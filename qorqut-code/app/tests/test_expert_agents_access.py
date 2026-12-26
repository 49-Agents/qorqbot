"""The expert read catalog: computed from the coordinator's own tools, never a hand-kept read list."""
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.domains.preferences import Preferences
from qorqut.service.changes import ChangeFeed
from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import schema
from qorqut_operations.application.registry import OperationDescriptor, OperationRegistry
from qorqut_operations.storage.database import Database

from qorqut.expert_agents.access import ALWAYS_PRESENT, COORDINATOR_ONLY, catalog_for

STAMP = "2026-11-10T12:00:00Z"
READS = ("tasks_get", "tasks_list", "context_home", "context_list", "personal_get",
         "relationships_list", "owner_conversation_get", "learnings_review_get")
# The reads whose handlers answer only the configured Ordubashy in person; the coordinator's own list has them, so only the
# catalog's own rule keeps them out of a session.
COORDINATOR_ONLY_READS = ("journal_entries_list", "journal_entry_get", "request_user_input")
WRITE = "tasks_update"
OPERATIONAL = frozenset({"tasks_get", "tasks_list"})
CONTEXT = frozenset({"context_home", "context_list", "personal_get", "relationships_list"})


def read(name):
    return OperationDescriptor(name, schema({}), effect_kind="read", supports_signoff=False,
                               scope_kinds=frozenset({"project"}),
                               read=lambda context, arguments, options, uow: {})


def write(name):
    return OperationDescriptor(name, schema({}), effect_kind="records", supports_signoff=False,
                               prepare=lambda context, arguments, options, uow: None,
                               apply=lambda context, plan, options: {})


def tool(name, *, available=True, mode="allow"):
    return {"canonical_operation": name, "available": available, "effective_mode": mode}


def class_of(*, operational="none", context="none", add=(), remove=(), groups=()):
    return NS(id="business-planner", tools=NS(operational=operational, context=context, add=tuple(add),
                                              remove=tuple(remove), groups=tuple(groups)))


class Resolver:
    """The coordinator's effective tool list, as the agent configuration resolver answers it."""

    def __init__(self, tools):
        self.tools = list(tools)
        self.asked = []

    def resolve_agent_config(self, principal, *, include_preparation=True):
        self.asked.append((principal, include_preparation))
        return NS(data={"tools": self.tools})


class Harness(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / "operations.sqlite3",
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.registry = OperationRegistry(())
        for name in (*READS, *COORDINATOR_ONLY_READS):
            self.registry.register(read(name))
        self.registry.register(write(WRITE))
        self.application = Application(self.db, self.registry)
        self.owner, self.coordinator = str(uuid4()), str(uuid4())
        with self.db.transaction() as uow:
            uow.repository("principals").insert(dict(id=self.owner, kind="human", display_name="Owner", active=1))
            uow.repository("principals").insert(dict(id=self.coordinator, kind="agent", display_name="Ordubashy", active=1))
            uow.repository("installation").insert(dict(id="service", installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.coordinator,
                created_at=STAMP, updated_at=STAMP))
            uow.repository("agent_profiles", project_id=None).insert(dict(
                agent_id=self.coordinator, principal_id=self.coordinator, name="ordubashy",
                workspace=str(Path(temporary.name) / "ordubashy"), status="active", created_at=STAMP, updated_at=STAMP,
                profile_json={"name": "ordubashy", "status": "active", "role": {"id": "ordubashy"},
                              "scope": {"kind": "ecosystem", "global_capabilities": ["read_global_context"]}}))
        # The write is available and allowed to the coordinator on purpose: the catalog must never take it. The
        # coordinator-only reads are in his own list too, so only the catalog's own rule keeps them out.
        self.resolver = Resolver([tool(name) for name in (*OPERATIONAL, *CONTEXT, WRITE, *COORDINATOR_ONLY_READS,
                                                          "preferences_list")]
                                 + [tool("owner_conversation_get", available=False), tool("learnings_review_get", mode="deny")])
        Preferences(self.resolver).register(self.registry)

    def catalog(self, **class_args):
        return catalog_for(class_of(**class_args), self.application, self.resolver)

    def test_an_operational_read_grants_the_coordinators_operational_reads_only(self):
        found = self.catalog(operational="read")
        self.assertEqual(found.names, OPERATIONAL | {ALWAYS_PRESENT})
        self.assertEqual(found.missing, ())

    def test_a_context_read_grants_the_published_context_reads_only(self):
        found = self.catalog(context="read")
        self.assertEqual(found.names, CONTEXT | {ALWAYS_PRESENT})

    def test_a_class_with_no_layers_is_offered_only_the_describe_tool(self):
        self.assertEqual(self.catalog().names, frozenset({ALWAYS_PRESENT}))

    def test_add_grants_one_read_and_sends_anything_that_is_not_a_read_to_missing(self):
        found = self.catalog(add=("context_home", WRITE, "no_such_tool"))
        self.assertEqual(found.names, frozenset({"context_home", ALWAYS_PRESENT}))
        self.assertEqual(found.missing, (WRITE, "no_such_tool"))

    def test_a_group_name_is_unknown_in_v1_and_goes_to_missing(self):
        found = self.catalog(operational="read", groups=("journal", "tasks"))
        self.assertEqual(found.missing, ("journal", "tasks"))
        self.assertEqual(found.names, OPERATIONAL | {ALWAYS_PRESENT})

    def test_remove_takes_names_out_but_never_the_describe_tool(self):
        found = self.catalog(operational="read", context="read", remove=("tasks_get", ALWAYS_PRESENT))
        self.assertEqual(found.names, (OPERATIONAL - {"tasks_get"}) | CONTEXT | {ALWAYS_PRESENT})

    def test_the_reads_only_ordubashy_in_person_may_call_are_left_out(self):
        # Their handlers refuse every caller but the configured Ordubashy, so a session would only ever see them fail.
        found = self.catalog(operational="read", context="read")
        self.assertTrue(COORDINATOR_ONLY.isdisjoint(found.names))
        self.assertEqual(found.missing, ())
        # A class that names one in its add list is told the installation does not have it for a session.
        added = self.catalog(add=COORDINATOR_ONLY_READS)
        self.assertTrue(COORDINATOR_ONLY.isdisjoint(added.names))
        self.assertEqual(added.missing, COORDINATOR_ONLY_READS)
        self.assertEqual(added.names, frozenset({ALWAYS_PRESENT}))

    def test_no_write_or_unavailable_tool_ever_appears(self):
        for class_args in ({}, {"operational": "read"}, {"context": "read"},
                           {"operational": "read", "context": "read", "add": (WRITE,)}):
            found = self.catalog(**class_args)
            self.assertNotIn(WRITE, found.names, class_args)
            self.assertNotIn("owner_conversation_get", found.names, class_args)
            self.assertNotIn("learnings_review_get", found.names, class_args)

    def test_the_catalog_asks_the_configured_coordinator_and_reads_its_own_tools(self):
        self.catalog(operational="read")
        self.assertEqual([(principal.id, include) for principal, include in self.resolver.asked],
                         [(self.coordinator, False)])

    def test_without_a_configured_coordinator_the_ordubashy_role_policy_stands_in(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE installation SET management_coordinator_id=NULL WHERE id='service'")
        found = self.catalog(operational="read")
        # The role allows a Task read and withholds the Learning Applier's review reads.
        self.assertIn("tasks_get", found.names)
        self.assertNotIn("learnings_review_get", found.names)
        self.assertNotIn("preferences_list", found.names)
        self.assertEqual(self.resolver.asked, [])

    def test_preferences_list_is_excluded_from_expert_layers_and_add(self):
        found = self.catalog(operational="read", context="read")
        self.assertNotIn("preferences_list", found.names)
        self.assertEqual(found.missing, ())
        added = self.catalog(add=("preferences_list",))
        self.assertNotIn("preferences_list", added.names)
        self.assertEqual(added.missing, ("preferences_list",))


if __name__ == "__main__":
    unittest.main()