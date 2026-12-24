"""The Slack folder as Qorqbot loads it: found as a built-in extension and passing the checker, set up by the two typed Slack
keys on the real registry, its listener following the switch (running only while Slack is ready and on for an agent, the
connection kept while it is off, a refused authentication shown as needing attention without a retry loop), and an
installation made before the contract carried over and started. Nothing is contacted: Slack, the sockets and the host's
worker and grant steps are stand-ins."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut import extension_connections, extension_contract as contract, extension_registry as registry
from qorqut.agentic.installation import IDENTITY
from qorqut.agents.resolver import contract_tools_in_effect
from qorqut.bootstrap.slack_carry_over import SLACK_FACTORY, carry_over
from qorqut.extension_private import PrivateFolder
from qorqut.extension_setup import KEY_REFUSED, ExtensionSetups, GatedService
from qorqut.extensions import NO_EXTENSIONS
from qorqut_agentic import AgenticLayer
from qorqut_operations.background import ProgramRegistry
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from private_thread_runtime import build_runtime
from test_extension_registry import Case

# The extension is bundled source beside the host: one built-in folder under the extension contract, its code in ``code/``.
FOLDER = Path(__file__).resolve().parents[2] / "extensions" / "slack"
sys.path.insert(0, str(FOLDER / "code"))

from qorqut_slack import manifest, setup, store  # noqa: E402

# Made-up values in the shape of a token. They are assembled from words so a secret scanner does not read them as real ones.
APP_TOKEN = "-".join(("xapp", "1", "made", "up", "app", "token", "for", "tests"))
USER_TOKEN = "-".join(("xoxp", "made", "up", "user", "token", "for", "tests"))
OTHER_APP = "-".join(("xapp", "1", "another", "made", "up", "app", "token"))
OTHER_USER = "-".join(("xoxp", "another", "made", "up", "user", "token"))
TOKENS = {"app_token": APP_TOKEN, "user_token": USER_TOKEN}
IDENTITY_KEYS = {"team_id", "team_name", "user_id", "user_name", "agent_id", "connected_at"}
CALENDAR = {"factory": "qorqut_google_calendar.extension:create", "config": {}}
TOOLS = ("slack_conversations", "slack_messages", "slack_search", "slack_send")


class FakeSlack:
    """The Slack Web API as the connection check and a disconnect use it."""

    def __init__(self, world, token):
        self.world, self.token = world, token

    def auth_test(self):
        self.world["calls"].append(("auth_test", self.token))
        if self.token in self.world["refused"]:
            raise DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")
        return dict(self.world["identity"])

    def revoke(self):
        self.world["calls"].append(("revoke", self.token))
        if self.world["revoke_fails"]:
            raise DomainError("operation_unavailable", "Slack could not be reached. Try again in a moment.")
        return {"revoked": True}


class QuietSocket:
    """A Socket Mode connection that says hello and then stays quiet until it is closed."""

    def __init__(self):
        self.script, self.closed = [json.dumps({"type": "hello", "num_connections": 1})], threading.Event()

    def recv(self, timeout=None):
        if self.script:
            return self.script.pop(0)
        if self.closed.wait(timeout or 0.05):
            raise ConnectionError("closed")
        raise TimeoutError()

    def send(self, text):
        pass

    def close(self):
        self.closed.set()


class Host(setup.RuntimeHost):
    """The real host steps that read the installation (the configured Ordubashy, the status), and stand-ins for the two that
    would change the background workers and the agent's permissions."""

    def __init__(self, runtime, world):
        super().__init__(runtime)
        self.world = world

    def register_worker(self):
        self.world["host"].append("worker")

    def grant(self, agent_id):
        self.world["host"].append(("grant", agent_id))
        return True


def wait_for(test, condition, what, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    test.fail("timed out waiting for " + what)


def code_folder(case, code):
    """What a runtime prepared now looks like to a start: ``code`` is where ``qorqut_slack`` comes from. The repository's own
    folder, which another test module imported from, is taken off the path meanwhile and put back after."""
    path, modules = list(sys.path), {name: module for name, module in sys.modules.items() if name.split(".")[0] == "qorqut_slack"}
    for name in modules:
        del sys.modules[name]
    sys.path[:] = [str(code), *(entry for entry in sys.path if entry != str(FOLDER / "code"))]

    def restore():
        sys.path[:] = path
        for name in [name for name in sys.modules if name.split(".")[0] == "qorqut_slack"]:
            del sys.modules[name]
        sys.modules.update(modules)
    case.addCleanup(restore)


class FolderTest(Case):
    def test_the_folder_passes_the_checker_with_its_code_loaded(self):
        # A copy: the repository's own folder may hold compiled files from another test that loaded it in this process.
        copy = self.root / "copied" / "slack"
        shutil.copytree(FOLDER, copy, ignore=shutil.ignore_patterns("__pycache__"))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = contract.main(["--load", str(copy)])
        lines = [line for line in output.getvalue().splitlines() if line != contract.NAMES_NOT_CHECKED]
        self.assertEqual((status, lines), (0, lines))
        self.assertEqual(status, 0, lines)
        self.assertEqual(contract.check_folder(copy), [])

    def test_the_manifest_says_what_the_handoff_decided(self):
        loaded = contract.load_manifest(FOLDER)
        self.assertEqual((loaded.id, loaded.delivery, loaded.platforms), ("slack", "built-in", ("linux", "mac", "windows")))
        self.assertEqual(loaded.requires_qorqbot, contract.load_manifest(FOLDER.parent / "treg").requires_qorqbot)
        self.assertEqual(loaded.factory, "qorqut_slack.extension:create")
        self.assertEqual((loaded.setup_kind, loaded.setup_sign_in), ("key", False))
        self.assertEqual([(field.id, field.label, field.secret) for field in loaded.setup_fields],
                         [("app_token", "Slack app token", True), ("user_token", "Slack user token", True)])
        self.assertEqual((loaded.agents_allowed, loaded.agents_on_after_setup), (("ordubashy",), ("ordubashy",)))
        self.assertTrue((FOLDER / "plugin" / loaded.setup_guide).is_file())
        for name in ("README.md", "LICENSE", "code/pyproject.toml", "plugin/skills/slack/SKILL.md"):
            self.assertTrue((FOLDER / name).is_file(), name)
        self.assertTrue((FOLDER / "code" / "qorqut_slack" / "extension.py").is_file())
        self.assertFalse((FOLDER / "qorqut_slack").exists())
        self.assertFalse((FOLDER / "pyproject.toml").exists())

    def test_the_plugin_skill_covers_the_four_tools(self):
        text = (FOLDER / "plugin" / "skills" / "slack" / "SKILL.md").read_text()
        front = text.split("---")[1]
        self.assertIn("name: qorqut-plugin-slack", front)
        self.assertIn("description:", front)
        self.assertIn("read_for:", front)
        self.assertIn("slack_*", front)

    def test_the_set_up_guide_carries_the_app_manifest_and_names_the_two_keys_and_no_removed_tool(self):
        guide = (FOLDER / "plugin" / "instructions" / "setup.md").read_text()
        self.assertIn(manifest.text(), guide)
        for word in ("app_token", "user_token", "extensions_setup", "xapp-", "xoxp-", "connections:write"):
            self.assertIn(word, guide)
        self.assertNotIn("slack_setup", guide)


class SlackCase(Case):
    """A real store, agentic layer and registry with the real Slack folder as a built-in extension. ``start`` is one start
    of the installation."""

    def setUp(self):
        super().setUp()
        shutil.copytree(FOLDER, self.built_in / "slack", ignore=shutil.ignore_patterns("__pycache__"))
        code_folder(self, self.built_in / "slack" / "code")
        self.instance = self.paths.instance_root
        self.world = {"calls": [], "refused": set(), "revoke_fails": False, "host": [],
                      "identity": {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner"},
                      "opened": [], "open_fails": [], "sockets": []}

    # -- the stand-ins -------------------------------------------------------------------------------------------------
    def open_url(self, app_token):
        self.world["opened"].append(app_token)
        if app_token in self.world["open_fails"]:
            raise DomainError("slack_reconnect_required", "Slack no longer accepts the saved keys. Connect Slack again.")
        return "wss://example.test/%d" % len(self.world["opened"])

    def connect(self, url):
        socket = QuietSocket()
        self.world["sockets"].append(socket)
        return socket

    def old_installation(self, record):
        (self.instance / "config").mkdir(parents=True, mode=0o700)
        os.chmod(self.instance, 0o700)
        (self.instance / "config/extensions.json").write_text(json.dumps(
            {"extensions": [CALENDAR, {"factory": SLACK_FACTORY, "config": {}}]}))
        old = self.instance / "private/slack"
        old.mkdir(parents=True, mode=0o700)
        os.chmod(self.instance / "private", 0o700)
        (old / "connection.json").write_bytes(json.dumps(record, sort_keys=True).encode())
        os.chmod(old / "connection.json", 0o600)

    def selected_ids(self):
        path = self.instance / "config/extensions.json"
        if not path.is_file():
            return ()
        entries = json.loads(path.read_text())["extensions"]
        return tuple(sorted({"slack" for item in entries if item.get("factory") == SLACK_FACTORY}))

    def start(self, *, gate=True):
        self.base = build_runtime(self.root)
        self.addCleanup(self.base.database.close)
        layer = AgenticLayer.initialize(self.root / "agentic", self.root / "agentic-state", git_user=IDENTITY,
                                        attribution_source="host_authenticated")
        found = self.discover(selected=self.selected_ids())
        self.assertEqual([(item.id, item.delivery, item.findings) for item in found], [("slack", "built-in", ())])
        found, selection, loaded = registry.load_code(found, NO_EXTENSIONS)
        self.extension = loaded["slack"].extension
        self.extension.client_factory = lambda token: FakeSlack(self.world, token)
        self.extension.open_url, self.extension.socket_connect = self.open_url, self.connect
        self.extension.host_factory = lambda runtime: Host(runtime, self.world)
        self.found = registry.ExtensionRegistry(found, changes=self.base.database.assembly.change_publisher, code=loaded)
        self.found.sync(self.base.database, layer)
        runtime = NS(paths=NS(instance_root=self.instance), application=self.base.application,
                     registry=self.base.application.registry, programs=ProgramRegistry(), database=self.base.database,
                     extension_registry=self.found, extension_private=lambda ext_id: PrivateFolder(self.instance, ext_id))
        registry.install_code(runtime, self.found, self.base.application.registry)
        self.setups = ExtensionSetups(self.found, self.found.setup_handler)
        self.setups.kept_new()                      # what the runtime does after it recorded the extensions at start
        self.gate = None
        if gate:
            [declaration] = self.extension.services()
            self.gate = GatedService("slack", declaration, self.found, changes=self.base.database.assembly.change_publisher,
                                     schedule=lambda work: work())
            self.addCleanup(self.stop_listener)
            self.gate.start()
        self.coordinator, self.worker = self.base.coordinator.principal_id, self.base.worker.principal_id

    def stop_listener(self):
        if self.extension.listener is not None:
            self.extension.listener.stop(1)

    # -- looking --------------------------------------------------------------------------------------------------------
    def status(self):
        return self.found.get("slack").status

    def note(self):
        return self.found.get("slack").note

    def give(self, **values):
        return self.setups.accept("slack", {**TOKENS, **values})

    def saved(self, name):
        path = self.instance / "private/extensions/slack" / name
        return json.loads(path.read_bytes()) if path.exists() else None

    def running(self):
        return self.extension.listener.running()

    def switch(self, agent, on):
        with self.base.database.transaction() as uow:
            self.found.switch("slack", agent, on, uow=uow)


class FreshTest(SlackCase):
    """Set up and disconnect with no service started, so what the stand-ins saw is only what set-up itself asked."""

    def setUp(self):
        super().setUp()
        self.start(gate=False)

    def test_the_folder_is_found_as_built_in_and_is_not_set_up_and_nothing_started_or_was_read(self):
        entry = self.found.get("slack")
        self.assertEqual((entry.delivery, entry.status, entry.name, entry.refused_findings), ("built-in", "not_set_up", "Slack", ()))
        for name in TOOLS:
            self.assertEqual(self.found.extension_of(name), "slack", name)
        self.assertIsNone(self.found.extension_of("slack_setup"))
        self.assertEqual(self.found.loaded, frozenset({"slack"}))
        self.assertFalse((self.instance / "private/extensions/slack").exists())
        self.assertEqual(self.world["calls"] + self.world["opened"], [])
        self.assertFalse(self.running())

    def test_the_card_is_drawn_from_the_manifest_with_the_two_secret_fields(self):
        with self.base.database.read() as uow:
            [card] = extension_connections.items(self.found, uow.connection)
        self.assertEqual((card["id"], card["kind"], card["status"]), ("slack", "contract", "not_set_up"))
        self.assertEqual(card["setup"]["fields"], [{"id": "app_token", "label": "Slack app token", "secret": True},
                                                   {"id": "user_token", "label": "Slack user token", "secret": True}])
        self.assertFalse(card["setup"].get("sign_in"))

    def test_giving_both_keys_makes_it_ready_and_on_for_ordubashy_only(self):
        entry = self.give()
        self.assertEqual((entry.status, entry.note), ("ready", None))
        # Both keys were proven with Slack: the user key by auth.test, the app key by asking for a socket address.
        self.assertIn(("auth_test", USER_TOKEN), self.world["calls"])
        self.assertEqual(self.world["opened"], [APP_TOKEN])
        self.assertEqual(self.saved("setup.json"), TOKENS)
        identity = self.saved("connection.json")
        self.assertEqual(set(identity), IDENTITY_KEYS)
        self.assertEqual((identity["team_id"], identity["team_name"], identity["user_id"], identity["user_name"]),
                         ("T1", "Acme", "U1", "owner"))
        # The identity is bound to the configured Ordubashy of that moment; the worker and the grant were made for him.
        self.assertEqual(identity["agent_id"], self.coordinator)
        self.assertEqual(self.world["host"], ["worker", ("grant", self.coordinator)])
        self.assertTrue(self.found.is_on("slack", self.coordinator))
        self.assertFalse(self.found.is_on("slack", self.worker))
        # The tokens are in the set-up file only, never in the identity file or in anything answered.
        self.assertNotIn(APP_TOKEN, json.dumps(identity))
        self.assertNotIn(USER_TOKEN, json.dumps(identity))
        self.assertNotIn(USER_TOKEN, json.dumps(entry.__dict__, default=str))
        for name in ("setup.json", "connection.json"):
            mode = (self.instance / "private/extensions/slack" / name).stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, name)

    def test_the_loaded_record_joins_the_two_files_as_the_eight_keys_the_tools_read(self):
        self.give()
        record = store.load(self.instance)
        self.assertEqual(set(record), IDENTITY_KEYS | {"app_token", "user_token"})
        self.assertEqual((record["app_token"], record["user_token"], record["agent_id"]), (APP_TOKEN, USER_TOKEN, self.coordinator))

    def test_keys_of_the_wrong_kind_are_refused_with_a_fixed_sentence_and_nothing_is_contacted_or_saved(self):
        for values in ({"app_token": USER_TOKEN, "user_token": APP_TOKEN}, {"app_token": "xapp-", "user_token": USER_TOKEN},
                       {"app_token": APP_TOKEN, "user_token": "xoxp-" + "x" * 600}):
            with self.subTest(values=sorted(values.values())):
                entry = self.give(**values)
                self.assertEqual(entry.status, "needs_attention")
                self.assertTrue(entry.note)
                for token in (*values.values(), *TOKENS.values()):
                    self.assertNotIn(token, entry.note)
        self.assertEqual(self.world["calls"] + self.world["opened"], [])
        self.assertFalse((self.instance / "private/extensions/slack/setup.json").exists())

    def test_a_key_slack_refuses_is_not_saved_and_the_note_quotes_nothing(self):
        for refused, field in (({USER_TOKEN}, "user_token"), ({APP_TOKEN}, "app_token")):
            with self.subTest(field=field):
                self.world["refused"] = refused if field == "user_token" else set()
                self.world["open_fails"] = [APP_TOKEN] if field == "app_token" else []
                entry = self.give()
                self.assertEqual(entry.status, "needs_attention")
                self.assertNotIn(USER_TOKEN, entry.note)
                self.assertNotIn(APP_TOKEN, entry.note)
                self.assertIsNone(self.saved("setup.json"))
                self.assertIsNone(self.saved("connection.json"))
        self.assertEqual(self.world["host"], [])

    def test_an_answer_that_names_no_workspace_or_person_is_refused(self):
        self.world["identity"] = {"team_id": "T1", "team_name": "Acme", "user_id": None, "user_name": "owner"}
        self.assertEqual(self.give().status, "needs_attention")
        self.assertIsNone(self.saved("connection.json"))

    def test_without_a_configured_ordubashy_nothing_is_saved(self):
        self.extension.handler.host.coordinator = lambda: None
        entry = self.give()
        self.assertEqual(entry.status, "needs_attention")
        self.assertTrue(entry.note)
        self.assertIsNone(self.saved("setup.json"))
        self.assertIsNone(self.saved("connection.json"))
        self.assertEqual(self.world["host"], [])

    def test_a_refused_replacement_leaves_the_connection_fully_usable(self):
        self.give()
        before = (self.saved("setup.json"), self.saved("connection.json"), store.load(self.instance))
        self.world["refused"] = {OTHER_USER}
        with self.assertRaises(DomainError) as refused:
            self.setups.accept("slack", {"app_token": OTHER_APP, "user_token": OTHER_USER}, keep_ready=True)
        self.assertEqual(refused.exception.code, KEY_REFUSED)
        self.assertNotIn(OTHER_USER, refused.exception.message)
        self.assertEqual((self.saved("setup.json"), self.saved("connection.json"), store.load(self.instance)), before)
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.world["host"], ["worker", ("grant", self.coordinator)])     # nothing was changed for the refused keys

    def test_disconnect_forgets_both_files_and_ends_the_user_key(self):
        self.give()
        entry = self.setups.disconnect("slack")
        self.assertEqual(entry.status, "not_set_up")
        self.assertIsNone(self.saved("setup.json"))
        self.assertIsNone(self.saved("connection.json"))
        self.assertIn(("revoke", USER_TOKEN), self.world["calls"])

    def test_disconnect_removes_the_connection_even_when_slack_cannot_be_reached(self):
        self.give()
        self.world["revoke_fails"] = True
        self.assertEqual(self.setups.disconnect("slack").status, "not_set_up")
        self.assertIsNone(self.saved("connection.json"))
        self.assertIsNone(self.saved("setup.json"))

    def test_only_one_of_the_two_files_is_not_a_connection(self):
        self.give()
        os.unlink(self.instance / "private/extensions/slack/connection.json")
        self.assertIsNone(store.load(self.instance))
        self.assertEqual(self.extension.handler.status().state, "needs_attention")

    def test_the_old_tool_and_the_old_routes_are_gone(self):
        self.assertFalse(self.base.application.registry.known("slack_setup"))
        self.assertEqual(self.extension.owner_routes(), ())


class SwitchTest(SlackCase):
    """The listener follows the switch: it runs while Slack is ready and on for an agent, and only then."""

    def setUp(self):
        super().setUp()
        self.start()

    def test_it_does_not_run_before_set_up_and_runs_once_after(self):
        self.assertFalse(self.running())
        self.give()
        wait_for(self, self.running, "the listener")
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "one connection")
        self.gate.reconcile()
        self.gate.reconcile()
        time.sleep(0.1)
        self.assertEqual(len(self.world["sockets"]), 1)                    # checking again starts no second listener

    def test_a_refused_replacement_leaves_the_listener_running_on_the_old_key(self):
        self.give()
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "the connection")
        self.world["refused"] = {OTHER_USER}
        with self.assertRaises(DomainError):
            self.setups.accept("slack", {"app_token": OTHER_APP, "user_token": OTHER_USER}, keep_ready=True)
        self.assertEqual(self.status(), "ready")
        self.assertTrue(self.running())
        self.assertEqual(len(self.world["sockets"]), 1)
        self.assertFalse(self.world["sockets"][0].closed.is_set())
        self.assertEqual(store.load(self.instance)["app_token"], APP_TOKEN)

    def test_a_replacement_restarts_the_listener_on_the_new_key_and_ends_the_old_user_key(self):
        self.give()
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "the first connection")
        entry = self.give(app_token=OTHER_APP, user_token=OTHER_USER)
        self.assertEqual(entry.status, "ready")
        wait_for(self, lambda: len(self.world["sockets"]) == 2, "the connection on the new key")
        self.assertTrue(self.world["sockets"][0].closed.is_set())
        self.assertFalse(self.world["sockets"][1].closed.is_set())
        self.assertEqual(self.world["opened"][-1], OTHER_APP)
        self.assertIn(("revoke", USER_TOKEN), self.world["calls"])
        self.assertNotIn(("revoke", OTHER_USER), self.world["calls"])
        self.assertEqual(store.load(self.instance)["user_token"], OTHER_USER)

    def test_disconnect_stops_the_listener_and_forgets_the_connection(self):
        self.give()
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "the connection")
        self.assertEqual(self.setups.disconnect("slack").status, "not_set_up")
        wait_for(self, lambda: not self.running(), "the listener to stop")
        self.assertIsNone(store.load(self.instance))
        self.assertTrue(self.world["sockets"][0].closed.is_set())

    def test_switching_ordubashy_off_stops_it_and_removes_the_tools_and_keeps_the_connection_and_switching_on_resumes(self):
        self.give()
        wait_for(self, self.running, "the listener")
        before = (self.saved("setup.json"), self.saved("connection.json"))

        def listed(agent, role):
            profile = NS(agent_id=agent, data={"role": {"id": role}})
            with self.base.database.read() as uow:
                return [name for name in TOOLS if contract_tools_in_effect(self.found, profile, connection=uow.connection)(name)]
        self.assertEqual(listed(self.coordinator, "ordubashy"), list(TOOLS))
        self.assertEqual(listed(self.worker, "global-worker"), [])
        self.switch(self.coordinator, False)
        wait_for(self, lambda: not self.running(), "the listener to stop")
        self.assertEqual(listed(self.coordinator, "ordubashy"), [])
        self.assertEqual(self.status(), "ready")
        self.assertEqual((self.saved("setup.json"), self.saved("connection.json")), before)       # the connection is kept
        calls = len(self.world["calls"])
        self.switch(self.coordinator, True)
        wait_for(self, self.running, "the listener to resume")
        self.assertEqual(listed(self.coordinator, "ordubashy"), list(TOOLS))
        self.assertEqual(self.status(), "ready")
        self.assertEqual(self.world["calls"][calls:], [])             # it resumed without Slack being asked again to set up
        self.assertEqual(self.world["host"], ["worker", ("grant", self.coordinator)])

    def test_a_general_worker_may_not_have_slack(self):
        self.give()
        with self.assertRaises(DomainError) as refused:
            self.switch(self.worker, True)
        self.assertEqual(refused.exception.code, "forbidden")

    def test_a_refused_authentication_shows_needs_attention_and_does_not_retry_in_a_loop(self):
        self.give()
        # The thread is alive before it has asked for its first address; count only once it is connected, so the first
        # request is not counted as one of the later ones.
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "the first connection")
        self.world["open_fails"] = [APP_TOKEN]
        opened = len(self.world["opened"])
        self.extension.listener.stop(2)                  # the socket drops; the listener asks for a new address
        self.extension.listener.start()
        wait_for(self, lambda: self.status() == "needs_attention", "needs_attention")
        self.assertIn("no longer accepts", self.note())
        self.assertNotIn(APP_TOKEN, self.note())
        wait_for(self, lambda: not self.running(), "the listener to end")
        asked = len(self.world["opened"])
        self.assertEqual(asked, opened + 1)
        for _ in range(5):                                # registry and profile changes check again, and it stays stopped
            self.gate.reconcile()
        time.sleep(0.1)
        self.assertEqual(len(self.world["opened"]), asked)
        self.assertFalse(self.running())
        # The owner types new keys; Slack accepts them; it is ready again and connects on them.
        self.world["open_fails"] = []
        self.assertEqual(self.setups.accept("slack", {"app_token": OTHER_APP, "user_token": OTHER_USER}).status, "ready")
        wait_for(self, lambda: self.world["opened"][-1] == OTHER_APP and self.running(), "the connection on the new keys")


class UpgradeTest(SlackCase):
    """An installation made before the contract: its record in ``private/slack/connection.json``, its entry selected."""

    def record(self, **changes):
        return {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner",
                "agent_id": self.base_agent, "app_token": APP_TOKEN, "user_token": USER_TOKEN,
                "connected_at": "2026-11-29T10:00:00Z", **changes}

    def test_after_carry_over_and_start_it_is_ready_and_connects_with_nothing_re_entered(self):
        self.base_agent = "agent-1"
        self.old_installation(self.record())
        self.assertEqual(self.selected_ids(), ("slack",))
        self.assertTrue(carry_over(self.instance))
        self.assertEqual(self.selected_ids(), ())
        self.start()
        self.assertEqual(self.status(), "ready")                       # a kept set-up is ready at the first start
        wait_for(self, lambda: len(self.world["sockets"]) == 1, "the listener to connect on the carried keys")
        self.assertEqual(self.world["opened"], [APP_TOKEN])
        self.assertEqual(self.world["calls"], [])                      # and nothing asked Slack to set it up again
        record = store.load(self.instance)
        self.assertEqual((record["app_token"], record["user_token"], record["team_id"]), (APP_TOKEN, USER_TOKEN, "T1"))
        self.assertFalse((self.instance / "private/slack/connection.json").exists())

    def test_the_folder_is_refused_while_the_old_entry_is_still_selected_so_the_carry_over_comes_first(self):
        self.base_agent = "agent-1"
        self.old_installation(self.record())
        found = self.discover(selected=self.selected_ids())
        self.assertEqual(len(found), 1)
        self.assertIn("also selected", found[0].findings[0])

    def test_an_installation_that_never_had_slack_starts_not_set_up_and_reads_nothing(self):
        self.start()
        self.assertEqual(self.status(), "not_set_up")
        self.assertEqual(self.world["calls"] + self.world["opened"], [])
        self.assertFalse(self.running())


if __name__ == "__main__":
    unittest.main()
