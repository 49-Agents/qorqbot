"""Slack setup without a terminal: dormancy, connect, failed checks, disconnect, the tool's access rule, the keys never
leaving, the owner routes. Fake Slack clients and a fake listener stand in for Slack; nothing contacts it."""
import asyncio
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.contracts import DomainError

import windows_access

# The extension is bundled source beside the host (qorqut-code/extensions/slack); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack"))

from qorqut_slack import listener as listener_module, routes, setup, store  # noqa: E402
from qorqut_slack.extension import Slack, create  # noqa: E402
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
        self.workers, self.grants, self.ready = 0, [], True
        self.worker_failure = None

    def coordinator(self):
        return AGENT

    def register_worker(self):
        if self.worker_failure:
            raise self.worker_failure
        self.workers += 1

    def grant(self, agent_id):
        self.grants.append(agent_id)
        return True

    def send_ready(self, agent_id):
        return self.ready


class FakeListener:
    def __init__(self):
        self.events, self.alive, self.error = [], False, None

    def start(self):
        self.events.append("start")
        self.alive = True

    def stop(self, timeout=5):
        self.events.append("stop")
        self.alive = False

    def running(self):
        return self.alive

    def state(self):
        return {"connected": self.alive, "last_error": self.error, "since": None}


def no_key(test, value):
    text = json.dumps(value, default=str)
    for key in KEYS:
        test.assertNotIn(key, text)


class SqlGrantHost(setup.RuntimeHost):
    """The fixture has no ``permissions_set`` operation (the full host does), so the owner's grant is written to the profile
    directly; ``RuntimeHost.grant``'s own early returns (a decision already there) still run."""

    def grant(self, agent_id):
        with self.runtime.database.read() as uow:
            _, overrides = self._profile(uow, agent_id)
        if setup.OPERATION in overrides:
            return super().grant(agent_id)
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                   "WHERE agent_id=?", (json.dumps({"overrides": {**overrides, setup.OPERATION: "signoff"}}), agent_id))
        return True


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "instance"
        self.root.mkdir(mode=0o700)
        self.paths = NS(instance_root=self.root)
        FakeSlack.identity, FakeSlack.failure, FakeSlack.revoke_failure, FakeSlack.calls = dict(IDENTITY), None, None, []
        self.opened = []
        self.host, self.listener = FakeHost(), FakeListener()
        self.setup = setup.Setup(self.paths, self.listener, self.host, client_factory=FakeSlack, open_url=self.open_url)
        self.open_failure = None

    def open_url(self, token):
        self.opened.append(token)
        if self.open_failure:
            raise self.open_failure
        return "wss://example.invalid/link"

    def record(self):
        return store.load(self.root)

    def assertNoKey(self, value):
        no_key(self, value)


class DormantTest(Base):
    def test_with_no_record_nothing_runs_and_nothing_is_contacted(self):
        self.assertEqual(self.setup.status()["state"], "not_set_up")
        self.assertIsNone(self.record())
        self.assertEqual((FakeSlack.calls, self.opened, self.host.workers), ([], [], 0))

    def test_the_real_listener_is_dormant_without_a_record(self):
        def refuse(*_):
            raise AssertionError("a dormant listener contacted Slack")
        real = listener_module.Listener(self.paths, lambda event: None, open_url=refuse, connect=refuse)
        service = setup.Setup(self.paths, real, self.host, client_factory=FakeSlack, open_url=refuse)
        service.start()
        self.assertFalse(service.running())
        service.stop(1)

    def test_start_returns_the_manifest_and_what_to_bring_back_and_changes_nothing(self):
        answer = self.setup.begin()
        manifest = json.loads(answer["manifest"])
        self.assertEqual(manifest["display_information"]["name"], "Qorqbot")
        self.assertEqual(answer["state"], "not_set_up")
        self.assertEqual(len(answer["bring_back"]), 2)
        self.assertIn("xapp-", answer["bring_back"][0])
        self.assertIn("connections:write", answer["bring_back"][0])
        self.assertIn("xoxp-", answer["bring_back"][0])
        self.assertIsNone(self.record())
        self.assertEqual(self.listener.events, [])


class ConnectTest(Base):
    def test_connect_checks_both_keys_saves_and_starts_the_listener(self):
        view = self.setup.connect(AGENT, APP, USER)
        self.assertEqual((view["state"], view["workspace"], view["user"]), ("connected", "Acme", "owner"))
        self.assertTrue(view["sending_through_approval"])
        self.assertNoKey(view)
        self.assertEqual(FakeSlack.calls, [("auth_test", USER)])
        self.assertEqual(self.opened, [APP])
        saved = self.record()
        self.assertEqual((saved["agent_id"], saved["team_id"], saved["user_id"], saved["app_token"], saved["user_token"]),
                         (AGENT, "T1", "U1", APP, USER))
        self.assertEqual((self.host.workers, self.host.grants), (1, [AGENT]))
        self.assertEqual(self.listener.events, ["stop", "start"])
        path = store.directory(self.root) / store.FILE
        windows_access.assert_private(self, path, 0o600)
        windows_access.assert_private(self, path.parent, 0o700)

    def test_a_failed_check_saves_nothing(self):
        for bad in ((None, USER), (APP, None), ("xoxp-" + "a" * 20, USER), (APP, "xapp-" + "a" * 20), ("", ""), (APP, USER + "x" * 600)):
            with self.assertRaises(DomainError) as caught:
                self.setup.connect(AGENT, *bad)
            self.assertEqual(caught.exception.code, "validation_error")
            self.assertNoKey({"m": caught.exception.message, "f": caught.exception.field_errors})
        FakeSlack.failure = DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")
        with self.assertRaises(DomainError) as caught:
            self.setup.connect(AGENT, APP, USER)
        self.assertEqual(caught.exception.code, "slack_reconnect_required")
        FakeSlack.failure = None
        self.open_failure = DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")
        with self.assertRaises(DomainError):
            self.setup.connect(AGENT, APP, USER)
        self.open_failure = RuntimeError("boom with " + APP)
        with self.assertRaises(DomainError) as caught:
            self.setup.connect(AGENT, APP, USER)
        self.assertEqual(caught.exception.code, "operation_unavailable")
        self.assertNoKey(caught.exception.message)
        FakeSlack.identity = {**IDENTITY, "team_id": None}
        self.open_failure = None
        with self.assertRaises(DomainError):
            self.setup.connect(AGENT, APP, USER)
        self.host.worker_failure = DomainError("operation_unavailable", "Background programs are not installed")
        FakeSlack.identity = dict(IDENTITY)
        with self.assertRaises(DomainError):
            self.setup.connect(AGENT, APP, USER)
        self.assertIsNone(self.record())
        self.assertEqual((self.host.grants, self.listener.events), ([], []))

    def test_a_failed_check_keeps_an_existing_connection_untouched(self):
        self.setup.connect(AGENT, APP, USER)
        before = (store.directory(self.root) / store.FILE).read_bytes()
        self.listener.events.clear()
        FakeSlack.failure = DomainError("operation_unavailable", "Slack could not be reached. Try again in a moment.", retryable=True)
        with self.assertRaises(DomainError):
            self.setup.connect(AGENT, APP2, USER2)
        self.assertEqual((store.directory(self.root) / store.FILE).read_bytes(), before)
        self.assertEqual((self.setup.status()["state"], self.listener.events), ("connected", []))

    def test_connecting_again_replaces_the_record_and_restarts_the_listener(self):
        self.setup.connect(AGENT, APP, USER)
        FakeSlack.identity = {**IDENTITY, "team_id": "T2", "team_name": "Other"}
        self.setup.connect(AGENT, APP2, USER2)
        saved = self.record()
        self.assertEqual((saved["team_id"], saved["user_token"], saved["app_token"]), ("T2", USER2, APP2))
        self.assertEqual(self.listener.events, ["stop", "start", "stop", "start"])
        self.assertEqual([call for call in FakeSlack.calls if call[0] == "revoke"], [("revoke", USER)])   # the replaced key

    def test_connecting_again_with_the_same_key_revokes_nothing(self):
        self.setup.connect(AGENT, APP, USER)
        self.setup.connect(AGENT, APP2, USER)
        self.assertEqual([call for call in FakeSlack.calls if call[0] == "revoke"], [])
        FakeSlack.revoke_failure = DomainError("operation_unavailable", "Slack could not be reached. Try again in a moment.")
        self.assertEqual(self.setup.connect(AGENT, APP2, USER2)["state"], "connected")                  # best effort only
        self.assertEqual(self.record()["user_token"], USER2)

    def test_nothing_logs_or_echoes_a_key(self):
        with self.assertLogs("qorqut_slack", level=logging.DEBUG) as logged:
            self.setup.connect(AGENT, APP, USER)
            self.setup.disconnect()
            logging.getLogger("qorqut_slack").info("end")
        self.assertNoKey(logged.output)


class StatusTest(Base):
    def test_states(self):
        self.setup.connect(AGENT, APP, USER)
        self.assertEqual(self.setup.status()["state"], "connected")
        self.listener.error = "rate_limited"
        self.assertEqual(self.setup.status()["state"], "connected")      # transient: the listener backs off by itself
        self.listener.error = "reconnect_required"
        view = self.setup.status()
        self.assertEqual((view["state"], view["reason"]), ("needs_attention", "reconnect_required"))
        self.listener.error, self.listener.alive = None, False
        self.assertEqual(self.setup.status()["reason"], "stopped")
        self.assertNoKey(view)

    def test_an_unsafe_record_file_is_needs_attention_and_never_read(self):
        self.setup.connect(AGENT, APP, USER)
        windows_access.open_to_others(store.directory(self.root) / store.FILE, 0o644)
        view = self.setup.status()
        self.assertEqual((view["state"], view["reason"]), ("needs_attention", "store_refused"))
        self.assertNoKey(view)


class DisconnectTest(Base):
    def test_disconnect_revokes_stops_and_deletes(self):
        self.setup.connect(AGENT, APP, USER)
        self.listener.events.clear()
        view = self.setup.disconnect()
        self.assertEqual(view["state"], "not_set_up")
        self.assertIn(("revoke", USER), FakeSlack.calls)
        self.assertEqual(self.listener.events, ["stop"])
        self.assertIsNone(self.record())
        self.assertFalse((store.directory(self.root) / store.FILE).exists())

    def test_a_revocation_slack_does_not_confirm_still_removes_the_record(self):
        self.setup.connect(AGENT, APP, USER)
        FakeSlack.revoke_failure = DomainError("operation_unavailable", "Slack could not be reached. Try again in a moment.")
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertIsNone(self.record())

    def test_disconnecting_when_not_connected_is_harmless(self):
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertEqual(FakeSlack.calls, [])


class _Unit:
    def __enter__(self):
        return NS(connection=None)

    def __exit__(self, *_):
        return False


class AccessTest(unittest.TestCase):
    def tool(self):
        app = NS(current_context=lambda ctx, uow: ctx, database=NS(read=lambda: _Unit()))
        return setup.SetupTool(app, NS())

    def caller(self, ctx, coordinator=AGENT):
        from unittest import mock
        with mock.patch("qorqut.management.identity.configured_ordubashy", return_value=coordinator):
            return self.tool().caller(ctx, NS())

    def test_only_the_configured_global_ordubashy_in_person(self):
        from dataclasses import replace
        from qorqut_operations.contracts import InvocationContext, Principal
        agent = InvocationContext(Principal(AGENT, "agent"), source="mcp")
        self.assertEqual(self.caller(agent), AGENT)
        for refused in (InvocationContext(Principal(OTHER, "agent"), source="mcp"),
                        replace(agent, delegation_assignment_id=OTHER, delegation_binding_id=OTHER, delegation_generation=1),
                        InvocationContext(Principal(AGENT, "human"), source="dashboard")):
            with self.assertRaises(DomainError) as caught:
                self.caller(refused)
            self.assertEqual(caught.exception.code, "forbidden")
        with self.assertRaises(DomainError):
            self.caller(agent, coordinator=None)

    def test_the_arguments_are_checked_by_action_with_fixed_messages(self):
        check = setup.SetupTool.check
        check({"action": "status"})
        check({"action": "connect", "app_token": APP, "user_token": USER})
        for bad in ({"action": "connect"}, {"action": "connect", "app_token": APP},
                    {"action": "status", "user_token": USER}, {"action": "start", "app_token": APP}):
            with self.assertRaises(DomainError) as caught:
                check(bad)
            no_key(self, caught.exception.message)

    def test_policy_offers_the_tool_to_ordubashy_only(self):
        from qorqut.composition.catalog import builtin_registry
        from qorqut.composition.policy import resolve_operation_policy
        from qorqut.extensions import ExtensionSet
        from qorqut_operations.background import ProgramRegistry
        extension = create()
        registry = builtin_registry(ExtensionSet((extension,)))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        extension.install(NS(paths=NS(instance_root=Path(folder.name)), registry=registry, programs=ProgramRegistry(),
                             application=NS(database=None), database=None))
        descriptor = registry.get(setup.TOOL)
        self.assertEqual((descriptor.effect_kind, descriptor.supports_signoff, set(descriptor.exposure)), ("records", False, {"mcp"}))
        for role, mode in (("ordubashy", "allow"), ("global-worker", "deny"), ("learning-applier", "deny")):
            self.assertEqual(resolve_operation_policy(setup.TOOL, {}, {}, registry, role_id=role).mode, mode, role)
        self.assertEqual(resolve_operation_policy(setup.TOOL, {}, {setup.TOOL: "deny"}, registry, role_id="ordubashy").mode, "deny")
        self.assertIn("agentic-management/set-up-slack", descriptor.description)
        for action in ("status", "start", "connect", "disconnect"):
            self.assertIn(action, descriptor.description)
        self.assertLess(len(descriptor.description), 400)
        self.assertEqual(set(descriptor.input_schema["properties"]) if hasattr(descriptor, "input_schema") else {"action", "app_token", "user_token"},
                         {"action", "app_token", "user_token"})


class InstalledTest(unittest.TestCase):
    """The tool and the host steps against a real store: the engine's own prepare, external and apply path, the program
    worker registration, the owner's grant, and where the keys could end up."""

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
        BackgroundAuthority(self.runtime.database, self.runtime.programs)
        self.host = SqlGrantHost(self.runtime)
        FakeSlack.identity, FakeSlack.failure, FakeSlack.revoke_failure, FakeSlack.calls = dict(IDENTITY), None, None, []
        self.listener = FakeListener()
        self.service = setup.Setup(self.runtime.paths, self.listener, self.host, client_factory=FakeSlack,
                                   open_url=lambda token: "wss://example.invalid/link")
        setup.SetupTool(self.runtime.application, self.service).register(self.runtime.application.registry)

    def call(self, ctx, **args):
        from qorqut_operations.contracts import InvocationOptions, new_id, plain
        result = self.runtime.application.invoke(ctx, setup.TOOL, args, InvocationOptions(idempotency_key=new_id()))
        return plain(result.data) if result.status == "ok" else plain(result.error)

    def test_the_coordinator_runs_every_action_and_everyone_else_is_refused(self):
        coordinator, ordubashy = self.runtime.coordinator.principal_id, self.runtime.coordinator
        self.assertEqual(self.call(ordubashy, action="status")["state"], "not_set_up")
        started = self.call(ordubashy, action="start")
        self.assertEqual(set(started), {"state", "note", "manifest", "bring_back"})
        for ctx in (self.runtime.worker, self.runtime.owner):
            self.assertEqual(self.call(ctx, action="start")["code"], "forbidden")
            self.assertEqual(self.call(ctx, action="connect", app_token=APP, user_token=USER)["code"], "forbidden")
        self.assertIsNone(store.load(self.runtime.paths.instance_root))
        answer = self.call(ordubashy, action="connect", app_token=APP, user_token=USER)
        self.assertEqual((answer["state"], answer["workspace"], answer["sending_through_approval"]), ("connected", "Acme", True))
        self.assertIn("approve", answer["next"])
        self.assertNoKeyIn(answer)
        self.assertEqual(store.load(self.runtime.paths.instance_root)["agent_id"], coordinator)
        self.assertEqual(self.call(ordubashy, action="status")["state"], "connected")
        self.assertEqual(self.call(ordubashy, action="disconnect")["state"], "not_set_up")
        self.assertIsNone(store.load(self.runtime.paths.instance_root))

    def assertNoKeyIn(self, value):
        no_key(self, value)

    def test_a_refused_call_never_echoes_a_key_and_saves_nothing(self):
        ordubashy = self.runtime.coordinator
        for args in ({"action": "connect", "app_token": USER, "user_token": APP}, {"action": "connect", "app_token": APP},
                     {"action": "connect", "app_token": APP, "user_token": USER, "extra": USER},
                     {"action": "connect", "app_token": 7, "user_token": USER}, {"action": "status", "app_token": APP}):
            answer = self.call(ordubashy, **args)
            self.assertIn("code", answer)
            self.assertNoKeyIn(answer)
        self.assertIsNone(store.load(self.runtime.paths.instance_root))

    def test_the_keys_are_not_stored_by_the_engine(self):
        """A non-Signoff tool without file effects keeps its arguments only in the running call's memory: after a connect no
        table of the operations store (idempotency receipts, action logs, signoffs, apply receipts, inbox) holds a key."""
        self.call(self.runtime.coordinator, action="connect", app_token=APP, user_token=USER)

        with self.runtime.database.read() as uow:
            tables = [row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for table in tables:
                for row in uow.connection.execute(f'SELECT * FROM "{table}"'):
                    for value in tuple(row):
                        if isinstance(value, (str, bytes)):
                            text = value if isinstance(value, str) else value.decode("utf-8", "ignore")
                            for key in KEYS:
                                self.assertNotIn(key, text, table)


    def test_the_worker_is_registered_once_and_sending_needs_the_grant(self):
        coordinator = self.runtime.coordinator.principal_id
        self.assertFalse(self.host.send_ready(coordinator))
        self.host.register_worker()
        self.host.register_worker()
        self.assertFalse(self.host.send_ready(coordinator))
        self.assertTrue(self.host.grant(coordinator))
        self.assertTrue(self.host.send_ready(coordinator))
        self.assertTrue(setup.RuntimeHost(self.runtime).grant(coordinator))      # already granted: nothing is changed
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.tool_policy',json(?)) "
                                   "WHERE agent_id=?", (json.dumps({"overrides": {OPERATION: "deny"}}), coordinator))
        self.assertFalse(setup.RuntimeHost(self.runtime).grant(coordinator))     # the owner's deny is kept
        self.assertFalse(self.host.send_ready(coordinator))


class Request:
    def __init__(self, body=None, headers=None):
        self.body = json.dumps(body).encode() if body is not None else b""
        self.headers = {"content-type": "application/json", "content-length": str(len(self.body)), **(headers or {})}

    async def stream(self):
        yield self.body


class RoutesTest(Base):
    def setUp(self):
        super().setUp()
        self.extension = Slack()
        self.extension.setup = self.setup
        self.handlers = {(route.method, route.path[-1]): route.handler for route in routes.owner_routes(self.extension)}

    def api(self, principal_kind="human", principal_id="owner-1"):
        installation = {"owner_principal_id": "owner-1"}
        unit = NS(repository=lambda name: NS(get=lambda key: installation))

        class Read:
            def __enter__(self):
                return unit

            def __exit__(self, *_):
                return False
        return NS(context=lambda actor: (NS(principal_kind=principal_kind, principal_id=principal_id), None),
                  runtime=NS(database=NS(read=Read)), statuses={})

    def call(self, method, request=None, api=None):
        try:
            return asyncio.run(self.handlers[(method, "setup")](api or self.api(), request or Request(), object(), "request-1"))
        except DomainError as problem:
            return problem

    def test_only_status_and_disconnect_are_declared(self):
        self.assertEqual(set(self.handlers), {("GET", "setup"), ("POST", "setup")})
        for route in routes.owner_routes(self.extension):
            self.assertEqual(route.path, ("root", "extensions", "slack", "setup"))

    def test_the_owner_reads_the_state_and_disconnects(self):
        answer = self.call("GET")
        self.assertEqual(answer.headers["cache-control"], "private, no-store")
        self.assertEqual(json.loads(answer.body)["data"]["state"], "not_set_up")
        self.setup.connect(AGENT, APP, USER)
        answer = self.call("GET")
        self.assertEqual(json.loads(answer.body)["data"]["state"], "connected")
        self.assertNoKey(answer.body.decode())
        answer = self.call("POST", Request({"action": "disconnect"}))
        self.assertEqual(json.loads(answer.body)["data"]["state"], "not_set_up")
        self.assertIsNone(self.record())
        self.assertIn(("revoke", USER), FakeSlack.calls)

    def test_anyone_but_the_owners_dashboard_is_refused(self):
        self.setup.connect(AGENT, APP, USER)
        self.assertEqual(self.call("GET", api=self.api("agent", AGENT)).code, "forbidden")
        self.assertEqual(self.call("GET", api=self.api("human", "someone-else")).code, "forbidden")
        self.assertEqual(self.call("GET", Request(headers={"authorization": "Bearer x"})).code, "forbidden")
        self.assertEqual(self.call("POST", Request({"action": "connect"})).code, "validation_error")
        self.assertEqual(self.call("POST", Request({"action": "disconnect", "x": 1})).code, "validation_error")
        self.assertEqual(self.call("POST", Request({"action": "disconnect"}), api=self.api("agent", AGENT)).code, "forbidden")
        self.assertEqual(self.setup.status()["state"], "connected")


if __name__ == "__main__":
    unittest.main()
