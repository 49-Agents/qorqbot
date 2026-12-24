"""An Expert class may hold an installed extension's tools: its groups, the class-identity call, and the signoff.

The extension here is a small fake — one read, one change and one change the owner approves first — so nothing of a real
extension is loaded. Nothing starts a client and nothing leaves this machine.
"""

from contextlib import asynccontextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from uuid import uuid4

import httpx
import yaml

from qorqut.composition.assembly import host_assembly
from qorqut.composition.catalog import add_extension_hooks
from qorqut.composition.policy import HOST_POLICY_RULES
from qorqut.extensions import owner_sends_decision
from qorqut.service.changes import ChangeFeed
from qorqut.transport.auth import Authentication, human_global_capabilities
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut.transport.mcp import MCPTransport
from qorqut_operations.application import Application
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, PolicyDecision, Principal, new_id
from qorqut_operations.policy.resolver import PolicyResolver
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths

from qorqut_agentic.util import split_frontmatter

from qorqut.agents.resolver import AgentConfigResolver
from qorqut.composition import locations
from qorqut.expert_agents import classes, credentials, identity
from qorqut.expert_agents import prepare as prepare_module
from qorqut.expert_agents import runtime as runtime_module
from qorqut.expert_agents.store import SessionStore
from qorqut.extension_exports import ExportFolder
from qorqut.file_viewer import files as viewer_files
from qorqut.instance_paths import InstancePaths
from qorqut.expert_agents.access import ALWAYS_PRESENT, GroupSkills, catalog_for, group_grant, group_signal, group_skills
from qorqut.signoffs.ports import (HostExecution, HostPeers, HostReferences, HostTasks, PrivateSignoffVisibility)

STAMP = "2026-11-10T12:00:00Z"
SESSION = "abc234"
CLASS = "demo-class"
EXTENSION = "demo"
READ_TOOL = "demo_read"
WRITE_TOOL = "demo_write"
SIGNOFF_TOOL = "demo_voice_set"
SETUP_TOOL = "demo_key_set"
TASKS_GET = "tasks_get"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
DESCRIPTION = "A small fake extension."


def read_tool(name, *, exposure=("mcp",), owner_only=False, default_mode=None):
    return OperationDescriptor(name, schema({}), effect_kind="read", supports_signoff=False,
                               scope_kinds=frozenset({"global"}), global_capability="read_global_context",
                               exposure=frozenset(exposure), owner_only=owner_only, default_mode=default_mode,
                               read=lambda *args: {})


def change_tool(name, *, signoff=False, exposure=("mcp",), default_mode=None):
    return OperationDescriptor(name, schema({}), effect_kind="records", supports_signoff=signoff,
                               scope_kinds=frozenset({"global"}), global_capability="read_global_context",
                               exposure=frozenset(exposure), default_mode=default_mode,
                               prepare=lambda *args: None, apply=lambda *args: {})


def tool(name, *, available=True, mode="allow"):
    return {"canonical_operation": name, "available": available, "effective_mode": mode}


def class_of(*, operational="none", context="none", add=(), remove=(), groups=(), class_id=CLASS):
    return NS(id=class_id, tools=NS(operational=operational, context=context, add=tuple(add),
                                    remove=tuple(remove), groups=tuple(groups)))


class Extensions:
    """The extension registry as the class reads it: which extension declares a tool, and its status."""

    def __init__(self, names, *, setup=(), installed=True, on=True, status="ready", extra=()):
        self.names, self.setup, self.installed, self.on = tuple(names), tuple(setup), installed, on
        self.status = status
        self.extra = dict(extra)
        self.asked = []

    def extension_of(self, operation):
        return EXTENSION if operation in self.names else None

    def get(self, ext_id, *, connection=None):
        if ext_id in self.extra:
            status = self.extra[ext_id]
            if status is None:
                raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
            return NS(id=ext_id, status=status, folder=None, manifest=NS(setup_tools=()))
        if not self.installed or ext_id != EXTENSION:
            raise DomainError("not_found", f"No extension {ext_id!r} is installed.")
        return NS(id=ext_id, status=self.status, folder=None, manifest=NS(setup_tools=self.setup))

    def in_use(self):
        return self.installed

    def routes_tools(self):
        return True

    def is_on(self, ext_id, agent_id, *, connection=None, role=None):
        self.asked.append((ext_id, agent_id, role))
        return self.on

    def open_setup_tools(self, agent_id, *, connection=None, role=None):
        return frozenset()


class Layer:
    """The agentic layer, as far as the class's skills are read from it: each extension's package skills."""

    def __init__(self, skills=None, problem=None):
        self.skills, self.problem, self.asked = skills or {}, problem, []
        self._bindings, self.extensions = {}, None
        self.layer = NS(catalog=NS(read_entry=lambda ref: {"resources": []}))

    def consistent(self, reader):
        return reader()

    def change_marker(self):
        return (1, 2)

    def extension_skills(self, package, *, selection):
        self.asked.append((package, selection))
        return list(self.skills), self.problem


class Resolver:
    """The coordinator's effective tool list, as the agent configuration resolver answers it."""

    def __init__(self, tools, extensions=None, view=None):
        self.tools, self.extensions, self.view = [tool(name) if isinstance(name, str) else name for name in tools], extensions, view
        self.asked = []

    def resolve_agent_config(self, principal, *, include_preparation=True):
        self.asked.append((principal, include_preparation))
        return NS(data={"tools": list(self.tools)})

    def require_agentic_view(self):
        return self.view


class Store(unittest.IsolatedAsyncioTestCase):
    """A store with the installation owner and the configured Ordubashy, as the catalog reads them."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.db = Database(self.root / "operations.sqlite3", assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.coordinator = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository("principals").insert(dict(id=self.owner, kind="human", display_name="Owner", active=1))
            uow.repository("principals").insert(dict(id=self.coordinator, kind="agent", display_name="Ordubashy", active=1))
            uow.repository("installation").insert(dict(id="service", installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.coordinator,
                created_at=STAMP, updated_at=STAMP))
            uow.repository("agent_profiles", project_id=None).insert(dict(
                agent_id=self.coordinator, principal_id=self.coordinator, name="ordubashy",
                workspace=str(self.root / "ordubashy"), status="active", created_at=STAMP, updated_at=STAMP,
                profile_json={"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"},
                              "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}))


class Catalog(Store):
    """What a class holds through its groups (access)."""

    def setUp(self):
        super().setUp()
        self.registry = OperationRegistry(())
        for name in (READ_TOOL, SETUP_TOOL):
            self.registry.register(read_tool(name))
        self.registry.register(change_tool(WRITE_TOOL, default_mode="allow"))
        self.registry.register(change_tool(SIGNOFF_TOOL, signoff=True, default_mode="signoff"))
        self.registry.register(read_tool(TASKS_GET, exposure=("mcp",)))
        self.registry.register(change_tool("extensions_switch", default_mode="allow"))
        self.application = Application(self.db, self.registry)
        self.extensions = Extensions((READ_TOOL, WRITE_TOOL, SIGNOFF_TOOL, SETUP_TOOL, "extensions_switch"),
                                     setup=(SETUP_TOOL,))
        # Ordubashy's own list holds only TASKS_GET: groups must not depend on his tools or switches.
        self.resolver = Resolver([TASKS_GET], self.extensions)

    def catalog(self, klass):
        return catalog_for(klass, self.application, self.resolver)

    def grant(self, klass):
        return group_grant(klass, self.db, self.registry, self.resolver)

    def test_a_ready_extension_gives_its_tools_even_when_off_for_ordubashy_or_without_a_coordinator(self):
        self.extensions.on = False
        grant = self.grant(class_of(groups=(EXTENSION,)))
        self.assertEqual(grant.tools, {READ_TOOL: "allow", WRITE_TOOL: "allow", SIGNOFF_TOOL: "signoff"})
        self.assertEqual(grant.extensions, (EXTENSION,))
        found = self.catalog(class_of(groups=(EXTENSION,)))
        self.assertEqual(found.names, {READ_TOOL, WRITE_TOOL, SIGNOFF_TOOL, ALWAYS_PRESENT})
        self.assertEqual(found.missing, ())
        self.assertEqual((self.resolver.asked, self.extensions.asked), ([], []))
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        grant_no_coord = self.grant(class_of(groups=(EXTENSION,)))
        self.assertEqual(grant_no_coord.tools, {READ_TOOL: "allow", WRITE_TOOL: "allow", SIGNOFF_TOOL: "signoff"})
        self.assertEqual(self.catalog(class_of(groups=(EXTENSION,))).missing, ())

    def test_the_extensions_setup_and_the_hosts_managing_tools_are_not_a_groups(self):
        # ``setup.tools`` is the coordinator's whatever the extension's status is, so that he can set it up himself; the
        # host's own managing tools are the owner's and the coordinator's alone.
        found = self.catalog(class_of(groups=(EXTENSION,)))
        self.assertNotIn(SETUP_TOOL, found.names)
        self.assertNotIn("extensions_switch", found.names)

    def test_not_installed_or_not_ready_group_goes_to_missing_with_no_tools_and_no_skills(self):
        self.resolver.view = Layer([("qorqut-plugin-video_studio", {"description": "How to make a video."},
                                     {"entry_id": "video_studio"}, {"SKILL.md": b"---\nname: qorqut-plugin-video_studio\n"
                                                                                b"description: How to make a video.\n---\n"})])
        unknown = self.catalog(class_of(groups=("no_such_extension",)))
        self.assertEqual(unknown.missing, ("no_such_extension",))
        self.assertEqual(unknown.names, frozenset({ALWAYS_PRESENT}))
        self.assertEqual(group_skills(class_of(groups=("no_such_extension",)), self.application, self.resolver), {})

        self.extensions.installed = False
        uninstalled = self.catalog(class_of(groups=(EXTENSION,)))
        self.assertEqual(uninstalled.missing, (EXTENSION,))
        self.assertEqual(uninstalled.names, frozenset({ALWAYS_PRESENT}))
        self.assertEqual(self.grant(class_of(groups=(EXTENSION,))).tools, {})
        self.assertEqual(group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver), {})

        self.extensions.installed = True
        self.extensions.status = "not_set_up"
        not_ready = self.catalog(class_of(groups=(EXTENSION,)))
        self.assertEqual(not_ready.missing, (EXTENSION,))
        self.assertEqual(not_ready.names, frozenset({ALWAYS_PRESENT}))
        self.assertEqual(self.grant(class_of(groups=(EXTENSION,))).tools, {})
        self.assertEqual(group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver), {})

    def test_a_skills_only_extension_and_the_groups_skills_work_when_ready(self):
        self.resolver.view = Layer([("qorqut-plugin-video_studio", {"description": "How to make a video."},
                                     {"entry_id": "video_studio"}, {"SKILL.md": b"---\nname: qorqut-plugin-video_studio\n"
                                                                                b"description: How to make a video.\n---\n"})])
        found = group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver)
        self.assertEqual(sorted(found), ["video_studio"])
        self.assertEqual(self.resolver.view.asked, [(EXTENSION, {"package_ids": [EXTENSION], "project_id": None,
                                                                   "work_type": None})])
        # A ready extension with skills and no tools is not missing, and its skills are given.
        self.extensions.extra["skills_only"] = "ready"
        skills_grant = self.grant(class_of(groups=("skills_only",)))
        self.assertEqual((skills_grant.tools, skills_grant.extensions), ({}, ("skills_only",)))
        self.assertEqual(self.catalog(class_of(groups=("skills_only",))).missing, ())
        self.assertEqual(sorted(group_skills(class_of(groups=("skills_only",)), self.application, self.resolver)),
                         ["video_studio"])
        # A package the layer refuses gives no skill, and never stops the session.
        self.resolver.view = Layer([], problem="The skill cannot be used")
        self.assertEqual(group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver), {})
        # A read that fails is not an answer without skills.
        self.resolver.view.extension_skills = mock.Mock(side_effect=DomainError("agentic_unavailable", "Not readable"))
        with self.assertRaises(DomainError):
            group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver)

    def test_group_skills_say_which_owner_rule_each_holds(self):
        rule = b"Ask first."
        view = Layer([("qorqut-plugin-video_studio", {}, {"entry_id": "video_studio"},
                       {"SKILL.md": b"---\nname: qorqut-plugin-video_studio\ndescription: d\n---\nBody\n"})])
        path = "scoped/skills/extension/%s/video_studio.md" % EXTENSION
        view.layer = NS(catalog=NS(
            read_entry=lambda ref: {"resources": [{"path": path, "size": len(rule)}]},
            read_resource=lambda package, path, max_bytes: {"encoding": "utf-8", "content": rule.decode(),
                                                            "sha256": hashlib.sha256(rule).hexdigest()}))
        self.resolver.view = view
        found = group_skills(class_of(groups=(EXTENSION,)), self.application, self.resolver)
        self.assertIn(rule, found["video_studio"]["SKILL.md"])
        self.assertEqual(found.rules, {"video_studio": "sha256:" + hashlib.sha256(rule).hexdigest()})
        signal = group_signal(class_of(groups=(EXTENSION,)), self.application, self.resolver)
        self.assertEqual(signal, ((1, 2), (EXTENSION,), None))
        self.assertEqual(found.signal, signal)
        self.extensions.status = "not_set_up"
        self.assertEqual(group_signal(class_of(groups=(EXTENSION,)), self.application, self.resolver), ((1, 2), (), None))

    def test_a_folder_follows_a_status_that_flips_back_during_the_read_and_the_classs_own_skill(self):
        rule = b"Ask first."
        view = Layer([("qorqut-plugin-send", {}, {"entry_id": "send"},
                       {"SKILL.md": b"---\nname: send\ndescription: Send.\n---\nBody\n"})])
        path = "scoped/skills/extension/%s/send.md" % EXTENSION
        view.layer = NS(catalog=NS(
            read_entry=lambda ref: {"resources": [{"path": path, "size": len(rule)}]},
            read_resource=lambda package, path, max_bytes: {"encoding": "utf-8", "content": rule.decode(),
                                                            "sha256": hashlib.sha256(rule).hexdigest()}))
        self.resolver.view = view
        klass = class_of(groups=(EXTENSION,))
        klass.instructions, klass.skills_dir, klass.revision, klass.tools.web = "Work.", None, "one", "none"
        store = SessionStore(self.root / "expert-agents")
        session_id = store.create(CLASS, "claude")["id"]
        folder = Path(store.work_folder(session_id))
        prepare_module.prepare(folder, klass, endpoint="http://127.0.0.1:1096", session_id=session_id,
                               instance_root=self.root, credential="token-1", extension_skills=GroupSkills())
        flips = [True]

        def skills(class_def):
            # Ready before and after, and not set up exactly while the first read runs.
            self.extensions.status = "not_set_up" if flips and flips.pop() else "ready"
            try:
                return group_skills(class_def, self.application, self.resolver)
            finally:
                self.extensions.status = "ready"

        runtime = runtime_module.ExpertRuntime(
            operations_root=self.root, store=store, classes_root=self.root, endpoint="http://127.0.0.1:1096",
            issue_credential=None, defaults=None, skills=skills,
            skills_signal=lambda class_def: group_signal(class_def, self.application, self.resolver))
        skill = folder / ".claude/skills/send/SKILL.md"

        def rules():
            return json.loads((folder / prepare_module.RULES_SNAPSHOT).read_text())["rules"]

        with mock.patch.object(runtime_module, "load_class", lambda root, class_id: klass):
            runtime.tick()
            self.assertFalse(skill.exists())
            runtime.tick()
            self.assertIn(rule, skill.read_bytes())
            self.assertEqual(rules(), {"send": "sha256:" + hashlib.sha256(rule).hexdigest()})
            own = self.root / "class-skills/send"
            own.mkdir(parents=True)
            (own / "SKILL.md").write_text("---\nname: send\ndescription: Own.\n---\nOwn\n")
            klass.skills_dir, klass.revision = own.parent, "two"
            runtime.tick()
            self.assertIn("Own", skill.read_text())
            self.assertEqual(rules(), {})

    def test_a_disabled_package_gives_no_skill_and_leaves_the_others(self):
        self.extensions.extra["skills_only"] = "ready"
        view = Layer()
        healthy = [("qorqut-plugin-plan", {}, {"entry_id": "plan"}, {"SKILL.md": b"text"})]

        def fail(code, agentic_code):
            def extension_skills(package, *, selection):
                if package == EXTENSION:
                    raise DomainError(code, "No", details={"agentic_code": agentic_code} if agentic_code else {})
                return healthy, None
            view.extension_skills = extension_skills

        self.resolver.view = view
        both = class_of(groups=(EXTENSION, "skills_only"))
        for gone in (("agentic_unavailable", "unavailable"), ("agentic_unavailable", "not_found"),
                     ("agentic_skill_unavailable", None)):
            fail(*gone)
            self.assertEqual(sorted(group_skills(both, self.application, self.resolver)), ["plan"], gone)
        for passing in (("agentic_revision_conflict", None), ("agentic_unavailable", "recovery_required"),
                        ("agentic_unavailable", "lock_timeout"), ("agentic_unavailable", None)):
            fail(*passing)
            with self.assertRaises(DomainError, msg=passing):
                group_skills(both, self.application, self.resolver)

    def test_modes_follow_policy_rules_default_mode_and_undeclared_capabilities(self):
        self.registry.register(change_tool("demo_deny_default", default_mode="deny"))
        self.registry.register(change_tool("demo_ordubashy_send", signoff=True, default_mode="allow"))
        self.registry.register(change_tool("demo_undeclared_signoff", signoff=True))
        self.registry.register(change_tool("demo_undeclared_no_signoff", signoff=False))
        add_extension_hooks(self.registry, policy_rules={
            "demo_ordubashy_send": lambda name, defaults, overrides, registry, *, role_id, scope, resolve: owner_sends_decision(role_id),
        })
        self.extensions.names = (*self.extensions.names, "demo_deny_default", "demo_ordubashy_send",
                                 "demo_undeclared_signoff", "demo_undeclared_no_signoff")
        grant = self.grant(class_of(groups=(EXTENSION,)))
        self.assertEqual(grant.tools, {
            READ_TOOL: "allow",
            WRITE_TOOL: "allow",
            SIGNOFF_TOOL: "signoff",
            "demo_undeclared_signoff": "signoff",
        })

    def test_a_class_without_the_group_is_unchanged(self):
        found = self.catalog(class_of())
        self.assertEqual(found.names, frozenset({ALWAYS_PRESENT}))
        self.assertEqual(found.missing, ())
        # A layer read takes the coordinator's own reads, as it always did; a group's writes stay with the group.
        layers = self.catalog(class_of(operational="read"))
        self.assertIn(TASKS_GET, layers.names)
        self.assertNotIn(WRITE_TOOL, layers.names)
        self.assertNotIn(SIGNOFF_TOOL, layers.names)

    def test_remove_takes_one_name_out_of_a_group(self):
        found = self.catalog(class_of(groups=(EXTENSION,), remove=(WRITE_TOOL,)))
        self.assertEqual(found.names, {READ_TOOL, SIGNOFF_TOOL, ALWAYS_PRESENT})

    def test_a_group_gives_only_the_extensions_tools_offered_over_mcp(self):
        # An owner-only tool is no agent tool at all (the registry refuses one); a tool of another route is no agent's.
        self.registry.register(read_tool("demo_dashboard_read", exposure=("dashboard",)))
        self.extensions.names = (*self.extensions.names, "demo_dashboard_read")
        self.assertNotIn("demo_dashboard_read", self.catalog(class_of(groups=(EXTENSION,))).names)


class Authority:
    """The real Expert branches of ``AgentConfigResolver`` over a store with no loaded class of its own."""

    def __init__(self, runtime):
        self.paths, self.registry, self.database = runtime.paths, runtime.registry, runtime.database
        self.extensions, self.runtime = runtime.extensions, runtime

    def refresh_invocation_context(self, ctx, uow):
        return AgentConfigResolver.refresh_invocation_context(self, ctx, uow)

    def validate_profileless_agent(self, ctx, uow):
        return AgentConfigResolver.validate_profileless_agent(self, ctx, uow)

    def policy_basis(self, ctx, uow):
        if identity.class_for(self.paths.expert_agents, ctx.principal_id):
            return AgentConfigResolver.policy_basis(self, ctx, uow)
        role = "ordubashy" if ctx.principal_id == self.runtime.coordinator.principal_id else "session"
        from qorqut_operations.policy import AgentPolicyBasis
        return AgentPolicyBasis(defaults={}, overrides={}, role={"id": role}, revision=1)

    def operation_available(self, ctx, basis, descriptor, uow):
        return AgentConfigResolver.operation_available(self, ctx, basis, descriptor, uow)

    def plugin_declares(self, *args):
        return False

    def resolve_agent_config(self, principal, **options):
        return NS(data={"tools": list(self.runtime.tools)})

    @staticmethod
    def require_agentic_view():
        return View()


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
    """The managed instruction layer, as the route reads the tool list inside it."""

    @staticmethod
    def read_snapshot():
        return nullcontext()

    @staticmethod
    def tool_instructions():
        return Instructions()


class Delivery:
    """Records any timeline delivery the route might attempt."""

    def __init__(self):
        self.calls = []

    def chain(self, *arguments, **options):
        self.calls.append(("chain", arguments))

    def chain_if_changed(self, *arguments, **options):
        self.calls.append(("chain_if_changed", arguments))


class Mcp(Store):
    """The /mcp/expert route with a class that holds a fake extension's tools through its group."""

    def setUp(self):
        super().setUp()
        self.paths = NS(expert_agents=self.root / "operations/expert-agents", runtime=self.root / "runtime")
        self.registry = OperationRegistry(())
        self.seen = []
        self.registry.register(read_tool("operations_describe"))
        # The session's own messaging tool: no group gives it, and the policy validates every name it judges.
        self.registry.register(change_tool("agents_message_send"))
        self.registry.register(read_tool(READ_TOOL, exposure=("mcp",)))
        self.registry.register(self.write_descriptor(WRITE_TOOL, default_mode="allow"))
        self.registry.register(self.write_descriptor(SIGNOFF_TOOL, signoff=True, default_mode="signoff"))
        self.tools = [tool("operations_describe")]
        self.extensions = Extensions((READ_TOOL, WRITE_TOOL, SIGNOFF_TOOL))
        self.class_def = self.write_class(groups=[EXTENSION])
        self.runtime = NS(database=self.db, registry=self.registry, extensions=self.extensions,
                          paths=self.paths, tools=self.tools,
                          coordinator=NS(principal=NS(id=self.coordinator)))
        self.authority = Authority(self.runtime)
        self.policy = PolicyResolver(self.registry, agent_resolver=self.authority, rules=HOST_POLICY_RULES,
                                     human_global_capabilities=human_global_capabilities)
        self.signoffs = self.signoff_service()
        self.application = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.signoffs.bind(self.application)
        self.application.context_resolver = self.policy.refresh_context
        self.runtime.application, self.runtime.policy = self.application, self.policy
        self.runtime.resolver, self.runtime.require_authority = self.authority, lambda: None
        self.runtime.timeline_delivery = Delivery()
        self.authentication = Authentication(self.db, NS(runtime=self.root / "runtime"))
        self.bearer = "Bearer " + credentials.issue(self.db, SESSION, CLASS)
        self.sessions = {SESSION: {"id": SESSION, "class": CLASS, "archived": False, "name": ""}}
        self.caller = ExpertSessionCaller(self.runtime, self.authentication, session_lookup=self.sessions.get,
                                          class_lookup=self.class_lookup)
        self.transport = MCPTransport(self.runtime, self.authentication, NS(validate=lambda request: None),
                                      caller=self.caller)

    def write_class(self, *, groups, class_id=CLASS):
        """A class folder the shape ``classes.load`` accepts: the identity of a class is its folder's name."""
        root = self.paths.expert_agents / classes.LOADED_CLASSES
        folder = root / class_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / classes.CLASS_FILE).write_text(yaml.safe_dump({
            "id": class_id, "title": "Demo", "description": DESCRIPTION,
            "tools": {"operational": "none", "context": "none", "web": "none", "groups": list(groups),
                      "add": [], "remove": []}}))
        (folder / classes.INSTRUCTIONS).write_text("Demo instructions.\n")
        (folder / classes.MESSAGE_HOOK).write_text("Keep notes.\n")
        return classes.get(self.paths.expert_agents, class_id)

    def class_lookup(self, class_id):
        return classes.get(self.paths.expert_agents, class_id)

    def signoff_service(self):
        """The real Signoff service of this store: the owner approves, and the approved proposal applies as its proposer."""
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
                             platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT,
                             narrowing=PrivateSignoffVisibility({}))
        return SignoffService(self.db, ports, locks=LockPaths.under(self.root / "locks"))

    def write_descriptor(self, name, *, signoff=False, default_mode=None):
        def prepare(context, arguments, options, uow):
            return PlanBuilder(context, name, arguments, f"Write {name}", namespace="global",
                               affected_scope={"kind": "global"}).build()

        def apply(context, plan, uow):
            self.seen.append((plan.operation_name, context.principal_id))
            return {"saved": True}

        return OperationDescriptor(name, schema({"name": {"type": "string"}}, ("name",)), effect_kind="records",
                                   supports_signoff=signoff, scope_kinds=frozenset({"global"}),
                                   global_capability="read_global_context", exposure=frozenset({"mcp"}),
                                   default_mode=default_mode, prepare=prepare, apply=apply)

    # -- the route --------------------------------------------------------------------------------------------------

    async def post(self, client, message, identity=None):
        headers = {**HEADERS, "authorization": self.bearer, **(identity or {})}
        return await client.post("/mcp/expert", content=json.dumps(message), headers=headers)

    @asynccontextmanager
    async def session(self):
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

    def expert_principal(self):
        return identity.principal_id(CLASS)

    def signoff(self, signoff_id, *, dto=False):
        """The stored proposal row, or the proposal as the owner's Signoffs list is given it."""
        with self.db.read() as uow:
            row = uow.repository("signoffs", project_id=None).get(signoff_id)
            return self.signoffs._dto(row, uow) if dto else row

    def decide(self, row, decision, *, feedback=None):
        """The owner's decision on a proposal, as the dashboard makes it."""
        owner = InvocationContext(Principal(self.owner, "human", "Owner"), source="dashboard",
                                  global_capabilities={"read_global_context"}, policy_revision=1)
        return self.signoffs.review(owner, row["id"], decision=decision,
                                    proposal_revision=row["proposal_revision"], payload_hash=row["payload_hash"],
                                    expected_status_revision=row["status_revision"], idempotency_key=new_id(),
                                    feedback=feedback)

    async def test_the_tool_list_holds_the_groups_reads_and_writes(self):
        async with self.session() as post:
            response = await post({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        self.assertEqual(200, response.status_code, response.text)
        listed = sorted(item["name"] for item in response.json()["result"]["tools"])
        self.assertEqual(listed, sorted(["agents_message_send", "operations_describe", READ_TOOL, WRITE_TOOL,
                                         SIGNOFF_TOOL]))

    async def test_a_read_write_and_signoff_tool_each_run_as_the_class_principal(self):
        async with self.session() as post:
            read = self.wire(await post(self.call(READ_TOOL)))
            written = self.wire(await post(self.call(WRITE_TOOL, {"name": "a", "idempotency_key": new_id()})))
            signed = self.wire(await post(self.call(SIGNOFF_TOOL, {"name": "a", "reason": "It was asked for today.",
                                                                    "idempotency_key": new_id()})))
        self.assertEqual(read["status"], "ok", read)
        self.assertEqual(written["status"], "ok", written)
        self.assertEqual([item for item in self.seen], [(WRITE_TOOL, self.expert_principal())])
        # The Signoff tool is staged for the owner under the class's name: the row names the class principal, its agent
        # column stays empty (a class has no agent profile), and the owner reads "Demo (expert)" as the proposer.
        self.assertEqual(signed["status"], "signoff_required", signed)
        row = self.signoff(signed["signoff"]["id"])
        self.assertEqual((row["proposer_principal_id"], row["proposer_agent_id"]), (self.expert_principal(), None))
        self.assertEqual(self.signoff(signed["signoff"]["id"], dto=True)["proposer_display_name"], "Demo (expert)")
        accepted = self.decide(row, "approve")
        self.assertEqual(accepted.status, "accepted", accepted.to_dict())
        self.signoffs.run_one(row["id"])
        self.assertEqual(self.seen[-1], (SIGNOFF_TOOL, self.expert_principal()))
        self.assertEqual(self.signoff(row["id"])["state"], "applied")

    async def test_a_signoff_tool_the_owner_rejects_is_refused_without_a_fault(self):
        async with self.session() as post:
            staged = self.wire(await post(self.call(SIGNOFF_TOOL, {"name": "b", "reason": "It was asked for today.",
                                                                    "idempotency_key": new_id()})))
        row = self.signoff(staged["signoff"]["id"])
        # There is no agent to notify: the proposal's agent column is empty, and the rejection still goes through.
        rejected = self.decide(row, "reject", feedback="Not this one")
        self.assertEqual(rejected.status, "ok", rejected.to_dict())
        self.assertEqual(self.signoff(row["id"])["state"], "rejected")
        self.assertEqual(self.seen, [])

    async def test_a_class_without_the_group_is_refused(self):
        self.write_class(groups=[])
        async with self.session() as post:
            response = await post(self.call(READ_TOOL))
        self.assertTrue(response.json()["result"]["isError"], response.text)
        self.assertEqual(self.wire(response)["error"]["code"], "forbidden")

    async def test_a_group_tool_with_a_project_is_refused(self):
        async with self.session() as post:
            response = await post(self.call(WRITE_TOOL, {"name": "a", "project_id": str(uuid4())}))
        self.assertTrue(response.json()["result"]["isError"], response.text)
        self.assertEqual(self.wire(response)["error"]["code"], "forbidden")

    async def test_a_ready_extension_off_for_ordubashy_or_with_no_coordinator_works(self):
        self.extensions.on = False
        async with self.session() as post:
            read = self.wire(await post(self.call(READ_TOOL)))
            written = self.wire(await post(self.call(WRITE_TOOL, {"name": "a", "idempotency_key": new_id()})))
            with self.db.transaction() as uow:
                uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
            read_no_coord = self.wire(await post(self.call(READ_TOOL)))
        self.assertEqual(read["status"], "ok", read)
        self.assertEqual(written["status"], "ok", written)
        self.assertEqual(read_no_coord["status"], "ok", read_no_coord)
        self.assertEqual(self.extensions.asked, [])

    async def test_a_not_installed_or_not_ready_extension_is_refused(self):
        async with self.session() as post:
            self.extensions.status = "not_set_up"
            response = await post(self.call(READ_TOOL))
            self.extensions.installed = False
            uninstalled = await post(self.call(READ_TOOL))
        self.assertTrue(response.json()["result"]["isError"], response.text)
        self.assertEqual(self.wire(response)["error"]["code"], "forbidden")
        self.assertTrue(uninstalled.json()["result"]["isError"], uninstalled.text)
        self.assertEqual(self.wire(uninstalled)["error"]["code"], "forbidden")
        with self.db.transaction() as uow:
            identity.ensure(self.class_def, uow)
        with self.db.read() as uow:
            ctx = self.policy.context_for(self.expert_principal(), project_id=None, review_project_id=None, uow=uow,
                                          source="mcp")
            basis = NS(role={"id": "expert"})
            descriptor = self.registry.get(READ_TOOL)
            self.assertFalse(self.authority.operation_available(ctx, basis, descriptor, uow))
            self.extensions.installed = True
            self.assertFalse(self.authority.operation_available(ctx, basis, descriptor, uow))
            self.extensions.status = "ready"
            self.assertTrue(self.authority.operation_available(ctx, basis, descriptor, uow))
        self.assertEqual(self.extensions.asked, [])

    def test_the_route_never_offers_an_operation_that_is_no_agent_tool(self):
        self.registry.register(change_tool("demo_dashboard_write", exposure=("dashboard",)))
        self.assertFalse(self.caller.exposes(self.registry.get("demo_dashboard_write")))
        self.assertTrue(self.caller.exposes(self.registry.get(WRITE_TOOL)))


class Export(Store):
    """A file the fake extension saves: it lands in the class's own folder and the owner's viewer opens its link."""

    def setUp(self):
        super().setUp()
        self.paths = InstancePaths(self.root / "instance", {})
        self.exporter = ExportFolder(self.paths, EXTENSION)
        self.write_class()

    def write_class(self, *, class_id=CLASS):
        root = self.paths.expert_agents / classes.LOADED_CLASSES
        folder = root / class_id
        folder.mkdir(parents=True, exist_ok=True)
        (folder / classes.CLASS_FILE).write_text(yaml.safe_dump({
            "id": class_id, "title": "Demo", "description": DESCRIPTION,
            "tools": {"operational": "none", "context": "none", "web": "none", "groups": [EXTENSION],
                      "add": [], "remove": []}}))
        (folder / classes.INSTRUCTIONS).write_text("Demo instructions.\n")
        (folder / classes.MESSAGE_HOOK).write_text("Keep notes.\n")

    def test_an_export_saved_as_the_class_lands_in_the_class_folder_and_its_link_opens_in_the_viewer(self):
        saved = self.exporter.save(identity.principal_id(CLASS), "walkthrough.mp4", b"frames")
        path = f"expert-agents/work/{CLASS}/exports/{EXTENSION}/walkthrough.mp4"
        self.assertEqual(saved["path"], path)
        self.assertEqual(saved["url"], "/files/view?path=" + path)
        self.assertEqual(saved["markdown"], f"[walkthrough.mp4](/files/view?path={path})")
        self.assertEqual((self.paths.operations / path).read_bytes(), b"frames")
        opened = viewer_files.open_regular(self.paths.operations, saved["path"])
        try:
            self.assertEqual(opened.read_preview(100), (b"frames", False))
        finally:
            opened.close()

    def test_the_class_folder_is_what_a_file_argument_is_relative_to(self):
        self.assertEqual(locations.agent_workspace(self.paths, identity.principal_id(CLASS)),
                         self.paths.expert_agents / "work" / CLASS)
        # A registered agent keeps its own workspace.
        agent = str(uuid4())
        self.assertEqual(locations.agent_workspace(self.paths, agent), self.paths.agent_workspace(agent))


class Skills(unittest.TestCase):
    """The skills a session is given: the class's own folder and its groups' extensions, in both client folders."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.work = self.base / "operations/expert-agents/work" / CLASS / SESSION
        self.work.mkdir(parents=True, mode=0o700)
        self.skills_dir = self.base / "classes" / CLASS / classes.SKILLS
        self.skills_dir.mkdir(parents=True)

    def class_def(self):
        return NS(instructions="Demo instructions for {work folder}.\n", message_hook="Keep notes.\n",
                  skills_dir=self.skills_dir if any(self.skills_dir.iterdir()) else None,
                  tools=NS(web="none", operational="none", context="none", groups=(EXTENSION,), add=(), remove=()))

    def prepare(self, extension_skills=None):
        return prepare_module.prepare(self.work, self.class_def(), endpoint="http://127.0.0.1:1096", session_id=SESSION,
                                      instance_root=self.base, credential="token-1", extension_skills=extension_skills)

    def skill(self, name, text):
        folder = self.skills_dir / name
        folder.mkdir()
        (folder / "SKILL.md").write_bytes(text)

    def read(self, name):
        return {directory: (self.work / directory / name / "SKILL.md").read_text()
                for directory in prepare_module.SKILL_FOLDERS
                if (self.work / directory / name / "SKILL.md").is_file()}

    def test_both_client_folders_get_the_extensions_skill_named_as_its_folder(self):
        self.prepare({"video_studio": {"SKILL.md": self.package_skill("qorqut-plugin-video_studio")}})
        found = self.read("video_studio")
        self.assertEqual(sorted(found), [".agents/skills", ".claude/skills"])
        for text in found.values():
            fields, problem = split_frontmatter(text)
            self.assertIsNone(problem)
            self.assertEqual((fields["name"], fields["description"]), ("video_studio", "How to make a video."))
            self.assertNotIn("qorqut-plugin-video_studio", text)
            self.assertIn("Recording a run", text)

    def test_the_classs_own_skills_folder_is_delivered_and_its_resources_with_it(self):
        self.skill("demo-making", self.package_skill("demo-making", description="How to make a demo."))
        (self.skills_dir / "demo-making" / "checklist.md").write_text("one page")
        self.prepare()
        found = self.read("demo-making")
        self.assertEqual(sorted(found), [".agents/skills", ".claude/skills"])
        self.assertIn("How to make a demo.", found[".claude/skills"])
        self.assertEqual((self.work / ".claude/skills/demo-making/checklist.md").read_text(), "one page")
        self.assertEqual((self.work / ".agents/skills/demo-making/checklist.md").read_text(), "one page")

    def test_the_snapshot_names_no_rule_for_a_skill_the_classs_own_replaces(self):
        given = GroupSkills({name: {"SKILL.md": self.package_skill(name)} for name in ("send", "plan")},
                            {"send": "sha256:" + "a" * 64, "plan": "sha256:" + "b" * 64})
        self.skill("send", self.package_skill("send", description="The class's own."))
        self.prepare(given)
        snapshot = json.loads((self.work / prepare_module.RULES_SNAPSHOT).read_text())
        self.assertEqual(snapshot, {"rules": {"plan": "sha256:" + "b" * 64}})

    def test_a_skill_no_longer_granted_is_removed_and_a_foreign_one_is_kept(self):
        self.prepare({"video_studio": {"SKILL.md": self.package_skill("qorqut-plugin-video_studio")}})
        mine = self.work / ".claude/skills/mine"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("the owner's own")
        self.prepare()
        for directory in prepare_module.SKILL_FOLDERS:
            self.assertFalse((self.work / directory / "video_studio").exists(), directory)
        self.assertEqual((mine / "SKILL.md").read_text(), "the owner's own")
        self.assertFalse((self.work / prepare_module.SKILLS_RECORD).exists())

    def test_skills_that_could_not_be_read_stay_until_a_read_lacks_them(self):
        self.prepare({"video_studio": {"SKILL.md": self.package_skill("qorqut-plugin-video_studio")}})
        self.prepare(prepare_module.UNREAD)
        self.assertEqual(sorted(self.read("video_studio")), [".agents/skills", ".claude/skills"])
        self.prepare()
        self.assertEqual(self.read("video_studio"), {})

    def test_a_skill_with_no_usable_front_matter_is_not_written(self):
        self.prepare({"unusable": {"SKILL.md": b"No front matter here\n"}})
        self.assertEqual(self.read("unusable"), {})
        self.assertNotIn(".claude/skills/unusable/SKILL.md", self.prepare({"unusable": {"SKILL.md": b"x"}}))

    @staticmethod
    def package_skill(name, *, description="How to make a video."):
        return ("---\nname: " + name + "\ndescription: " + description + "\nread_for: making one\n---\n\n"
                "# Recording a run\n").encode("utf-8")


if __name__ == "__main__":
    unittest.main()
