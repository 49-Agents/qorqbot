"""The record of who closed an installation's writes, and the command that opens them (``storage.maintenance_gate``).

A synthetic empty store in a private folder; no service, no agent program. Every refusal is checked to have changed nothing."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from qorqut.composition.assembly import host_assembly
from qorqut.extensions import NO_EXTENSIONS
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.service.ownership import InstanceOwnership
from qorqut.storage import backup_place, maintenance_gate as gate
from qorqut_operations.contracts import DomainError, new_id, utc_now
from qorqut_operations.storage.admission import InstallationRecoveryLock
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.recovery_gate import DatabaseMaintenanceGate, RECOVERY_MESSAGE
from qorqut_system import private_files

OPTION = "--database-not-from-a-backup"


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.paths = self.installation("instance")
        selected = mock.patch("qorqut.extensions.installed_selection", return_value=NO_EXTENSIONS)
        selected.start()
        self.addCleanup(selected.stop)

    def installation(self, name):
        private_files.make_private_directory(self.root / name, parents=True)
        (self.root / name / "operations" / ".runtime").mkdir(parents=True, mode=0o700)
        paths = InstancePaths(self.root / name, {})
        Database(paths.database, assembly=host_assembly(ChangeFeed())).initialize_target().close()
        return paths

    def store(self, paths=None):
        database = Database((paths or self.paths).database, assembly=host_assembly(ChangeFeed())).open_existing()
        self.addCleanup(database.close)
        return database

    def row(self, paths=None):
        with contextlib.closing(sqlite3.connect((paths or self.paths).database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM maintenance_state WHERE id='service'").fetchone()
        return dict(row) if row else None

    def execute(self, statement, values=(), paths=None):
        with contextlib.closing(sqlite3.connect((paths or self.paths).database)) as connection:
            connection.execute(statement, values)
            connection.commit()

    def close(self, message=RECOVERY_MESSAGE, state="closed", paths=None):
        """Close the row the way the code does: insert, or update at the next revision."""
        now = utc_now()
        if self.row(paths) is None:
            self.execute("INSERT INTO maintenance_state VALUES ('service',?,?,1,?,?)", (state, message, now, now), paths)
        else:
            self.execute("UPDATE maintenance_state SET state=?,message=?,revision=revision+1,updated_at=?", (state, message, now), paths)
        return self.row(paths)

    def record(self, *, paths=None, **changes):
        paths = paths or self.paths
        row = self.row(paths)
        record = {"schema_version": 1, "kind": "backup", "closed_by": "nightly", "backup_id": new_id(), "phase": "established",
                  "previous": None, "row": {"revision": row["revision"], "updated_at": row["updated_at"]}, "refusal": None,
                  "root": str(paths.operations), "parts": [], "written_at": utc_now(), **changes}
        gate.write_record(paths, record)
        return record

    def run_command(self, command="open", *options, paths=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = gate.main([command, "--instance-root", str((paths or self.paths).instance_root), *options])
        return status, json.loads(output.getvalue())

    def state(self, paths=None):
        """What must not change on a refusal: the whole store by its rows, and every file below ``operations`` but the locks."""
        paths = paths or self.paths
        with contextlib.closing(sqlite3.connect(paths.database)) as connection:
            rows = list(connection.iterdump())
        files = {str(path): path.read_bytes() if not path.is_symlink() else os.readlink(path)
                 for path in sorted(paths.operations.rglob("*")) if (path.is_symlink() or path.is_file())
                 and not path.name.startswith("operations.sqlite3") and path.suffix != ".lock"}
        return rows, files

    def refused(self, code, *, paths=None, both=True):
        """``open`` refuses with ``code``, without and with the option, and changes nothing."""
        before = self.state(paths)
        for options in ([], [OPTION]) if both else ([],):
            with self.subTest(code=code, options=options):
                status, answer = self.run_command("open", *options, paths=paths)
                self.assertEqual((status, answer["ok"], answer["error"]["code"]), (1, False, code), answer)
                self.assertEqual(self.state(paths), before)
        return answer["error"]


class LeftOver(Case):
    """The record of an earlier closing lies beside a later one that has none, as after a backup of an older version that was cut
    off. The owner is asked, as without any record, and nothing opens by itself."""

    def start(self):
        ownership = InstanceOwnership(self.paths).acquire()
        try:
            return gate.reopen_after_cut_off(self.paths, self.store(), ownership)
        finally:
            ownership.release()

    def asked(self):
        """Every way says the same: the start leaves it closed, the status names the command, the command wants the statement."""
        before = self.state()
        self.assertIsNone(self.start())
        self.assertIn("then run:\n", gate.advice(self.paths))
        status = self.run_command("status")[1]["result"]
        self.assertEqual((status["refused"]["code"], status["reason"]), ("gate_record_missing", "backup"))
        self.assertNotIn("closed_by", status)                          # what the record says is about another closing
        self.refused("gate_record_missing", both=False)
        self.assertEqual(self.state(), before)
        answer = self.run_command("open", OPTION)[1]["result"]
        self.assertEqual((answer["kind"], answer["closed_by"], answer["backup_id"]), ("backup", None, None))
        self.assertIsNone(gate.read_record(self.paths))
        self.assertIsNone(self.start())
        self.assertEqual(self.run_command()[1]["result"]["state"], "already_open")

    def test_a_later_closing_of_the_same_row(self):
        self.close("", state="open")
        self.close()
        self.record()
        self.close("", state="open")
        self.close()
        self.execute("UPDATE maintenance_state SET updated_at='2026-01-01T00:00:00.000000Z'")      # the clock was set back
        self.asked()

    def test_a_row_that_was_deleted_and_made_again(self):
        self.close()
        self.record()
        self.execute("DELETE FROM maintenance_state")
        self.assertEqual(self.close()["revision"], 1)
        self.asked()

    def closing_that_is_never_saved(self):
        """What a process leaves that ends after it wrote the record and before its closing is saved."""
        real = gate.RecordedGate(self.store(), self.paths)
        real.window = ("nightly", new_id())

        def closing(closure):
            type(real).closing(real, closure)
            raise KeyboardInterrupt
        before = self.row()
        with mock.patch.object(real, "closing", closing), self.assertRaises(KeyboardInterrupt):
            real.close()
        self.assertEqual(self.row(), before)
        self.assertIsNotNone(gate.read_record(self.paths))

    def test_a_record_whose_closing_was_never_saved(self):
        """The later closing has the very revision that the record names."""
        for first in (None, "a note"):
            with self.subTest(first):
                if first:
                    self.close(first, state="open")
                self.closing_that_is_never_saved()
                self.assertEqual(self.close()["revision"], gate.read_record(self.paths)["row"]["revision"])
                self.asked()

    def test_the_next_start_removes_a_record_whose_closing_was_never_saved(self):
        self.closing_that_is_never_saved()
        self.assertIsNone(self.start())
        self.assertIsNone(gate.read_record(self.paths))

    def test_a_record_that_belongs_to_this_closing_still_opens_it(self):
        for phase in ("closing", "established"):
            with self.subTest(phase):
                closing = gate.RecordedGate(self.store(), self.paths)
                closing.window = ("nightly", new_id())
                closure = closing.close()
                if phase == "established":
                    closing.established(closure)
                record = gate.read_record(self.paths)
                self.assertEqual((record["phase"], record["row"]), (phase, {name: self.row()[name] for name in ("revision", "updated_at")}))
                self.assertEqual(self.start(), record)
                self.assertIsNone(self.row())


class KnownReason(Case):
    def test_the_list_of_texts_is_closed(self):
        self.assertEqual(gate.known_reason(None), "open")
        for state, message, wanted in (("open", "", "open"), ("open", "anything", "open"), ("closed", RECOVERY_MESSAGE, "backup"),
                                       ("closed", gate.REHEARSAL_MESSAGE, "restore"), ("closed", gate.FULL_RESTORE_MESSAGE, "restore"),
                                       ("closed", "", None), ("closed", RECOVERY_MESSAGE + ".", None),
                                       ("draining", RECOVERY_MESSAGE, None), ("retired", RECOVERY_MESSAGE, None)):
            self.assertEqual(gate.known_reason({"state": state, "message": message}), wanted, (state, message))

    def test_the_barrier_writes_the_text_this_module_knows(self):
        DatabaseMaintenanceGate(self.store()).close()
        self.assertEqual(gate.known_reason(self.row()), "backup")


class Opened(Case):
    def test_an_open_gate_is_already_open_and_nothing_changes(self):
        for close_first in (False, True):
            if close_first:
                self.close("", state="open")
            before = self.state()
            status, answer = self.run_command()
            self.assertEqual((status, answer), (0, {"ok": True, "result": {"state": "already_open", "next": "Start Qorqbot again."}}))
            self.assertEqual(self.state(), before)

    def test_a_backup_closure_with_its_record_is_undone_exactly(self):
        for previous, row_before in ((None, None), ({"state": "open", "message": "a note"}, "a note")):
            with self.subTest(previous=previous):
                if row_before is not None:
                    self.close(row_before, state="open")
                self.close()
                record = self.record(previous=previous)
                status, answer = self.run_command()
                self.assertEqual((status, answer["result"]), (0, {
                    "state": "opened", "kind": "backup", "closed_by": "nightly", "backup_id": record["backup_id"],
                    "phase": "established", "unfinished_changes": 0, "next": "Start Qorqbot again."}))
                row = self.row()
                self.assertEqual(None if row is None else {key: row[key] for key in ("state", "message")}, previous)
                self.assertIsNone(gate.read_record(self.paths))
                self.assertEqual(self.run_command()[1]["result"]["state"], "already_open")

    def test_the_real_gate_closure_is_opened(self):
        closure = DatabaseMaintenanceGate(self.store()).close()
        row = self.row()
        self.assertEqual(row["revision"], closure.revision)
        self.record()
        self.assertEqual(self.run_command()[0], 0)
        self.assertIsNone(self.row())

    def test_an_installation_closed_by_an_older_version_needs_the_statement(self):
        self.close()
        error = self.refused("gate_record_missing", both=False)
        self.assertIn(OPTION, error["message"])
        status, answer = self.run_command("open", OPTION)
        self.assertEqual((status, answer["result"]["kind"], answer["result"]["closed_by"]), (0, "backup", None))
        self.assertEqual((self.row()["state"], self.row()["message"]), ("open", ""))

    def test_a_record_that_cannot_be_removed_afterwards_is_no_refusal(self):
        """The opening is saved by then. The record fits nothing any more, and a later start removes it."""
        self.close()
        self.record()
        with mock.patch.object(gate.private_files, "remove_entry", side_effect=OSError("synthetic")), \
                self.assertLogs(gate.LOGGER, "WARNING"):
            self.assertEqual(self.run_command()[1]["result"]["state"], "opened")
            self.assertIsNone(self.row())
            self.assertIsNotNone(gate.read_record(self.paths))
            ownership = InstanceOwnership(self.paths).acquire()
            try:
                self.assertIsNone(gate.reopen_after_cut_off(self.paths, self.store(), ownership))      # the start goes on
            finally:
                ownership.release()
        self.assertEqual(self.run_command()[1]["result"]["state"], "already_open")

    def test_an_unreadable_record_is_like_none(self):
        self.close()
        for data in (b"", b"{", b"[]", b'{"schema_version": 2}'):
            private_files.replace_entry(self.paths.runtime, gate.RECORD, data)
            self.refused("gate_record_missing", both=False)
        self.assertEqual(self.run_command("open", OPTION)[0], 0)
        self.assertFalse((self.paths.runtime / gate.RECORD).exists())

    def claim(self):
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("INSERT INTO resource_claims VALUES ('documents','document','one','apply',?)", (utc_now(),))
            connection.commit()

    def test_an_open_claim_does_not_stop_a_backup_closure_and_is_kept_and_named(self):
        self.claim()
        self.close()
        self.record()
        status, answer = self.run_command()
        self.assertEqual((status, answer["result"]["unfinished_changes"]), (0, 1))
        with contextlib.closing(sqlite3.connect(self.paths.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM resource_claims").fetchone()[0], 1)

    def test_an_open_claim_stops_a_finished_restore(self):
        self.close(gate.REHEARSAL_MESSAGE)
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=["operations"])
        self.claim()
        self.refused("effects_in_progress")


class StaysClosed(Case):
    def test_a_rehearsal(self):
        for message in (gate.REHEARSAL_MESSAGE, gate.FULL_RESTORE_MESSAGE):
            self.close(message)
            self.refused("restore_rehearsal")
            self.record()                                   # a backup's record says nothing about a restore
            self.refused("restore_rehearsal")
            gate.remove_record(self.paths)

    def test_a_record_copied_from_another_folder(self):
        other = self.installation("other")
        self.close(gate.REHEARSAL_MESSAGE, paths=other)
        gate.record_finished_restore(other, backup_id=new_id(), original_root=other.operations, parts=[])
        shutil.copyfile(other.database, self.paths.database)
        shutil.copy2(other.runtime / gate.RECORD, self.paths.runtime / gate.RECORD)
        self.refused("restore_other_root")
        self.assertEqual(self.run_command(paths=other)[0], 0)          # control: at its own place it opens

    def test_a_backup_record_of_another_folder(self):
        self.close()
        self.record(root=str(self.root / "other/operations"))
        self.refused("gate_record_mismatch")

    def test_an_unfinished_restore(self):
        self.close()
        self.record()
        journal = self.paths.context.parent / f".{self.paths.context.name}.context-restore.json"
        signs = [(self.paths.runtime / "restore-incomplete.json", b"{}"), (self.paths.runtime / "restore-incomplete.json.held-1", b""),
                 (journal, b'{"phase": "bound"}'), (journal, b"{"), (journal, b"[]"), (journal, b"{}")]
        for path, data in signs:
            path.write_bytes(data)
            self.assertEqual(self.refused("restore_unfinished")["details"]["sign"], path.name)
            path.unlink()
        target = self.root / "journal"
        target.write_text('{"phase": "complete"}')
        journal.symlink_to(target)
        self.refused("restore_unfinished")
        journal.unlink()
        journal.write_text('{"phase": "complete"}')                    # stays after a good restore
        self.assertEqual(self.run_command()[0], 0)

    def test_a_row_that_is_older_than_the_record(self):
        """The file may be an earlier one: by its revision, or by its time where the revision is the same."""
        self.close("", state="open")
        self.close()
        for changed in ("revision=1", "updated_at='2026-01-01T00:00:00.000000Z'",
                        "revision=1,updated_at='2099-01-01T00:00:00.000000Z'"):
            with self.subTest(changed):
                self.record()
                before = self.row()
                self.execute("UPDATE maintenance_state SET " + changed)
                self.refused("gate_record_mismatch")
                self.execute("UPDATE maintenance_state SET revision=?,updated_at=?", (before["revision"], before["updated_at"]))

    def test_a_row_of_revision_1_that_is_older_than_the_record(self):
        self.close()
        self.record()
        self.execute("UPDATE maintenance_state SET updated_at='2026-01-01T00:00:00.000000Z'")
        self.refused("gate_record_mismatch")

    def test_a_finished_restore_that_was_changed_by_hand(self):
        self.close(gate.REHEARSAL_MESSAGE)
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=[])
        self.close(gate.REHEARSAL_MESSAGE)
        self.refused("restore_rehearsal")

    def test_a_reason_this_version_does_not_know(self):
        for state, message in (("closed", "Something else"), ("closed", ""), ("draining", RECOVERY_MESSAGE), ("retired", "")):
            self.close(message, state=state)
            self.refused("maintenance_reason_unknown")
            self.record()
            self.refused("maintenance_reason_unknown")
            gate.remove_record(self.paths)

    def test_while_qorqbot_runs(self):
        self.close()
        self.record()
        ownership = InstanceOwnership(self.paths).acquire()
        self.addCleanup(ownership.release)
        self.refused("instance_in_use")

    def test_while_another_process_is_in_a_window(self):
        self.close()
        self.record()
        with InstallationRecoveryLock(LockPaths.under(self.paths.locks).recovery).shared(timeout=0):
            self.refused("recovery_in_progress")
        self.assertEqual(self.run_command()[0], 0)                     # both locks were given back

    def test_a_missing_installation_or_a_foreign_store(self):
        missing = InstancePaths(self.root / "nothing", {})
        status, answer = self.run_command(paths=missing)
        self.assertEqual((status, answer["error"]["code"]), (1, "ownership_unavailable"))
        self.assertFalse((self.root / "nothing").exists())
        self.close()
        self.record()
        self.execute("CREATE TABLE stranger (id TEXT)")
        self.refused("invalid_database")


class FinishedRestore(Case):
    def setUp(self):
        super().setUp()
        self.close(gate.FULL_RESTORE_MESSAGE)
        self.values = {"backup_id": new_id(), "original_root": self.paths.operations, "parts": ["operations", "config"]}

    def fails(self, code, **changes):
        before = self.state()
        with self.assertRaises(DomainError) as caught:
            gate.record_finished_restore(self.paths, **{**self.values, **changes})
        self.assertEqual((caught.exception.code, self.state()), (code, before))

    def test_it_records_and_opens_nothing_and_then_the_command_opens(self):
        row = self.row()
        record = gate.record_finished_restore(self.paths, **self.values)
        self.assertEqual((self.row(), gate.read_record(self.paths)), (row, record))
        status, answer = self.run_command()
        self.assertEqual((status, answer["result"]["kind"], answer["result"]["backup_id"]), (0, "restore", self.values["backup_id"]))
        self.assertEqual((self.row()["state"], self.row()["message"]), ("open", ""))

    def test_the_callers_own_locks(self):
        with gate.hold(self.paths) as locks:
            gate.record_finished_restore(self.paths, **self.values, locks=locks)
            other = self.installation("other")
            with gate.hold(other) as foreign:
                self.fails("ownership_lost", locks=foreign)
            self.fails("invalid_configuration", locks=True)
            self.fails("instance_in_use")                              # without them it takes its own, which are taken
        self.fails("ownership_lost", locks=locks)                      # given back

    def test_refusals(self):
        self.fails("restore_other_root", original_root=self.root / "elsewhere/operations")
        marker = self.paths.runtime / "restore-incomplete.json"
        marker.write_text("{}")
        self.fails("restore_unfinished")
        marker.unlink()
        self.close()
        self.fails("gate_record_mismatch")
        self.close("", state="open")
        self.fails("gate_record_mismatch")


class Status(Case):
    def test_it_reads_only_and_works_while_qorqbot_runs(self):
        ownership = InstanceOwnership(self.paths).acquire()
        self.addCleanup(ownership.release)
        self.assertEqual(self.run_command("status"), (0, {"ok": True, "result": {
            "state": "open", "reason": "open", "backup_place": backup_place.KEPT_INSIDE}}))
        self.close()
        before = self.state()
        result = self.run_command("status")[1]["result"]
        self.assertEqual((result["state"], result["reason"], result["refused"]["code"]), ("closed", "backup", "gate_record_missing"))
        self.assertEqual(self.state(), before)
        self.record()
        result = self.run_command("status")[1]["result"]
        self.assertEqual((result["closed_by"], result["phase"], "refused" in result), ("nightly", "established", False))


class Advice(Case):
    """What a stopped installation's owner reads; the command is named only where it can help."""

    def named(self, why):
        with mock.patch.dict(os.environ, {gate.LAUNCHER: "'/a folder/qorqbot'"}):
            text = gate.advice(self.paths)
        self.assertTrue(text.startswith(why), text)
        self.assertIn("then run:\n'/a folder/qorqbot' reopen\n", text)
        with mock.patch.dict(os.environ):
            os.environ.pop(gate.LAUNCHER, None)
            line = gate.advice(self.paths).splitlines()[1]
        self.assertEqual(shlex.split(line)[1:], ["-B", "-m", "qorqut.storage.maintenance_gate", "--instance-root",
                                                 str(self.paths.instance_root), "open"])

    def not_named(self, *expected):
        before, text = self.state(), gate.advice(self.paths)
        for part in expected:
            self.assertIn(part, text)
        self.assertNotIn("run:", text)
        self.assertEqual(self.run_command("status")[1]["result"]["advice"], text)
        self.assertEqual(self.state(), before)

    def test_open(self):
        self.assertIsNone(gate.advice(self.paths))

    def test_closed_by_an_older_version(self):
        self.close()
        self.named("Qorqbot is closed, probably by a backup of an older version")

    def test_a_finished_restore(self):
        self.close(gate.FULL_RESTORE_MESSAGE)
        gate.record_finished_restore(self.paths, backup_id=new_id(), original_root=self.paths.operations, parts=["database"])
        self.named("The restore is complete.")
        with mock.patch.object(gate, "_claims", return_value=1):     # ``open`` would refuse it
            self.not_named("cannot be opened", "Restore the backup again.")

    def test_a_cut_off_backup_needs_no_command(self):
        self.close()
        self.record()
        self.not_named("A backup is running, or the last one was cut off. Your data was not changed.",
                       "If Qorqbot is stopped, its next start ends this by itself.")

    def test_what_the_command_refuses(self):
        self.close(gate.REHEARSAL_MESSAGE)
        self.not_named("cannot be opened", "It stays closed.")
        self.close("Something else")
        self.not_named("cannot be opened", "a reason that this version does not know")
        self.close()
        self.record(row={"revision": 99, "updated_at": utc_now()})
        self.not_named("cannot be opened", "replaced by hand")


CHILD = """
import os, signal, sys
from unittest import mock
from qorqut.extensions import NO_EXTENSIONS
from qorqut.storage import maintenance_gate as gate
def die(*_, **__):
    os.kill(os.getpid(), signal.SIGKILL)
with mock.patch("qorqut.extensions.installed_selection", return_value=NO_EXTENSIONS), mock.patch.object(gate, sys.argv[2], die):
    gate.main(["open", "--instance-root", sys.argv[1]])
"""


@unittest.skipUnless(hasattr(os, "symlink") and sys.platform != "win32", "needs links that any user can make")
class UnfinishedCopies(Case):
    """What cut-off backups left goes with the start that undoes a cut-off backup, and only then and there."""

    def setUp(self):
        super().setUp()
        self.backups = self.paths.runtime / "backups"
        self.backups.mkdir(mode=0o700)
        self.left = [self.copy(self.backups / name) for name in (".incomplete-first", ".incomplete-second")]

    def copy(self, folder):
        (folder / "authored").mkdir(parents=True, mode=0o700)
        (folder / "state.sqlite3").write_bytes(b"synthetic")
        (folder / "authored" / "sources.tar").write_bytes(b"synthetic")
        return folder

    def tree(self, folder):
        return {str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None for path in sorted(folder.rglob("*"))}

    def start(self):
        """The first step of a start, which owns the instance; the record it undid."""
        ownership = InstanceOwnership(self.paths).acquire()
        try:
            return gate.reopen_after_cut_off(self.paths, self.store(), ownership)
        finally:
            ownership.release()

    def cut_off(self):
        self.close()
        self.record()

    def test_every_leftover_goes_and_everything_else_stays(self):
        complete = self.copy(self.backups / new_id())
        (complete / "link").symlink_to(self.left[0])
        outside = self.copy(self.root / "elsewhere")
        (self.left[0] / "link").symlink_to(outside)                    # a link inside a leftover goes, its target does not
        link, file = self.backups / ".incomplete-link", self.backups / ".incomplete-file"
        link.symlink_to(outside)
        file.write_bytes(b"not a folder")
        others = [self.copy(self.root / "chosen" / ".incomplete-third"), self.copy(complete / ".incomplete-inside"),
                  self.copy(self.paths.instance_root / "extension-backups" / "x.incomplete-1")]
        before = [self.tree(folder) for folder in (outside, *others)]
        self.cut_off()
        with self.assertLogs(gate.LOGGER, "INFO") as logged:
            self.assertIsNotNone(self.start())
        self.assertEqual(sorted(path.name for path in self.backups.iterdir()), sorted([complete.name, link.name, file.name]))
        self.assertEqual([self.tree(folder) for folder in (outside, *others)], before)
        self.assertEqual((os.readlink(link), file.read_bytes()), (str(outside), b"not a folder"))
        text = "\n".join(logged.output)
        for path in (*self.left, link, file):
            self.assertIn(str(path), text)
        self.assertEqual(text.count("WARNING"), 3)                     # the link, the file, and the cut-off backup itself

    def test_a_linked_backup_folder_is_not_searched(self):
        real = self.root / "real"
        self.backups.rename(real)
        self.backups.symlink_to(real)
        before = self.tree(real)
        self.cut_off()
        with self.assertLogs(gate.LOGGER, "WARNING") as logged:
            self.assertIsNotNone(self.start())
        self.assertEqual(self.tree(real), before)
        self.assertIn("symbolic link", "\n".join(logged.output))

    def test_a_refused_removal_is_logged_and_the_gate_stays_open(self):
        self.left[0].chmod(0o500)
        self.addCleanup(self.left[0].chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("the superuser may remove everything")
        self.cut_off()
        with self.assertLogs(gate.LOGGER, "WARNING") as logged:
            self.assertIsNotNone(self.start())
        self.assertIsNone(self.row())
        self.assertIsNone(gate.read_record(self.paths))
        self.assertEqual([path.exists() for path in self.left], [True, False])
        self.assertIn(f"stays: {self.left[0]} (", "\n".join(logged.output))

    def test_the_state_is_saved_before_anything_is_removed(self):
        self.cut_off()

        class Killed(BaseException):
            """Nothing catches it, as nothing catches a kill."""

        def ends(folder, name):
            self.assertIsNone(self.row())
            self.assertIsNone(gate.read_record(self.paths))
            raise Killed
        with mock.patch.object(gate.private_files, "remove_tree", ends), self.assertRaises(Killed):
            self.start()
        self.assertIsNone(self.start())                                # an ordinary start now; it leaves them alone
        self.assertEqual([path.exists() for path in self.left], [True, True])
        self.cut_off()
        self.assertIsNotNone(self.start())                             # the next cut-off clears them
        self.assertEqual([path.exists() for path in self.left], [False, False])

    def test_nothing_is_removed_by_an_ordinary_start_the_command_or_a_refused_one(self):
        self.assertIsNone(self.start())
        self.cut_off()
        self.assertEqual(self.run_command()[0], 0)
        self.close("Something else")
        self.assertIsNone(self.start())
        self.assertEqual([path.exists() for path in self.left], [True, True])


@unittest.skipUnless(hasattr(signal, "SIGKILL"), "needs a signal that cannot be caught")
class CutOff(Case):
    def test_a_command_killed_between_its_two_writes(self):
        self.close()
        self.record()
        ended = subprocess.run([sys.executable, "-c", CHILD, str(self.paths.instance_root), "remove_record"], timeout=60)
        self.assertEqual(ended.returncode, -signal.SIGKILL)
        self.assertIsNone(self.row())                                  # the opening itself was saved
        self.assertIsNotNone(gate.read_record(self.paths))
        self.assertEqual(self.run_command()[1]["result"]["state"], "already_open")
        self.close()                                                   # the next closure is not covered by the old record
        self.refused("gate_record_missing", both=False)

    def test_a_command_killed_before_its_first_write(self):
        self.close()
        self.record()
        before = self.state()
        ended = subprocess.run([sys.executable, "-c", CHILD, str(self.paths.instance_root), "judge"], timeout=60)
        self.assertEqual((ended.returncode, self.state()), (-signal.SIGKILL, before))
        self.assertEqual(self.run_command()[0], 0)

    def test_two_commands_at_the_same_time(self):
        self.close()
        self.record()
        first = [None]
        real = gate.judge

        def judge(*arguments, **options):
            if first[0] is None:
                first[0] = self.run_command()
            return real(*arguments, **options)
        with mock.patch.object(gate, "judge", judge):
            status, _ = self.run_command()
        self.assertEqual((status, first[0][0], first[0][1]["error"]["code"]), (0, 1, "instance_in_use"))


if __name__ == "__main__":
    unittest.main()
