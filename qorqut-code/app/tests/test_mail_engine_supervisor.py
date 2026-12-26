"""``mail_engine.supervisor.MailEngine``: a real child process (a tiny loopback server behind the real entry) started, handed
accounts, restarted, stopped, and recovered after its service was killed. ``mail_engine_fixture`` makes the situations."""
import json
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

from engine_email import instance_lock  # noqa: E402
from mail_engine_fixture import LAUNCHER, SLEEPER, Scene, until  # noqa: E402
from qorqut_operations.contracts import DomainError  # noqa: E402

from qorqut.mail_engine import files, owner, supervisor  # noqa: E402
from qorqut.mail_engine.client import ENDPOINT_FILE, Engine, account_id_for, engine_directory  # noqa: E402
from qorqut.mail_engine.supervisor import MailEngine, child_environment, free_port  # noqa: E402


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        self.scene = Scene(self)
        self.root, self.paths = self.scene.root, self.scene.paths
        self.env_out = self.root / "child-env.json"
        self.accounts = []
        self.selection = SimpleNamespace(mail_accounts=lambda: list(self.accounts))
        self.engines = []

    def engine(self, command=None, **options):
        options.setdefault("environ", {**self.scene.environment,
                                       "SECRET_TOKEN": "leak-me", "FASTMAIL_API_TOKEN": "leak-fastmail",
                                       "EMAIL_READ_TOKEN": "leak-read", "LC_ALL": "C"})
        options.setdefault("backoff", (0.05, 0.2))
        options.setdefault("health_timeout", 10)
        engine = MailEngine(self.paths, self.selection, command=command or self.scene.command(), **options)
        self.engines.append(engine)
        self.addCleanup(self.finish, engine)
        return engine

    @staticmethod
    def finish(engine):
        try:
            engine.stop(timeout=5)
        except Exception:  # noqa: BLE001
            pass

    def endpoint_path(self):
        return engine_directory(self.paths) / ENDPOINT_FILE

    def endpoint(self):
        try:
            return json.loads(self.endpoint_path().read_text())
        except (OSError, ValueError):
            return None

    def started(self, engine):
        engine.start()
        data = until(self.endpoint)
        if data is None:
            log = self.paths.instance_root / "logs" / "mail-engine" / "engine.log"
            tail = log.read_bytes()[-2000:].decode("utf-8", "replace") if log.exists() else "(no engine log)"
            self.fail(f"the endpoint file did not appear (supervisor {engine.state}); the child's log ends:\n{tail}")
        return data


    def refused(self, engine, reason):
        """Start ``engine`` and check that it gives up with ``reason`` and starts nothing."""
        starts = self.scene.starts()
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logged:
            engine.start()
            self.assertTrue(until(lambda: not engine.running()), "the supervisor did not give up")
        self.assertEqual([item.getMessage() for item in logged.records], [reason])
        self.assertEqual(engine.state, "unavailable")
        self.assertIsNone(engine.process)
        self.assertEqual(self.scene.starts(), starts)


class Running(SupervisorCase):
    def test_the_child_is_started_and_the_endpoint_file_is_private_and_removed_at_stop(self):
        engine = self.engine()
        data = self.started(engine)
        self.assertEqual(set(data), {"url", "token", "pid", "started_at"})
        self.assertRegex(data["url"], r"^http://127\.0\.0\.1:\d+$")
        self.assertGreaterEqual(len(data["token"]), 32)
        self.assertEqual(data["pid"], engine.process.pid)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.endpoint_path().stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.endpoint_path().parent.stat().st_mode), 0o700)
        self.assertTrue(engine.running())
        self.assertEqual(Engine(self.paths).accounts(), [])           # the client works with the file
        process = engine.process
        engine.stop()
        self.assertFalse(engine.running())
        self.assertIsNotNone(process.poll())
        self.assertFalse(self.endpoint_path().exists())
        with self.assertRaises(DomainError) as caught:
            Engine(self.paths).accounts()
        self.assertEqual((caught.exception.code, caught.exception.retryable), ("operation_unavailable", True))

    def test_the_child_gets_only_the_allow_listed_environment_and_its_own_loopback_settings(self):
        engine = self.engine()
        data = self.started(engine)
        env = json.loads(until(lambda: self.env_out.read_text() if self.env_out.exists() and self.env_out.stat().st_size else None))
        for leaked in ("SECRET_TOKEN", "FASTMAIL_API_TOKEN"):
            self.assertNotIn(leaked, env)
        self.assertEqual((env["EMAIL_HOST"], env["LC_ALL"]), ("127.0.0.1", "C"))
        self.assertEqual(data["url"], f"http://127.0.0.1:{env['EMAIL_PORT']}")
        self.assertEqual(env["EMAIL_ADMIN_TOKEN"], data["token"])
        tokens = [env["EMAIL_ADMIN_TOKEN"], env["EMAIL_READ_TOKEN"], env["EMAIL_SEND_TOKEN"]]
        self.assertEqual(len(set(tokens)), 3)                         # the leaked read token was replaced by a random one
        self.assertNotIn("leak-read", tokens)
        self.assertTrue(all(len(token) >= 32 and token.isascii() for token in tokens))
        self.assertEqual(Path(env["EMAIL_DATABASE"]), engine_directory(self.paths) / "engine.sqlite3")
        self.assertFalse([name for name in env if name.startswith("FASTMAIL")])

    def test_every_start_has_a_new_port_token_and_pid(self):
        engine = self.engine()
        first = self.started(engine)
        engine.stop()
        second = self.started(engine)
        self.assertNotEqual(first["token"], second["token"])
        self.assertNotEqual(first["pid"], second["pid"])

    def test_the_child_log_is_in_the_instance_logs_and_private(self):
        engine = self.engine()
        self.started(engine)
        log = self.paths.instance_root / "logs" / "mail-engine" / "engine.log"
        self.assertTrue(log.exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_stop_before_start_and_twice_is_fine(self):
        engine = self.engine()
        engine.stop()
        self.started(engine)
        engine.stop()
        engine.stop()
        self.assertFalse(engine.running())


class Accounts(SupervisorCase):
    ACCOUNT = {"address": "me@example.com", "client_id": "cid", "client_secret": "csecret", "refresh_token": "rkey"}

    def test_every_account_the_selection_lists_is_handed_over_at_start(self):
        self.accounts = [self.ACCOUNT, {**self.ACCOUNT, "address": "you@example.com"}]
        engine = self.engine()
        self.started(engine)
        held = until(lambda: len(Engine(self.paths).accounts()) == 2 and Engine(self.paths).accounts())
        self.assertEqual(sorted(item["address"] for item in held), ["me@example.com", "you@example.com"])
        self.assertEqual({item["account_id"] for item in held}, {account_id_for("me@example.com"), account_id_for("you@example.com")})

    def test_no_account_is_fine_and_the_engine_still_runs(self):
        engine = self.engine()
        self.started(engine)
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertTrue(engine.running())

    def test_a_refused_account_does_not_stop_the_others_and_no_log_line_names_it(self):
        self.accounts = [{"address": "bad@example.com"}, self.ACCOUNT]           # the first is not a complete account
        engine = self.engine()
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logged:
            self.started(engine)
            held = until(lambda: Engine(self.paths).accounts())
        self.assertEqual([item["address"] for item in held], ["me@example.com"])
        text = " ".join(logged.output)
        for word in ("bad@example.com", "me@example.com", "csecret", "rkey"):
            self.assertNotIn(word, text)
        self.assertIn("validation_error", text)

    def test_a_selection_that_fails_hands_over_nothing_and_the_engine_keeps_running(self):
        def broken():
            raise RuntimeError("a bad extension")
        self.selection = SimpleNamespace(mail_accounts=broken)
        engine = self.engine()
        self.started(engine)
        self.assertEqual(Engine(self.paths).accounts(), [])
        self.assertTrue(engine.running())

    def test_an_account_the_engine_lost_is_handed_over_again(self):
        self.accounts = [self.ACCOUNT]
        engine = self.engine(reconcile_seconds=0.2)
        self.started(engine)
        until(lambda: Engine(self.paths).accounts())
        self.accounts.append({**self.ACCOUNT, "address": "later@example.com"})      # added after the first hand-over
        held = until(lambda: len(Engine(self.paths).accounts()) == 2 and Engine(self.paths).accounts())
        self.assertIsNotNone(held)


class Restart(SupervisorCase):
    def test_a_dead_child_is_started_again_with_a_new_token_and_its_accounts_handed_over_again(self):
        self.accounts = [Accounts.ACCOUNT]
        engine = self.engine()
        first = self.started(engine)
        until(lambda: Engine(self.paths).accounts())
        engine.process.kill()
        second = until(lambda: (data := self.endpoint()) and data["pid"] != first["pid"] and data)
        self.assertIsNotNone(second, "no new endpoint after the child died")
        self.assertNotEqual(second["token"], first["token"])
        held = until(lambda: Engine(self.paths).accounts())
        self.assertEqual([item["address"] for item in held], ["me@example.com"])
        self.assertTrue(engine.running())

    def test_the_endpoint_file_of_a_dead_child_is_gone_until_the_next_one_is_healthy(self):
        engine = self.engine(backoff=(0.5, 0.5))
        first = self.started(engine)
        engine.process.kill()
        self.assertTrue(until(lambda: not self.endpoint_path().exists() or self.endpoint()["pid"] != first["pid"], 5))

    def test_a_child_that_dies_at_once_is_retried_with_a_growing_wait_and_never_for_ever_after_stop(self):
        starts = []

        def popen(command, **options):
            starts.append(time.monotonic())
            return subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], **{k: v for k, v in options.items() if k != "env"})
        engine = self.engine(popen=popen, backoff=(0.05, 0.4))
        engine.start()
        self.assertTrue(until(lambda: len(starts) >= 5, 20))         # a Windows child takes longer to start and end
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertGreater(gaps[3], gaps[0])                         # doubling
        self.assertLess(max(gaps), 3.0)                              # capped
        self.assertFalse(self.endpoint_path().exists())
        engine.stop()
        count = len(starts)
        time.sleep(0.6)
        self.assertEqual(len(starts), count)

    def test_a_child_that_never_answers_is_ended_and_started_again(self):
        starts = []

        def popen(command, **options):
            process = subprocess.Popen([sys.executable, "-c", SLEEPER], **{k: v for k, v in options.items() if k != "env"})
            starts.append(process)
            self.scene.children.append(process)
            return process
        engine = self.engine(popen=popen, health_timeout=0.5)
        engine.start()
        self.assertTrue(until(lambda: len(starts) >= 2, 10))
        self.assertIsNotNone(starts[0].poll())
        self.assertFalse(self.endpoint_path().exists())

    def test_a_failing_spawn_is_a_retry_not_the_end_of_the_service(self):
        calls = []

        def popen(command, **options):
            calls.append(1)
            raise OSError("no such file")
        engine = self.engine(popen=popen)
        with self.assertLogs(supervisor.LOGGER, level="WARNING"):
            engine.start()
            self.assertTrue(until(lambda: len(calls) >= 3, 10))
        self.assertTrue(engine.running())


class Dormant(SupervisorCase):
    def test_a_runtime_without_the_engine_package_stays_quiet_and_unavailable(self):
        engine = MailEngine(self.paths, self.selection, environ={})
        self.addCleanup(self.finish, engine)
        with mock.patch.object(supervisor.importlib.util, "find_spec", return_value=None), \
                self.assertLogs(supervisor.LOGGER, level="WARNING"):
            engine.start()
        self.assertFalse(engine.running())
        self.assertEqual(engine.state, "unavailable")
        self.assertIsNone(engine.thread)
        with self.assertRaises(DomainError) as caught:
            Engine(self.paths).accounts()
        self.assertEqual(caught.exception.code, "operation_unavailable")
        engine.stop()


class Orphans(SupervisorCase):
    def stale(self, pid):
        files.write_private(files.private_directory(engine_directory(self.paths)), ENDPOINT_FILE, json.dumps(
            {"url": "http://127.0.0.1:9", "token": "x" * 40, "pid": pid, "started_at": "then"}).encode())

    def test_an_engine_left_by_a_killed_service_is_ended_and_its_file_replaced(self):
        service = self.scene.service()
        first, record = self.endpoint(), self.scene.record()
        service.kill()
        service.wait()
        self.assertTrue(self.scene.answers(first["url"]), "the engine did not outlive its service")
        self.assertFalse(self.scene.lock_free())
        other = self.scene.unrelated()                                # the same module name, and nothing of ours
        engine = self.engine()
        engine.start()
        data = until(lambda: (found := self.endpoint()) and found["pid"] != first["pid"] and found)   # not the stale file
        self.assertIsNotNone(data, "the stale endpoint file was not replaced")
        self.assertFalse(self.scene.answers(first["url"]))
        self.assertEqual(data["pid"], engine.process.pid)
        self.assertNotEqual(self.scene.record()["launch"], record["launch"])
        self.assertEqual(self.scene.starts(), 2)
        self.assertIsNone(other.poll())

    def test_a_process_that_is_not_the_engine_is_never_ended(self):
        other = self.scene.unrelated()
        self.stale(other.pid)
        self.scene.make_lock()                                        # an earlier engine ended and let its lock go
        engine = self.engine()
        engine.start()
        self.assertIsNotNone(until(lambda: (found := self.endpoint()) and found["pid"] != other.pid and found))
        self.assertIsNone(other.poll())

    def test_the_command_line_check_is_exact(self):
        """A command line proves nothing now. A live process with the engine's own command, named by the endpoint file and by
        a whole ownership record, is still not the engine when its birth is another one."""
        left = self.scene.engine()
        other = self.scene.unrelated()
        self.stale(other.pid)
        self.scene.change_record(pid=other.pid)
        before = self.scene.snapshot()
        self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])
        self.assertIsNone(other.poll())
        self.assertIsNone(left.process.poll())


class Refused(SupervisorCase):
    """Nothing is started, stopped or changed when ownership cannot be proved."""

    def broken(self, make, kind, reason, *, busy):
        left = self.scene.engine()
        if not busy:
            left.process.kill()                                       # its record stays, and its lock is free
            left.process.wait()
        path = self.scene.directory / owner.OWNER_FILE
        before_unreadable = path.read_bytes()
        make()
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(owner.read_owner(self.scene.directory, self.scene.instance), (kind, None))
        self.assertEqual(self.scene.lock_free(), not busy)
        path.chmod(0o600)
        before = self.scene.snapshot()
        path.chmod(mode)
        engine = self.engine()
        self.refused(engine, reason)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        path.chmod(0o600)
        self.assertEqual(self.scene.changed(before), [])
        if make == self.unreadable:
            self.assertEqual(path.read_bytes() == before_unreadable, True)
        self.assertEqual(left.process.poll() is None, busy)
        self.assertEqual(self.scene.answers(left.url), busy)
        engine.stop(timeout=3)                                        # never asked, so left alone
        self.assertEqual(engine.state, "stopped")
        self.assertEqual(self.scene.changed(before), [])
        self.assertEqual(self.scene.answers(left.url), busy)

    def unreadable(self):
        (self.scene.directory / owner.OWNER_FILE).chmod(0o000)

    def foreign(self):
        self.scene.change_record(instance=str(self.root / "copied-from"))

    def test_a_damaged_record_with_a_free_lock(self):
        self.broken(self.scene.damage_record, owner.DAMAGED, supervisor.REASON_DAMAGED, busy=False)

    def test_a_damaged_record_with_a_busy_lock(self):
        self.broken(self.scene.damage_record, owner.DAMAGED, supervisor.REASON_DAMAGED, busy=True)

    @unittest.skipUnless(os.name == "posix", "a file mode that refuses its owner")
    def test_an_unreadable_record_with_a_free_lock(self):
        self.broken(self.unreadable, owner.DAMAGED, supervisor.REASON_DAMAGED, busy=False)

    @unittest.skipUnless(os.name == "posix", "a file mode that refuses its owner")
    def test_an_unreadable_record_with_a_busy_lock(self):
        self.broken(self.unreadable, owner.DAMAGED, supervisor.REASON_DAMAGED, busy=True)

    def test_a_record_of_another_folder_with_a_free_lock(self):
        self.broken(self.foreign, owner.FOREIGN, supervisor.REASON_FOREIGN, busy=False)

    def test_a_record_of_another_folder_with_a_busy_lock(self):
        self.broken(self.foreign, owner.FOREIGN, supervisor.REASON_FOREIGN, busy=True)

    def test_a_busy_lock_without_a_record_is_refused_and_a_later_start_works_when_it_is_free(self):
        left = self.scene.engine()
        owner.remove_owner(self.scene.directory)                      # as an engine of an older version left it
        before = self.scene.snapshot()
        self.assertFalse(self.scene.lock_free())
        engine = self.engine()
        self.refused(engine, supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])
        self.assertTrue(self.scene.answers(left.url))
        left.process.terminate()
        left.process.wait()
        self.assertTrue(self.scene.lock_free())
        engine.start()
        self.assertIsNotNone(until(lambda: self.endpoint()["pid"] != left.process.pid))
        self.assertTrue(engine.running())

    def test_a_live_engine_whose_lock_file_was_replaced_is_never_asked_to_stop(self):
        left = self.scene.engine()
        self.scene.replace_lock()
        self.assertTrue(self.scene.lock_free())                       # the new file; the engine holds the first one
        before = self.scene.snapshot()
        with mock.patch.object(MailEngine, "_request") as asked:
            self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
            handle = instance_lock.acquire(self.scene.directory / supervisor.LOCK_FILE)
            self.addCleanup(instance_lock.release, handle)
            self.assertFalse(self.scene.lock_free())                  # now somebody else holds the new file
            self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
        asked.assert_not_called()
        self.assertEqual(self.scene.changed(before), [])
        self.assertTrue(self.scene.answers(left.url))

    def test_a_missing_lock_with_an_endpoint_and_no_record_is_refused(self):
        self.stale_endpoint()
        before = self.scene.snapshot()
        self.assertFalse((self.scene.directory / supervisor.LOCK_FILE).exists())
        self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])
        self.assertFalse((self.scene.directory / supervisor.LOCK_FILE).exists())

    def stale_endpoint(self):
        files.write_private(files.private_directory(self.scene.directory), ENDPOINT_FILE, json.dumps(
            {"url": "http://127.0.0.1:9", "token": "x" * 40, "pid": 1, "started_at": "then"}).encode())


class Replaced(SupervisorCase):
    """When an engine may be started beside old files, and what happens to the old endpoint file."""

    def test_a_first_start_makes_the_lock_the_record_and_the_published_launch_note(self):
        self.assertFalse(self.scene.directory.exists())
        data = self.started(self.engine())
        note, record = owner.read_launch(self.scene.directory, self.scene.instance)[1], self.scene.record()
        self.assertEqual(note["launch"], record["launch"])
        self.assertEqual({name: note[name] for name in ("url", "pid", "started_at")}, {name: data[name] for name in ("url", "pid", "started_at")})
        self.assertNotIn(data["token"], (self.scene.directory / owner.LAUNCH_FILE).read_text())
        self.assertFalse(self.scene.lock_free())

    def test_a_failed_replacement_keeps_the_old_endpoint_until_one_is_healthy(self):
        left = self.scene.engine()
        old = self.scene.snapshot()[ENDPOINT_FILE]
        left.process.kill()
        left.process.wait()
        self.scene.set("unhealthy")
        engine = self.engine(health_timeout=0.5)
        engine.start()
        self.assertTrue(until(lambda: self.scene.starts() >= 3, 20))  # two replacements were tried and at least one failed
        self.assertTrue(self.scene.snapshot()[ENDPOINT_FILE] == old)
        self.scene.set("unhealthy", False)
        self.assertTrue(until(lambda: self.endpoint()["pid"] != left.process.pid))

    def test_a_missing_or_replaced_lock_is_accepted_when_the_last_engine_is_confirmed_gone(self):
        for change in (self.scene.remove_lock, self.scene.replace_lock):
            with self.subTest(change.__name__):
                left = self.scene.engine()
                left.process.kill()
                left.process.wait()
                change()
                engine = self.engine()
                engine.start()
                self.assertTrue(until(lambda: self.endpoint()["pid"] != left.process.pid), engine.state)
                engine.stop()

    def test_a_replaced_lock_is_refused_when_a_later_launch_left_no_record(self):
        left = self.scene.engine()
        left.process.kill()
        left.process.wait()
        self.scene.replace_lock()
        owner.write_launch(self.scene.directory, owner.launch_note(instance=self.scene.instance, launch="later"))
        before = self.scene.snapshot()
        self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])

    def test_a_later_launch_without_a_record_is_enough_when_there_is_no_endpoint_file(self):
        left = self.scene.engine(publish=False)
        left.process.kill()
        left.process.wait()
        self.scene.replace_lock()
        owner.write_launch(self.scene.directory, owner.launch_note(instance=self.scene.instance, launch="later"))
        before = self.scene.snapshot()
        self.assertNotIn(ENDPOINT_FILE, before)
        self.refused(self.engine(), supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])

    def test_a_start_publishes_nothing_after_the_launch_note_of_a_later_start(self):
        self.scene.set("unhealthy")
        engine = self.engine()
        engine.start()
        self.assertTrue(until(self.scene.record))
        owner.write_launch(self.scene.directory, owner.launch_note(instance=self.scene.instance, launch="later"))
        before = self.scene.snapshot()
        self.assertNotIn(ENDPOINT_FILE, before)
        with self.assertLogs(supervisor.LOGGER, level="WARNING"):
            self.scene.set("unhealthy", False)
            self.assertTrue(until(lambda: not engine.running()), "the start was not given up")
        self.assertEqual(self.scene.changed(before), [owner.OWNER_FILE])      # our own engine removed its own record

    def test_the_publication_of_a_later_start_is_not_overwritten_or_removed(self):
        self.scene.set("unhealthy")
        engine = self.engine()
        engine.start()
        self.assertTrue(until(self.scene.record))
        owner.write_launch(self.scene.directory, owner.launch_note(instance=self.scene.instance, launch="later"))
        files.write_private(self.scene.directory, ENDPOINT_FILE, b'{"of": "the later start"}')
        before = self.scene.snapshot()
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logged:
            self.scene.set("unhealthy", False)
            self.assertTrue(until(lambda: not engine.running()))
        self.assertIn(supervisor.REASON_UNCONFIRMED, [item.getMessage() for item in logged.records])
        self.assertEqual(engine.state, "unavailable")
        engine.stop()
        self.assertEqual(self.scene.changed(before), [owner.OWNER_FILE])      # our own engine removed its own record
        self.assertEqual(self.scene.starts(), 1)

    def test_an_endpoint_file_written_during_a_start_is_not_overwritten_by_that_start(self):
        self.scene.set("unhealthy")
        engine = self.engine()
        engine.start()
        self.assertTrue(until(self.scene.record))
        files.write_private(self.scene.directory, ENDPOINT_FILE, b'{"of": "another"}')
        self.scene.set("unhealthy", False)
        self.assertTrue(until(lambda: "pid" in self.endpoint()))
        self.assertEqual(self.scene.starts(), 2)                      # the next one, which found the lock free beside that file

    def test_an_engine_that_cannot_be_spawned_leaves_the_launch_note_of_the_last_one(self):
        left = self.scene.engine()
        left.process.kill()
        left.process.wait()
        before, calls = self.scene.snapshot(), []

        def popen(command, **options):
            calls.append(owner.read_launch(self.scene.directory, self.scene.instance)[1]["launch"])
            raise OSError("no such file")
        engine = self.engine(popen=popen)
        with self.assertLogs(supervisor.LOGGER, level="WARNING"):
            engine.start()
            self.assertTrue(until(lambda: len(calls) >= 2))
        engine.stop()
        self.assertNotIn("earlier", calls)                            # each attempt had noted its own launch first
        self.assertEqual(self.scene.changed(before), [])


class Recovery(SupervisorCase):
    """An engine that is proved ours is asked to stop, and replaced once it ended and its lock is free."""

    def test_an_engine_behind_a_launcher_is_asked_by_its_own_pid(self):
        left = self.scene.engine(launcher=True)
        self.assertNotEqual(left.record["pid"], left.process.pid)
        asked = []
        real = MailEngine._request

        def request(engine, directory, record):
            asked.append(record["pid"])
            real(engine, directory, record)
        with mock.patch.object(MailEngine, "_request", request):
            engine = self.engine()
            engine.start()
            self.assertTrue(until(lambda: self.endpoint()["pid"] != left.process.pid))
        self.assertEqual(asked, [left.record["pid"]])
        self.assertFalse(self.scene.answers(left.url))
        self.assertEqual(left.process.wait(timeout=5), 0)
        self.assertFalse((self.scene.directory / owner.STOP_FILE).exists())

    def test_an_engine_that_does_not_stop_keeps_everything_and_is_not_asked_again_and_again(self):
        self.scene.set("stubborn")
        left = self.scene.engine()
        before = self.scene.snapshot()
        engine = self.engine(recovery_timeout=1)
        self.refused(engine, supervisor.REASON_UNCONFIRMED)
        self.assertEqual(self.scene.changed(before), [])              # the stop request was taken back too
        self.assertTrue(self.scene.answers(left.url))
        began = time.monotonic()
        with self.assertRaises(TimeoutError):                         # it was asked, so its end must be confirmed
            engine.stop(timeout=1.5)
        self.assertLess(time.monotonic() - began, 3)
        self.assertNotEqual(engine.state, "stopped")
        self.assertEqual(self.scene.changed(before), [])
        self.scene.set("quit")
        engine.stop(timeout=5)
        self.assertEqual(engine.state, "stopped")

    def test_a_stop_during_the_recovery_waits_for_the_engine_that_was_asked(self):
        self.scene.set("stubborn")
        left = self.scene.engine()
        before = self.scene.snapshot()
        engine = self.engine()
        engine.start()
        self.assertTrue(until(lambda: engine.asked is not None))
        with self.assertRaises(TimeoutError):
            engine.stop(timeout=1.5)
        self.assertEqual(self.scene.changed(before), [])
        self.assertTrue(self.scene.answers(left.url))
        self.scene.set("quit")
        engine.stop(timeout=5)
        self.assertEqual(self.scene.starts(), 1)
        self.assertIsNone(self.scene.record())


    def test_our_own_engine_is_replaced_after_its_launcher_died(self):
        engine = self.engine(self.scene.command(launcher=True))
        data = self.started(engine)
        engine.process.kill()
        self.assertTrue(until(lambda: (self.endpoint() or data)["pid"] != data["pid"]))
        self.assertFalse(self.scene.answers(data["url"]))
        self.assertEqual(self.scene.starts(), 2)

    def test_our_own_engine_that_outlives_its_launcher_and_does_not_stop_keeps_its_endpoint(self):
        self.scene.set("stubborn")
        engine = self.engine(self.scene.command(launcher=True), recovery_timeout=0.5)
        data = self.started(engine)
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logged:
            engine.process.kill()
            self.assertTrue(until(lambda: not engine.running()))
        self.assertEqual([item.getMessage() for item in logged.records], [supervisor.REASON_UNCONFIRMED])
        self.assertEqual((engine.state, self.scene.starts()), ("unavailable", 1))
        self.assertTrue(self.endpoint() == data)                      # compared here, so that a failure prints no token
        self.assertTrue(self.scene.answers(data["url"]))
        self.scene.set("quit")


class Stopping(SupervisorCase):
    """``stop()`` reports stopped only when the engine itself ended, within the one time it was given."""

    def test_the_engine_behind_a_launcher_has_ended_when_stop_returns(self):
        engine = self.engine(self.scene.command(launcher=True))
        data = self.started(engine)
        self.assertNotEqual(self.scene.record()["pid"], data["pid"])
        engine.stop()
        self.assertFalse(self.scene.engines_alive())
        self.assertTrue(self.scene.lock_free())
        self.assertIsNone(self.endpoint())
        self.assertEqual(engine.state, "stopped")

    def test_an_engine_behind_a_launcher_that_never_became_healthy_has_ended_too(self):
        self.scene.set("unhealthy")
        engine = self.engine(self.scene.command(launcher=True))
        engine.start()
        self.assertTrue(until(self.scene.record))
        engine.stop()
        self.assertFalse(self.scene.engines_alive())

    def test_a_child_that_ignores_the_request_is_ended_by_force_in_time(self):
        self.scene.set("stubborn")
        engine = self.engine()
        self.started(engine)
        began = time.monotonic()
        engine.stop(timeout=3)
        self.assertLess(time.monotonic() - began, 3.5)
        self.assertFalse(self.scene.engines_alive())
        self.assertIsNone(self.endpoint())

    def test_an_engine_that_stays_behind_its_launcher_is_not_reported_as_stopped(self):
        self.scene.set("stubborn")
        engine = self.engine(self.scene.command(launcher=True))
        data = self.started(engine)
        began = time.monotonic()
        with self.assertRaises(TimeoutError):
            engine.stop(timeout=2)
        self.assertLess(time.monotonic() - began, 3.5)
        self.assertNotEqual(engine.state, "stopped")
        self.assertTrue(self.scene.answers(data["url"]))
        self.assertTrue(self.endpoint() == data)                      # the evidence stays
        self.scene.set("quit")
        engine.stop(timeout=5)
        self.assertEqual(engine.state, "stopped")
        self.assertIsNone(self.endpoint())


class Unrecorded(SupervisorCase):
    """The launcher ended before the engine behind it took its lock and wrote its record, so nothing names that engine yet."""

    def left(self, engine):
        """Start ``engine``, end its launcher, and check that its engine runs on without a record or the lock."""
        self.scene.set("slow")
        engine.start()
        self.assertTrue(until(lambda: self.scene.starts() == 1))
        engine.process.kill()
        self.assertTrue(until(lambda: engine.process is None or engine.process.poll() is not None))
        self.assertTrue(self.scene.engines_alive())
        self.assertIsNone(self.scene.record())
        self.assertFalse((self.scene.directory / supervisor.LOCK_FILE).exists())

    def test_stop_does_not_report_success_and_no_second_engine_starts_until_it_ended(self):
        other = self.scene.unrelated()
        engine = self.engine(self.scene.command(launcher=True), recovery_timeout=1)
        self.left(engine)
        with self.assertRaises(TimeoutError):
            engine.stop(timeout=1.5)
        self.assertNotEqual(engine.state, "stopped")
        self.assertTrue(self.scene.engines_alive())
        self.refused(engine, supervisor.REASON_UNCONFIRMED)           # a new start says so, and starts no second engine
        self.assertTrue(self.scene.engines_alive())
        self.assertIsNone(other.poll())
        self.scene.set("quit")                                        # the engine ends
        self.assertTrue(until(lambda: not self.scene.engines_alive()))
        self.scene.set("quit", False)
        self.scene.set("slow", False)
        self.started(engine)                                          # which clears it
        engine.stop()
        self.assertEqual(engine.state, "stopped")

    def test_it_is_asked_to_stop_once_it_wrote_its_record(self):
        engine = self.engine(self.scene.command(launcher=True))
        self.left(engine)
        self.assertEqual(self.scene.starts(), 1)
        self.scene.set("slow", False)
        self.assertTrue(until(self.endpoint))
        self.assertEqual(self.scene.starts(), 2)
        self.assertEqual(self.scene.record()["launch"], engine.launch)

    def test_another_service_shares_no_mail_store_with_it(self):
        first = self.engine(self.scene.command(launcher=True), recovery_timeout=30)
        self.left(first)
        with self.assertRaises(TimeoutError):
            first.stop(timeout=1)
        second = self.engine()                                        # held up before its lock too
        second.start()
        self.assertTrue(until(lambda: self.scene.starts() == 2))
        self.scene.set("slow", False)                                 # now both want the lock at once
        data = until(self.endpoint)
        self.assertIsNotNone(data)
        self.assertTrue(until(lambda: self.scene.record() and self.scene.record()["launch"] == second.launch))
        self.assertTrue(self.scene.answers(self.endpoint()["url"]))
        self.assertTrue(until(first.gone.is_set))                     # the other engine ended by itself or was asked to

    def test_a_launcher_that_keeps_the_pipe_to_itself_leaves_the_end_unconfirmed_on_windows(self):
        """Simulated: this system, told that it is Windows. The launcher ends and its pipe closes while the engine runs on."""
        self.scene.launcher.write_text(LAUNCHER % ", stdin=subprocess.DEVNULL")
        with mock.patch.object(supervisor.families, "family", return_value="windows"):
            engine = self.engine(self.scene.command(launcher=True), recovery_timeout=1)
            self.left(engine)
            self.assertTrue(until(lambda: not self.watching()), "the pipe did not close")
            self.assertFalse(engine.gone.is_set())
            with self.assertRaises(TimeoutError):
                engine.stop(timeout=1.5)
            self.assertNotEqual(engine.state, "stopped")
            self.assertTrue(self.scene.engines_alive())
            self.refused(engine, supervisor.REASON_UNCONFIRMED)

    def test_an_engine_that_said_it_has_the_pipe_is_confirmed_ended_on_windows(self):
        """Simulated in the same way, with a launcher that hands the pipe on."""
        with mock.patch.object(supervisor.families, "family", return_value="windows"):
            # The next start waits longer than this test takes, so that no second engine begins before the stop.
            engine = self.engine(self.scene.command(launcher=True), backoff=(30, 30))
            self.left(engine)
            self.assertFalse(engine.gone.is_set())
            self.scene.set("quit")
            self.assertTrue(until(engine.gone.is_set))
            engine.stop()
        self.assertEqual(engine.state, "stopped")

    @staticmethod
    def watching():
        return [thread for thread in threading.enumerate() if thread.name == "mail-engine-end"]

    def test_a_program_the_engine_started_or_this_service_started_does_not_hold_the_pipe(self):
        self.scene.set("helper")
        self.scene.set("unhealthy")
        engine = self.engine()
        engine.start()
        self.assertTrue(until(self.scene.record))
        beside = self.scene.popen([sys.executable, "-c", SLEEPER])    # started by this service while the engine runs
        gone = engine.gone
        engine.process.kill()
        self.assertTrue(until(gone.is_set), "something else holds the pipe")
        self.assertTrue(self.scene.helper_runs())                     # and the helper did outlive its engine
        self.assertIsNone(beside.poll())

    def test_an_ordinary_stop_during_a_start_is_quick(self):
        self.scene.set("slow")
        engine = self.engine()
        engine.start()
        self.assertTrue(until(lambda: self.scene.starts() == 1))
        began = time.monotonic()
        engine.stop()
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual(engine.state, "stopped")
        self.assertFalse(self.scene.engines_alive())


class Helpers(unittest.TestCase):
    def test_child_environment_is_the_allow_list_plus_the_engines_own_settings(self):
        base = {"PATH": "/bin", "LC_TIME": "C", "LANG": "C", "SECRET": "x", "EMAIL_PORT": "1", "FASTMAIL_API_TOKEN": "t", "AWS_KEY": "k"}
        env = child_environment(base, host="127.0.0.1", port=1234, admin="a" * 40, read="r" * 40, send="s" * 40, database=Path("/d/e.sqlite3"))
        self.assertEqual(set(env), {"PATH", "LC_TIME", "LANG", "EMAIL_HOST", "EMAIL_PORT", "EMAIL_ADMIN_TOKEN", "EMAIL_READ_TOKEN",
                                    "EMAIL_SEND_TOKEN", "EMAIL_DATABASE", "PYTHONUNBUFFERED"})
        self.assertEqual((env["EMAIL_PORT"], env["EMAIL_DATABASE"]), ("1234", str(Path("/d/e.sqlite3"))))

    def test_free_port_is_a_loopback_port_nobody_listens_on(self):
        port = free_port()
        self.assertTrue(1024 <= port <= 65535)
        import socket
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))                           # still free


class Decision(unittest.TestCase):
    """``supervisor.decide``: every combination of the facts, against the rules as they are written down."""

    OWNERS = (supervisor.OWNER_LIVE, supervisor.OWNER_GONE, supervisor.OWNER_DIFFERENT,
              supervisor.OWNER_UNREADABLE)
    LOCKS = (supervisor.LOCK_MISSING, supervisor.LOCK_FREE, supervisor.LOCK_BUSY, supervisor.LOCK_UNCHECKABLE)
    RECORDS = (owner.ABSENT, owner.DAMAGED, owner.FOREIGN, owner.VALID)
    GOING = (supervisor.OWNER_GONE, supervisor.OWNER_DIFFERENT)

    LAUNCH = (supervisor.LAUNCH, None)
    STOP = (supervisor.ASK_TO_STOP, None)

    def unavailable(self, reason):
        return (supervisor.UNAVAILABLE, reason)

    def cells(self):
        """The rules, one entry each: name, when it applies, the answer written out for it.

        The entries are read in this order and the first match is the rule that decides.
        """
        damaged = self.unavailable(supervisor.REASON_DAMAGED)
        foreign = self.unavailable(supervisor.REASON_FOREIGN)
        unconfirmed = self.unavailable(supervisor.REASON_UNCONFIRMED)
        free = lambda f: f.lock == supervisor.LOCK_FREE
        same_and_free = lambda f: f.lock == supervisor.LOCK_FREE and f.lock_same
        same_and_busy = lambda f: f.lock == supervisor.LOCK_BUSY and f.lock_same
        elsewhere = lambda f: not (f.lock_same and f.lock in (supervisor.LOCK_FREE, supervisor.LOCK_BUSY))

        def gone(f):                                                       # rule 5: confirmed gone
            if f.owner == supervisor.OWNER_GONE:
                return True
            return not f.windows and f.owner in self.GOING

        def recoverable(f):                                                # rule 5: launch, otherwise unavailable
            return f.last_launch and f.endpoint_same and gone(f)

        return [
            ("1 damaged record, whatever the lock shows", lambda f: f.record == owner.DAMAGED, damaged),
            ("1 foreign record, whatever the lock shows", lambda f: f.record == owner.FOREIGN, foreign),
            ("2 lock cannot be checked", lambda f: f.lock == supervisor.LOCK_UNCHECKABLE, unconfirmed),
            ("3 no record, free lock", lambda f: f.record == owner.ABSENT and free(f), self.LAUNCH),
            ("3 no record, no lock, no endpoint",
             lambda f: f.record == owner.ABSENT and f.lock == supervisor.LOCK_MISSING and not f.endpoint_present, self.LAUNCH),
            ("3 no record, any other state", lambda f: f.record == owner.ABSENT, unconfirmed),
            ("4 valid record, its busy lock, live engine", lambda f: same_and_busy(f) and f.owner == supervisor.OWNER_LIVE, self.STOP),
            ("4 valid record, its busy lock, engine not live", same_and_busy, unconfirmed),
            ("4 valid record, its free lock, live engine", lambda f: same_and_free(f) and f.owner == supervisor.OWNER_LIVE, unconfirmed),
            ("4 valid record, its free lock, engine not live", same_and_free, self.LAUNCH),
            ("5 valid record, busy lock not its own", lambda f: elsewhere(f) and f.lock == supervisor.LOCK_BUSY, unconfirmed),
            ("5 valid record, free or no lock, everything points at the old engine", lambda f: elsewhere(f) and recoverable(f), self.LAUNCH),
            ("5 valid record, free or no lock, otherwise", elsewhere, unconfirmed),
        ]

    def answer(self, facts):
        """The first rule that applies to ``facts``; its answer is written out in ``cells``."""
        for name, applies, result in self.cells():
            if applies(facts):
                return name, result
        raise AssertionError(f"no rule applies to {facts}")

    def facts(self, **changes):
        base = dict(endpoint_present=True, record=owner.VALID, owner=supervisor.OWNER_LIVE, lock=supervisor.LOCK_BUSY,
                    lock_same=True, last_launch=True, endpoint_same=True, windows=False)
        return supervisor.Facts(**{**base, **changes})

    def every(self):
        for endpoint_present in (False, True):
            for record in self.RECORDS:
                for holder in ((None,) if record != owner.VALID else self.OWNERS):
                    for lock in self.LOCKS:
                        for lock_same in (False, True):
                            for last_launch in (False, True):
                                for endpoint_same in (False, True):
                                    for windows in (False, True):
                                        yield self.facts(endpoint_present=endpoint_present, record=record, owner=holder,
                                                         lock=lock, lock_same=lock_same, last_launch=last_launch,
                                                         endpoint_same=endpoint_same, windows=windows)

    def test_every_combination_gives_the_written_down_answer(self):
        used = set()
        for facts in self.every():
            name, result = self.answer(facts)
            used.add(name)
            with self.subTest(facts=facts, rule=name):
                self.assertEqual(supervisor.decide(facts), result)
        self.assertEqual(used, {name for name, _applies, _result in self.cells()})   # no rule is wasted

    def test_a_stop_asks_only_for_a_proved_live_engine_under_its_own_busy_lock(self):
        wrong = [(facts, supervisor.decide(facts)) for facts in self.every()
                 if supervisor.decide(facts)[0] == supervisor.ASK_TO_STOP
                 and (facts.record, facts.owner, facts.lock, facts.lock_same) != (owner.VALID, supervisor.OWNER_LIVE, supervisor.LOCK_BUSY, True)]
        self.assertEqual(wrong, [])

    def test_no_launch_ever_shares_a_lock_with_a_running_or_unreadable_engine(self):
        wrong = [(facts, supervisor.decide(facts)) for facts in self.every()
                 if supervisor.decide(facts)[0] == supervisor.LAUNCH
                 and facts.lock in (supervisor.LOCK_BUSY, supervisor.LOCK_UNCHECKABLE)]
        self.assertEqual(wrong, [])

    def test_a_damaged_or_foreign_record_says_so_whatever_the_lock_shows(self):
        for record, reason in ((owner.DAMAGED, supervisor.REASON_DAMAGED), (owner.FOREIGN, supervisor.REASON_FOREIGN)):
            wrong = [(facts, supervisor.decide(facts)) for facts in self.every()
                     if facts.record == record and supervisor.decide(facts) != self.unavailable(reason)]
            self.assertEqual(wrong, [], record)

    def test_a_reason_is_a_fixed_text_with_no_path_pid_or_content(self):
        reasons = set()
        for facts in self.every():
            action, reason = supervisor.decide(facts)
            if action == supervisor.UNAVAILABLE:
                self.assertTrue(reason)
                self.assertTrue(reason.startswith("mail is unavailable because "))
                reasons.add(reason)
            else:
                self.assertIsNone(reason)
        self.assertEqual(reasons, {supervisor.REASON_DAMAGED, supervisor.REASON_FOREIGN, supervisor.REASON_UNCONFIRMED})


if __name__ == "__main__":
    unittest.main()
