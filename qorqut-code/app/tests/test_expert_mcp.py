"""The /mcp/expert route: the class's read catalog on the owner's Global context, and nothing written after a read."""
from contextlib import asynccontextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import secrets
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

import httpx
from starlette.applications import Starlette
from starlette.routing import Route

from qorqut.composition.assembly import host_assembly
from qorqut.composition.policy import HOST_POLICY_RULES
from qorqut.domains.preferences import Preferences
from qorqut.service.changes import ChangeFeed
from qorqut.transport.auth import Authentication, human_global_capabilities
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut.transport.http import HTTPAPI
from qorqut.transport.mcp import MCPTransport
from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.contracts import DomainError
from qorqut_operations.policy.resolver import PolicyResolver
from qorqut_operations.records import public_ids
from qorqut_operations.storage.database import Database

from qorqut.expert_agents import credentials

STAMP = "2026-11-10T12:00:00Z"
SESSION = "abcdef"
CLASS = "business-planner"
GLOBAL_TASK = "global-report"
PROJECT_TASK = "project-plan"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def read(name, *, scope=("project",), global_capability=None, resolve_namespace=None, properties=None,
         required=(), handler=None):
    return OperationDescriptor(name, schema(properties or {}, required), effect_kind="read", supports_signoff=False,
                               scope_kinds=frozenset(scope), global_capability=global_capability,
                               resolve_namespace=resolve_namespace, read=handler or (lambda *args: {}))


def write(name):
    return OperationDescriptor(name, schema({}), effect_kind="records", supports_signoff=False,
                               prepare=lambda context, arguments, options, uow: None,
                               apply=lambda context, plan, options: {})


def tool(name):
    return {"canonical_operation": name, "available": True, "effective_mode": "allow"}


def class_of(operational="read"):
    return NS(id=CLASS, tools=NS(operational=operational, context="none", add=(), remove=(), groups=()))


class Instructions:
    messages = ()

    @staticmethod
    def description(text):
        return text

    @staticmethod
    def metadata(value):
        return value

    @staticmethod
    def runtime_instructions():
        return ""


class View:
    layer = None

    @staticmethod
    def consistent(reader):
        return reader()

    @staticmethod
    def read_snapshot():
        return nullcontext()

    @staticmethod
    def tool_instructions():
        return Instructions()


class Resolver:
    """The coordinator's effective tool list, and the agentic view the tool list is built inside."""

    def __init__(self, tools):
        self.tools = [tool(name) for name in tools]

    def resolve_agent_config(self, principal, *, include_preparation=True):
        return NS(data={"tools": list(self.tools)})

    @staticmethod
    def require_agentic_view():
        return View()


class Delivery:
    """Records any timeline delivery the route might attempt; the owner's reads must never cause one."""

    def __init__(self):
        self.calls = []

    def chain(self, *arguments, **options):
        self.calls.append(("chain", arguments))

    def chain_if_changed(self, *arguments, **options):
        self.calls.append(("chain_if_changed", arguments))


class Harness(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / "operations.sqlite3",
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.coordinator, self.agent_principal = str(uuid4()), str(uuid4()), str(uuid4())
        self.project = str(uuid4())
        with self.db.transaction() as uow:
            for identity, kind, name in ((self.owner, "human", "Owner"), (self.coordinator, "agent", "Ordubashy"),
                                         (self.agent_principal, "agent", "Worker")):
                uow.repository("principals").insert(dict(id=identity, kind=kind, display_name=name, active=1,
                                                         created_at=STAMP, updated_at=STAMP))
            uow.repository("installation").insert(dict(id="service", installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.coordinator,
                created_at=STAMP, updated_at=STAMP))
            uow.repository("projects").insert(dict(id=self.project, slug="alpha", name="Alpha", workspace="alpha",
                                                   created_at=STAMP, updated_at=STAMP))
            uow.repository("agent_profiles", project_id=None).insert(dict(
                agent_id=self.coordinator, principal_id=self.coordinator, name="ordubashy",
                workspace=str(Path(temporary.name) / "ordubashy"), status="active", created_at=STAMP, updated_at=STAMP,
                profile_json={"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"},
                              "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}))
            for task_id, project_id, title in ((GLOBAL_TASK, None, "Global report"), (PROJECT_TASK, self.project, "Plan")):
                uow.connection.execute("INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                    "VALUES(?,?,?,'done',?,'2026-11-01T09:00:00.000000Z','2026-11-01T09:00:00.000000Z')",
                    (project_id, task_id, title, self.owner))
        self.registry = OperationRegistry(())
        self.registry.register(read("operations_describe",
                                    handler=lambda *args: {"names": ["operations_describe"]}))
        self.registry.register(read("tasks_get", scope=("project", "global"), global_capability="read_global_context",
            resolve_namespace=lambda context, arguments: "global",
            properties={"task_id": {"type": "string"}}, required=("task_id",), handler=self.read_global_task))
        self.registry.register(read("tasks_list", handler=self.list_project_tasks))
        self.registry.register(write("tasks_create"))
        self.policy = PolicyResolver(self.registry, rules=HOST_POLICY_RULES,
                                     human_global_capabilities=human_global_capabilities)
        self.application = Application(self.db, self.registry, policy=self.policy)
        self.resolver = Resolver(("operations_describe", "tasks_get", "tasks_list", "preferences_list"))
        Preferences(self.resolver).register(self.registry)
        self.delivery = Delivery()
        self.runtime = NS(database=self.db, registry=self.registry, application=self.application,
                          policy=self.policy, resolver=self.resolver, require_authority=lambda: None,
                          timeline_delivery=self.delivery)
        self.authentication = Authentication(self.db, NS(runtime=Path(temporary.name) / "runtime"))
        self.bearer = "Bearer " + credentials.issue(self.db, SESSION, CLASS)
        self.class_def = class_of()
        self.sessions = {SESSION: {"id": SESSION, "class": CLASS, "archived": False, "name": ""}}
        self.caller = ExpertSessionCaller(self.runtime, self.authentication, session_lookup=self.sessions.get,
                                          class_lookup=self.class_lookup)
        self.transport = MCPTransport(self.runtime, self.authentication, NS(validate=lambda request: None),
                                      caller=self.caller)

    @staticmethod
    def read_global_task(context, arguments, options, uow):
        row = uow.connection.execute("SELECT id, title FROM tasks WHERE project_id IS NULL AND id=?",
                                     (arguments["task_id"],)).fetchone()
        if row is None:
            raise DomainError("not_found", "Task does not exist")
        return {"task": dict(row)}

    @staticmethod
    def list_project_tasks(context, arguments, options, uow):
        rows = uow.connection.execute("SELECT id, title FROM tasks WHERE project_id=? ORDER BY title",
                                      (context.project_id,)).fetchall()
        return {"project_id": context.project_id, "tasks": [dict(row) for row in rows]}

    def class_lookup(self, class_id):
        if class_id != self.class_def.id:
            raise DomainError("not_found", "The class is not installed")
        return self.class_def

    def agent_bearer(self):
        token = secrets.token_urlsafe(32)
        with self.db.transaction() as uow:
            uow.repository("credentials").insert(dict(id=str(uuid4()), principal_id=self.agent_principal,
                token_hash=hashlib.sha256(token.encode()).hexdigest(), metadata_json={},
                created_at=STAMP, updated_at=STAMP))
        return "Bearer " + token

    async def post(self, client, message, credential=None, identity=None):
        headers = {**HEADERS, "authorization": credential or self.bearer, **(identity or {})}
        return await client.post("/mcp/expert", content=json.dumps(message), headers=headers)

    @asynccontextmanager
    async def session(self):
        """An initialized expert MCP session; yields ``post(message)``."""
        async with self.transport.manager.run(), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.transport), base_url="http://test") as client:
            identity = {}

            async def post(message):
                return await self.post(client, message, identity=identity)
            started = await post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
            self.assertEqual(200, started.status_code, started.text)
            identity["mcp-session-id"] = started.headers["mcp-session-id"]
            await post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            yield post

    @staticmethod
    def call(name, arguments=None):
        return {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}}}

    @staticmethod
    def wire(response):
        return json.loads(response.json()["result"]["content"][0]["text"])

    async def test_the_tool_list_is_exactly_the_class_catalog(self):
        async with self.session() as post:
            response = await post({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(sorted(item["name"] for item in response.json()["result"]["tools"]),
                         ["operations_describe", "tasks_get", "tasks_list"])

    async def test_a_write_name_is_refused(self):
        async with self.session() as post:
            response = await post(self.call("tasks_create", {}))
        result = response.json()["result"]
        self.assertTrue(result["isError"], response.text)
        self.assertEqual(self.wire(response)["error"]["code"], "forbidden")

    async def test_a_read_outside_the_class_catalog_is_refused(self):
        self.class_def = class_of(operational="none")
        async with self.session() as post:
            response = await post(self.call("tasks_get", {"task_id": GLOBAL_TASK}))
        self.assertTrue(response.json()["result"]["isError"], response.text)
        self.assertEqual(self.wire(response)["error"]["code"], "forbidden")

    async def test_a_real_global_read_returns_data(self):
        async with self.session() as post:
            response = await post(self.call("tasks_get", {"task_id": GLOBAL_TASK}))
        wire = self.wire(response)
        self.assertEqual(wire["status"], "ok", wire)
        self.assertEqual((wire["data"]["task"]["id"], wire["data"]["task"]["title"]),
                         (GLOBAL_TASK, "Global report"))

    async def test_a_real_project_read_returns_data(self):
        async with self.session() as post:
            response = await post(self.call("tasks_list", {"project_id": self.project}))
        wire = self.wire(response)
        self.assertEqual(wire["status"], "ok", wire)
        # The result names the Project by its public id; the read itself ran inside the selected Project.
        with self.db.read() as uow:
            self.assertEqual(public_ids.resolve(uow.connection, wire["data"]["project_id"])[1], self.project)
        self.assertEqual([(item["id"], item["title"]) for item in wire["data"]["tasks"]],
                         [(PROJECT_TASK, "Plan")])

    async def test_a_tasks_get_writes_no_timeline_delivery(self):
        async with self.session() as post:
            response = await post(self.call("tasks_get", {"task_id": GLOBAL_TASK}))
        self.assertEqual(self.wire(response)["status"], "ok")
        self.assertEqual(self.delivery.calls, [])
        with self.db.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT count(*) FROM timeline_deliveries").fetchone()[0], 0)

    async def test_an_archived_session_is_refused(self):
        self.sessions[SESSION]["archived"] = True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.transport),
                                     base_url="http://test") as client:
            response = await self.post(client, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        self.assertEqual(403, response.status_code, response.text)
        self.assertEqual(response.json()["error"]["code"], "forbidden")

    async def test_an_agent_credential_is_refused(self):
        agent = self.agent_bearer()
        with self.assertRaises(DomainError) as refused:
            self.authentication.expert_session(agent)
        self.assertEqual(refused.exception.code, "unauthenticated")
        with self.assertRaises(DomainError):
            self.caller.authenticate(agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.transport),
                                     base_url="http://test") as client:
            response = await self.post(client, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
                credential=agent)
        self.assertEqual(401, response.status_code, response.text)

    def test_the_expert_credential_is_refused_on_the_other_routes(self):
        for resolve in (self.authentication.agent, self.authentication.owner_session):
            with self.assertRaises(DomainError) as refused:
                resolve(self.bearer)
            self.assertEqual(refused.exception.code, "unauthenticated")

    def test_issuing_again_revokes_the_sessions_earlier_bearer_and_revoke_ends_it(self):
        first = self.bearer
        second = "Bearer " + credentials.issue(self.db, SESSION, CLASS)
        with self.assertRaises(DomainError):
            self.authentication.expert_session(first)
        self.assertEqual(self.authentication.expert_session(second).expert_session_id, SESSION)
        credentials.revoke(self.db, SESSION)
        with self.assertRaises(DomainError):
            self.authentication.expert_session(second)

    def test_a_missing_session_or_class_is_refused(self):
        self.sessions.clear()
        with self.assertRaises(DomainError) as refused:
            self.caller.authenticate(self.bearer)
        self.assertEqual(refused.exception.code, "forbidden")
        self.sessions[SESSION] = {"id": SESSION, "class": CLASS, "archived": False, "name": ""}
        original = self.class_def
        self.class_def = NS(id="other-class", tools=original.tools)
        with self.assertRaises(DomainError) as refused:
            self.caller.authenticate(self.bearer)
        self.assertEqual(refused.exception.code, "forbidden")

    async def test_preferences_list_is_omitted_and_forbidden_on_both_grant_routes(self):
        async with self.session() as post:
            for class_def in (class_of(operational="read"),
                              NS(id=CLASS, tools=NS(operational="none", context="none", add=("preferences_list",),
                                                    remove=(), groups=()))):
                self.class_def = class_def
                listed = await post({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
                self.assertEqual(200, listed.status_code, listed.text)
                self.assertNotIn("preferences_list", [item["name"] for item in listed.json()["result"]["tools"]])
                called = await post(self.call("preferences_list", {}))
                self.assertTrue(called.json()["result"]["isError"], called.text)
                self.assertEqual(self.wire(called)["error"]["code"], "forbidden")

    async def test_http_preferences_list_requires_installation_owner(self):
        other = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository("principals").insert(dict(id=other, kind="human", display_name="Other", active=1,
                                                     created_at=STAMP, updated_at=STAMP))
        selection = NS(error_statuses={}, operation_guards=lambda: {}, routes=lambda: ({}, {}, {}))
        http_runtime = NS(database=self.db, application=self.application, registry=self.registry, policy=self.policy,
                          require_authority=lambda: None, selection=selection)
        origins = NS(validate=lambda request, mutation=False: None)
        api = HTTPAPI(http_runtime, self.authentication, origins)

        async def handle(request):
            return await api(request)

        app = Starlette(routes=[Route("/api/{path:path}", handle, methods=["POST"])])
        agent = self.agent_bearer()
        payload = {"preferences": [], "skills": [],
                   "all": {"path": "user-preferences/SKILL.md", "bytes": 0, "limit": 8192}}
        with mock.patch("qorqut.domains.preferences.rules_status", return_value={"rules": [], "skills": []}), \
                mock.patch("qorqut.domains.preferences._current", return_value=(None, None)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                ok = await client.post("/api/root/operations/preferences_list", json={})
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(ok.json()["data"], payload)

                bad_scope = await client.post("/api/root/operations/preferences_list", json={"scope": "project"})
                self.assertEqual(bad_scope.status_code, 403, bad_scope.text)
                self.assertEqual(bad_scope.json()["error"]["code"], "forbidden")

                for headers in ({"authorization": ""}, {"authorization": agent}, {"authorization": self.bearer}):
                    denied = await client.post("/api/root/operations/preferences_list", json={}, headers=headers)
                    self.assertEqual(denied.status_code, 403, denied.text)
                    self.assertEqual(denied.json()["error"]["code"], "forbidden")

                with mock.patch.object(self.authentication, "installation_owner",
                                       return_value=(NS(id=other, kind="human", display_name="Other"), None, None)):
                    wrong_owner = await client.post("/api/root/operations/preferences_list", json={})
                    self.assertEqual(wrong_owner.status_code, 403, wrong_owner.text)
                    self.assertEqual(wrong_owner.json()["error"]["code"], "forbidden")


if __name__ == "__main__":
    unittest.main()