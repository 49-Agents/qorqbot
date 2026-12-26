"""WhatsApp set-up without a terminal: the dormant state, linking, finishing by itself after the scan, the set-up handler the
card and Ordubashy's ``extensions_setup`` run, and disconnecting. A fake helper process and a fake connector client stand in
for WhatsApp; nothing contacts it."""
from contextlib import closing
import errno
import hashlib
import json
import logging
import os
import traceback
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError
from qorqut_system import private_files

# The extension is a built-in folder beside the host (qorqut-code/extensions/whatsapp/code); it is not installed in the test environment.
from whatsapp_runtime import put_package  # noqa: E402,F401  (puts the folder's code first on the import path)
from qorqut.extensions import SetupStart  # noqa: E402
from qorqut_whatsapp import binding, privacy, setup  # noqa: E402
from qorqut_whatsapp.extension import create  # noqa: E402
from qorqut_whatsapp.operations import NOT_SET_UP, WhatsAppSendOperations  # noqa: E402
from qorqut_whatsapp.receiver import Receiver  # noqa: E402

AGENT = "6f0d8a52-3f4e-4f43-9a0e-2a1f6c1c9b01"
OTHER = "0b9a3c1e-5d2f-4a7b-8c6d-1e2f3a4b5c6d"
REF = "ab" * 32


class FakeProcess:
    def __init__(self, args):
        self.args, self.code, self.done, self.terminated = list(args), None, threading.Event(), False

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        if not self.done.wait(10 if timeout is None else timeout):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.code

    def exit(self, code):
        self.code = code
        self.done.set()

    def terminate(self):
        self.terminated = True
        self.exit(1)

    kill = terminate


class FakeClient:
    failures = 0

    def __init__(self, config):
        self.config = config

    def account(self):
        if FakeClient.failures:
            FakeClient.failures -= 1
            raise DomainError("operation_unavailable", "The personal WhatsApp connector is unavailable")
        return {"account_ref": REF, "connected": True}


class FakeHost:
    def __init__(self):
        self.workers, self.grants, self.restarts, self.ready, self.refreshed, self.notes = 0, [], [], True, 0, []

    def refresh(self):
        self.refreshed += 1

    def coordinator(self):
        return AGENT

    def register_worker(self):
        self.workers += 1

    def grant(self, agent_id):
        self.grants.append(agent_id)
        return True

    def send_ready(self, agent_id):
        return self.ready == "always" or (self.ready is True and self.workers > 0)

    def restart(self, agent_id, text, key):
        self.restarts.append((agent_id, text, key))

    def attention(self, note):
        self.notes.append(note)


def wait_until(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    raise AssertionError("condition not reached")


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        private_files.make_private_directory(self.root)
        helper = Path(folder.name).resolve() / "helper" / binding.NAME
        helper.parent.mkdir()
        helper.write_bytes(b"#!/bin/sh\n# knows --privacy-file\nexit 0\n")
        helper.chmod(0o755)
        self.helper = helper
        # Temporary folders can be deeper than a Unix socket path allows; the limit itself is tested on its own.
        for patch in (mock.patch.object(binding, "bundled_helper", lambda: self.helper),
                      mock.patch.object(binding, "socket_limit", lambda: 4096)):
            patch.start()
            self.addCleanup(patch.stop)
        FakeClient.failures = 0
        self.processes = []
        self.paths = NS(instance_root=self.root)
        self.receiver = Receiver(self.paths, popen=self.popen)
        self.host = FakeHost()
        self.setup = self.make_setup()
        self.addCleanup(self.setup.stop, 1)

    def wait_finished(self):
        """Wait for the setup's marker to be gone, and say which step failed when it does not go.

        The retry line keeps only the failure's code, and an ``AttributeError`` has none, so the finishing step is
        wrapped for the wait and the last traceback is put in the message."""
        records, problems = [], []
        handler = logging.Handler()
        handler.emit = records.append
        root = logging.getLogger()
        level = root.level
        root.setLevel(logging.INFO)      # the retry line is an INFO record, which the default level drops
        root.addHandler(handler)
        original = type(self.setup).finish

        def finish(inner):
            try:
                return original(inner)
            except Exception:
                problems.append(traceback.format_exc())
                raise

        type(self.setup).finish = finish
        try:
            wait_until(lambda: not binding.setup_marker_path(self.root).exists(), 30.0)   # a Windows runner flushes slowly
        except AssertionError:
            self.fail("the setup did not finish: " + json.dumps(self.setup.status())
                      + ". Retries said: " + " | ".join(record.getMessage() for record in records[-6:])
                      + ". Last failure: " + (problems[-1] if problems else "none recorded"))
        finally:
            type(self.setup).finish = original
            root.removeHandler(handler)
            root.setLevel(level)

    def make_setup(self):
        service = setup.Setup(self.paths, self.receiver, self.host, popen=self.popen, client_factory=FakeClient)
        service.RETRY_SECONDS, service.ACCOUNT_SECONDS = 0.01, 2.0
        return service

    def popen(self, args, **options):
        process = FakeProcess(args)
        process.options = options
        self.processes.append(process)
        return process

    def pairings(self):
        return [process for process in self.processes if "--pair-only" in process.args]

    def receivers(self):
        return [process for process in self.processes if "--pair-only" not in process.args]

    def data(self):
        binding.make_private(self.root)
        private_files.make_private_directory(binding.data_path(self.root), parents=True)
        return binding.data_path(self.root)

    def link_phone(self):
        data = self.data()
        with closing(sqlite3.connect(data / "session.sqlite3")) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS whatsmeow_device (jid TEXT PRIMARY KEY)")
            connection.execute("INSERT OR IGNORE INTO whatsmeow_device VALUES ('device')")
            connection.commit()

    def binding_value(self):
        path = binding.root_binding(self.root)
        return json.loads(path.read_text()) if path.exists() else None

    def launch(self, agent=AGENT):
        return binding.launch(self.paths, {"agent_id": agent, "role": {"id": "ordubashy"}, "scope": {"kind": "ecosystem"}})

    def hand_binding(self, version):
        from qorqut_whatsapp.__main__ import install_reader
        value = install_reader(self.root, AGENT)
        if version == 2:
            value = {**value, "version": 2, "managed_send": {"socket": str(binding.send_socket_path(self.root)),
                     "secret_file": str(binding.send_secret_path(self.root)), "account_ref": "cd" * 32}}
            path = binding.root_binding(self.root)
            path.unlink()
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        return value


class DormantTest(Base):
    def test_with_no_binding_nothing_runs_and_nothing_is_offered(self):
        self.setup.start()
        self.assertEqual(self.processes, [])
        self.assertEqual(self.setup.status(), {"state": "not_set_up", "note": setup.NOTES["not_set_up"],
                                               "reason": "not_set_up", "qr": False, "send_ready": False})
        self.assertEqual(self.launch(), (None, None))
        self.assertIsNone(self.setup.qr())
        self.assertEqual(self.setup.cancel()["state"], "not_set_up")
        self.setup.stop(1)
        self.assertFalse(self.setup.running())

    def test_without_a_bundled_helper_it_is_unsupported_and_start_does_nothing(self):
        with mock.patch.object(binding, "bundled_helper", lambda: self.root / "missing"):
            self.assertEqual(self.setup.status()["state"], "unsupported")
            self.assertEqual(self.setup.begin(AGENT)["state"], "unsupported")
        self.assertEqual(self.processes, [])
        self.assertIsNone(self.binding_value())

    def test_a_store_its_helper_holds_locked_still_reads_as_linked(self):
        self.link_phone()
        with mock.patch.object(binding.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertTrue(binding.linked(self.root))
        with mock.patch.object(binding.sqlite3, "connect", side_effect=sqlite3.OperationalError("no such table: whatsmeow_device")):
            self.assertFalse(binding.linked(self.root))

    def test_a_binding_without_a_linked_phone_starts_no_helper(self):
        self.hand_binding(1)
        self.setup.start()
        self.assertEqual(self.processes, [])
        self.assertEqual(self.launch()[0], {"prepared": False, "reason": "not_linked"})
        self.assertEqual(self.setup.status()["state"], "not_set_up")
        # An empty session store (a pairing that never finished) is not linked either.
        sqlite3.connect(self.data() / "session.sqlite3").close()
        self.receiver.start()
        self.assertEqual(self.processes, [])

    def test_sending_refuses_with_the_fixed_not_set_up_text(self):
        operations = WhatsAppSendOperations(NS(current_context=lambda ctx, uow: ctx), self.paths, NS())
        agent = NS(principal_kind="agent", project_id=None, principal_id=AGENT)
        with self.assertRaises(DomainError) as caught:
            operations._access(agent, NS())
        self.assertEqual((caught.exception.code, str(caught.exception)), ("operation_unavailable", NOT_SET_UP))

    def test_the_socket_limit_is_the_platforms(self):
        mock.patch.stopall()
        try:
            with mock.patch.object(binding, "PLATFORM", "darwin"):
                self.assertEqual(binding.socket_limit(), 104)
                self.assertFalse(binding.socket_fits("/" + "a" * 103))
                self.assertTrue(binding.socket_fits("/" + "a" * 102))
            with mock.patch.object(binding, "PLATFORM", "linux"):
                self.assertEqual(binding.socket_limit(), 108)
                self.assertTrue(binding.socket_fits("/" + "a" * 106))
        finally:
            for patch in (mock.patch.object(binding, "bundled_helper", lambda: self.helper),
                          mock.patch.object(binding, "socket_limit", lambda: 4096)):
                patch.start()


class LinkingTest(Base):
    def test_start_binds_the_reader_and_pairs_as_a_child_of_the_service(self):
        view = self.setup.begin(AGENT)
        self.assertEqual(view["state"], "linking")
        value = self.binding_value()
        self.assertEqual((value["version"], value["agent_id"]), (1, AGENT))
        record = binding.root_binding(self.root)
        if sys.platform == "win32":
            self.assertTrue(private_files.is_private(private_files.stat_entry(record.parent, record.name)))
        else:
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        self.assertTrue(binding.setup_marker_path(self.root).is_file())
        [pairing] = self.pairings()
        self.assertEqual(pairing.args[1:], ["serve", "--data-dir", str(binding.data_path(self.root)), "--socket",
                                            value["socket"], "--pair", "--pair-only",
                                            "--privacy-file", str(binding.private_path(self.root) / "privacy.json")])
        self.assertNotIn("--managed-send-socket", pairing.args)
        # The pairing log names the code image, so it is kept beside it in the private data folder.
        self.assertTrue((binding.data_path(self.root) / "pair.log").is_file())
        self.assertFalse((self.root / "logs").exists())
        self.assertTrue(pairing.options["start_new_session"])
        # Idempotent while linking.
        self.assertEqual(self.setup.begin(AGENT)["state"], "linking")
        self.assertEqual(len(self.pairings()), 1)
        self.assertEqual(self.setup.status()["qr"], False)
        (binding.data_path(self.root) / "pair.png").write_bytes(b"\x89PNG-made-up")
        self.assertEqual(self.setup.status()["qr"], True)
        self.assertEqual(self.setup.qr(), b"\x89PNG-made-up")

    def test_an_expired_code_fails_and_a_later_start_is_clean(self):
        self.setup.begin(AGENT)
        [pairing] = self.pairings()
        (binding.data_path(self.root) / "pair.log").write_bytes(b"pairing ended (timeout); restart the operator pairing command\n")
        pairing.exit(1)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        self.assertEqual(self.setup.status()["note"], setup.NOTES["expired"])
        self.assertIsNone(self.binding_value())
        self.assertFalse(binding.setup_marker_path(self.root).exists())
        self.assertEqual(self.setup.begin(AGENT)["state"], "linking")
        self.assertEqual(len(self.pairings()), 2)

    def test_another_failure_says_linking_did_not_finish(self):
        self.setup.begin(AGENT)
        self.pairings()[0].exit(1)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        self.assertEqual(self.setup.status()["note"], setup.NOTES["pair_failed"])

    def test_cancel_stops_the_pairing_and_removes_the_never_linked_binding(self):
        self.setup.begin(AGENT)
        view = self.setup.cancel()
        self.assertTrue(self.pairings()[0].terminated)
        self.assertEqual(view["state"], "not_set_up")
        self.assertIsNone(self.binding_value())
        self.assertFalse(binding.setup_marker_path(self.root).exists())

    def test_stopping_the_service_ends_a_pairing(self):
        self.setup.begin(AGENT)
        self.setup.stop(1)
        self.assertTrue(self.pairings()[0].terminated)
        self.assertFalse(self.setup.running())
        self.assertEqual(self.make_setup().status()["state"], "not_set_up")


class FinishingTest(Base):
    def scan(self):
        self.setup.begin(AGENT)
        self.link_phone()
        self.pairings()[0].exit(0)
        self.wait_finished()

    def assert_finished(self):
        value = self.binding_value()
        binding.validate_binding(value, self.root)
        self.assertEqual((value["version"], value["agent_id"], value["managed_send"]["account_ref"]), (2, AGENT, REF))
        secret = binding.send_secret_path(self.root)
        if sys.platform == "win32":
            info = private_files.stat_entry(secret.parent, secret.name)
            self.assertTrue(private_files.is_private(info), "the sending secret must be private to this user")
        else:
            self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)
        self.assertEqual(len(secret.read_bytes()), 64)
        receiver = self.receivers()[-1]
        self.assertEqual(receiver.args[receiver.args.index("--managed-send-socket") + 1], value["managed_send"]["socket"])
        self.assertEqual(receiver.args[receiver.args.index("--managed-send-secret-file") + 1], str(secret))
        self.assertTrue(self.receiver.running() and self.receiver.managed)
        self.assertGreaterEqual(self.host.workers, 1)
        self.assertEqual(self.host.grants[-1], AGENT)
        self.assertEqual(self.host.restarts[-1][:2], (AGENT, setup.LINKED_NOTICE))
        self.assertNotIn(secret.read_text(), json.dumps(value))
        self.assertEqual(self.setup.status(), {"state": "connected", "note": setup.NOTES["connected"],
                                               "reason": "connected", "qr": False, "send_ready": True})

    def test_after_the_scan_everything_finishes_by_itself(self):
        self.scan()
        self.assert_finished()
        self.assertEqual(len(self.pairings()), 1)
        self.assertEqual(self.launch()[0], {"prepared": True})
        self.assertEqual(self.launch(OTHER), (None, None))

    def test_a_connector_that_answers_late_is_waited_for(self):
        FakeClient.failures = 3
        self.scan()
        self.assert_finished()

    def test_a_restart_after_the_scan_finishes_on_the_next_start(self):
        self.hand_binding(1)
        self.setup._mark(AGENT)
        self.link_phone()
        self.setup.start()
        wait_until(lambda: not binding.setup_marker_path(self.root).exists())
        self.assert_finished()
        self.assertEqual(self.pairings(), [])

    def test_a_resumed_setup_also_finishes_on_status(self):
        self.hand_binding(1)
        self.setup._mark(AGENT)
        self.link_phone()
        self.assertEqual(self.setup.status()["state"], "finishing")
        wait_until(lambda: not binding.setup_marker_path(self.root).exists())
        self.assert_finished()

    def test_a_step_that_keeps_failing_is_reported_and_start_retries(self):
        FakeClient.failures = 10 ** 6
        self.setup.ACCOUNT_SECONDS = 0
        self.setup.FINISH_ATTEMPTS = 2
        self.setup.begin(AGENT)
        self.link_phone()
        self.pairings()[0].exit(0)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        self.assertEqual(self.setup.status()["note"], setup.NOTES["finish_failed"])
        FakeClient.failures = 0
        self.assertEqual(self.setup.begin(AGENT)["state"], "finishing")
        self.wait_finished()
        self.assert_finished()
        self.assertEqual(len(self.pairings()), 1)

    def test_a_linked_read_only_binding_gains_sending_on_start_without_relinking(self):
        self.hand_binding(1)
        self.link_phone()
        self.setup.start()
        self.assertFalse(self.receiver.managed)
        self.host.ready = False
        self.assertEqual(self.setup.status(), {"state": "connected", "note": setup.NOTES["read_only"],
                                               "reason": "read_only", "qr": False, "send_ready": False})
        self.assertEqual(self.host.workers, 0)
        self.host.ready = True
        self.assertEqual(self.setup.begin(AGENT)["state"], "finishing")
        wait_until(lambda: not binding.setup_marker_path(self.root).exists())
        self.assert_finished()
        self.assertEqual(self.pairings(), [])

    def test_a_binding_set_up_by_hand_is_left_exactly_as_it_is(self):
        self.hand_binding(2)
        self.link_phone()
        before = binding.root_binding(self.root).read_bytes()
        self.host.ready = "always"
        self.assertEqual(self.setup.status()["state"], "connected")
        self.assertEqual(self.setup.begin(AGENT)["state"], "connected")
        self.assertEqual(binding.root_binding(self.root).read_bytes(), before)
        self.assertFalse(binding.setup_marker_path(self.root).exists())
        self.assertEqual((self.host.workers, self.host.grants, self.host.restarts, self.pairings()), (0, [], [], []))

    def test_a_phone_linked_for_another_ordubashy_is_refused(self):
        self.hand_binding(1)
        self.link_phone()
        with self.assertRaises(DomainError) as caught:
            self.setup.begin(OTHER)
        self.assertEqual(caught.exception.code, "forbidden")


class PowerCut(BaseException):
    pass


class RenewedHelperTest(Base):
    """A phone linked under an earlier version, whose helper does not know the chat privacy rules."""
    OLD = b"#!/bin/sh\nexit 2\n"

    def linked_before(self, version=2):
        new = self.helper.read_bytes()
        self.helper.write_bytes(self.OLD)
        value = self.hand_binding(version)
        self.helper.write_bytes(new)
        self.link_phone()
        self.assertEqual(Path(value["binary"]).read_bytes(), self.OLD)
        return value

    def renewed(self, value):
        digest = hashlib.sha256(self.helper.read_bytes()).hexdigest()
        copy = self.root / "runtime" / "connectors" / binding.NAME / digest[:40] / binding.NAME
        return {**value, "binary": str(copy), "sha256": digest}

    def assert_renewed(self, value):
        now = self.binding_value()
        self.assertEqual(now, self.renewed(value))
        copy = Path(now["binary"])
        self.assertEqual(copy.read_bytes(), self.helper.read_bytes())
        self.assertEqual([path.name for path in copy.parent.iterdir()], [binding.NAME])     # no half-written copy is left
        self.assertEqual(Path(value["binary"]).read_bytes(), self.OLD)                       # the way back
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(binding.root_binding(self.root).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o700)

    def test_the_start_gives_it_the_new_helper_and_changes_nothing_else(self):
        for version in (1, 2):
            with self.subTest(version=version):
                shutil.rmtree(self.root / "private", ignore_errors=True)
                self.processes.clear()
                value = self.linked_before(version)
                self.setup.start()
                self.assert_renewed(value)
                [child] = self.processes                         # the receiver alone: nothing is paired again
                self.assertEqual(child.args[0], self.binding_value()["binary"])
                self.assertEqual(child.args[child.args.index("--privacy-file") + 1], str(privacy.path(self.root)))
                written = binding.root_binding(self.root).stat()
                self.setup.stop(1)
                self.setup.start()
                again = binding.root_binding(self.root).stat()
                self.assertEqual((again.st_ino, again.st_mtime_ns), (written.st_ino, written.st_mtime_ns))
                self.setup.stop(1)
                self.assertEqual(self.host.notes, [])

    def test_a_cut_at_any_rename_leaves_a_valid_binding_and_the_next_start_finishes(self):
        value = self.linked_before()
        replace = os.replace
        for good in (0, 1):                                      # the copy's rename, then the binding's
            left = [good]

            def cut(source, target):
                if not left[0]:
                    raise PowerCut()
                left[0] -= 1
                replace(source, target)
            with mock.patch("os.replace", cut), self.assertRaises(PowerCut):
                self.setup.start()
            self.assertEqual(binding.load_binding(self.root), value)
            self.assertEqual(self.processes, [])
        self.setup.start()
        self.assert_renewed(value)
        self.assertEqual(len(self.processes), 1)

    def test_a_half_written_copy_is_made_again(self):
        value = self.linked_before()
        copy = Path(self.renewed(value)["binary"])
        private_files.make_private_directory(copy.parent, parents=True)
        for name in (binding.NAME, "." + binding.NAME + ".partial"):
            (copy.parent / name).write_bytes(self.helper.read_bytes()[:9])
            (copy.parent / name).chmod(0o700)
        self.setup.start()
        self.assert_renewed(value)
        self.assertEqual(len(self.processes), 1)

    def test_without_a_usable_helper_nothing_starts_and_the_owner_is_told_why(self):
        def full(source, target):
            raise OSError(errno.ENOSPC, "No space left on device", str(target))
        missing, outdated = self.root / "missing", self.root / "outdated"
        outdated.write_bytes(b"#!/bin/sh\nexit 3\n")
        outdated.chmod(0o755)
        value = self.linked_before()
        for name, patch, note, reason in (
                ("none is bundled", mock.patch.object(binding, "bundled_helper", lambda: missing), binding.HELPER_TOO_OLD, "too old"),
                ("the bundled one is old", mock.patch.object(binding, "bundled_helper", lambda: outdated), binding.HELPER_TOO_OLD, "too old"),
                ("the disk is full", mock.patch("os.replace", full), binding.HELPER_NOT_PLACED, "No space left on device")):
            with self.subTest(name):
                note += binding.STILL_LINKED
                self.host.notes.clear()
                with patch:
                    with self.assertLogs("qorqut_whatsapp", "WARNING") as logged:
                        self.setup.start()
                    [record] = logged.records
                    self.assertIn(reason, record.getMessage())
                    self.assertNotIn(str(self.root), record.getMessage())
                    self.assertEqual(self.host.notes, [note])
                    with self.assertRaises(DomainError) as refused:      # Try again says it too
                        self.setup.begin(AGENT)
                    self.assertEqual(refused.exception.message, note)
                self.assertEqual(self.processes, [])
                self.assertEqual(self.binding_value(), value)
        self.assertEqual(self.setup.begin(AGENT)["state"], "connected")
        self.setup.start()
        self.assert_renewed(value)
        self.assertEqual(len(self.processes), 1)

    def test_with_none_bundled_a_copy_that_knows_the_rules_goes_on(self):
        value = self.hand_binding(2)
        self.link_phone()
        with mock.patch.object(binding, "bundled_helper", lambda: self.root / "missing"):
            self.setup.start()
        [child] = self.processes
        self.assertEqual(child.args[0], value["binary"])
        self.assertIn("--privacy-file", child.args)
        self.assertEqual(self.binding_value(), value)

    def test_a_setup_finished_after_the_update_keeps_the_new_helper(self):
        value = self.linked_before(1)
        self.setup._mark(AGENT)
        self.setup.status()                                      # finishes it before the service itself starts
        self.wait_finished()
        now = self.binding_value()
        self.assertEqual((now["version"], now["managed_send"]["account_ref"]), (2, REF))
        self.assertEqual({key: now[key] for key in value if key != "version"},
                         {key: item for key, item in self.renewed(value).items() if key != "version"})
        self.assertEqual({child.args[0] for child in self.processes}, {now["binary"]})

    def test_a_phone_not_linked_yet_is_paired_with_the_new_helper(self):
        value = self.linked_before(1)
        (binding.data_path(self.root) / "session.sqlite3").unlink()
        self.assertEqual(self.setup.begin(AGENT)["state"], "linking")
        self.assert_renewed(value)
        self.assertEqual(self.pairings()[0].args[0], self.binding_value()["binary"])

    def test_the_terminal_pairs_with_the_new_helper_too(self):
        from qorqut_whatsapp import __main__ as terminal
        value = self.linked_before(1)
        (binding.data_path(self.root) / "session.sqlite3").unlink()
        with mock.patch.object(terminal.subprocess, "call", return_value=0) as call:
            self.assertEqual(terminal.main(["pair", "--instance", str(self.root)]), 0)
        self.assert_renewed(value)
        self.assertEqual(call.call_args.args[0][0], self.binding_value()["binary"])


class DroppedLinkTest(Base):
    """WhatsApp itself drops the linked device, or the helper ends by itself."""

    def connected(self):
        self.setup.begin(AGENT)
        self.link_phone()
        self.pairings()[0].exit(0)
        self.wait_finished()
        return self.receivers()[-1]

    def end(self, process, line):
        with open(self.root / "logs" / "whatsapp" / "receiver.log", "ab") as log:
            log.write(b"2026/12/23 20:00:04 " + line + b"\n")
        process.exit(1)

    def test_a_dropped_phone_needs_attention_and_can_be_linked_again_with_its_messages_kept(self):
        receiver = self.connected()
        index = self.data() / "messages.sqlite3"
        index.write_bytes(b"the message index")
        self.end(receiver, b"WhatsApp unlinked this device; operator pairing is required")
        wait_until(lambda: self.host.refreshed)
        # The helper can exit before its library deleted the session row: the row is still there.
        handler = setup.Handler(self.setup)
        self.assertEqual((handler.status().state, handler.status().note), ("needs_attention", setup.NOTES["unlinked"]))
        self.assertEqual(self.launch()[0], {"prepared": False, "reason": "not_linked"})
        self.setup.start()
        self.assertEqual(len(self.receivers()), 1)
        # A new code works although this release has no helper of its own: the installed copy is used.
        with mock.patch.object(binding, "bundled_helper", lambda: self.root / "missing"):
            self.assertEqual(handler.start(SetupStart("owner")).state, "setting_up")
            (self.data() / "pair.log").write_bytes(setup.CODE_EXPIRED)
            self.pairings()[-1].exit(1)
            wait_until(lambda: self.setup.status()["reason"] == "expired")
            self.assertEqual(handler.start(SetupStart("owner")).state, "setting_up")
        self.link_phone()
        self.pairings()[-1].exit(0)
        self.wait_finished()
        self.assertEqual(handler.status().state, "ready")
        self.assertTrue(self.receiver.running())
        self.assertEqual(index.read_bytes(), b"the message index")

    def test_a_link_already_lost_at_the_start_is_reported(self):
        self.hand_binding(2)
        self.setup.start()
        wait_until(lambda: self.host.refreshed)
        self.assertEqual(self.setup.status()["reason"], "unlinked")

    def test_a_helper_that_stops_is_started_again_until_it_keeps_stopping(self):
        self.connected()
        first = len(self.receivers())
        for number in range(self.setup.RECEIVER_ATTEMPTS):
            wait_until(lambda: len(self.receivers()) == first + number)
            self.end(self.receivers()[-1], b"listen unix: some fault")
        wait_until(lambda: self.host.refreshed)
        self.assertEqual(self.setup.status()["reason"], "stopped")
        self.assertEqual(self.setup.begin(AGENT)["state"], "connected")      # Try again: the host starts it as it is ready

    def test_another_account_starts_its_own_message_index(self):
        receiver = self.connected()
        (self.data() / "messages.sqlite3").write_bytes(b"the first account")
        self.end(receiver, b"this data directory belongs to another WhatsApp account; use a new private directory")
        wait_until(lambda: len(self.receivers()) == 2)
        self.assertFalse((self.data() / "messages.sqlite3").exists())
        [kept] = binding.private_path(self.root).glob("other-account-*/messages.sqlite3")
        self.assertEqual(kept.read_bytes(), b"the first account")


class _Unit:
    def __enter__(self):
        return NS(connection=None)

    def __exit__(self, *_):
        return False


class HandlerTest(Base):
    """The set-up interface the host runs: the card's start, image, cancel and disconnect, Ordubashy's start, and what each
    state is called to the host."""

    def handler(self):
        return setup.Handler(self.setup)

    def test_the_states_as_the_host_names_them(self):
        handler = self.handler()
        self.assertEqual((handler.status().state, handler.status().note), ("not_set_up", setup.NOTES["not_set_up"]))
        started = handler.start(SetupStart("owner"))
        self.assertEqual((started.state, started.note, started.image), ("setting_up", setup.NOTES["linking"], False))
        (binding.data_path(self.root) / "pair.png").write_bytes(b"\x89PNG-made-up")
        self.assertEqual((handler.status().state, handler.status().image), ("setting_up", True))
        self.link_phone()
        self.pairings()[0].exit(0)
        self.wait_finished()
        ready = handler.status()
        self.assertEqual((ready.state, ready.note, ready.image, ready.open_url), ("ready", setup.NOTES["connected"], False, None))

    def test_a_linked_phone_is_ready_also_while_the_setup_finishes_and_when_it_reads_only(self):
        self.hand_binding(1)
        self.setup._mark(AGENT)
        self.link_phone()
        self.host.ready = False
        self.setup.FINISH_ATTEMPTS = 0       # nothing finishes: the marker stays
        status = self.handler().status()
        self.assertEqual((status.state, status.note), ("ready", setup.NOTES["connected"]))
        binding.setup_marker_path(self.root).unlink()
        status = self.handler().status()
        self.assertEqual((status.state, status.note), ("ready", setup.NOTES["read_only"]))

    def test_an_expired_code_takes_it_back_to_not_set_up_and_the_other_failures_need_attention(self):
        handler = self.handler()
        handler.start(SetupStart("owner"))
        (binding.data_path(self.root) / "pair.log").write_bytes(b"pairing ended (timeout); restart the operator pairing command\n")
        self.pairings()[0].exit(1)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        status = handler.status()
        self.assertEqual((status.state, status.note, status.image), ("not_set_up", "The linking code expired. Start again.", False))
        handler.start(SetupStart("owner"))
        self.pairings()[1].exit(1)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        self.assertEqual((handler.status().state, handler.status().note), ("needs_attention", setup.NOTES["pair_failed"]))
        binding.root_binding(self.root).parent.mkdir(parents=True, exist_ok=True)
        binding.root_binding(self.root).write_text("{not json")
        self.assertEqual((handler.status().state, handler.status().note), ("needs_attention", setup.NOTES["damaged"]))

    def test_an_expired_pairing_shows_no_stale_image_and_does_not_reconnect(self):
        handler = self.handler()
        handler.start(SetupStart("owner"))
        (binding.data_path(self.root) / "pair.png").write_bytes(b"\x89PNG-made-up")
        self.assertEqual(handler.image(), b"\x89PNG-made-up")
        self.pairings()[0].exit(1)
        wait_until(lambda: self.setup.status()["state"] == "failed")
        # The code file is still on disk, as a killed helper leaves it: it is not shown, and nothing is started again.
        self.assertTrue((binding.data_path(self.root) / "pair.png").exists())
        self.assertIsNone(handler.image())
        self.assertFalse(handler.status().image)
        self.assertEqual((len(self.pairings()), self.receivers()), (1, []))
        self.assertFalse(self.setup.running())

    def test_the_owner_starts_it_for_the_configured_ordubashy_and_he_starts_it_for_himself(self):
        handler = self.handler()
        self.assertEqual(handler.start(SetupStart("ordubashy", agent_id=AGENT)).state, "setting_up")
        self.assertEqual(self.binding_value()["agent_id"], AGENT)
        self.assertEqual(handler.start(SetupStart("owner")).state, "setting_up")        # idempotent while linking
        self.assertEqual(len(self.pairings()), 1)

    def test_another_agent_or_no_ordubashy_refuses_to_start(self):
        with self.assertRaises(DomainError) as caught:
            self.handler().start(SetupStart("ordubashy", agent_id=OTHER))
        self.assertEqual(caught.exception.code, "forbidden")
        self.host.coordinator = lambda: None
        with self.assertRaises(DomainError) as caught:
            self.handler().start(SetupStart("owner"))
        self.assertEqual((caught.exception.code, str(caught.exception)), ("operation_unavailable", setup.NOT_READY))
        self.assertEqual(self.processes, [])

    def test_a_computer_with_no_helper_needs_attention_and_refuses_to_start_with_the_same_sentence(self):
        with mock.patch.object(binding, "bundled_helper", lambda: self.root / "missing"):
            status = self.handler().status()
            self.assertEqual((status.state, status.note), ("needs_attention", "WhatsApp can't be linked on this computer yet."))
            with self.assertRaises(DomainError) as caught:
                self.handler().start(SetupStart("owner"))
            self.assertEqual((caught.exception.code, str(caught.exception)), ("operation_unavailable", status.note))
        self.assertEqual(self.processes, [])
        self.assertIsNone(self.binding_value())

    def test_neither_a_status_nor_an_error_carries_the_code_or_where_it_is(self):
        handler = self.handler()
        (self.data() / "pair.png").write_bytes(b"\x89PNG-made-up")
        seen = [repr(handler.start(SetupStart("ordubashy", agent_id=AGENT))), repr(handler.status()), repr(handler.cancel())]
        for text in seen:
            for hidden in ("pair.png", str(self.root), "PNG"):
                self.assertNotIn(hidden, text)
        with self.assertRaises(DomainError) as caught:
            handler.accept({"key": "x"})
        self.assertEqual((caught.exception.code, str(caught.exception)), ("validation_error", setup.NO_VALUES))

    def test_the_image_is_only_a_png_of_a_pairing_in_progress(self):
        handler = self.handler()
        self.assertIsNone(handler.image())
        handler.start(SetupStart("owner"))
        self.assertIsNone(handler.image())
        (binding.data_path(self.root) / "pair.png").write_bytes(b"\x89PNG-made-up")
        self.assertEqual(handler.image(), b"\x89PNG-made-up")
        self.assertEqual(handler.cancel().state, "not_set_up")
        self.assertIsNone(handler.image())

    def test_cancel_stops_the_pairing_and_the_binding_goes(self):
        handler = self.handler()
        handler.start(SetupStart("owner"))
        self.assertEqual(handler.cancel().state, "not_set_up")
        self.assertTrue(self.pairings()[0].terminated)
        self.assertIsNone(self.binding_value())

    def test_starting_and_stopping_twice_gives_one_receiver(self):
        self.hand_binding(2)
        self.link_phone()
        self.host.ready = "always"
        self.setup.start()
        self.setup.start()
        self.assertEqual(len(self.receivers()), 1)
        self.setup.stop(1)
        self.setup.stop(1)
        self.assertFalse(self.setup.running())
        self.setup.start()
        self.assertEqual(len(self.receivers()), 2)
        self.assertEqual([process.terminated for process in self.receivers()], [True, False])


class DisconnectTest(Base):
    """Disconnect takes the linked phone out of use and keeps every file: the helper has no logout."""

    def linked(self):
        self.setup.begin(AGENT)
        self.link_phone()
        self.pairings()[0].exit(0)
        self.wait_finished()
        (binding.data_path(self.root) / "messages.sqlite3").write_bytes(b"the message index")
        return setup.Handler(self.setup)

    def put_away(self):
        return sorted(binding.private_path(self.root).glob("disconnected-*"))

    def test_it_stops_the_receiver_and_moves_every_file_without_deleting_one(self):
        handler = self.linked()
        before = {name: (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
                  for name, path in ((n, binding.private_path(self.root) / n) for n in ("binding.json", "send.key", "data"))}
        data = {path.name: (path.stat().st_mode, path.read_bytes()) for path in binding.data_path(self.root).iterdir() if path.is_file()}
        self.assertTrue(self.receiver.running())
        status = handler.disconnect()
        self.assertEqual((status.state, status.note), ("not_set_up", "Also remove this linked device on your phone: Settings, Linked devices."))
        self.assertFalse(self.receiver.running())
        self.assertTrue(self.receivers()[-1].terminated)
        [folder] = self.put_away()
        self.assertRegex(folder.name, r"^disconnected-\d{8}T\d{6}Z$")
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for name in ("binding.json", "send.key", "data"):
            self.assertTrue((folder / name).exists(), name)
            self.assertFalse((binding.private_path(self.root) / name).exists(), name)
            if before[name][1] is not None:
                self.assertEqual((folder / name).stat().st_mode, before[name][0])
                self.assertEqual((folder / name).read_bytes(), before[name][1])
        self.assertEqual({path.name: (path.stat().st_mode, path.read_bytes()) for path in (folder / "data").iterdir()
                          if path.is_file()}, data)
        self.assertFalse(binding.linked(self.root))
        self.assertIsNone(binding.load_binding(self.root))

    def test_the_note_stays_until_the_next_start(self):
        handler = self.linked()
        handler.disconnect()
        self.assertEqual(handler.status().note, setup.NOTES["disconnected"])
        handler.start(SetupStart("owner"))
        self.assertEqual(handler.status().note, setup.NOTES["linking"])

    def test_it_ends_a_pairing_and_a_setup_under_way(self):
        self.setup.begin(AGENT)
        handler = setup.Handler(self.setup)
        handler.disconnect()
        self.assertTrue(self.pairings()[0].terminated)
        self.assertEqual(handler.status().state, "not_set_up")
        self.assertIsNone(self.binding_value())
        self.assertFalse(binding.setup_marker_path(self.root).exists())

    def test_with_nothing_linked_it_does_nothing_and_says_the_same_note(self):
        handler = setup.Handler(self.setup)
        self.assertEqual(handler.disconnect().state, "not_set_up")
        self.assertEqual(self.put_away(), [])

    def test_a_later_link_of_a_phone_starts_clean_and_each_disconnect_keeps_its_own_folder(self):
        handler = self.linked()
        first_key = binding.send_secret_path(self.root).read_bytes()
        handler.disconnect()
        handler.disconnect()
        self.assertEqual(len(self.put_away()), 1)
        FakeClient.failures = 0
        self.assertEqual(handler.start(SetupStart("owner")).state, "setting_up")
        self.assertEqual(self.binding_value()["version"], 1)
        self.link_phone()
        self.pairings()[-1].exit(0)
        self.wait_finished()
        self.assertEqual(handler.status().state, "ready")
        self.assertNotEqual(binding.send_secret_path(self.root).read_bytes(), first_key)
        self.assertTrue(binding.linked(self.root))
        handler.disconnect()
        self.assertEqual(len(self.put_away()), 2)
        self.assertEqual(len({path.name for path in self.put_away()}), 2)

    def test_the_gate_restarts_the_setup_after_the_host_stops_it(self):
        handler = self.linked()
        handler.disconnect()
        self.setup.stop(1)              # the host stops the service when the extension is no longer ready
        self.assertEqual(handler.start(SetupStart("owner")).state, "setting_up")

    def test_a_send_approved_before_is_refused_after_a_disconnect(self):
        from whatsapp_runtime import Env
        env = Env(self)
        job = env.approve(env.propose())
        from qorqut_whatsapp import binding as shared
        folder = shared.private_path(env.root)
        target = folder / "disconnected-20261204T000000Z"
        target.mkdir(mode=0o700)
        for name in ("binding.json", "send.key", "data"):
            os.rename(folder / name, target / name)
        with self.assertRaises(DomainError) as caught:
            env.run(job)
        self.assertEqual(caught.exception.code, "operation_unavailable")
        self.assertEqual(env.world["sent"], [])
        self.assertEqual([name for name, _ in env.world["calls"] if name == "send"], [])


class InstalledTest(unittest.TestCase):
    """The host steps against a real store: the program worker registration and the grant check."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from private_thread_runtime import build_runtime
        from qorqut_operations.background import BackgroundAuthority, ProgramRegistry
        from qorqut_whatsapp.extension import register_program
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)
        self.runtime.programs = ProgramRegistry()
        self.runtime.paths.instance_root = Path(directory.name)
        operations = WhatsAppSendOperations(self.runtime.application, self.runtime.paths, self.runtime.programs)
        register_program(self.runtime.programs, operations)
        BackgroundAuthority(self.runtime.database, self.runtime.programs)
        self.host = setup.RuntimeHost(self.runtime)

    def test_the_coordinator_is_the_configured_ordubashy(self):
        self.assertEqual(self.host.coordinator(), self.runtime.coordinator.principal_id)

    def test_the_worker_is_registered_once_and_sending_needs_the_grant(self):
        coordinator = self.runtime.coordinator.principal_id
        self.assertFalse(self.host.send_ready(coordinator))
        self.host.register_worker()
        self.host.register_worker()
        self.assertFalse(self.host.send_ready(coordinator))
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                   "WHERE agent_id=?", (json.dumps({"overrides": {"whatsapp_send": "signoff"}}), coordinator))
        self.assertTrue(self.host.send_ready(coordinator))
        self.assertTrue(self.host.grant(coordinator))      # already granted: nothing is changed
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                   "WHERE agent_id=?", (json.dumps({"overrides": {"whatsapp_send": "deny"}}), coordinator))
        self.assertFalse(self.host.grant(coordinator))     # the owner's deny is kept
        self.assertFalse(self.host.send_ready(coordinator))



if __name__ == "__main__":
    unittest.main()
