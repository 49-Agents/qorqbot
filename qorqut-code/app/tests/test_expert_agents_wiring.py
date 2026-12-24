"""The expert sessions' pieces built together: the real store, class loader, runtime, service composition and HTTP surface.

One flow through all of them: a session is created through the owner route, its first message opens it (the work folder is
prepared, a real credential is issued against a test database), a ``turn_finished`` event from the fake host is read by
``tick`` and the model's name, summary and reply mark reach the row, the unread dot appears and is cleared, the owner's name
wins over a name the model writes afterwards, and archiving closes the host.

Only the launcher and the host client are stand-ins, and the client executable's lookup is stood in so that no client is
installed or started; everything else is the code under test. The database and the application are made the way the expert
tests make them. Needs the service extras (Starlette); without them the module is skipped."""

import json
from pathlib import Path
import shlex
from types import SimpleNamespace
import tempfile
import tomllib
import unittest
from unittest import mock
from uuid import uuid4

import yaml

try:
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    SERVICE = True
except ImportError:  # the service extras are not installed
    SERVICE = False

from qorqut.bootstrap.client import service_url
from qorqut.composition.assembly import host_assembly
from qorqut.instance_paths import InstancePaths
from qorqut.service.changes import ChangeFeed
from qorqut.service.runtime import Runtime
from qorqut.transport.auth import Authentication
from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.storage.database import Database

from qorqut.expert_agents import access, classes, credentials, service
from qorqut.expert_agents import runtime as runtime_module
from qorqut.expert_agents.http import ExpertHttp
from qorqut.expert_agents.runtime import ExpertRuntime
from qorqut.expert_agents.store import SessionStore
from qorqut.managed_runtime import options

STAMP = "2026-11-10T12:00:00Z"
CLASS = "business-planner"
ENDPOINT = "http://127.0.0.1:1049"
BASE = "/api/root/expert-agents"
JSON = {"Content-Type": "application/json"}
PROVIDERS = {"providers": [{"id": "claude", "name": "Claude Code", "ready": True},
                           {"id": "codex", "name": "Codex", "ready": False}],
             "default_provider": "claude"}
DEFINITION = {
    "id": CLASS,
    "title": "Business planner",
    "description": "Plans operational work with you and writes the work items for Ordubashy.",
    "tools": {"operational": "read", "context": "read", "web": "full", "groups": [], "add": [], "remove": []},
}
INSTRUCTIONS = ("# Who you are\n\nYou are a business planner. Keep everything in {work folder}.\n\n"
                "{missing tools note, only when the class names tools this installation does not have}\n")
MESSAGE_HOOK = "Before you answer: update the summary in SESSION.md.\n\n{only while the session has no name}\n"
TURN_FINISHED = "2026-01-01T00:00:00.000Z"


def read(name):
    return OperationDescriptor(name, schema({}), effect_kind="read", supports_signoff=False,
                               scope_kinds=frozenset({"project"}), read=lambda context, arguments, options, uow: {})


def tool(name):
    return {"canonical_operation": name, "available": True, "effective_mode": "allow"}


class Resolver:
    """The coordinator's effective tool list, as the agent configuration resolver answers it."""

    def __init__(self, tools):
        self.tools = [tool(name) for name in tools]

    def resolve_agent_config(self, principal, *, include_preparation=True):
        return SimpleNamespace(data={"tools": list(self.tools)})


class FakeClient:
    """The host client's surface the runtime uses, with the event pages the test queues."""

    def __init__(self, on_close=None):
        self.status_reply, self.event_pages = {}, []
        self.sent, self.closed, self.on_close = [], False, on_close

    def status(self):
        return dict(self.status_reply)

    def events(self, since=0):
        page = self.event_pages.pop(0) if self.event_pages else {"events": [], "next": since, "seq": since}
        return page

    def send(self, text, message_uuid, steer=False):
        self.sent.append((text, message_uuid, steer))
        return {"status": "ok", "mode": "started", "turn_started": True, "duplicate": False}

    def interrupt(self):
        return {"status": "ok", "sent": True}

    def close(self, mode="graceful"):
        self.closed = True
        if self.on_close is not None:
            self.on_close()
        return {"status": "ok"}


class FakeHost:
    def __init__(self, agent_id, instance, client):
        self.agent_id, self.instance, self.state = agent_id, instance, "ready"
        self.held = client

    def client(self):
        return self.held


class FakeLauncher:
    """The launcher module's functions the runtime uses, over a dict keyed by the state folder's name."""

    def __init__(self):
        self.hosts, self.specs = {}, []

    def inspect_host(self, state_dir):
        host = self.hosts.get(Path(state_dir).name)
        return SimpleNamespace(status="running" if host is not None else "absent", reason="", host=host)

    def start_host(self, state_dir, spec, timeout=None):
        name = Path(state_dir).name
        self.specs.append(dict(spec))
        if name not in self.hosts:
            client = FakeClient(on_close=lambda: self.hosts.pop(name, None))
            self.hosts[name] = FakeHost(name, "instance-%d" % len(self.specs), client)
        return self.hosts[name]


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class Fixture(unittest.TestCase):
    """The real parts of the expert sessions, built together once per test."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.base = Path(holder.name).resolve()
        (self.base / "instance").mkdir()
        (self.base / "app").mkdir()
        self.paths = InstancePaths(self.base / "instance", {"app": self.base / "app"})
        self.classes_root = self.paths.expert_agents
        self.write_class()
        self.db = Database(self.paths.database, assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.coordinator = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            for identity, kind, name in ((self.owner, "human", "Owner"), (self.coordinator, "agent", "Ordubashy")):
                uow.repository("principals").insert(dict(id=identity, kind=kind, display_name=name, active=1))
            uow.repository("installation").insert(dict(id="service", installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.coordinator,
                created_at=STAMP, updated_at=STAMP))
            uow.repository("agent_profiles", project_id=None).insert(dict(
                agent_id=self.coordinator, principal_id=self.coordinator, name="ordubashy",
                workspace=str(self.base / "ordubashy"), status="active", created_at=STAMP, updated_at=STAMP,
                profile_json={"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"},
                              "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}))
        self.registry = OperationRegistry(())
        for name in ("operations_describe", "tasks_list", "context_home"):
            self.registry.register(read(name))
        self.application = Application(self.db, self.registry)
        self.resolver = Resolver(("operations_describe", "tasks_list", "context_home"))
        self.authentication = Authentication(self.db, self.paths)
        self.launcher = FakeLauncher()
        self.store = SessionStore(self.classes_root)
        self.runtime = ExpertRuntime(
            operations_root=self.paths.operations, runtime_root=self.paths.expert_agents_runtime, store=self.store,
            classes_root=self.classes_root, endpoint=ENDPOINT,
            issue_credential=lambda session_id, class_id: credentials.issue(self.db, session_id, class_id),
            defaults=lambda provider: (None, None), launcher=self.launcher,
            missing_tools=lambda class_def: access.catalog_for(class_def, self.application, self.resolver).missing)
        self.surface = ExpertHttp(store=self.store, runtime=self.runtime, classes_root=self.classes_root,
                                  providers=lambda: PROVIDERS)
        self.surface.interval = 3600            # the tick is driven by the test, not by an interval
        patcher = mock.patch.object(runtime_module, "find_executable", lambda program, env: "/nonexistent/" + program)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.make_client()

    # ----- the pieces a test needs ------------------------------------------------------------------------------------

    def write_class(self):
        """The class folder in the shape of the business planner class: definition, instructions and message hook."""
        folder = self.classes_root / classes.LOADED_CLASSES / CLASS
        folder.mkdir(parents=True)
        (folder / classes.CLASS_FILE).write_text(yaml.safe_dump(DEFINITION, sort_keys=False), encoding="utf-8")
        (folder / classes.INSTRUCTIONS).write_text(INSTRUCTIONS, encoding="utf-8")
        (folder / classes.MESSAGE_HOOK).write_text(MESSAGE_HOOK, encoding="utf-8")

    def make_client(self):
        from qorqut.transport.http import HTTPAPI

        api = HTTPAPI.__new__(HTTPAPI)
        api.runtime = SimpleNamespace(database=self.db, require_authority=lambda: None,
                                      expert_agents=self.surface, paths=self.paths)
        api.authentication = self.authentication
        api.origins = SimpleNamespace(validate=lambda request, mutation=False: None)
        api.statuses, api.owner_routes = {}, {}
        api.route_counters = SimpleNamespace(record=lambda *args, **options: None)

        async def handler(request):
            return await api(request)
        self.client = TestClient(Starlette(routes=[Route("/api/{path:path}", handler, methods=["GET", "POST"])]))
        self.addCleanup(self.client.close)

    def data(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def get(self, tail):
        return self.client.get(f"{BASE}/{tail}")

    def post(self, tail, body=None):
        content = b"" if body is None else json.dumps(body).encode()
        return self.client.post(f"{BASE}/{tail}", content=content, headers=dict(JSON))

    def host(self, row):
        """The fake host this session's open started, found by the state folder's name (the row's uuid)."""
        return self.launcher.hosts[row["uuid"]]

    def write_session_file(self, work, *, name, summary):
        (work / "SESSION.md").write_text("---\nname: %s\nsummary: %s\n---\n" % (name, summary), encoding="utf-8")

    def finish_turn(self, row, *, seq, ts=TURN_FINISHED):
        self.host(row).held.event_pages.append(
            {"events": [{"type": "turn_finished", "ts": ts}], "next": seq, "seq": seq})
        self.runtime.tick()


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class JoinTest(Fixture):
    """One session through every piece, from creation to archive."""

    def test_the_pieces_run_one_session_from_creation_to_archive(self):
        # The class loader is read through the route: the class the test wrote is what the screen may offer.
        offered = self.data(self.get("classes"))
        self.assertEqual([item["id"] for item in offered["classes"]], [CLASS])
        self.assertEqual((offered["refused"], offered["default_provider"]), ([], "claude"))

        # A new session, created through the owner's own route.
        row = self.data(self.post("sessions", {"class": CLASS}))
        session_id, session_uuid = row["id"], row["uuid"]
        self.assertRegex(session_id, "^[23456789abcdefghjkmnpqrstuvwxyz]{6}$")
        self.assertEqual((row["class"], row["provider"], row["name"], row["name_by"]), (CLASS, "claude", "", None))
        work = self.store.work_folder(session_id)
        self.assertTrue((work / "SESSION.md").is_file())

        # The first message opens the session: the work folder is prepared and a real credential is issued.
        answer = self.data(self.post(f"sessions/{session_id}/chat/messages",
                                     {"text": "Plan the quarter", "idempotency_key": "key-000001"}))
        self.assertTrue(answer["created"])
        self.assertEqual(self.host(row).held.sent, [("Plan the quarter", answer["message_uuid"], True)])
        self.assertEqual(self.launcher.specs[0]["folder"], str(work))
        self.assertEqual(self.launcher.specs[0]["agent_id"], session_uuid)
        self.assertTrue((self.paths.expert_agents_runtime / session_uuid / "session.json").is_file())
        agents = (work / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("You are a business planner.", agents)
        self.assertIn(str(work), agents)
        # The class names no tool this installation lacks, so the missing-tools note is gone.
        self.assertNotIn("tools that this installation does not have", agents)
        server = json.loads((work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]
        self.assertEqual(server["url"], ENDPOINT + "/mcp/expert")
        token = (work / ".expert/credential").read_text()
        self.assertTrue(token)
        # The bearer the open issued is written into both client entries, so the session's first request authorizes.
        self.assertEqual(server["headers"], {"Authorization": "Bearer " + token})
        self.assertNotIn("headersHelper", server)
        codex = tomllib.loads((work / ".codex/config.toml").read_text())["mcp_servers"]["qorqbot"]
        self.assertEqual(codex["http_headers"], {"Authorization": "Bearer " + token})
        self.assertNotIn("http_headers_helper", codex)
        self.assertFalse((work / ".expert/headers").exists())
        hook = json.loads((work / ".claude/settings.local.json").read_text())["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        # Claude's hook uses a POSIX shell (Git Bash on Windows). Check the
        # actual arguments even when the instance path needs shell quoting.
        self.assertEqual(shlex.split(hook["command"])[-5:],
                         ["qorqut.expert_agents.hook", "--session", session_id,
                          "--instance-root", str(self.paths.instance_root)])
        resolved = self.authentication.expert_session("Bearer " + token)
        self.assertEqual((resolved.expert_session_id, resolved.expert_class_id), (session_id, CLASS))

        # The model writes the session's name and summary; a finished turn brings both and the reply mark into the row.
        self.write_session_file(work, name="Quarter plan", summary="The quarter is planned.")
        self.finish_turn(row, seq=1)
        row = self.store.get(session_id)
        self.assertEqual((row["name"], row["name_by"], row["summary"]), ("Quarter plan", "self", "The quarter is planned."))
        self.assertEqual(row["last_reply_at"], TURN_FINISHED)
        listed = self.data(self.get("sessions"))["sessions"]
        self.assertEqual([(item["id"], item["unread"], item["open"]) for item in listed], [(session_id, True, True)])

        # The owner sees the chat: the dot is cleared.
        seen = self.data(self.post(f"sessions/{session_id}/seen"))
        self.assertEqual(seen["seen_at"], self.store.get(session_id)["seen_at"])
        self.assertFalse(self.data(self.get("sessions"))["sessions"][0]["unread"])

        # The owner renames the session; a name the model writes afterwards is not kept anywhere.
        renamed = self.data(self.post(f"sessions/{session_id}", {"name": "The plan"}))
        self.assertEqual((renamed["name"], renamed["name_by"]), ("The plan", "owner"))
        self.write_session_file(work, name="Another plan", summary="The quarter is under way.")
        self.finish_turn(row, seq=2)
        row = self.store.get(session_id)
        self.assertEqual((row["name"], row["name_by"], row["summary"]), ("The plan", "owner", "The quarter is under way."))
        session_file = (work / "SESSION.md").read_text(encoding="utf-8")
        self.assertEqual(yaml.safe_load(session_file.split("---")[1])["name"], "The plan")
        self.assertNotIn("Another plan", session_file)

        # Archive closes the session's host first, and the archived session leaves the list.
        host = self.host(row)
        archived = self.data(self.post(f"sessions/{session_id}/archive"))
        self.assertTrue(archived["archived"])
        self.assertTrue(host.held.closed)
        self.assertEqual(self.launcher.hosts, {})
        self.assertEqual(self.data(self.get("sessions"))["sessions"], [])


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class ServiceBuildTest(Fixture):
    """``service.build`` over the service's real ``Runtime``: one store, one runtime and their owner surface."""

    def test_build_composes_the_roots_the_runtime_and_the_mount_use(self):
        runtime = Runtime(database=self.db, root=self.paths.instance_root, workspace=self.base / "export",
                          registry=self.registry, resolver=self.resolver, policy=None, application=self.application,
                          agents=None, catalog=None, publisher=None, domains=None, file_applier=None, signoffs=None)
        runtime.paths = self.paths
        # The dashboard's first origin is a different address on purpose: a session's client is pointed at the service's
        # advertised endpoint, the same one the managed sessions are given.
        runtime.service_origins = ("http://dashboard.example:1071", "http://localhost:1049")
        surface = service.build(runtime, endpoint=ENDPOINT + "/mcp")
        self.assertIsInstance(surface, ExpertHttp)
        self.assertIsInstance(surface.store, SessionStore)
        self.assertIs(surface.runtime.store, surface.store)
        self.assertEqual(Path(surface.store.root), self.paths.expert_agents)
        self.assertEqual(Path(surface.classes_root), self.paths.expert_agents)
        self.assertEqual(Path(surface.runtime.classes_root), self.paths.expert_agents)
        self.assertEqual(Path(surface.runtime.runtime_root), self.paths.expert_agents_runtime)
        self.assertEqual(Path(surface.runtime.operations_root), self.paths.operations)
        # The address is kept as the service advertises it (either form, with or without /mcp), and the owner-preparation
        # normalisation accepts it.
        self.assertEqual(surface.runtime.endpoint, ENDPOINT + "/mcp")
        self.assertEqual(service_url(surface.runtime.endpoint), ENDPOINT)
        # The client files a session gets name the advertised endpoint, not the dashboard's first origin.
        surface.runtime._launcher_given = self.launcher          # the one stand-in ``build`` cannot take as an argument
        row = surface.store.create(CLASS, "claude")
        surface.runtime.open(row["id"])
        work = surface.store.work_folder(row["id"])
        server = json.loads((work / ".mcp.json").read_text())["mcpServers"]["qorqbot"]
        self.assertEqual(server["url"], ENDPOINT + "/mcp/expert")
        # The built runtime issued this session's bearer and wrote it into the client entry.
        client_bearer = (work / ".expert/credential").read_text()
        self.assertTrue(client_bearer)
        self.assertEqual(server["headers"], {"Authorization": "Bearer " + client_bearer})
        codex = tomllib.loads((work / ".codex/config.toml").read_text())["mcp_servers"]["qorqbot"]
        self.assertEqual(codex["http_headers"], {"Authorization": "Bearer " + client_bearer})
        # Without an endpoint the dashboard's first configured origin is the fallback.
        self.assertEqual(service.build(runtime).runtime.endpoint, "http://dashboard.example:1071")
        # The credential issuer is the service's own database, and the defaults are Ordubashy's role defaults.
        token = surface.runtime.issue_credential("abc234", CLASS)
        resolved = self.authentication.expert_session("Bearer " + token)
        self.assertEqual((resolved.expert_session_id, resolved.expert_class_id), ("abc234", CLASS))
        self.assertEqual(len(surface.runtime.defaults("claude")), 2)
        # The /mcp/expert mount is built with no lookups of its own, so its defaults must read the same roots: the
        # session the built store wrote and the class the built loader reads resolve through it.
        from qorqut.transport.expert_mcp import ExpertSessionCaller
        bearer = "Bearer " + surface.runtime.issue_credential(row["id"], CLASS)
        actor = ExpertSessionCaller(runtime, self.authentication).authenticate(bearer)
        self.assertEqual((actor.expert_session_id, actor.expert_class_id), (row["id"], CLASS))


    def test_the_owners_preferences_reach_an_experts_folder_and_a_change_reaches_it_again(self):
        body = ["Short lists."]
        entry = {"ref": "user-preferences/preferences", "kind": "skill", "path": "SKILL.md",
                 "root_path": "user-preferences/SKILL.md", "revision": "1"}
        catalog = SimpleNamespace(read_entry=lambda ref: {"entry": entry, "body": body[0]})
        self.resolver.agentic_view = SimpleNamespace(change_marker=lambda: body[0], consistent=lambda read: read(),
                                                     layer=SimpleNamespace(catalog=catalog))
        runtime = Runtime(database=self.db, root=self.paths.instance_root, workspace=self.base / "export",
                          registry=self.registry, resolver=self.resolver, policy=None, application=self.application,
                          agents=None, catalog=None, publisher=None, domains=None, file_applier=None, signoffs=None)
        runtime.paths = self.paths
        surface = service.build(runtime, endpoint=ENDPOINT + "/mcp")
        surface.runtime._launcher_given = self.launcher
        row = surface.store.create(CLASS, "claude")
        surface.runtime.open(row["id"])
        work = surface.store.work_folder(row["id"])
        self.assertIn("Short lists.", (work / "AGENTS.md").read_text())
        body[0] = "Long lists."
        surface.runtime.tick()
        self.assertEqual((work / ".expert/preferences.md").read_text(), "Long lists.")


@unittest.skipUnless(SERVICE, "Starlette is not installed")
class DefaultProviderTest(Fixture):
    """The client a new session starts on: Ordubashy's own, unless this installation cannot run it now."""

    def built_surface(self):
        runtime = Runtime(database=self.db, root=self.paths.instance_root, workspace=self.base / "export",
                          registry=self.registry, resolver=self.resolver, policy=None, application=self.application,
                          agents=None, catalog=None, publisher=None, domains=None, file_applier=None, signoffs=None)
        runtime.paths = self.paths
        runtime.service_origins = ("http://dashboard.example:1071",)
        return service.build(runtime, endpoint=ENDPOINT + "/mcp")

    def providers(self, surface, states):
        """The providers answer, with this installation's client status read by the test."""
        ready = lambda client: bool(states.get(client, False))
        with mock.patch.object(options, "ready_function", lambda environ=None, run=None: ready):
            return surface.providers()

    def test_a_client_ordubashy_uses_but_cannot_be_run_is_not_the_default(self):
        # Ordubashy's stored client is Codex; a first install has no Codex, so the screen must not preselect it.
        options.write(self.paths, self.coordinator, client="codex")
        surface = self.built_surface()
        answer = self.providers(surface, {"claude": True, "codex": False})
        self.assertEqual([(item["id"], item["ready"]) for item in answer["providers"]],
                         [("claude", True), ("codex", False)])
        self.assertEqual(answer["default_provider"], "claude")
        # His own client is the default while it can run, and it stays when nothing at all can.
        self.assertEqual(self.providers(surface, {"claude": True, "codex": True})["default_provider"], "codex")
        self.assertEqual(self.providers(surface, {"claude": False, "codex": False})["default_provider"], "codex")


if __name__ == "__main__":
    unittest.main()
