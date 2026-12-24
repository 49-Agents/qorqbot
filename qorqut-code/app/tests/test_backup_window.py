"""What a backup window leaves behind, whatever ends it: the installation can be used again, now or after the next start.

The real service composition, barrier, nightly job and capture of ``test_backup_open_sessions``, with its stand-ins. Where the
process itself has to end, a child serves and is killed, and the test's process is the next start."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import pickle
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError, InvocationOptions, new_id
from qorqut_operations.storage.recovery_gate import DatabaseMaintenanceGate
from qorqut.bootstrap.initialize import owner_context
from qorqut.instance_paths import InstancePaths
from qorqut.managed_runtime import launcher
from qorqut.service import no_room
from qorqut.service.lifetime import ShutdownIncomplete
from qorqut.service.runtime import Runtime
from qorqut.service.ownership import InstanceOwnership
from qorqut.storage import backup_notices, maintenance_gate as gate_module, recovery
from qorqut.storage.maintenance_capture import _Run
from qorqut.storage.recovery import BackupStore

import test_extension_runtime as extension_runtime
from test_backup_open_sessions import BackupCase
from test_recovery_window import Disk

SLOW = "broadcast_dispatcher"


class WindowCase(BackupCase):
    def setUp(self):
        super().setUp()
        self.export_stand_in()

    def serve(self):
        runtime = super().serve()
        runtime.recovery_settler.interval = 0.05
        runtime.recovery_settler.stop()
        runtime.recovery_settler.start()
        return runtime

    def slow(self, runtime):
        """One real service that stays inside its pass until the returned event is set; the barrier gives it 10 s."""
        entered, release = threading.Event(), threading.Event()
        service = runtime.broadcast_dispatcher
        real = service.tick

        def tick():
            if not release.is_set():
                entered.set()
                release.wait(150)
            return real()
        service.tick = tick
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(30), "the service never entered its pass")
        runtime.maintenance_capture.quiesce_timeout = 10
        return release

    def refused(self, runtime):
        """The code a write is refused with, or ``None``."""
        try:
            result = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "tasks_create",
                                                {"scope": "global", "title": "Synthetic task"},
                                                InvocationOptions(idempotency_key=new_id()))
        except DomainError as error:
            return error.code
        return None if result.error is None else result.error["code"]

    def stopped(self, runtime):
        """Whether the stop was clean."""
        try:
            return runtime.stop().clean
        except ShutdownIncomplete as error:
            return error.report.clean

    def start_refused(self):
        """The refusal of a start whose process then ends, which is what gives the instance back."""
        tried, real = [], Runtime.start
        with mock.patch.object(Runtime, "start", lambda runtime: tried.append(runtime) or real(runtime)), \
                self.assertRaises(DomainError) as caught:
            self.serve()
        runtime, = tried
        runtime.database.close()
        runtime.ownership.release()
        return caught.exception

    def record(self):
        return gate_module.read_record(self.paths)

    def assert_saved_open(self, runtime):
        row = self.gate(runtime)
        self.assertTrue(row is None or row["state"] == "open", row)
        self.assertIsNone(self.record())

    def assert_usable(self, runtime):
        """Writes work and a new backup is complete."""
        self.assert_saved_open(runtime)
        self.assertIsNone(self.refused(runtime))
        generation = self.request(runtime, self.routine(runtime, "Nightly " + new_id()[:8]))
        capture = self.try_once(runtime, generation)
        self.assertEqual(capture["state"], "complete", capture)
        self.assertNotIn("quiescence_exit_error", capture["result"])
        self.assertIsNone(self.refused(runtime))

    def full_at_the_copy(self, runtime):
        """A nightly backup whose copy fails because the disk is full, and nothing can be written to the store after it."""
        disk = Disk(self)

        def create(store, *arguments, **options):
            disk.full = True
            raise DomainError("backup_incomplete", "synthetic", details={"owner_message": "There was not enough space."})
        generation = self.request(runtime, self.routine(runtime))
        with mock.patch.object(BackupStore, "create", create):
            self.assertEqual(self.try_once(runtime, generation)["error"]["code"], "backup_incomplete")
        return disk, generation

    def failed(self, runtime, code="recovery_not_quiescent"):
        capture = self.try_once(runtime, self.request(runtime, self.routine(runtime)))
        self.assertEqual((capture["state"], capture["error"]["code"]), ("failed", code), capture)
        return capture


class SameProcess(WindowCase):
    def test_a_slow_service_comes_back_with_all_others_once_it_has_stopped(self):
        runtime = self.serve()
        services, release = self.alive(runtime), self.slow(runtime)
        self.failed(runtime)
        quiescer = runtime.recovery_quiescer
        self.assert_saved_open(runtime)
        self.assertEqual((quiescer.paused, quiescer.paused_by, self.refused(runtime)), ("waiting", SLOW, "maintenance"))
        self.assertNotEqual(self.alive(runtime), services)
        time.sleep(1)                                               # it is asked many times, and time alone changes nothing
        self.assertEqual((quiescer.paused, self.refused(runtime)), ("waiting", "maintenance"))
        release.set()
        self.wait("everything back", lambda: quiescer.paused is None)
        self.assertEqual(self.alive(runtime), services)
        self.assert_usable(runtime)                                 # a later backup in the same process
        self.assertTrue(runtime.stop().clean)
        self.assert_usable(self.serve())

    def test_a_stop_while_the_slow_service_runs_is_incomplete_and_brings_nothing_back(self):
        runtime = self.serve()
        release = self.slow(runtime)
        self.failed(runtime)
        self.assertFalse(self.stopped(runtime))
        release.set()
        self.assertTrue(runtime.stop().clean)
        self.assertEqual([name for name, alive in self.alive(runtime).items() if alive], [])
        self.assert_usable(self.serve())

    def test_a_service_that_does_not_start_again_leaves_the_saved_gate_open(self):
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        with mock.patch.object(runtime.broadcast_dispatcher, "start", side_effect=RuntimeError("synthetic")):
            capture = self.try_once(runtime, generation)
        self.assertEqual(capture["state"], "complete")              # the copy is good; only leaving the window failed
        self.assertIn("quiescence_exit_error", capture["result"])
        self.assert_saved_open(runtime)
        self.assertEqual((runtime.recovery_quiescer.paused, runtime.recovery_quiescer.paused_by, self.refused(runtime)),
                         ("not_started", SLOW, "maintenance"))
        self.assertTrue(runtime.stop().clean)
        self.assert_usable(self.serve())

    def test_a_replaced_database_is_left_alone_and_the_earlier_file_put_back_works(self):
        runtime = self.serve()
        self.assertEqual(self.try_once(runtime, self.request(runtime, self.routine(runtime)))["state"], "complete")
        copied, = (self.paths.operations / ".runtime/backups").glob("[0-9a-f]*/state.sqlite3")
        aside = Path(tempfile.mkdtemp(dir=self.paths.instance_root.parent))
        self.addCleanup(shutil.rmtree, aside, True)
        live, real = Path(self.paths.database), BackupStore.create

        def create(store, *arguments, **options):
            for side in ("", "-wal", "-shm"):
                if Path(str(live) + side).exists():
                    os.replace(str(live) + side, aside / (live.name + side))
            shutil.copy2(copied, live)                              # what somebody might do by hand
            raise DomainError("backup_incomplete", "synthetic")
        generation = self.request(runtime, self.routine(runtime))
        with mock.patch.object(BackupStore, "create", create):
            capture = self.try_once(runtime, generation)
        self.assertIs(BackupStore.create, real)
        self.assertEqual(capture["state"], "failed")
        self.assertEqual(runtime.recovery_quiescer.paused, "replaced")
        before = live.read_bytes()
        self.assertEqual(self.refused(runtime), "maintenance")
        runtime.stop()
        self.assertEqual(live.read_bytes(), before)
        refusal = self.start_refused()
        self.assertEqual(refusal.code, "gate_record_mismatch")
        self.assertEqual(live.read_bytes(), before)
        for side in ("", "-wal", "-shm"):                           # not named in the message: it needs all three files
            Path(str(live) + side).unlink(missing_ok=True)
            if (aside / (live.name + side)).exists():
                os.replace(aside / (live.name + side), str(live) + side)
        self.assert_usable(self.serve())

    def titles(self, runtime):
        with runtime.database.read() as uow:
            return {row[0] for row in uow.connection.execute("SELECT title FROM tasks")}

    def older_copy(self):
        path = Path(tempfile.mkdtemp(dir=self.paths.instance_root.parent)) / "older.sqlite3"
        self.addCleanup(shutil.rmtree, path.parent, True)
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            connection.execute("VACUUM INTO ?", (str(path),))
        return path

    def test_a_database_replaced_before_the_backup_is_not_called_a_backup(self):
        runtime = self.serve()
        older, live = self.older_copy(), str(self.paths.database)
        close = self.open_session()                                 # the owner is told, also when a session is open all night
        self.call(runtime, "tasks_create", {"title": "Before"})
        aside = Path(tempfile.mkdtemp(dir=self.paths.instance_root.parent))
        self.addCleanup(shutil.rmtree, aside, True)
        for side in ("", "-wal", "-shm"):
            if os.path.exists(live + side):
                os.replace(live + side, aside / ("state" + side))
        shutil.copy2(older, live)
        before = Path(live).read_bytes()
        self.call(runtime, "tasks_create", {"title": "After"})
        self.failed(runtime, "database_replaced")
        self.assertEqual((runtime.recovery_quiescer.paused, self.refused(runtime)), ("replaced", "maintenance"))
        text = backup_notices.view(runtime)["notices"][0]["text"]   # status and the log say the same
        self.assertEqual(text, "Changes are paused, and no backup was made. The database file was replaced while Qorqbot was running. "
                         "After a restart Qorqbot uses the new file, and your latest changes are not in it. Copy what you need from "
                         "the dashboard first. Then restart Qorqbot.")
        with self.assertLogs("qorqut.storage.maintenance_capture", "WARNING") as log:
            runtime.maintenance_capture.log_notices()
        self.assertIn(text, "\n".join(log.output))
        self.assertEqual(list((self.paths.runtime / "backups").glob("*/state.sqlite3")), [])
        with ThreadPoolExecutor(20) as pool:                        # a page asks for many things at once
            for found in pool.map(lambda _number: self.titles(runtime), range(60)):
                self.assertLessEqual({"Before", "After"}, found)
        self.assertEqual(launcher.inspect_host(self.session_state).status, "running")
        close()
        self.assertTrue(self.stopped(runtime))
        self.assertEqual(Path(live).read_bytes(), before)
        for side in ("", "-wal", "-shm"):                           # the owner still has the three files: nothing is lost
            Path(live + side).unlink(missing_ok=True)
            if (aside / ("state" + side)).exists():
                os.replace(aside / ("state" + side), live + side)
        runtime = self.serve()
        self.assertLessEqual({"Before", "After"}, self.titles(runtime))
        self.assert_usable(runtime)

    def test_a_file_that_was_put_in_place_before_the_start_is_the_one_that_is_served(self):
        runtime = self.serve()
        self.assert_usable(runtime)
        older = self.older_copy()
        self.assertTrue(runtime.stop().clean)
        for side in ("-wal", "-shm"):
            Path(str(self.paths.database) + side).unlink(missing_ok=True)
        os.replace(older, self.paths.database)                      # as a restore or an update does it
        runtime = self.serve()
        for _ in range(2):
            self.assert_usable(runtime)
            for number in range(100):
                self.call(runtime, "tasks_create", {"title": f"Task {number}"})
            with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertTrue(runtime.stop().clean)
        self.assert_usable(self.serve())                            # and after one more start


class ClosedByAnOlderVersion(WindowCase):
    """The same row as an older version's window leaves, and no record of it."""

    def command(self, *options):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = gate_module.main(["--instance-root", str(self.paths.instance_root), *options, "open"])
        return code, json.loads(printed.getvalue())

    def test_the_refused_start_names_the_command_and_the_command_leads_to_a_start(self):
        runtime = self.serve()
        DatabaseMaintenanceGate(runtime.database).close()
        runtime.stop()
        refusal = self.start_refused()
        self.assertEqual(refusal.code, "maintenance")
        self.assertTrue(refusal.message.startswith("Qorqbot does not start. Qorqbot is closed, probably by a backup"))
        self.assertIn(gate_module.open_command(self.paths), refusal.message)
        code, answer = self.command()
        self.assertEqual((code, answer["error"]["code"]), (1, "gate_record_missing"))
        code, answer = self.command("--database-not-from-a-backup")
        self.assertEqual((code, answer["ok"]), (0, True), answer)
        self.assert_usable(self.serve())


def serve_in_child():
    """The process that ``ProcessEnds.ended`` starts: it serves the instance of the test, up to the point where it is killed."""
    child, notes, point, export, root, components, created, now = pickle.load(sys.stdin.buffer)

    def refuse(*_arguments, **_options):
        raise launcher.LaunchError("driver_unavailable", "no client runs in this test")
    case = ProcessEnds(child)
    case.export, case.paths, case.created = export, InstancePaths(root, components), created
    case.now, case.refuse_client = now, refuse
    try:
        with mock.patch.object(launcher, "start_host", refuse):
            extension_runtime.RuntimeCase.setUp(case)
            case.export_stand_in()
            getattr(case, child)(notes, point)
    except BaseException:  # noqa: BLE001 - the test shows it
        (notes / "error").write_text(traceback.format_exc())
    os._exit(1)


class ProcessEnds(WindowCase):
    """The child serves, makes a backup and stops at ``point``; there it is killed with signal 9."""

    def child(self, notes, point):
        def reached(*_arguments, **_options):
            (notes / "reached").write_text(point)
            threading.Event().wait(300)
        runtime = self.serve()
        if point == "with a change half done":
            self.half_done(runtime)
        if point == "with a copy half made":
            self.assert_usable(runtime)                             # a complete backup lies beside it
        target, name, before = {
            "with a change half done": (gate_module.RecordedGate, "close", False),
            "before the gate closes": (gate_module.RecordedGate, "close", True),
            "after it closed": (gate_module.RecordedGate, "established", True),
            "during the copy": (BackupStore, "create", False),
            "with a copy half made": (recovery, "_capture_authored", True),
            "before the record is removed": (gate_module, "remove_record", True)}[point]
        real = getattr(target, name)

        def stopped(*arguments, **options):
            if not before:                                          # the copy is made, and the window still open
                real(*arguments, **options)
            reached()
        generation = self.request(runtime, self.routine(runtime, "Nightly " + new_id()[:8]))
        with mock.patch.object(target, name, stopped):
            self.try_once(runtime, generation)

    def half_done(self, runtime):
        """A note whose file is written and whose record is not, because the database did not take it: its claims stay until it is
        tried again. (An error of the file system itself is tried again only by a start.)"""
        applier = runtime.application.file_executor.file_applier

        def fails(*_arguments):
            raise sqlite3.OperationalError("synthetic")
        applier.after_replace = fails
        result = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "notes_create",
                                            {"title": "Half done", "body": "Synthetic"},
                                            InvocationOptions(idempotency_key=new_id()))
        assert result.status == "error" and self.claims() > 0, (result.error, self.claims())
        applier.apply = fails                                       # nothing in this process finishes it

    def claims(self):
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            return connection.execute("SELECT COUNT(*) FROM resource_claims").fetchone()[0]

    def slow_child(self, notes, _point):
        runtime = self.serve()
        self.slow(runtime)
        self.failed(runtime)
        (notes / "clean").write_text(str(self.stopped(runtime)))
        (notes / "reached").write_text("stopped")
        threading.Event().wait(300)

    def ended(self, point, child="child"):
        notes = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, notes, True)
        # A new process, not a fork: on macOS a forked copy of a process with threads can stop for good.
        with mock.patch.dict(os.environ, PYTHONPATH=os.pathsep.join(os.path.abspath(item) for item in sys.path if item)):
            process = subprocess.Popen([sys.executable, "-B", "-c", "import test_backup_window; test_backup_window.serve_in_child()"],
                                       stdin=subprocess.PIPE)
        with process.stdin:
            pickle.dump((child, notes, point, self.export, self.paths.instance_root, dict(self.paths.components), self.created,
                         self.now), process.stdin)
        try:
            end = time.monotonic() + 240
            while not (notes / "reached").exists():
                if (notes / "error").exists():
                    self.fail((notes / "error").read_text())
                self.assertIsNone(process.poll(), "the child ended before the point")
                self.assertLess(time.monotonic(), end, "the child did not reach the point")
                time.sleep(0.05)
        finally:
            process.kill()
            process.wait()
        return notes

    def killed(self, point, state, phase):
        """A start by itself opens it, finishes what the killed process left, and can make a backup."""
        self.ended(point)
        row, record = gate_module._saved_row(self.paths.database), self.record()
        self.assertEqual((gate_module.known_reason(row), record and record["phase"]), (state, phase))
        if record:
            self.assertEqual((record["closed_by"], gate_module.fits(record, row)), ("nightly", state == "backup"))
        self.assert_usable(self.serve())

    def test_killed_before_the_gate_closes(self):
        self.killed("before the gate closes", "open", None)

    def test_killed_after_it_closed(self):
        self.killed("after it closed", "backup", "closing")

    def test_killed_during_the_copy(self):
        self.killed("during the copy", "backup", "established")

    def test_the_start_after_a_copy_was_cut_off_removes_the_half_copy(self):
        self.ended("with a copy half made")
        backups = self.paths.runtime / "backups"
        half, = backups.glob(".incomplete-*")
        self.assertTrue((half / "state.sqlite3").is_file())
        complete, = (path for path in backups.iterdir() if path != half)
        before = {path: path.read_bytes() for path in complete.rglob("*") if path.is_file()}
        holder = InstanceOwnership(self.paths).acquire()            # another Qorqbot may be making this copy
        try:
            self.assertEqual(self.start_refused().code, "instance_in_use")
            self.assertTrue((half / "state.sqlite3").is_file())
        finally:
            holder.release()
        runtime = self.serve()
        self.assertFalse(half.exists())
        self.assertEqual({path: path.read_bytes() for path in complete.rglob("*") if path.is_file()}, before)
        self.assert_usable(runtime)

    def test_killed_before_the_record_is_removed(self):
        self.killed("before the record is removed", "open", "established")

    def test_a_change_that_was_half_done_is_finished_once_by_the_start(self):
        self.ended("with a change half done")
        self.assertEqual(gate_module.known_reason(gate_module._saved_row(self.paths.database)), "backup")
        self.assertGreater(self.claims(), 0)
        for _ in range(2):                                          # the second start has nothing left to finish
            runtime = self.serve()
            listed = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "notes_list", {}, {})
            self.assertEqual(listed.status, "ok", listed.error)
            notes = [item["metadata"]["title"] for item in listed.data["items"]]
            self.assertEqual((notes.count("Half done"), self.claims()), (1, 0), notes)
            self.assert_usable(runtime)
            runtime.stop()

    def test_every_failed_backup_says_that_an_earlier_change_is_half_finished_until_a_start_clears_it(self):
        """As after a full disk: the file is written, and the database did not take the rest. Only a start takes that up."""
        runtime = self.serve()
        error = DomainError("storage_error", "Operational storage failed")
        with mock.patch.object(runtime.application.file_executor.file_applier, "after_replace", side_effect=error):
            result = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), "notes_create",
                                                {"title": "Half done", "body": "Synthetic"}, InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "error")
        self.assertGreater(self.claims(), 0)
        cards = []
        for time_of_day in ("first", "second"):
            with self.subTest(time_of_day):
                capture = self.try_once(runtime, self.request(runtime, self.routine(runtime, "Nightly " + time_of_day)))
                self.assertEqual((capture["state"], capture["error"]["code"]), ("failed", "recovery_not_quiescent"), capture)
                runtime.maintenance_capture.poll_once()
                card, = backup_notices.view(runtime)["notices"]
                self.assertRegex(card["text"], "did not finish\\. An earlier change is only half finished, so no backup can be made\\. "
                                               "Restart Qorqbot to clear this\\. There is no complete backup yet\\.$")
                cards.append(card["id"])
                backup_notices.close(runtime, card["id"])            # closed by the owner; the next failure is told again
                self.now += 60                                       # no two backups are asked for at the same moment
        self.assertEqual(len(set(cards)), 2)
        self.assertTrue(runtime.stop().clean)
        self.assert_usable(self.serve())

    def test_a_change_that_the_next_start_finishes_is_not_called_half_finished(self):
        runtime = self.serve()
        self.half_done(runtime)
        self.failed(runtime)
        runtime.maintenance_capture.poll_once()
        card, = backup_notices.view(runtime)["notices"]
        self.assertIn("Qorqbot could not pause its own work.", card["text"])

    def test_the_command_opens_it_too_and_a_start_follows(self):
        self.ended("during the copy")
        code, answer = ClosedByAnOlderVersion.command(self)
        self.assertEqual((code, answer["ok"]), (0, True), answer)
        opened = answer["result"]
        self.assertEqual((opened["state"], opened["closed_by"]), ("opened", "nightly"))
        self.assert_usable(self.serve())

    def test_a_slow_service_that_never_stops_does_not_lock_the_next_start(self):
        notes = self.ended("stopped", "slow_child")
        self.assertEqual((notes / "clean").read_text(), "False")
        self.assertIsNone(self.record())
        self.assert_usable(self.serve())


class WhatTheOwnerIsTold(ProcessEnds):
    """The facts reach ``backup_runs`` also when writes were refused, or the process ended, before they could be written."""
    for _name in [name for name in dir(ProcessEnds) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def polled_until_told(self, runtime):
        """The job itself may hold the request at the first look. Two more tries afterwards: they change nothing."""
        def step():
            runtime.maintenance_capture.poll_once(_Run())
            return backup_notices.view(runtime)["notices"]
        self.wait("a card", step)
        for _ in range(2):
            runtime.maintenance_capture.poll_once(_Run())

    def told(self, runtime):
        runtime.maintenance_capture.poll_once()
        return [(item["kind"], item["text"]) for item in backup_notices.view(runtime)["notices"]]

    def test_a_backup_that_a_stop_leaves_to_the_next_start_is_no_failed_one(self):
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        real = runtime.recovery_quiescer.quiesce

        def quiesce(**options):
            runtime.application.writer_admission.begin_shutdown()
            return real(**options)
        runtime.recovery_quiescer.quiesce = quiesce
        self.assertEqual(self.try_once(runtime, generation)["state"], "requested")
        self.assertEqual((self.told(runtime), backup_notices.rows(runtime.database)), ([], []))
        self.assertTrue(runtime.stop().clean)
        self.assertEqual(self.told(self.serve()), [])

    def test_a_slow_service_first_as_a_pause_and_then_as_a_failed_backup(self):
        runtime = self.serve()
        release = self.slow(runtime)
        self.failed(runtime)
        (kind, text), = self.told(runtime)
        self.assertEqual(kind, "paused")
        self.assertIn("a part of Qorqbot (Broadcasts) did not stop in time", text)
        self.assertEqual(backup_notices.rows(runtime.database), [])
        release.set()
        self.wait("everything back", lambda: runtime.recovery_quiescer.paused is None)
        (kind, text), = self.told(runtime)
        self.assertEqual(kind, "failed")
        self.assertIn("A part of Qorqbot (Broadcasts) did not stop in time. There is no complete backup yet.", text)

    def test_the_log_says_once_what_the_card_says_and_that_changes_are_open_again(self):
        runtime = self.serve()
        capture = runtime.maintenance_capture
        with self.assertNoLogs("qorqut.storage.maintenance_capture", "WARNING"):
            capture.log_notices()
        release = self.slow(runtime)
        self.failed(runtime)

        def logged():
            """What two passes of the service write."""
            with self.assertLogs("qorqut.storage.maintenance_capture", "WARNING") as written:
                for _ in range(2):
                    capture.poll_once()
                    capture.log_notices()
            return [record.getMessage() for record in written.records]
        line, = logged()
        self.assertTrue(line.startswith("Backup: A backup could not start because a part of Qorqbot (Broadcasts) did not stop"), line)
        release.set()
        self.wait("everything back", lambda: runtime.recovery_quiescer.paused is None)
        first, second = logged()
        self.assertEqual(first, "Changes are open again.")
        self.assertIn("A part of Qorqbot (Broadcasts) did not stop in time. There is no complete backup yet.", second)
        capture.poll_once()
        with self.assertNoLogs("qorqut.storage.maintenance_capture", "WARNING"):
            capture.log_notices()

    def test_a_slow_service_whose_process_ended_first(self):
        self.ended("stopped", "slow_child")
        (kind, text), = self.told(self.serve())
        self.assertEqual(kind, "failed")
        self.assertIn("(Broadcasts) did not stop in time.", text)

    def test_a_cut_off_backup_at_every_such_start(self):
        for count in ("The last backup was cut off", "The last 2 backups were cut off"):
            self.ended("with a copy half made")
            runtime = self.serve()
            with mock.patch.object(backup_notices, "made_at", return_value=None):    # the start may have made the backup again
                told = self.told(runtime)
            self.assertTrue(any(kind == "cut_off" and text.startswith(count) for kind, text in told), told)
            self.assertTrue(runtime.stop().clean)

    def test_a_saved_gate_that_could_not_be_opened_is_opened_by_the_restart_the_card_names(self):
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        with mock.patch.object(gate_module.RecordedGate, "restore", side_effect=OSError("synthetic")):
            self.try_once(runtime, generation)
        (kind, text), *_ = self.told(runtime)
        self.assertEqual((kind, text), ("paused", "Changes have been paused since the last backup. Restart Qorqbot."))
        self.assertEqual(self.refused(runtime), "maintenance")
        self.assertTrue(runtime.stop().clean)
        self.assert_usable(self.serve())

    def test_a_replaced_database_that_is_open_is_served_after_the_restart_the_card_names(self):
        runtime = self.serve()
        live = Path(self.paths.database)

        def create(store, *arguments, **options):
            connection = sqlite3.connect(live)
            connection.execute("VACUUM INTO ?", (str(live) + ".new",))
            connection.close()
            connection = sqlite3.connect(str(live) + ".new")
            connection.execute("DELETE FROM maintenance_state")
            connection.commit()
            connection.close()
            for side in ("-wal", "-shm"):
                Path(str(live) + side).unlink(missing_ok=True)
            os.replace(str(live) + ".new", live)
            raise DomainError("backup_incomplete", "synthetic")
        generation = self.request(runtime, self.routine(runtime))
        with mock.patch.object(BackupStore, "create", create):
            self.assertEqual(self.try_once(runtime, generation)["state"], "failed")
        text = backup_notices.view(runtime)["notices"][0]["text"]
        self.assertEqual(text, "Changes have been paused since the last backup. The database file was replaced while Qorqbot was "
                         "running. After a restart Qorqbot uses the new file, and your latest changes are not in it. Restart Qorqbot.")
        runtime.stop()
        self.assert_usable(self.serve())

    def test_a_receipt_that_cannot_be_written_stops_nothing_and_is_told(self):
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        maintenance, drain = runtime.maintenance_capture.maintenance, self.watch_stops()
        gate, services = self.gate(runtime), self.alive(runtime)
        with mock.patch.object(type(maintenance), "write_receipt", side_effect=OSError(28, "No space left on device")):
            self.polled_until_told(runtime)
        self.assert_untouched(runtime, drain, gate, services)
        (kind, text), = [(item["kind"], item["text"]) for item in backup_notices.view(runtime)["notices"]]
        self.assertEqual(kind, "failed")
        self.assertIn(" did not start. Qorqbot could not write to its own folder. The disk may be full.", text)
        self.assertEqual(self.try_once(runtime, generation)["state"], "complete")       # there is room again, and time left
        self.assertEqual(backup_notices.view(runtime)["notices"], [])

    def test_a_disk_that_takes_neither_the_receipt_nor_the_row_is_told_at_once_and_stays_one_card(self):
        runtime = self.serve()
        self.request(runtime, self.routine(runtime))
        maintenance, drain = runtime.maintenance_capture.maintenance, self.watch_stops()
        gate, services = self.gate(runtime), self.alive(runtime)
        disk = Disk(self)
        with mock.patch.object(type(maintenance), "write_receipt", side_effect=OSError(28, "No space left on device")):
            disk.full = True
            self.polled_until_told(runtime)
            card, = backup_notices.view(runtime)["notices"]
            self.assertEqual(backup_notices.rows(runtime.database), [])
            disk.full = False
            self.assert_untouched(runtime, drain, gate, services)
            runtime.maintenance_capture.poll_once()
            self.assertEqual([row["id"] for row in backup_notices.rows(runtime.database)], [card["id"]])
        self.assertEqual(backup_notices.view(runtime)["notices"], [card])
        self.assertEqual(card["kind"], "failed")
        self.assertIn(" did not start. Qorqbot could not write to its own folder. The disk may be full.", card["text"])

    def test_a_full_disk_at_the_end_of_the_window_pauses_until_there_is_room(self):
        runtime = self.serve()
        services = self.alive(runtime)
        disk, generation = self.full_at_the_copy(runtime)
        time.sleep(0.5)                                             # it is tried many times
        (first, pause), (second, failed) = self.told(runtime)
        self.assertEqual((first, pause), ("paused", "Changes have been paused since the last backup. Qorqbot could not write to its "
                                          "database. The disk may be full. Free some space. Changes open again by themselves."))
        self.assertEqual(second, "failed")
        self.assertIn(" did not finish. There was not enough space. There is no complete backup yet.", failed)
        self.assertEqual((self.refused(runtime), self.gate(runtime)["state"], self.alive(runtime)), ("maintenance", "closed", services))
        with self.assertRaises(DomainError) as caught:
            backup_notices.close(runtime, generation)
        self.assertEqual((caught.exception.code, backup_notices.refusal(runtime)["reason"]), ("maintenance", "unwritable"))
        disk.full = False
        self.wait("everything back", lambda: runtime.recovery_quiescer.paused is None)
        self.assertEqual(self.told(runtime), [("failed", failed)])
        self.assertEqual([row["id"] for row in backup_notices.rows(runtime.database)], [generation])
        self.assertEqual(backup_notices.close(runtime, generation)["notices"], [])
        self.assertEqual(self.alive(runtime), services)
        self.assert_usable(runtime)

    def test_a_restart_while_the_disk_is_full_loses_nothing(self):
        runtime = self.serve()
        self.call(runtime, "tasks_create", {"title": "Kept"})
        disk, generation = self.full_at_the_copy(runtime)
        runtime.stop()
        self.assertEqual(self.record()["backup_id"], generation)
        refusal = self.start_refused()
        self.assertTrue(no_room.stopped_by_disk(refusal), refusal)
        self.assertEqual(self.record()["backup_id"], generation)
        disk.full = False
        runtime = self.serve()
        with runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM tasks WHERE title='Kept'").fetchone()[0], 1)
        (kind, text), = self.told(runtime)                          # one card for that backup, not also that it was cut off
        self.assertEqual(kind, "failed")
        self.assertIn("There was not enough space.", text)
        self.assert_usable(runtime)

    def test_a_complete_backup_is_not_called_cut_off_when_qorqbot_ends_before_the_gate_is_open(self):
        """The copy is good and recorded, then the disk is full. Only a record that says itself that it is complete counts."""
        disk, real, remember = Disk(self), BackupStore.create, BackupStore._remember
        for says, kinds in ((True, []), (False, ["cut_off"])):
            runtime = self.serve()

            def create(store, *arguments, **options):
                metadata = real(store, *arguments, **options)
                if not says:                                            # as an earlier version wrote it
                    remember(store, metadata["generation_id"], "complete",
                             metadata={name: value for name, value in metadata.items() if name != "complete"})
                disk.full = True
                return metadata
            generation = self.request(runtime, self.routine(runtime, "Nightly " + new_id()[:8]))
            with mock.patch.object(BackupStore, "create", create):
                self.assertEqual(self.try_once(runtime, generation)["state"], "complete")
            self.assertEqual(runtime.recovery_quiescer.paused, "unwritable")
            runtime.stop()
            disk.full = False
            runtime = self.serve()
            self.assertEqual([kind for kind, _ in self.told(runtime)], kinds)
            self.assertTrue(runtime.stop().clean)

    def test_a_session_found_open_until_the_time_limit(self):
        runtime = self.serve()
        self.open_session()
        generation = self.request(runtime, self.routine(runtime))
        self.try_once(runtime, generation)
        self.now = self.captured(runtime, generation)["request"]["deadline_at"] - 59
        self.assertEqual(self.try_once(runtime, generation)["state"], "failed")
        (kind, text), = self.told(runtime)
        self.assertEqual(kind, "failed")
        self.assertIn("did not start, because an agent session was open.", text)


if __name__ == "__main__":
    unittest.main()
