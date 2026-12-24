"""A session agent's first browser_turn acquire connects it to the Shared browser automatically."""

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE, WATCHER_ROLE
from qorqut.bootstrap import browser
from qorqut.bootstrap.client import write_json_private
from qorqut.browser import agent_browsers, managed_chrome
from qorqut.browser.access import BrowserAccess, _SESSION_ENSURE_BACKOFF

OWNER_ID = "owner-1"
SESSION_A = "11111111-1111-4111-8111-111111111111"
SESSION_B = "22222222-2222-4222-8222-222222222222"
ORDUBASHY_ID = "33333333-3333-4333-8333-333333333333"
LEARNING_ID = "44444444-4444-4444-8444-444444444444"
WATCHER_ID = "55555555-5555-4555-8555-555555555555"


def actor(principal_id):
    return SimpleNamespace(
        principal=SimpleNamespace(id=principal_id),
        registration_id="registration",
        credential_id="credential",
    )


class SessionBrowserAutoConnectTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db_lock = threading.Lock()
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE installation (id TEXT, owner_principal_id TEXT, management_coordinator_id TEXT);
            INSERT INTO installation VALUES ('service', 'owner-1', '33333333-3333-4333-8333-333333333333');
            CREATE TABLE principals (id TEXT, kind TEXT, display_name TEXT, active INTEGER);
            CREATE TABLE agent_profiles (agent_id TEXT, status TEXT, profile_json TEXT);
            CREATE TABLE browser_handles (id TEXT, turn_id TEXT, binding_json TEXT, arguments_json TEXT, superseded INT);
        """)
        self.addCleanup(self.connection.close)

        for agent_id, name, role_id in (
            (SESSION_A, "Session A", SESSION_ROLE),
            (SESSION_B, "Session B", SESSION_ROLE),
            (ORDUBASHY_ID, "Ordubashy", ORDUBASHY_ROLE),
            (LEARNING_ID, "Learning Applier", LEARNING_APPLIER_ROLE),
            (WATCHER_ID, "Watcher", WATCHER_ROLE),
        ):
            profile = json.dumps({"status": "active", "role": {"id": role_id}, "scope": {"kind": "ecosystem"}})
            self.connection.execute("INSERT INTO principals VALUES (?, 'agent', ?, 1)", (agent_id, name))
            self.connection.execute("INSERT INTO agent_profiles VALUES (?, 'active', ?)", (agent_id, profile))
            (self.root / "agents" / agent_id).mkdir(parents=True, exist_ok=True)
        self.connection.commit()

        @contextmanager
        def read():
            with self.db_lock:
                yield SimpleNamespace(connection=self.connection)

        self.now = [100.0]
        self.manage_calls = []
        self.browser_manager = mock.Mock()
        render = mock.Mock(return_value="You are not connected to the Shared browser.")
        resolver = SimpleNamespace(
            require_agentic_view=lambda: SimpleNamespace(
                runtime_instructions=lambda: SimpleNamespace(render=render)
            )
        )
        self.runtime = SimpleNamespace(
            database=SimpleNamespace(read=read),
            paths=SimpleNamespace(runtime=self.root / "runtime", instance_root=self.root),
            browser_manager=self.browser_manager,
            resolver=resolver,
        )
        self.access = BrowserAccess(self.runtime)
        self.access.clock = lambda: self.now[0]

        for owner, name, value in (
            (managed_chrome, "chrome_available", lambda _runtime: True),
            (browser, "runtime_executable", lambda _runtime: Path(sys.executable)),
            (
                "qorqut.browser.access.agent_workspace_of",
                None,
                lambda _paths, agent_id: self.root / "agents" / agent_id,
            ),
        ):
            patcher = mock.patch(owner, value) if name is None else mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def connect_agent(self, agent_id):
        workspace = self.root / "agents" / agent_id
        target = {"schema_version": 1, "cdp_endpoint": "http://127.0.0.1:20400", "runtime_dir": sys.executable, "shared": True}
        write_json_private(workspace / ".qorqut/browser.json", target)
        state_dir = agent_browsers.agent_state(self.runtime.paths, agent_id)
        state_dir.mkdir(parents=True, exist_ok=True)
        write_json_private(
            state_dir / agent_browsers.MEMBERSHIP_FILE,
            {"schema_version": 1, "agent_id": agent_id, "browser": "shared"},
        )
        shared_dir = agent_browsers.agent_state(self.runtime.paths, agent_browsers.SHARED_ID)
        shared_dir.mkdir(parents=True, exist_ok=True)
        shared_content = {"schema_version": 1, "cdp_endpoint": "http://127.0.0.1:20400", "runtime_dir": sys.executable}
        write_json_private(
            shared_dir / "meta.json",
            {
                "schema_version": 1,
                "agent_id": agent_browsers.SHARED_ID,
                "mode": "managed",
                "target": {"workspace": str(agent_browsers.shared_workspace(self.runtime.paths)), "content": shared_content},
                "managed": {
                    "port": 20400,
                    "profile": str(shared_dir / "profile"),
                    "chrome": sys.executable,
                    "unit": agent_browsers.unit_name(agent_browsers.state_root(self.runtime.paths), agent_browsers.SHARED_ID),
                },
            },
        )

    def acquire(self, agent_id, *, protocol="handles", browser_id=None):
        body = {"action": "acquire", "protocol": protocol}
        if browser_id is not None:
            body["browser_id"] = browser_id
        return self.access.tool(actor(agent_id), "acquire", body)

    def test_unconnected_session_triggers_ensure_and_succeeds(self):
        def manage(owner, arguments, idempotency_key=None, owner_control=False):
            self.manage_calls.append((owner, arguments, idempotency_key, owner_control))
            if arguments["action"] == "status":
                return {"state": "target_missing"}
            self.connect_agent(SESSION_A)
            return {"state": "healthy"}

        self.browser_manager.manage.side_effect = manage
        with mock.patch.object(managed_chrome, "start") as download:
            receipt = self.acquire(SESSION_A)
        self.assertEqual(receipt["status"], "owning")
        self.assertRegex(receipt["handle"], r"^b[a-f0-9]{12}$")
        download.assert_not_called()
        self.assertEqual([call[1]["action"] for call in self.manage_calls], ["status", "ensure"])
        self.assertEqual(self.manage_calls[0][0], OWNER_ID)
        self.assertIs(self.manage_calls[0][3], True)
        self.assertEqual(self.manage_calls[1][0], OWNER_ID)
        self.assertIs(self.manage_calls[1][3], True)
        self.assertTrue(self.manage_calls[1][2])

    def test_second_failure_returns_original_browser_not_configured(self):
        def manage(_owner, arguments, **_kwargs):
            self.manage_calls.append(arguments["action"])
            if arguments["action"] == "status":
                return {"state": "target_missing"}
            return {"state": "target_missing"}

        self.browser_manager.manage.side_effect = manage
        with self.assertRaises(DomainError) as caught:
            self.acquire(SESSION_A)
        self.assertEqual(caught.exception.code, "browser_not_configured")
        self.assertEqual(str(caught.exception), "You are not connected to the Shared browser.")
        self.assertEqual(self.manage_calls, ["status", "ensure"])

    def test_ensure_error_is_hidden_behind_original_error_and_backs_off(self):
        def manage(_owner, arguments, **_kwargs):
            self.manage_calls.append(arguments["action"])
            if arguments["action"] == "status":
                return {"state": "missing"}
            raise DomainError("browser_not_ready", "Chrome started too slowly")

        self.browser_manager.manage.side_effect = manage
        with self.assertRaises(DomainError) as caught:
            self.acquire(SESSION_A)
        self.assertEqual(caught.exception.code, "browser_not_configured")
        self.assertEqual(self.manage_calls, ["status", "ensure"])

        # Within the short backoff window, ensure is not hammered.
        self.now[0] += _SESSION_ENSURE_BACKOFF - 1
        with self.assertRaises(DomainError) as caught:
            self.acquire(SESSION_A)
        self.assertEqual(caught.exception.code, "browser_not_configured")
        self.assertEqual(self.manage_calls, ["status", "ensure"])

        # Once backoff expires, ensure runs again and connects the session.
        self.now[0] += 1
        def healthy_manage(_owner, arguments, **_kwargs):
            self.manage_calls.append(arguments["action"])
            if arguments["action"] == "status":
                return {"state": "missing"}
            self.connect_agent(SESSION_A)
            return {"state": "healthy"}

        self.browser_manager.manage.side_effect = healthy_manage
        receipt = self.acquire(SESSION_A)
        self.assertEqual(receipt["status"], "owning")
        self.assertEqual(self.manage_calls, ["status", "ensure", "status", "ensure"])

    def test_non_session_agents_do_not_trigger_ensure(self):
        for agent_id in (ORDUBASHY_ID, LEARNING_ID, WATCHER_ID):
            with self.subTest(agent_id=agent_id), self.assertRaises(DomainError) as caught:
                self.acquire(agent_id)
            self.assertEqual(caught.exception.code, "browser_not_configured")
        self.browser_manager.manage.assert_not_called()

    def test_ordubashy_selecting_unconnected_session_does_not_trigger_ensure(self):
        with mock.patch.object(self.access, "authorize_ordubashy"):
            with self.assertRaises(DomainError) as caught:
                self.acquire(ORDUBASHY_ID, browser_id=SESSION_A)
        self.assertEqual(caught.exception.code, "browser_not_configured")
        self.assertIn("agent_browser_manage", str(caught.exception))
        self.browser_manager.manage.assert_not_called()

    def test_deliberate_stop_and_google_chrome_needed_do_not_run_ensure(self):
        self.browser_manager.manage.return_value = {"state": "stopped", "stop_requested": True}
        with self.assertRaises(DomainError) as caught:
            self.acquire(SESSION_A)
        self.assertEqual(caught.exception.code, "browser_not_configured")
        self.assertEqual([call.args[1]["action"] for call in self.browser_manager.manage.call_args_list], ["status"])

        self.browser_manager.manage.reset_mock()
        with mock.patch.object(managed_chrome, "chrome_available", return_value=False):
            with self.assertRaises(DomainError) as caught:
                self.acquire(SESSION_A)
        self.assertEqual(caught.exception.code, "google_chrome_needed")
        self.browser_manager.manage.assert_not_called()

    def test_concurrent_session_acquires_run_at_most_one_ensure_in_flight(self):
        in_ensure = threading.Event()
        release_ensure = threading.Event()
        active = 0
        max_active = 0
        count_lock = threading.Lock()
        ensure_calls = 0

        def manage(_owner, arguments, **_kwargs):
            nonlocal active, max_active, ensure_calls
            if arguments["action"] == "status":
                return {"state": "target_missing"}
            with count_lock:
                active += 1
                max_active = max(max_active, active)
                ensure_calls += 1
            in_ensure.set()
            release_ensure.wait(timeout=5)
            self.connect_agent(SESSION_A)
            self.connect_agent(SESSION_B)
            with count_lock:
                active -= 1
            return {"state": "healthy"}

        self.browser_manager.manage.side_effect = manage
        results, errors = {}, {}

        def run(agent_id):
            try:
                results[agent_id] = self.acquire(agent_id)
            except Exception as exc:
                errors[agent_id] = exc

        first = threading.Thread(target=run, args=(SESSION_A,))
        first.start()
        self.assertTrue(in_ensure.wait(timeout=5))
        second = threading.Thread(target=run, args=(SESSION_B,))
        second.start()
        # Give the second thread time to enter _ensure_session_browser and block on the lock.
        threading.Event().wait(0.05)
        release_ensure.set()
        first.join(timeout=5)
        second.join(timeout=5)

        self.assertEqual(errors, {})
        self.assertEqual(results[SESSION_A]["status"], "owning")
        self.assertEqual(results[SESSION_B]["status"], "owning")
        self.assertEqual(max_active, 1)
        self.assertEqual(ensure_calls, 1)
