"""Slack's set-up under the extension contract, without Qorqbot's card or registry: the check of the two keys, what is saved
after them, replacing and disconnecting, the status, the keys never leaving, and the host steps (the configured Ordubashy,
the program worker, the owner's grant, showing Slack as needing attention). Fake Slack clients, a fake listener and a fake host
stand in for Slack and the installation; nothing contacts Slack. The folder as Qorqbot loads it, with the real registry, is
``test_slack_contract.py``."""
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

# The extension is bundled source beside the host (qorqut-code/extensions/slack/code); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack" / "code"))

from qorqut.extension_private import PrivateFolder  # noqa: E402
from qorqut.extension_setup import SET_UP_AGAIN  # noqa: E402
from qorqut_slack import manifest, setup, store  # noqa: E402
from qorqut_slack.operations import OPERATION, SlackSendOperations  # noqa: E402

AGENT = "6f0d8a52-3f4e-4f43-9a0e-2a1f6c1c9b01"
OTHER = "0b9a3c1e-5d2f-4a7b-8c6d-1e2f3a4b5c6d"
# Made-up values in the shape of a key, assembled from words so a secret scanner does not read them as real ones.
APP = "xapp-" + "-".join(("made", "up", "app", "level", "key"))
USER = "xoxp-" + "-".join(("made", "up", "user", "key", "for", "tests"))
APP2 = "xapp-" + "-".join(("second", "made", "up", "app", "key"))
USER2 = "xoxp-" + "-".join(("second", "made", "up", "user", "key"))
KEYS = (APP, USER, APP2, USER2)
IDENTITY = {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner"}


class FakeSlack:
    """One shared script for every client the setup makes; records which key each call used."""
    identity, failure, revoke_failure, calls = IDENTITY, None, None, []

    def __init__(self, token, **_):
        self.token = token

    def auth_test(self):
        FakeSlack.calls.append(("auth_test", self.token))
        if FakeSlack.failure:
            raise FakeSlack.failure
        return dict(FakeSlack.identity)

    def revoke(self):
        FakeSlack.calls.append(("revoke", self.token))
        if FakeSlack.revoke_failure:
            raise FakeSlack.revoke_failure
        return {"revoked": True}


class FakeHost:
    def __init__(self):
        self.workers, self.grants, self.agent = 0, [], AGENT
        self.worker_failure = None

    def coordinator(self):
        return self.agent

    def register_worker(self):
        if self.worker_failure:
            raise self.worker_failure
        self.workers += 1

    def grant(self, agent_id):
        self.grants.append(agent_id)
        return True


class FakeListener:
    def __init__(self):
        self.events, self.alive = [], False

    def start(self):
        self.events.append("start")
        self.alive = True

    def stop(self, timeout=5):
        self.events.append("stop")
        self.alive = False

    def running(self):
        return self.alive


def no_key(test, value):
    text = json.dumps(value, default=str)
    for key in KEYS:
        test.assertNotIn(key, text)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        self.root.mkdir(mode=0o700)
        FakeSlack.identity, FakeSlack.failure, FakeSlack.revoke_failure, FakeSlack.calls = dict(IDENTITY), None, None, []
        self.opened, self.open_failure = [], None
        self.host, self.listener = FakeHost(), FakeListener()
        self.setup = setup.SlackSetup(PrivateFolder(self.root, "slack"), setup.FIELDS, host=self.host, listener=self.listener,
                                      root=self.root, client_factory=FakeSlack, open_url=self.open_url)

    def open_url(self, token):
        self.opened.append(token)
        if self.open_failure:
            raise self.open_failure
        return "wss://example.invalid/link"

    def give(self, app=APP, user=USER):
        return self.setup.accept({"app_token": app, "user_token": user})

    def record(self):
        return store.load(self.root)

    def assertNoKey(self, value):
        no_key(self, value)


class DormantTest(Base):
    def test_with_no_record_nothing_runs_and_nothing_is_contacted_or_made(self):
        self.assertEqual(self.setup.status().state, "not_set_up")
        self.assertEqual((FakeSlack.calls, self.opened, self.listener.events), ([], [], []))
        self.assertFalse((self.root / "private").exists())

    def test_the_two_fields_are_secret_and_named_as_the_manifest_names_them(self):
        self.assertEqual([(field.id, field.secret) for field in setup.FIELDS], [("app_token", True), ("user_token", True)])
        self.assertEqual(self.setup.fields, ("app_token", "user_token"))

    def test_the_app_manifest_the_guide_carries_is_the_one_this_code_makes(self):
        self.assertIn('"socket_mode_enabled": true', manifest.text())


class AcceptTest(Base):
    def test_both_keys_are_checked_then_saved_with_the_identity_and_nothing_else_starts(self):
        status = self.give()
        self.assertEqual((status.state, status.note), ("ready", ""))
        self.assertEqual(FakeSlack.calls, [("auth_test", USER)])
        self.assertEqual(self.opened, [APP])
        record = self.record()
        self.assertEqual((record["app_token"], record["user_token"], record["agent_id"]), (APP, USER, AGENT))
        self.assertEqual((record["team_id"], record["team_name"], record["user_id"], record["user_name"]),
                         ("T1", "Acme", "U1", "owner"))
        self.assertTrue(record["connected_at"].endswith("Z"))
        self.assertEqual((self.host.workers, self.host.grants), (1, [AGENT]))
        self.assertEqual(self.listener.events, [])            # the listener is Qorqbot's to start, while Slack is on
        self.assertNoKey(status.__dict__)

    def test_the_identity_is_bound_to_the_ordubashy_configured_at_that_moment(self):
        self.host.agent = OTHER
        self.give()
        self.assertEqual(self.record()["agent_id"], OTHER)
        self.assertEqual(self.host.grants, [OTHER])

    def test_a_failed_check_saves_nothing_and_registers_nothing(self):
        cases = (({"app": USER, "user": APP}, None, None), ({"app": "xapp-"}, None, None), ({"user": "xoxp-" + "x" * 600}, None, None),
                 ({}, DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again."), None),
                 ({}, DomainError("slack_missing_scope", "The Slack app lacks a permission this needs. Recreate it from the manifest."), None),
                 ({}, RuntimeError(USER), None), ({}, None, DomainError("slack_reconnect_required", "x")),
                 ({}, None, RuntimeError(APP)), ({}, DomainError("operation_unavailable", "x", retryable=True), None))
        for given, user_failure, open_failure in cases:
            with self.subTest(given=sorted(given), user=type(user_failure).__name__, app=type(open_failure).__name__):
                FakeSlack.failure, self.open_failure = user_failure, open_failure
                status = self.give(**given)
                self.assertEqual(status.state, "needs_attention")
                self.assertTrue(status.note)
                self.assertNoKey(status.__dict__)
                self.assertIsNone(self.record())
                self.assertEqual((self.host.workers, self.host.grants), (0, []))
        FakeSlack.failure = self.open_failure = None

    def test_an_answer_with_no_workspace_or_person_is_refused(self):
        for key in ("team_id", "team_name", "user_id", "user_name"):
            FakeSlack.identity = {**IDENTITY, key: ""}
            self.assertEqual(self.give().state, "needs_attention", key)
        self.assertIsNone(self.record())

    def test_without_an_ordubashy_there_is_nothing_to_connect_it_for(self):
        self.host.agent = None
        status = self.give()
        self.assertEqual((status.state, status.note), ("needs_attention", setup.NO_ORDUBASHY))
        self.assertIsNone(self.record())

    def test_a_failure_in_the_worker_step_leaves_an_existing_connection_untouched(self):
        self.give()
        before = self.record()
        self.host.worker_failure = DomainError("operation_unavailable", "Background programs are not installed")
        status = self.give(APP2, USER2)
        self.assertEqual((status.state, status.note), ("needs_attention", "Background programs are not installed"))
        self.assertEqual(self.record(), before)

    def test_a_failed_check_keeps_an_existing_connection_untouched(self):
        self.give()
        before, calls = self.record(), len(self.listener.events)
        FakeSlack.failure = DomainError("slack_reconnect_required", "x")
        self.assertEqual(self.give(APP2, USER2).state, "needs_attention")
        self.assertEqual(self.record(), before)
        self.assertNotIn(("revoke", USER), FakeSlack.calls)
        self.assertEqual(len(self.listener.events), calls)

    def test_a_replacement_restarts_a_running_listener_and_ends_the_replaced_user_key(self):
        self.give()
        self.listener.alive = True
        self.assertEqual(self.give(APP2, USER2).state, "ready")
        self.assertEqual(self.listener.events, ["stop", "start"])
        self.assertEqual((self.record()["app_token"], self.record()["user_token"]), (APP2, USER2))
        self.assertEqual([call for call in FakeSlack.calls if call[0] == "revoke"], [("revoke", USER)])

    def test_a_replacement_does_not_start_a_listener_that_is_not_running(self):
        self.give()
        self.give(APP2, USER2)
        self.assertEqual(self.listener.events, [])

    def test_giving_the_same_user_key_again_revokes_nothing(self):
        self.give()
        self.give(APP2, USER)
        self.assertEqual([call for call in FakeSlack.calls if call[0] == "revoke"], [])
        self.assertEqual(self.record()["app_token"], APP2)

    def test_a_revocation_slack_does_not_confirm_does_not_undo_the_replacement(self):
        self.give()
        FakeSlack.revoke_failure = DomainError("operation_unavailable", "x")
        self.assertEqual(self.give(APP2, USER2).state, "ready")
        self.assertEqual(self.record()["user_token"], USER2)

    def test_values_that_are_not_the_two_fields_are_refused_before_anything_is_asked(self):
        for values in ({"app_token": APP}, {"app_token": APP, "user_token": USER, "key": USER}, {"app_token": APP, "user_token": ""}, []):
            with self.assertRaises(DomainError):
                self.setup.accept(values)
        self.assertEqual((FakeSlack.calls, self.opened), ([], []))

    def test_nothing_logs_or_echoes_a_key(self):
        with self.assertLogs("qorqut_slack", level=logging.DEBUG) as logged:
            self.give()
            FakeSlack.failure = RuntimeError(USER)
            self.give(APP2, USER2)
            FakeSlack.failure = None
            self.setup.disconnect()
            logging.getLogger("qorqut_slack").info("end")
        text = "\n".join(logged.output)
        for key in KEYS:
            self.assertNotIn(key, text)
        self.assertIn("Slack connected", text)
        self.assertIn("Slack disconnected", text)


class StatusTest(Base):
    def test_states(self):
        self.assertEqual(self.setup.status().state, "not_set_up")
        self.give()
        self.assertEqual(self.setup.status().state, "ready")
        os.unlink(self.root / "private/extensions/slack/connection.json")
        status = self.setup.status()
        self.assertEqual((status.state, status.note), ("needs_attention", SET_UP_AGAIN))
        self.give()
        os.unlink(self.root / "private/extensions/slack/setup.json")
        self.assertEqual(self.setup.status().state, "needs_attention")

    def test_an_unsafe_file_is_needs_attention_and_never_read(self):
        self.give()
        os.chmod(self.root / "private/extensions/slack/setup.json", 0o644)
        status = self.setup.status()
        self.assertEqual((status.state, status.note), ("needs_attention", SET_UP_AGAIN))
        self.assertNoKey(status.__dict__)

    def test_the_status_contacts_nobody(self):
        self.give()
        calls, opened = list(FakeSlack.calls), list(self.opened)
        self.setup.status()
        self.assertEqual((FakeSlack.calls, self.opened), (calls, opened))


class DisconnectTest(Base):
    def test_disconnect_revokes_stops_and_deletes_both_files(self):
        self.give()
        self.listener.alive = True
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual(self.listener.events, ["stop"])
        self.assertIn(("revoke", USER), FakeSlack.calls)
        self.assertIsNone(self.record())
        self.assertEqual(store.present(self.root), (False, False))

    def test_a_revocation_slack_does_not_confirm_still_removes_the_connection(self):
        self.give()
        FakeSlack.revoke_failure = DomainError("operation_unavailable", "x")
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertIsNone(self.record())

    def test_disconnecting_when_not_connected_is_harmless(self):
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual(FakeSlack.calls, [])

    def test_an_unreadable_connection_is_removed_without_being_revoked(self):
        self.give()
        os.chmod(self.root / "private/extensions/slack/setup.json", 0o644)
        self.assertEqual(self.setup.disconnect().state, "not_set_up")
        self.assertEqual(store.present(self.root), (False, False))
        self.assertNotIn(("revoke", USER), FakeSlack.calls)


from qorqut_operations.background import ProgramRegistry  # noqa: E402


class HostTest(unittest.TestCase):
    """The host steps against a real store: the configured Ordubashy, the program worker registration, the owner's grant, and
    showing Slack as needing attention."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from private_thread_runtime import build_runtime
        from qorqut_operations.background import BackgroundAuthority, ProgramRegistry
        from qorqut_slack.program import register_program
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = build_runtime(Path(directory.name))
        self.addCleanup(self.runtime.database.close)
        self.runtime.programs = ProgramRegistry()
        self.runtime.paths.instance_root = Path(directory.name)
        os.chmod(directory.name, 0o700)
        operations = SlackSendOperations(self.runtime.application, self.runtime.paths, self.runtime.programs)
        register_program(self.runtime.programs, operations)
        self.authority = BackgroundAuthority(self.runtime.database, self.runtime.programs)
        self.statuses = []
        self.runtime.extension_registry = NS(set_status=lambda ext_id, status, note, *, uow: self.statuses.append((ext_id, status, note)))
        self.host = setup.RuntimeHost(self.runtime)
        self.coordinator = self.runtime.coordinator.principal_id

    def overrides(self):
        with self.runtime.database.read() as uow:
            return setup.RuntimeHost._profile(uow, self.coordinator)[1]

    def worker_registered(self):
        from qorqut_slack.operations import PROGRAM
        with self.runtime.database.read() as uow:
            try:
                self.authority.require_worker(self.authority.worker_id(PROGRAM, uow), None, uow)
            except DomainError:
                return False
        return True

    def test_the_configured_ordubashy_is_the_installations_coordinator(self):
        self.assertEqual(self.host.coordinator(), self.coordinator)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE principals SET active=0 WHERE id=?", (self.coordinator,))
        self.assertIsNone(self.host.coordinator())              # one that cannot act is none

    def test_the_worker_is_registered_once_and_the_grant_keeps_an_owners_decision(self):
        self.assertFalse(self.worker_registered())
        self.host.register_worker()
        self.host.register_worker()
        self.assertTrue(self.worker_registered())
        self.assertNotIn(OPERATION, self.overrides())

        class Granting(setup.RuntimeHost):
            """The fixture has no ``permissions_set`` operation (the full host does), so the owner's grant is written to the
            profile directly; ``RuntimeHost.grant``'s own early returns (a decision already there) still run."""

            def grant(self, agent_id):
                with self.runtime.database.read() as uow:
                    _, overrides = self._profile(uow, agent_id)
                if OPERATION in overrides:
                    return super().grant(agent_id)
                with self.runtime.database.transaction() as uow:
                    uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                           "WHERE agent_id=?", (json.dumps({"overrides": {**overrides, OPERATION: "signoff"}}), agent_id))
                return True
        self.assertTrue(Granting(self.runtime).grant(self.coordinator))
        self.assertEqual(self.overrides()[OPERATION], "signoff")
        self.assertTrue(self.host.grant(self.coordinator))                   # already granted: nothing is changed
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                   "WHERE agent_id=?", (json.dumps({"overrides": {OPERATION: "deny"}}), self.coordinator))
        self.assertFalse(self.host.grant(self.coordinator))                  # the owner's deny is kept

    def test_without_background_programs_the_worker_step_is_refused(self):
        self.runtime.programs = ProgramRegistry()
        with self.assertRaises(DomainError) as refused:
            self.host.register_worker()
        self.assertEqual(refused.exception.code, "operation_unavailable")

    def test_attention_writes_the_status_slack_shows(self):
        self.host.attention(setup.RECONNECT_NOTE)
        self.assertEqual(self.statuses, [("slack", "needs_attention", setup.RECONNECT_NOTE)])
        self.assertNotIn("xapp", setup.RECONNECT_NOTE)
        self.runtime.extension_registry = None
        self.host.attention("whatever")                                      # no registry in this composition: nothing happens


if __name__ == "__main__":
    unittest.main()
