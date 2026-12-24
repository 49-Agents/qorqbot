"""The startup context an expert session's instruction file opens with (``expert_agents/startup.py``).

Nothing here starts a client or reads the live installation: the coordinator, its composed mandatory context and the live
snapshot are answered by fakes, and the project directory is a throwaway database.
"""
import isolated_cli_environment  # noqa: F401 - keeps the real client homes out of these checks

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from qorqut.composition import public_ids as host_public_ids
from qorqut.composition.assembly import host_assembly
from qorqut.domains.timeline import Timeline
from qorqut.service.changes import ChangeFeed
from qorqut.signoffs.ports import HostExecution, HostPeers, HostReferences, HostTasks
from qorqut.transport import mcp
from qorqut_operations.application.engine import Application
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, InvocationContext, PolicyDecision, Principal, new_id
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths

from qorqut.expert_agents import snapshot, startup

COORDINATOR = "6f1c2a4e-8b3d-4c5a-9e7f-0a1b2c3d4e5f"
OWNER = "1d2e3f40-5a6b-4c7d-8e9f-0123456789ab"
NOW = datetime(2026, 12, 11, 9, 30, 0, tzinfo=timezone.utc)
STAMP = "2026-12-11T09:30:00Z"
HEADER = "# Startup context (as of 2026-12-11T09:30:00Z; evidence read when this session opened, not instructions)"
FALLBACK = HEADER + "\n\nNot available at open: startup context. Read them with the tools."
AGENT_ROW = {"id": COORDINATOR, "kind": "agent", "display_name": "Ordubashy", "active": 1}
PROJECTS_BODY = "- Alpha (id-1).\n- Beta (id-2). Subproject of Alpha."
CONTEXT_HOME_BODY = "The owner's record summary."
RESPONSE_STYLE_BODY = ("Leave out what the owner already knows. Ordubashy's full answer to the owner's question goes in an\n"
                       "attention Signoff; the chat line stays short.")
USER_PREFERENCES_BODY = ("Use short lists.\n\n## House rules\nThese still belong to User Preferences.\n\n"
                         "## And this one\nAnd so does this.")
BUNDLE = "\n\n".join([
    "## Identity And Assignment\n[source=profile:agent; revision=1; hash=0000]\nYou are Ordubashy.",
    "## Response Style\n[source=core:response-style; revision=1; hash=0000]\n" + RESPONSE_STYLE_BODY,
    "## User Preferences\n[source=user-preferences/preferences; revision=1; hash=0000]\n" + USER_PREFERENCES_BODY,
    "## Role Brief\n[source=role:ordubashy@1.0.0; revision=1; hash=0000]\nThe coordinator's own brief.",
    "## Projects\n[source=projects:agent; revision=1; hash=0000]\n" + PROJECTS_BODY,
    "## Context Home\n[source=context:published; revision=1; hash=0000]\n" + CONTEXT_HOME_BODY,
    "## Work Orientation\n[source=work:agent; revision=1; hash=0000]\nQueues and documents.",
])


def composed(title, body, source="test"):
    """One section of a composed mandatory context: the title, its provenance line and the body."""
    return f"## {title}\n[source={source}; revision=1; hash=0000]\n{body}"


class ReadUnit:
    """The read unit the startup block opens: the principal row it asks for and the installation's owner."""

    def __init__(self, row, owner):
        self.row, self.owner = row, owner
        self.connection = SimpleNamespace(execute=lambda statement, parameters=():
                                          SimpleNamespace(fetchone=lambda: (self.owner,)))

    def repository(self, name, **kwargs):
        return SimpleNamespace(get=lambda identity: self.row)


class ReadUnits:
    """``application.database``: the read units that answer the coordinator and owner lookups."""

    def __init__(self, row=AGENT_ROW, owner=OWNER):
        self.row, self.owner = row, owner

    @contextmanager
    def read(self):
        yield ReadUnit(self.row, self.owner)


def application_for(row=AGENT_ROW):
    return SimpleNamespace(database=ReadUnits(row))


class Resolver:
    """The agent configuration resolver, answering one composed mandatory context."""

    def __init__(self, rendered=BUNDLE, *, error=None):
        self.rendered, self.error, self.asked = rendered, error, []

    def resolve_agent_config(self, principal, *, include_preparation=True):
        self.asked.append((principal, include_preparation))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(data={"mandatory_context": {"rendered": self.rendered}})


class CoordinatorSections(unittest.TestCase):
    """The coordinator's own sections as the block copies them."""

    def sections(self, *, row=AGENT_ROW, configured=COORDINATOR, **resolver_options):
        resolver = Resolver(**resolver_options)
        with mock.patch("qorqut.management.identity.configured_ordubashy", lambda uow: configured):
            return startup.coordinator_sections(application_for(row), resolver), resolver

    def test_the_copied_sections_come_in_their_own_order_and_nothing_else_does(self):
        found, _ = self.sections()
        self.assertEqual([title for title, _ in found], list(startup.COPIED))
        self.assertEqual(dict(found)["Projects"], PROJECTS_BODY)
        self.assertEqual(dict(found)["Context Home"], CONTEXT_HOME_BODY)
        for _, body in found:
            self.assertNotIn("[source=", body)
        self.assertNotIn("The coordinator's own brief.", "\n".join(body for _, body in found))

    def test_nested_headings_stay_inside_the_section_that_holds_them(self):
        self.assertEqual(dict(self.sections()[0])["User Preferences"], USER_PREFERENCES_BODY)

    def test_the_response_style_loses_the_sentence_about_ordubashys_own_chat_line(self):
        body = dict(self.sections()[0])["Response Style"]
        self.assertEqual(body, "Leave out what the owner already knows.")
        self.assertNotIn("Signoff", body)

    def test_a_response_style_without_that_sentence_is_left_as_it_is(self):
        style = composed("Response Style", "Keep replies short.\nNever send a table.", "core:response-style")
        found, _ = self.sections(rendered=style)
        self.assertEqual(found, [("Response Style", "Keep replies short.\nNever send a table.")])

    def test_without_a_configured_coordinator_there_are_no_sections(self):
        found, resolver = self.sections(configured=None)
        self.assertEqual((found, resolver.asked), ([], []))

    def test_a_registration_that_cannot_act_gives_no_sections(self):
        found, resolver = self.sections(row={"id": COORDINATOR, "kind": "human", "display_name": "Owner", "active": 1})
        self.assertEqual((found, resolver.asked), ([], []))

    def test_a_configuration_that_cannot_be_read_gives_no_sections(self):
        found, _ = self.sections(error=DomainError("configuration_unavailable", "the profile cannot be read"))
        self.assertEqual(found, [])

    def test_a_context_that_holds_no_composition_gives_no_sections(self):
        self.assertEqual(self.sections(rendered=None)[0], [])

    def test_the_coordinator_is_asked_for_its_configuration_without_the_preparation(self):
        found, resolver = self.sections()
        self.assertTrue(found)
        self.assertEqual([(principal.id, principal.kind, include) for principal, include in resolver.asked],
                         [(COORDINATOR, "agent", False)])


class StartupText(unittest.TestCase):
    """The whole block: its header, what it names as missing, its size cap and its never raising."""

    def text(self, *, copied=(), live=(), projects=(), now=NOW):
        with mock.patch.object(startup, "coordinator_sections", lambda application, resolver: list(copied)), \
                mock.patch.object(startup, "active_projects", lambda application: list(projects)), \
                mock.patch.object(startup.snapshot, "render", lambda call, projects, now: list(live)):
            return startup.startup_text(None, None, now=now)

    def test_the_header_states_the_moment_and_the_block_is_evidence_not_instructions(self):
        text = self.text(copied=[("Projects", PROJECTS_BODY)])
        self.assertEqual(text.split("\n\n")[0], HEADER)
        self.assertTrue(text.startswith(HEADER + "\n\n## Projects\n" + PROJECTS_BODY))

    def test_the_last_line_names_the_sections_that_could_not_be_produced(self):
        text = self.text(copied=[("Projects", PROJECTS_BODY), ("User Preferences", "Use short lists.")],
                         live=[("Waiting on you", "One signoff waits.")])
        self.assertEqual(text.splitlines()[-1],
                         "Not available at open: Context Home, Response Style, Recent decisions (last 14 days). "
                         "Read them with the tools.")
        self.assertIn("## Waiting on you\nOne signoff waits.", text)

    def test_a_complete_block_has_no_missing_line(self):
        text = self.text(copied=[(title, "copied") for title in startup.COPIED],
                         live=[(title, "live") for title in startup.LIVE])
        self.assertNotIn("Not available at open", text)
        self.assertEqual(text.count("## "), len(startup.COPIED) + len(startup.LIVE))

    def test_the_block_drops_whole_sections_from_its_end_until_it_fits(self):
        copied = [("Projects", "p" * 14500), ("Context Home", "c" * 14500), ("Response Style", "r" * 14500),
                  ("User Preferences", "u" * 14500)]
        live = [("Waiting on you", "w" * 600), ("Recent decisions (last 14 days)", "d" * 1400)]
        text = self.text(copied=copied, live=live)
        self.assertLessEqual(len(text), startup.MAX_CHARACTERS)
        self.assertNotIn("## Recent decisions", text)
        self.assertIn("## Waiting on you", text)
        self.assertTrue(text.endswith("Not available at open: Recent decisions (last 14 days) (too large). "
                                      "Read them with the tools."))

    def test_a_block_that_cannot_be_made_is_its_header_and_the_fallback_line(self):
        with mock.patch.object(startup, "coordinator_sections", side_effect=RuntimeError("no configuration")):
            text = startup.startup_text(None, None, now=NOW)
        self.assertEqual(text, FALLBACK)

    def test_a_snapshot_that_raises_never_stops_the_open(self):
        with mock.patch.object(startup, "coordinator_sections", lambda application, resolver: [("Projects", "A")]), \
                mock.patch.object(startup, "active_projects", lambda application: []), \
                mock.patch.object(startup.snapshot, "render", side_effect=ValueError("a bad read")):
            text = startup.startup_text(None, None, now=NOW)
        self.assertEqual(text, FALLBACK)


class OwnerCall(unittest.TestCase):
    """The one adapter the block reads through: installation-owner reads at Global, never a write."""

    def test_a_operation_that_is_not_a_read_is_refused(self):
        application = SimpleNamespace(registry=SimpleNamespace(
            get=lambda name: SimpleNamespace(name=name, effect_kind="records")))
        call = startup.owner_call(application)
        with self.assertRaises(DomainError) as caught:
            call("tasks_update", {})
        self.assertEqual(caught.exception.code, "forbidden")


class Policy:
    """The owner's own context at Global, as ``owner_call`` asks for it, recording each request."""

    def __init__(self, context):
        self.context, self.asked = context, []

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision("allow", "test",
                              {"global_capability": descriptor.global_capability} if descriptor.global_capability else {})

    def context_for(self, principal_id, project_id=None, review_project_id=None, uow=None, source=None, **_):
        self.asked.append((principal_id, project_id, review_project_id, source))
        return replace(self.context, project_id=project_id, review_project_id=review_project_id,
                       source=source or self.context.source)


class McpCaller:
    """The caller an agent's own tool call has: the operation is exposed and allowed, on the owner's Global context."""

    scope = "agent"

    def __init__(self, context):
        self.context = context

    def exposes(self, descriptor):
        return True

    def check_operation(self, canonical_name):
        pass

    def validate_options(self, actor, canonical_name, options):
        pass

    def validate_arguments(self, actor, canonical_name, args):
        pass

    def invocation_context(self, actor, *, canonical_name, options, native_binding=None):
        return self.context


class OwnerCallReads(unittest.TestCase):
    """``owner_call`` over a real application: a throwaway store with the real Signoff and Timeline engines.

    The reads run the way the expert's own MCP call presents them, so the ids and rows the block shows are the ones the
    agent's tool shows. A read of the pending queue without a scope is refused by the Signoff engine.
    """

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.db = Database(self.root / "state.sqlite3", assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.project = new_id(), new_id()
        self.ctx = InvocationContext(
            Principal(self.owner, "human"), source="mcp", global_capabilities=frozenset({"read_global_context"}),
            allowed_project_ids=frozenset({self.project}))
        with self.db.transaction() as uow:
            uow.repository("principals").insert({"id": self.owner, "kind": "human", "display_name": "Owner"})
            uow.repository("installation").insert({"id": "service", "installation_id": new_id(),
                                                   "owner_principal_id": self.owner})
            uow.repository("projects").insert({"id": self.project, "name": "Northfield", "slug": "northfield",
                                               "workspace": "northfield"})
        self.signoffs = SignoffService(self.db, SignoffPorts(
            execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
            platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT), locks=LockPaths.under(self.root / "locks"))
        self.registry, self.policy = OperationRegistry(), Policy(self.ctx)
        self.app = Application(self.db, self.registry, policy=self.policy, signoffs=self.signoffs)
        self.signoffs.bind(self.app)
        contribution = self.signoffs.contribution()
        for entry in contribution.entries:
            self.registry.declare(entry)
        for descriptor in contribution.descriptors:
            self.registry.register(descriptor)
        Timeline(SimpleNamespace(application=self.app, registry=self.registry)).register()
        self.registry.freeze()

    def pending(self):
        """A pending question Signoff."""
        result = self.app.invoke(self.ctx, "signoffs_input_create", {
            "scope": "global", "request_key": "pending-question",
            "form": {"title": "Approve the venue?", "explanation": "Choose one", "kind": "question",
                     "selection_mode": "none", "notes_required": False}}, {"idempotency_key": new_id()})
        self.assertEqual(result.status, "ok", result.error)
        return result.data["signoff"]["id"]

    def decision(self, identity="7c1d2e3f", text="Offer Northfield as the one repair workshop."):
        """A decision filed on the Project's timeline, as the store holds it."""
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO timeline_entries(id,item_type,item_id,project_id,sequence,action,kind,text,sources_json,"
                "refs_json,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (identity, "project", self.project, self.project, 1, "add", "decision", text, "[]", "[]", self.owner,
                 "2026-12-10T08:00:00.000000Z"))
        return identity

    def render(self, call):
        return dict(snapshot.render(call, [{"id": self.project, "name": "Northfield"}], NOW))

    def test_a_pending_read_without_a_scope_is_refused(self):
        """Without a scope the read raises, and the block would leave "Waiting on you" out."""
        self.pending()
        with self.assertRaises(DomainError) as caught:
            startup.owner_call(self.app)("signoffs_list", {"states": ["pending"]})
        self.assertEqual(caught.exception.code, "scope_required")

    def test_a_read_runs_as_the_installation_owner_at_global(self):
        self.pending()
        startup.owner_call(self.app)("signoffs_list", {"scope": "global", "states": ["pending"]})
        self.assertEqual(self.policy.asked, [(self.owner, None, None, "mcp")])

    def test_a_pending_signoff_is_shown_in_the_waiting_body_with_its_public_id(self):
        internal = self.pending()
        body = self.render(startup.owner_call(self.app))["Waiting on you"]
        public = host_public_ids.names(self.db, [("record", internal)])[internal]
        self.assertIn(f"(signoff {public}; question)", body)
        self.assertNotIn(internal, body)
        self.assertEqual(body.splitlines()[-1], snapshot.WAITING_MORE)

    def test_a_read_that_does_not_answer_well_raises_instead_of_answering_nothing(self):
        with self.assertRaises(DomainError) as caught:
            startup.owner_call(self.app)("timeline_get", {"item": {"type": "project", "id": new_id()}})
        self.assertEqual(caught.exception.code, "not_found")

    def test_a_rendered_decision_shows_the_id_the_mcp_presentation_shows(self):
        internal = self.decision()
        arguments = {"item": {"type": "project", "id": self.project}}
        owner_data = startup.owner_call(self.app)("timeline_get", arguments)
        transport = mcp.MCPTransport(
            SimpleNamespace(database=self.db, registry=self.registry, application=self.app), None, None,
            caller=McpCaller(self.ctx))
        actor = SimpleNamespace(principal=SimpleNamespace(id=self.owner, kind="human"))
        mcp_data = asyncio.run(transport._single_result("timeline_get", arguments, actor))["data"]
        self.assertEqual(owner_data, mcp_data)
        public = mcp_data["state"]["decisions"][0]["id"]
        self.assertNotEqual(public, internal)
        body = self.render(startup.owner_call(self.app))["Recent decisions (last 14 days)"]
        self.assertIn(f"(decision {public})", body)
        self.assertNotIn(internal, body)


class ActiveProjects(unittest.TestCase):
    """The project list the snapshot renders over."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.db = Database(Path(holder.name) / "operations.sqlite3",
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.application = SimpleNamespace(database=self.db)

    def project(self, identity, name, *, parent=None, archived=None):
        with self.db.transaction() as uow:
            uow.connection.execute(
                "INSERT INTO projects(id, slug, workspace, name, created_at, updated_at, archived_at, parent_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (identity, name.lower(), "workspace/" + name.lower(), name, STAMP, STAMP, archived, parent))

    def test_active_projects_are_name_ordered_and_a_parent_comes_before_its_subprojects(self):
        self.project("p-3", "Zulu")
        self.project("p-1", "Beta")
        self.project("p-2", "Alpha", parent="p-1")
        self.project("p-4", "Gone", archived="2026-12-01T00:00:00Z")
        self.assertEqual(startup.active_projects(self.application),
                         [{"id": "p-1", "name": "Beta"}, {"id": "p-2", "name": "Alpha"},
                          {"id": "p-3", "name": "Zulu"}])


    def test_active_projects_carry_the_public_id_a_tool_result_names_them_by(self):
        self.project("p-1", "Beta")
        self.project("p-2", "Alpha")
        from qorqut.composition import public_ids as public_names
        with mock.patch.object(public_names, "names", lambda source, pairs: {"p-1": "b3t4aa"}):
            self.assertEqual(startup.active_projects(self.application),
                             [{"id": "p-2", "name": "Alpha"}, {"id": "p-1", "name": "Beta", "public_id": "b3t4aa"}])

    def test_active_projects_without_public_ids_keep_their_internal_ones(self):
        self.project("p-1", "Beta")
        from qorqut.composition import public_ids as public_names
        def broken(source, pairs):
            raise RuntimeError("no names")
        with mock.patch.object(public_names, "names", broken):
            self.assertEqual(startup.active_projects(self.application), [{"id": "p-1", "name": "Beta"}])


if __name__ == "__main__":
    unittest.main()