"""A backup asks for open agent sessions before it stops anything, and the nightly capture tries again.

The real service composition (``service.main.assemble``), barrier, nightly job, capture service, ``ManagedHostWriters`` and
host lock, on a synthetic instance per test. An open session is a real detached managed
host with the tests' fake session in it. The capture thread is stopped and each try is made on the test's thread, with the
maintenance clock standing still until a test moves it.

No real model is called: on a computer with a signed-in client the service may try to start one, and both its
``launcher.start_host`` and its background model are refused. The only hosts are the ones a test opens, and each is closed
before its folder is removed.

Other stand-ins: ``storage.exports.TABLES`` gets the CRM contribution's own table specs where a capture has to finish, because
without ``crm_entries`` no export succeeds at this base. No tmux runs (a fake command runner). Private recovery administration
keeps its real server, client and quiescence, with a store that only enters the window instead of the restic one.
"""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import

from qorqut_operations import crm
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.storage.executor import application_claim
from qorqut_operations.storage.quiescence import BoundedWriter
from qorqut_system import private_files
from qorqut.bootstrap.initialize import owner_context
from qorqut.managed_runtime import launcher
from qorqut.managed_runtime.client import HostClient
from qorqut.managed_runtime.state import agent_state, state_root
from qorqut.storage import exports, recovery_admin
from qorqut.storage.host_writers import CommandResult, HostTerminalWriters, ManagedHostWriters, ModeHostWriters
from qorqut.storage.maintenance_capture import _Run

import test_extension_runtime as extension_runtime

ORIGIN = "http://127.0.0.1:18765"
AGENT_OPEN = "An agent session is open, so the backup did not start."
TERMINAL_OPEN = "A terminal session is open, so the backup did not start."
UNREADABLE = "Open agent sessions could not be checked, so the backup did not start."
UNTIL_LIMIT = "The backup was tried until its time limit. Last reason: "
OPENING = "An agent session is still being opened, so the backup did not start."
START_HOST = launcher.start_host  # only ``open_session`` starts a host


class BackupCase(extension_runtime.RuntimeCase):
    FOLDER = extension_runtime.EXAMPLE

    @classmethod
    def setUpClass(cls):
        """Nothing: every test makes its own instance in ``setUp``."""

    def setUp(self):
        def refuse(*arguments, **options):
            raise launcher.LaunchError("driver_unavailable", "no client runs in this test")
        self.refuse_client = refuse
        patch = mock.patch.object(launcher, "start_host", refuse)
        patch.start()
        self.addCleanup(patch.stop)
        super().setUpClass()
        super().setUp()
        # The three steps ``bootstrap.initialize`` runs after seeding, which the test instance template leaves out.
        from qorqut.agentic.provisioning import apply as provision_private_roots
        from qorqut.bootstrap.context_repository import provision_context_repository
        from qorqut.bootstrap.history_repository import provision_history_repository
        with private_files.private_umask():
            provision_private_roots(self.paths)
            provision_history_repository(self.paths.operations)
            provision_context_repository(self.paths)
        self.now = time.time()  # the maintenance clock; it moves only when a test moves it

    # -- composition ----------------------------------------------------------------------------------------
    def serve(self):
        """A started service whose capture thread is stopped."""
        from qorqut.service.main import assemble
        runtime = assemble(self.export, paths=self.paths, origins=[ORIGIN], endpoint=ORIGIN, make_tables=True,
                           model_client_factory=self.refuse_client).state.runtime
        runtime.maintenance_capture.maintenance.wall_clock = lambda: self.now
        # Its own thread makes no try before it is stopped: a request left by an earlier start would then wait for a time that
        # the maintenance clock never reaches.
        with mock.patch.object(runtime.maintenance_capture, "poll_once", lambda run=None: False):
            runtime.start()
            self.addCleanup(runtime.stop)
            self.assertEqual(runtime.maintenance_capture.stop(timeout=15), {"stopped": True, "in_flight": False})
        with runtime.database.transaction() as uow:
            runtime.authority.register_workers(uow)
        return runtime

    def export_stand_in(self):
        patch = mock.patch.dict(exports.TABLES, crm.storage_contribution().tables)
        patch.start()
        self.addCleanup(patch.stop)

    # -- actions --------------------------------------------------------------------------------------------
    def call(self, runtime, operation, args, revision=None):
        result = runtime.application.invoke(owner_context(self.created["owner_principal_id"]), operation,
                                            {"scope": "global", **args},
                                            InvocationOptions(idempotency_key=new_id(), expected_revision=revision))
        self.assertIn(result.status, ("ok", "accepted"), plain(result.error))
        return plain(result.data)

    def routine(self, runtime, name="Nightly"):
        """Monthly: the last time of a schedule is searched minute by minute, which for a yearly one takes seconds in December."""
        self.call(runtime, "schedules_script_set", {
            "name": name, "program": "maintenance.nightly", "arguments": {}, "target": "root",
            "when": {"kind": "cron", "cron": "0 3 1 * *", "timezone": "UTC"}})
        return next(item for item in self.call(runtime, "schedules_list", {"kind": "script"})["schedules"] if item["name"] == name)

    def routine_act(self, runtime, operation, routine, **extra):
        args = {"schedule_id": routine["id"]}
        current = self.call(runtime, "schedules_get", args)["schedule"]
        self.call(runtime, operation, {**args, **extra}, revision=current["revision"])

    def request(self, runtime, routine):
        """Run the nightly routine as the owner and wait for the capture request of its job; the generation."""
        known = set(self.generations(runtime))
        self.routine_act(runtime, "schedules_run_now", routine)
        return self.wait("the capture request", lambda: next(
            (name for name in self.generations(runtime) if name not in known and self.captured(runtime, name)), None))

    def generations(self, runtime):
        return [path.stem for path in runtime.maintenance_capture.maintenance.receipt_directory().glob("*.json")]

    def captured(self, runtime, generation):
        return (runtime.maintenance_capture.maintenance.read_receipt(generation) or {}).get("capture")

    def job(self, runtime, generation):
        with runtime.database.read() as uow:
            return dict(uow.repository("jobs", project_id=None).get(generation))

    def finished_job(self, runtime, generation):
        return self.wait("the job's end", lambda: next(
            (row for row in [self.job(runtime, generation)] if row["state"] in ("succeeded", "failed", "cancelled")), None))

    def wait(self, what, probe, seconds=180):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            value = probe()
            if value:
                return value
            threading.Event().wait(0.05)
        self.fail(f"{what}: not within {seconds} s")

    def try_once(self, runtime, generation):
        """One try of the real capture service, on this thread; the capture as it left it."""
        before = self.captured(runtime, generation)

        def step():
            runtime.maintenance_capture.poll_once(_Run())
            after = self.captured(runtime, generation)
            return after if (after["state"], after["attempts"]) != (before["state"], before["attempts"]) else None
        return self.wait("a try", step)

    def nothing_in_flight(self, runtime, seconds=30):
        """Wait, in real time, until the look of a later try would find nothing: no session work but the backend's pass."""
        work = runtime.native_chat.session_work

        def alive():
            with work._changed:
                return sorted(kind for kind in work._alive.values() if kind != "chat-pass")
        end = time.monotonic() + seconds
        while found := alive():
            if time.monotonic() >= end:
                self.fail(f"session work still in flight after {seconds} s: {found}")
            threading.Event().wait(0.05)

    def succeeds(self, runtime, generation, attempt=None):
        """The capture once a try has completed it. A later try looks first, and soon after a start it can meet the Watcher's
        own run being opened: it is refused with ``sessions_opening``. As in the service, where a minute passes, that start is
        then let end and the next try is made 60 seconds later on the test's clock, at most five times. Anything else fails
        at once. ``attempt(number)`` waits for the try with that number and
        returns the capture it left; without it the try is made here."""
        attempt = attempt or (lambda number: self.try_once(runtime, generation))
        first = self.captured(runtime, generation).get("attempts", 0) + 1
        for number in range(first, first + 6):
            capture = attempt(number)
            self.assertEqual(capture["attempts"], number, capture)
            if capture["state"] == "complete":
                return capture
            self.assertEqual((capture["state"], (capture.get("refusal") or {}).get("code")),
                             ("requested", "sessions_opening"), capture)
            self.nothing_in_flight(runtime)
            self.now += 60
        self.fail(f"still refused after five more tries: {capture}")

    def open_session(self):
        """A real detached managed host for the seeded coordinator agent, left idle; returns how the owner closes it."""
        state = agent_state(self.paths, self.created["agents"]["ordubashy"])
        state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = self.paths.instance_root.parent / f"fake-work-{new_id()}"
        folder.mkdir()
        spec = {"agent_id": state.name, "folder": str(folder), "executable": "/usr/bin/claude-fake", "args": [],
                "env": {"FAKE_LOG": str(folder / "fake.log")}, "resume_session_id": None, "idle_seconds": 900,
                "close_seconds": 5, "driver": "test_managed_host:FakeSession"}

        def close():
            try:
                HostClient(state).close("now")
            except Exception:  # noqa: BLE001 - already gone
                pass
            self.assertTrue(launcher.wait_until_gone(state, 15))
        self.addCleanup(close)
        # The host is a process of its own and has to find the stand-in's module, whatever started these tests.
        with mock.patch.dict(os.environ, PYTHONPATH=os.pathsep.join(os.path.abspath(item) for item in sys.path if item)):
            START_HOST(state, spec, launcher=launcher.DetachedLauncher(), timeout=20)
        self.session_state = state
        return close

    # -- what a refusal leaves --------------------------------------------------------------------------------
    def gate(self, runtime):
        with runtime.database.read() as uow:
            row = uow.repository("maintenance_state").get("service")
        return None if row is None else dict(row)

    def alive(self, runtime):
        found = {}
        for step in runtime.lifetime().steps:
            if step.installed and step.start is not None:
                thread = getattr(step.service, "thread", None) or getattr(step.service, "_thread", None)
                found[step.name] = bool(step.running(step.service)) if step.running else bool(thread and thread.is_alive())
        return found

    def watch_stops(self):
        """Every stop the barrier asks of a service goes through ``BoundedWriter.drain``."""
        patch = mock.patch.object(BoundedWriter, "drain", autospec=True, side_effect=BoundedWriter.drain)
        drain = patch.start()
        self.addCleanup(patch.stop)
        return drain

    def assert_untouched(self, runtime, drain, gate, services):
        self.assertEqual(drain.call_count, 0, "a service was stopped")
        self.assertEqual(self.alive(runtime), services)
        self.assertEqual(self.gate(runtime), gate)
        self.assertFalse(runtime.application.writer_admission.refusing)
        self.assertFalse(runtime.recovery_guard.locked())
        self.call(runtime, "tasks_create", {"title": "Synthetic task"})

    def assert_refused(self, capture, code, message):
        self.assertEqual(capture["state"], "requested", capture)
        self.assertEqual(capture["refusal"], {"code": code, "message": message, "retryable": True})
        self.assertEqual(capture["retry_at"], self.now + 60)
        self.assertNotIn("error", capture)


class OpenSessions(BackupCase):
    def test_an_idle_session_refuses_before_any_stop_and_the_next_try_succeeds(self):
        self.export_stand_in()
        first = self.serve()
        close = self.open_session()
        generation = self.request(first, self.routine(first))
        gate, services, drain = self.gate(first), self.alive(first), self.watch_stops()
        self.assert_refused(self.try_once(first, generation), "agent_sessions_open", AGENT_OPEN)
        self.assertEqual(launcher.inspect_host(self.session_state).status, "running")
        self.assert_untouched(first, drain, gate, services)
        self.assertNotIn(self.job(first, generation)["state"], ("failed", "cancelled", "succeeded"))

        self.assertTrue(first.stop().clean)
        runtime = self.serve()  # a restart works, and the same request is still there
        close()
        self.now += 59
        runtime.maintenance_capture.poll_once(_Run())
        self.assertEqual(self.captured(runtime, generation)["attempts"], 1, "tried before 60 seconds had passed")
        self.now += 1
        self.succeeds(runtime, generation)
        row = self.finished_job(runtime, generation)
        self.assertEqual((row["state"], row["error_json"]), ("succeeded", None))

    @unittest.skipUnless(sys.platform.startswith("linux"), "private recovery administration runs on Linux only")
    def test_private_recovery_is_refused_before_any_stop(self):
        runtime = self.serve()
        self.open_session()
        folder = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, folder, True)
        private_files.make_private_directory(folder)
        config = SimpleNamespace(socket_path=folder / "recovery.sock", owner_uid=os.getuid(), daily=1, weekly=1,
                                 validate=lambda: None)
        refused = []

        class Store:
            def create(self, generation, *, quiescence, daily, weekly):
                try:
                    with quiescence:
                        return {"generation_id": generation}
                except DomainError as error:
                    refused.append((error.code, str(error), error.retryable))
                    raise
        administration = recovery_admin.RecoveryAdministration(
            runtime.database, config, lambda: runtime.recovery_quiescence(timeout=60),
            extensions=runtime.selection, background_worker=runtime.background)
        with mock.patch.object(administration, "_build_store", return_value=Store()):
            administration.start()
        self.addCleanup(administration.stop)
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        answer = recovery_admin.client_request(config, {"action": "create", "generation_id": new_id()}, timeout=60)
        self.assertEqual(answer, {"ok": False, "code": "agent_sessions_open"})
        self.assertEqual(refused, [("agent_sessions_open", AGENT_OPEN, True)])
        self.assert_untouched(runtime, drain, gate, services)

    def test_an_open_terminal_session_is_refused_in_the_same_way(self):
        runtime = self.serve()
        commands = []

        def tmux(arguments, *, timeout):
            commands.append(arguments[5])
            return CommandResult(0, "$1\tsynthetic\n")
        generation = self.request(runtime, self.routine(runtime))
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        with self.terminals_mode(runtime, tmux):
            self.assert_refused(self.try_once(runtime, generation), "agent_sessions_open", TERMINAL_OPEN)
        self.assertEqual(commands, ["list-sessions"])
        self.assert_untouched(runtime, drain, gate, services)

    def terminals_mode(self, runtime, command_runner):
        runtime.recovery_quiescer.host_writers = ModeHostWriters(
            ManagedHostWriters(lambda: state_root(runtime.paths)),
            HostTerminalWriters("/nonexistent/tmux", command_runner=command_runner), runtime.paths)
        return mock.patch("qorqut.managed_runtime.mode.is_terminal", return_value=True)

    def unreadable(self, failure):
        runtime = self.serve()

        def tmux(arguments, *, timeout):
            raise failure
        generation = self.request(runtime, self.routine(runtime))
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        with self.terminals_mode(runtime, tmux):
            self.assert_refused(self.try_once(runtime, generation), "session_inventory_unavailable", UNREADABLE)
        self.assert_untouched(runtime, drain, gate, services)

    def test_an_unexpected_exception_in_the_inventory_refuses_before_any_stop(self):
        self.unreadable(RuntimeError("synthetic"))

    def test_a_timeout_in_the_inventory_refuses_before_any_stop(self):
        self.unreadable(TimeoutError("synthetic"))

    def test_a_host_that_cannot_be_inspected_refuses_before_any_stop(self):
        runtime = self.serve()

        def inspect(directory):
            raise OSError("synthetic")
        agent_state(runtime.paths, self.created["agents"]["ordubashy"]).mkdir(mode=0o700, parents=True, exist_ok=True)
        runtime.recovery_quiescer.host_writers = ManagedHostWriters(lambda: state_root(runtime.paths), inspect=inspect)
        generation = self.request(runtime, self.routine(runtime))
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        self.assert_refused(self.try_once(runtime, generation), "session_inventory_unavailable", UNREADABLE)
        self.assert_untouched(runtime, drain, gate, services)


class Retries(BackupCase):
    def test_a_session_that_is_never_closed_fails_the_job_with_the_last_reason_before_its_time_limit(self):
        runtime = self.serve()
        self.open_session()
        generation = self.request(runtime, self.routine(runtime))
        deadline = self.captured(runtime, generation)["request"]["deadline_at"]
        tried = []
        while True:
            capture = self.try_once(runtime, generation)
            tried.append(self.now)
            if capture["state"] == "failed":
                break
            self.assert_refused(capture, "agent_sessions_open", AGENT_OPEN)
            self.now += 60
            self.assertLess(len(tried), 200)
        self.assertGreater(len(tried), 2)
        self.assertEqual(capture["attempts"], len(tried))
        self.assertLessEqual(tried[-1], deadline - 60)
        self.assertGreater(tried[-1], deadline - 120)
        error = {"code": "agent_sessions_open", "message": UNTIL_LIMIT + AGENT_OPEN, "retryable": True}
        self.assertEqual(capture["error"], error)
        row = self.finished_job(runtime, generation)
        self.assertLess(self.now, deadline)
        self.assertEqual((row["state"], row["error_json"]), ("failed", error))

    def test_a_try_that_comes_too_late_is_not_made_and_the_last_reason_is_kept(self):
        runtime = self.serve()
        self.open_session()
        generation = self.request(runtime, self.routine(runtime))
        self.try_once(runtime, generation)
        self.now = self.captured(runtime, generation)["request"]["deadline_at"] - 59
        capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["attempts"]), ("failed", 1))
        self.assertEqual(capture["error"]["code"], "agent_sessions_open")
        self.assertEqual(capture["error"]["message"], UNTIL_LIMIT + AGENT_OPEN)

    def test_every_other_failure_is_final(self):
        runtime = self.serve()
        runtime.recovery_quiescer.browser_writers = None  # the barrier refuses its own incomplete inventory
        generation = self.request(runtime, self.routine(runtime))
        capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["attempts"]), ("failed", 1))
        self.assertEqual(capture["error"]["code"], "recovery_not_quiescent")
        self.assertNotIn("refusal", capture)
        self.assertEqual(self.finished_job(runtime, generation)["error_json"], capture["error"])

    def test_between_two_tries_other_work_is_served_and_a_stop_and_a_new_start_work(self):
        self.export_stand_in()
        first = self.serve()
        close = self.open_session()
        capture = first.maintenance_capture
        waiting = self.request(first, self.routine(first, "Nightly A"))
        capture.start()  # the real thread and its own loop
        self.wait("the first try", lambda: "refusal" in self.captured(first, waiting)
                  and self.captured(first, waiting)["state"] == "requested")

        def claim_is_free():
            try:
                with application_claim(capture.maintenance.locks, waiting):
                    return True
            except DomainError:
                return False
        self.wait("the claim of a waiting request", claim_is_free, 5)
        close()
        # The waiting request is not due (the clock stands still); a second job and its capture are served meanwhile.
        second = self.request(first, self.routine(first, "Nightly B"))
        self.wait("the second capture", lambda: self.captured(first, second)["state"] == "complete")
        self.assertEqual(self.finished_job(first, second)["state"], "succeeded")
        self.assertEqual((self.captured(first, waiting)["state"], self.captured(first, waiting)["attempts"]),
                         ("requested", 1))
        began = time.monotonic()
        self.assertEqual(capture.stop(timeout=10), {"stopped": True, "in_flight": False})
        self.assertLess(time.monotonic() - began, 10)
        self.assertTrue(first.stop().clean)

        runtime = self.serve()
        self.now += 60

        def by_the_thread(number):
            runtime.maintenance_capture.start()  # only now, so that no try is made before the helper has counted them
            return self.wait("a try after the new start", lambda: next(
                (found for found in [self.captured(runtime, waiting)]
                 if found["attempts"] >= number and found["state"] != "capturing"), None))
        tried = self.captured(runtime, waiting)["attempts"]  # read before the thread can make the next one
        self.assertEqual(tried, 1)
        self.succeeds(runtime, waiting, by_the_thread)
        self.assertEqual(self.finished_job(runtime, waiting)["state"], "succeeded")

    def test_the_owner_can_stop_the_job_between_two_tries(self):
        runtime = self.serve()
        self.open_session()
        routine = self.routine(runtime)
        generation = self.request(runtime, routine)
        self.try_once(runtime, generation)
        self.routine_act(runtime, "schedules_script_stop", routine, job_id=generation)
        self.assertEqual(self.finished_job(runtime, generation)["state"], "cancelled")
        capture = self.try_once(runtime, generation)  # no time has passed: the next look ends the request
        self.assertEqual((capture["state"], capture["attempts"]), ("failed", 1))

    def test_control_with_no_open_session_one_try_succeeds(self):
        self.export_stand_in()
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["attempts"]), ("complete", 1))
        self.assertNotIn("refusal", capture)
        self.assertEqual(self.finished_job(runtime, generation)["state"], "succeeded")


class SessionsOpening(BackupCase):
    """A session start in flight, as one counted thread of the session work tracker. The first try's wait is over at once;
    a later try looks first."""

    def opening(self, runtime):
        """A session start that does not end until the event is set."""
        go, entered, ended = threading.Event(), threading.Event(), threading.Event()
        runtime.native_chat.session_work.spawner("fresh-run-start")(
            lambda: (entered.set(), go.wait(60), ended.set()))
        self.addCleanup(go.set)
        self.assertTrue(entered.wait(60))

        def end():
            go.set()
            self.assertTrue(ended.wait(60))
            runtime.native_chat.session_work.wait(60)
        return end

    def spent_wait(self, runtime):
        """The try's own wait: its limit is recorded and over at once."""
        work, limits = runtime.native_chat.session_work, []
        real = work.wait

        def wait(timeout):
            work.wait = real
            limits.append(timeout)
            real(0)
        work.wait = wait
        return limits

    def no_hold(self, runtime):
        """Fails the test if the try sets a hold or waits."""
        work = runtime.native_chat.session_work
        for name in ("hold", "wait"):
            patch = mock.patch.object(work, name, side_effect=AssertionError(name))
            patch.start()
            self.addCleanup(patch.stop)
        real, answers = work.hold_if_idle, []
        patch = mock.patch.object(work, "hold_if_idle", lambda *args: answers.append(real(*args)) or answers[-1])
        patch.start()
        self.addCleanup(patch.stop)
        return answers

    def test_refused_once_and_then_free_a_later_try_succeeds_in_the_same_job(self):
        self.export_stand_in()
        runtime = self.serve()
        end = self.opening(runtime)
        generation = self.request(runtime, self.routine(runtime))
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        limits = self.spent_wait(runtime)
        self.assert_refused(self.try_once(runtime, generation), "sessions_opening", OPENING)
        self.assertTrue(19 < limits[0] <= 20, limits)
        self.assert_untouched(runtime, drain, gate, services)
        end()
        self.now += 60
        self.succeeds(runtime, generation)
        self.assertEqual(self.finished_job(runtime, generation)["state"], "succeeded")

    def test_a_later_try_with_a_start_in_flight_holds_nothing_back_also_after_a_restart(self):
        first = self.serve()
        end = self.opening(first)
        generation = self.request(first, self.routine(first))
        self.spent_wait(first)
        self.assert_refused(self.try_once(first, generation), "sessions_opening", OPENING)
        end()
        self.assertTrue(first.stop().clean)

        runtime = self.serve()
        self.opening(runtime)
        answers, drain = self.no_hold(runtime), self.watch_stops()
        self.now += 60
        self.assert_refused(self.try_once(runtime, generation), "sessions_opening", OPENING)
        self.assertEqual((answers, drain.call_count, runtime.native_chat.session_work.held), ([False], 0, False))
        with runtime.native_chat.session_work.counted("owner-request"):
            pass  # a new start is accepted

    def test_a_start_that_never_ends_fails_the_job_with_the_refusal_before_its_time_limit(self):
        runtime = self.serve()
        self.opening(runtime)
        generation = self.request(runtime, self.routine(runtime))
        deadline = self.captured(runtime, generation)["request"]["deadline_at"]
        self.spent_wait(runtime)
        tries = 0
        while True:
            capture = self.try_once(runtime, generation)
            tries += 1
            if capture["state"] == "failed":
                break
            self.assert_refused(capture, "sessions_opening", OPENING)
            self.now += 60
            self.assertLess(tries, 200)
        self.assertGreater(tries, 2)
        error = {"code": "sessions_opening", "message": UNTIL_LIMIT + OPENING, "retryable": True}
        self.assertEqual(capture["error"], error)
        row = self.finished_job(runtime, generation)
        self.assertLess(self.now, deadline)
        self.assertEqual((row["state"], row["error_json"]), ("failed", error))

    def stop_begins_in_the_wait(self, runtime, end):
        """The service's stop begins while the window waits for the start in flight, which then ends."""
        work = runtime.native_chat.session_work
        real = work.wait

        def wait(timeout):
            work.wait = real
            runtime.application.writer_admission.begin_shutdown()
            end()
            real(timeout)
        work.wait = wait

    def assert_left_to_the_next_start(self, runtime, generation):
        """The try is no failure and stopped nothing; the next start makes this backup, once."""
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["attempts"], capture.get("error")), ("requested", 1, None), capture)
        self.assertEqual((drain.call_count, self.gate(runtime), self.alive(runtime)), (0, gate, services))
        self.assertTrue(runtime.stop().clean)
        again = self.serve()
        self.succeeds(again, generation)
        self.assertEqual(self.finished_job(again, generation)["state"], "succeeded")
        tries = self.captured(again, generation)["attempts"]
        self.now += 60
        again.maintenance_capture.poll_once(_Run())
        self.assertEqual(self.captured(again, generation)["attempts"], tries)
        self.assertEqual([path.name for path in again.maintenance_capture.maintenance.backups.destination.iterdir()], [generation])

    def test_a_stop_that_begins_during_the_wait_leaves_the_backup_to_the_next_start(self):
        self.export_stand_in()
        runtime = self.serve()
        end = self.opening(runtime)
        generation = self.request(runtime, self.routine(runtime))
        self.stop_begins_in_the_wait(runtime, end)
        self.assert_left_to_the_next_start(runtime, generation)

    def test_a_stop_that_begins_just_before_the_barrier_asks_does_the_same(self):
        self.export_stand_in()
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        real = runtime.recovery_quiescer.quiesce

        def quiesce(**options):
            runtime.application.writer_admission.begin_shutdown()
            return real(**options)
        runtime.recovery_quiescer.quiesce = quiesce
        self.assert_left_to_the_next_start(runtime, generation)

    def test_a_barrier_that_had_begun_fails_also_when_a_stop_begins(self):
        """Without a stop: ``test_every_other_failure_is_final``."""
        runtime = self.serve()
        generation = self.request(runtime, self.routine(runtime))
        admission = runtime.recovery_quiescer.admission
        real = admission.refuse_new

        def refuse_new():
            admission.refuse_new = real
            admission.begin_shutdown()
            raise DomainError("recovery_not_quiescent", "synthetic")
        admission.refuse_new = refuse_new
        capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["error"]["code"], capture["error"]["message"]),
                         ("failed", "recovery_not_quiescent", "synthetic"), capture)

    def private_recovery(self, runtime):
        """The answer to a backup asked for by hand."""
        folder = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, folder, True)
        private_files.make_private_directory(folder)
        config = SimpleNamespace(socket_path=folder / "recovery.sock", owner_uid=os.getuid(), daily=1, weekly=1,
                                 validate=lambda: None)

        class Store:
            def create(self, generation, *, quiescence, daily, weekly):
                with quiescence:
                    return {"generation_id": generation}
        administration = recovery_admin.RecoveryAdministration(
            runtime.database, config, lambda: runtime.recovery_quiescence(timeout=60),
            extensions=runtime.selection, background_worker=runtime.background)
        with mock.patch.object(administration, "_build_store", return_value=Store()):
            administration.start()
        self.addCleanup(administration.stop)
        return recovery_admin.client_request(config, {"action": "create", "generation_id": new_id()}, timeout=60)

    @unittest.skipUnless(sys.platform.startswith("linux"), "private recovery administration runs on Linux only")
    def test_private_recovery_makes_one_try_with_the_wait(self):
        runtime = self.serve()
        self.opening(runtime)
        gate, services, drain = self.gate(runtime), self.alive(runtime), self.watch_stops()
        limits = self.spent_wait(runtime)
        self.assertEqual(self.private_recovery(runtime), {"ok": False, "code": "sessions_opening"})
        self.assertEqual(len(limits), 1)
        self.assert_untouched(runtime, drain, gate, services)

    @unittest.skipUnless(sys.platform.startswith("linux"), "private recovery administration runs on Linux only")
    def test_private_recovery_says_that_the_service_is_stopping(self):
        runtime = self.serve()
        self.stop_begins_in_the_wait(runtime, self.opening(runtime))
        self.assertEqual(self.private_recovery(runtime), {"ok": False, "code": "service_stopping"})


class LateSession(BackupCase):
    def test_a_session_opened_after_the_early_look_refuses_the_backup_and_leaves_everything_as_it_was(self):
        """A session that opens between the early look and the barrier's own check is found only when every service is stopped
        and the database is closed for writes. Nothing is copied, everything comes back, and the session stays open."""
        runtime = self.serve()
        real = runtime.recovery_quiescer.host_writers.inventory_and_freeze
        looks = []

        def inventory_and_freeze(*, timeout):
            proof = real(timeout=timeout)
            if len(looks) == 1:  # after the second look, the one that follows the wait
                self.open_session()
            looks.append(timeout)
            return proof
        generation = self.request(runtime, self.routine(runtime))
        services = self.alive(runtime)
        with mock.patch.object(runtime.recovery_quiescer.host_writers, "inventory_and_freeze", inventory_and_freeze):
            capture = self.try_once(runtime, generation)
        self.assertEqual((capture["state"], capture["attempts"]), ("failed", 1))
        self.assertEqual(capture["error"], {
            "code": "recovery_not_quiescent", "message": "Live managed agent sessions require explicit close",
            "retryable": True, "details": {"open_session": "agent"}})
        self.assertIsNone(self.gate(runtime))
        self.assertEqual(self.alive(runtime), services)
        self.assertEqual(launcher.inspect_host(self.session_state).status, "running")
        self.call(runtime, "tasks_create", {"title": "Synthetic task"})
        self.assertTrue(runtime.stop().clean)
        self.call(self.serve(), "tasks_create", {"title": "Synthetic task"})


if __name__ == "__main__":
    unittest.main()
