"""Task-read results answer the next decision by default; full detail stays the canonical record."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import PropertyMock, patch
from uuid import uuid4

from qorqut.composition.assembly import host_assembly
from qorqut.domains.tasks.ports import HostHandovers
from qorqut.service.changes import ChangeFeed
from qorqut.transport import mcp
from qorqut.transport.mcp_presentation import present, split_detail
from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import timestamp
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import InvocationContext, PolicyDecision, Principal
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE
from qorqut_operations.storage.database import Database
from qorqut_operations.tasks.operations import TASK_ENTRIES, TaskOperations

from test_task_change_records import ports

STAMP = "2026-11-10T12:00:00Z"


class HarnessCaller:
    """The transport's caller for whichever agent a test acts as."""
    scope = "agent"

    def __init__(self, contexts):
        self.contexts = contexts

    def exposes(self, descriptor):
        return True

    def check_operation(self, canonical_name):
        pass

    def validate_options(self, actor, canonical_name, options):
        pass

    def validate_arguments(self, actor, canonical_name, args):
        pass

    def identity(self, actor):
        return (actor.principal.id,)

    def invocation_context(self, actor, *, canonical_name, options, native_binding=None):
        return replace(self.contexts[actor.principal.id], project_id=options.project_id,
                       review_project_id=options.review_project_id)


class TaskHarness(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Database(Path(temporary.name) / "operations.sqlite3",
                           assembly=host_assembly(ChangeFeed())).initialize_target()
        self.addCleanup(self.db.close)
        self.owner, self.lead, self.worker = (str(uuid4()) for _ in range(3))
        agents = ((self.lead, "Ordubashy", ORDUBASHY_ROLE), (self.worker, "Scout", LEARNING_APPLIER_ROLE))
        with self.db.transaction() as uow:
            uow.repository("principals").insert(dict(id=self.owner, kind="human", display_name="Owner",
                active=1, created_at=STAMP, updated_at=STAMP))
            for identity, name, role in agents:
                uow.repository("principals").insert(dict(id=identity, kind="agent", display_name=name,
                    active=1, created_at=STAMP, updated_at=STAMP))
                uow.repository("agent_profiles", project_id=None).insert(dict(agent_id=identity, principal_id=identity,
                    name=name.lower(), workspace="/tmp/" + name.lower(),
                    status="active", profile_json={"status": "active", "role": {"id": role}, "scope": {
                        "kind": "ecosystem", "project_id": None, "global_capabilities": ["read_global_context"]}},
                    created_at=STAMP, updated_at=STAMP))
            uow.repository("installation").insert(dict(id="service", installation_id=str(uuid4()),
                owner_principal_id=self.owner, management_coordinator_id=self.lead, created_at=STAMP, updated_at=STAMP))
        self.contexts = {self.owner: InvocationContext(Principal(self.owner, "human"), allowed_project_ids=frozenset(),
                                                       global_capabilities={"read_global_context"}, source="dashboard")}
        for identity, _, _ in agents:
            self.contexts[identity] = InvocationContext(Principal(identity, "agent"), allowed_project_ids=frozenset(),
                global_capabilities={"read_global_context"}, profile_revision=1, source="mcp")
        self.registry = OperationRegistry(TASK_ENTRIES)
        self.app = Application(self.db, self.registry, policy=NS(resolve=lambda *a: PolicyDecision("allow", "test")))
        noop = lambda *a, **k: None
        lookup = NS(resource=noop, resolve=noop, relationship_item=noop, fingerprint=noop)
        items = ItemResolver(self.app, [ItemContribution("test", ("task",), lookup)],
                             candidates=NS(candidates=lambda *a: ()))
        self.tasks = TaskOperations(self.app, items, ports=ports(handovers=HostHandovers()))
        for descriptor in self.tasks.descriptors():
            self.registry.register(descriptor)

    def invoke(self, who, operation, arguments, project=None):
        options = {"idempotency_key": str(uuid4()), **({"project_id": project} if project else {})}
        return self.app.invoke(self.contexts[who], operation, {**arguments, **({} if project else {"scope": "global"})},
                               options)

    def ok(self, result):
        self.assertEqual(result.status, "ok", result.to_dict())
        return result.data["task"]

    def task(self, project, title="Email the founding investors", who=None, **extra):
        return self.ok(self.invoke(who or self.owner, "tasks_create", {"title": title, **extra}, project))


def note(number, *, author="agent-1", name="Harbor", kind="agent", attribution=None, body=None):
    return {"id": f"note-{number}", "body": body or f"note {number}", "author_id": author,
            "created_by_name": name, "recorder_id": author, "recorder_name": name,
            "author_kind": kind, "is_owner": False, "attribution": attribution or {"kind": "self"},
            "created_at": f"2026-12-10T00:00:0{number}Z", "refs": [], "audience": "working",
            "item_type": "task", "item_id": "task-1", "summary": None}


def child(number):
    return {"id": f"task-{number}", "title": f"Child {number}", "status": "open"}


def task(**overrides):
    value = {
        "id": "task-1", "project_id": "project-1", "project_name": "Project", "revision": 7,
        "title": "Make the record say what is true", "status": "working", "work_status": "working",
        "created_by": "agent-1", "created_by_name": "Harbor",
        "input_needed": True, "input_requests": [{"id": "signoff-1", "title": "Choose one"}],
        "input_version": 4, "input_request_missing": False, "due": "2026-12-12",
        "follow_up": "2026-12-13", "snoozed": False, "snoozed_until": "2026-12-11T08:00:00Z",
        "assignee_ids": ["agent-1"],
        "assignees": [{"id": "agent-1", "kind": "agent", "name": "Harbor"}],
        "worker_ids": ["agent-1", "owner-1"],
        "workers": [{"id": "agent-1", "kind": "agent", "display_name": "Harbor", "is_owner": False},
                    {"id": "owner-1", "kind": "human", "display_name": "Robin", "is_owner": True}],
        "blocked_by": ["task-8"], "blockers": [{"id": "task-8", "title": "Needs a key", "status": "open"}],
        "unresolved_blockers": ["task-8"], "blocks": ["task-9"],
        "parent": {"id": "task-0", "title": "Parent", "status": "open"},
        "children": [child(number) for number in range(2, 9)], "children_has_more": False,
        "status_line": "Waiting on the key.", "next_step": "Harbor retries after the owner sends the key.",
        "note_count": 20, "notes_next_cursor": "cursor-1", "notes": [note(number) for number in range(7, 0, -1)],
        "tags": ["billing"], "fields": {"budget": 10}, "kind": "request_to_owner",
        "overview": "Long maintained summary.", "outcomes": [{"id": "outcome-1"}],
        "related_tasks": [{"id": "task-9"}], "stalled": False,
    }
    value.update(overrides)
    return value


class TaskGetPresentationTests(unittest.TestCase):
    def shown(self, value):
        return present("tasks_get", {"status": "ok", "data": {"task": value}}, "compact")["data"]["task"]

    def test_the_decision_fields_survive_and_the_rest_is_full_detail(self):
        shown = self.shown(task())

        for key in ("id", "revision", "project_id", "project_name", "title", "status", "kind", "created_by",
                    "assignee_ids", "workers", "blockers", "unresolved_blockers", "due", "snoozed_until", "status_line", "next_step",
                    "input_needed", "input_requests", "input_version", "input_request_missing", "parent"):
            self.assertIn(key, shown)
        self.assertEqual(shown["assignee_ids"], ["agent-1"])
        self.assertEqual(shown["workers"], [{"id": "agent-1", "kind": "agent", "display_name": "Harbor"},
                                            {"id": "owner-1", "kind": "human", "display_name": "Robin"}])
        for key in ("tags", "fields", "overview", "blocks", "outcomes", "related_tasks", "stalled",
                    "follow_up", "snoozed", "work_status", "assignees", "worker_ids", "blocked_by", "created_by_name"):
            self.assertNotIn(key, shown)

    def test_a_field_that_says_something_of_its_own_stays(self):
        other = {"id": "agent-2", "kind": "agent", "name": "Quay"}
        shown = self.shown(task(work_status="open", assignee_ids=["agent-2"], assignees=[other], created_by="agent-3",
                                created_by_name="Pier", blockers=[]))

        self.assertEqual((shown["work_status"], shown["assignees"], shown["created_by_name"], shown["blocked_by"]),
                         ("open", [other], "Pier", ["task-8"]))
        self.assertNotIn("assignee_ids", shown)

    def test_notes_keep_the_newest_three_and_every_note_holding_the_owner_s_words(self):
        notes = [note(7), note(6), note(5), note(4),
                 note(3, attribution={"kind": "explicit_owner_statement", "statement_text": "Do it today"}),
                 note(2, author="owner-1", name="Robin", kind="human"), note(1)]
        shown = self.shown(task(notes=notes))

        self.assertEqual([item["id"] for item in shown["notes"]], ["note-7", "note-6", "note-5", "note-3", "note-2"])
        self.assertEqual([item["body"] for item in shown["notes"]],
                         ["note 7", "note 6", "note 5", "note 3", "note 2"])
        self.assertEqual(shown["notes"][3]["attribution"]["statement_text"], "Do it today")
        self.assertEqual(shown["notes_omitted"], 2)
        self.assertIn("response_detail=full", shown["notes_omitted_read"])
        self.assertEqual(shown["note_count"], 20)

    def test_two_handover_notes_of_each_author_stay_and_the_older_ones_are_counted(self):
        def handover(number, text, **who):
            return note(number, body="Handoff: " + text, **who)
        notes = [handover(9, "the owner's message of 9 Dec, 10:00 is partly. Unchanged."), note(8), note(7), note(6),
                 handover(5, "unchanged since then"), handover(4, "the draft is in the folder"), handover(3, "an older state"),
                 handover(2, "what the session found", author="session-1", name="Dock"), handover(1, "the first state")]
        handovers = [f"note-{number}" for number in (1, 2, 3, 4, 5, 9)]
        shown = present("tasks_get", {"status": "ok", "data": {"task": task(notes=notes), "handover_notes": handovers}},
                        "compact")["data"]["task"]

        self.assertEqual([item["id"] for item in shown["notes"]], ["note-9", "note-8", "note-7", "note-4", "note-2"])
        self.assertEqual((shown["older_handover_notes"], shown["notes_omitted"]), (3, 1))

    def test_children_are_a_count_and_the_first_five(self):
        shown = self.shown(task())

        self.assertEqual([item["id"] for item in shown["children"]],
                         ["task-2", "task-3", "task-4", "task-5", "task-6"])
        self.assertEqual(shown["children_count"], 7)
        self.assertEqual(shown["children_omitted"], 2)
        self.assertIn("tasks_list", shown["children_read"])

    def test_a_task_without_children_or_notes_does_not_invent_bounds(self):
        shown = self.shown(task(children=[], children_has_more=False, notes=[], note_count=0,
                                notes_next_cursor=None))

        for key in ("children", "children_count", "children_read", "notes_omitted", "notes_omitted_read",
                    "notes_next_cursor"):
            self.assertNotIn(key, shown)
        self.assertEqual(shown["note_count"], 0)

    def test_a_whole_task_in_place_of_a_receipt_keeps_the_handover_index(self):
        # A report whose outcome cannot be found answers with the Task and its notes, not with a receipt.
        value = {"status": "ok", "data": {"task": task(), "handover_notes": ["note-1"]}}

        shown = present("tasks_outcome_report", value, "compact")

        self.assertEqual(shown["data"]["handover_notes"], ["note-1"])

    def test_full_detail_is_the_canonical_task(self):
        value = {"status": "ok", "data": {"task": task()}}

        shown = present("tasks_get", value, "full")

        self.assertIs(shown, value)


class RegisteredTaskCaller(HarnessCaller, mcp.RegisteredAgentCaller):
    """Use the same caller classification as agent Task timeline delivery."""


class TaskReadIntegrationTests(TaskHarness):
    def setUp(self):
        super().setUp()
        runtime = NS(database=self.db, registry=self.registry, application=self.app)
        self.transport = mcp.MCPTransport(runtime, None, None, caller=RegisteredTaskCaller(self.contexts))
        headers = NS(getlist=lambda name: [], get=lambda name, default=None: default)
        request = NS(request=NS(headers=headers, scope={}), meta={})
        patcher = patch.object(type(self.transport.server), "request_context", new_callable=PropertyMock,
                               return_value=request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def agent_read(self, operation, **arguments):
        actor = NS(principal=self.contexts[self.lead].principal)
        result = asyncio.run(self.transport._single_result(operation, arguments, actor))
        self.assertEqual(result["status"], "ok", result)
        return result["data"]

    def commented_task(self):
        made = self.task(None)
        for text in ("First comment", "Second comment", "Third comment"):
            self.ok(self.invoke(self.lead, "tasks_comment", {"task_id": made["id"], "text": text}))
        return made

    def test_agent_task_read_uses_a_pointer_unless_notes_are_requested(self):
        made = self.commented_task()
        expected = {"count": 3, "read_with": "tasks_notes_list",
                    "about": "this Task's conversation, newest page first"}
        for arguments in ({}, {"response_detail": "full"}, {"notes_limit": 0}):
            with self.subTest(arguments=arguments):
                shown = self.agent_read("tasks_get", task_id=made["id"], **arguments)["task"]
                self.assertEqual(shown["notes"], expected)
                self.assertNotIn("notes_next_cursor", shown)
                self.assertNotIn("notes_omitted_read", shown)
                for text in ("First comment", "Second comment", "Third comment"):
                    self.assertNotIn(text, json.dumps(shown))

        requested = self.agent_read("tasks_get", task_id=made["id"], notes_limit=2)["task"]
        self.assertEqual([row["body"] for row in requested["notes"]], ["Third comment", "Second comment"])
        self.assertNotIn("notes_next_cursor", requested)
        self.assertEqual(requested["note_count"], 3)

        empty = self.task(None, title="A Task without comments")
        self.assertEqual(self.agent_read("tasks_get", task_id=empty["id"])["task"]["notes"]["count"], 0)

    def test_a_write_receipt_names_no_older_handover_notes(self):
        made = self.commented_task()
        at = timestamp()
        with self.db.transaction() as uow:
            uow.repository("compactions", project_id=None).insert(dict(id="filing", agent_id=self.lead, reason="context",
                requested_at=at, request_json={}, listed_from=at, listed_until=at, filed_at=at, filing_json={},
                opened_at=None, opened_json=None))

        def comment(text, **more):
            return self.agent_read("tasks_comment", task_id=made["id"], text=text, idempotency_key=text, **more)

        handed = comment("Handoff: the draft is in the folder")
        # The note this call wrote is one of them: the list says so and stays.
        self.assertIn(handed["task"]["note"]["id"], handed["handover_notes"])

        wrote = comment("Sent the draft")
        self.assertNotIn("handover_notes", wrote)
        self.assertEqual((set(wrote["task"]["note"]), wrote["task"]["note_count"]), ({"id"}, 5))
        self.assertIn("handover_notes", comment("Again", response_detail="full"))
        read = self.agent_read("tasks_get", task_id=made["id"], notes_limit=10)["task"]
        self.assertIn("Handoff: the draft is in the folder", [row["body"] for row in read["notes"]])

    def test_only_what_a_filing_wrote_is_a_handover_note(self):
        made = self.commented_task()
        for number in range(1, 5):
            if number == 2:                     # the first note only reads like one: nothing was filed before it
                at = timestamp()
                with self.db.transaction() as uow:
                    uow.repository("compactions", project_id=None).insert(dict(id="filing", agent_id=self.lead, reason="context",
                        requested_at=at, request_json={}, listed_from=at, listed_until=at, filed_at=at, filing_json={},
                        opened_at=None, opened_json=None))
            self.ok(self.invoke(self.lead, "tasks_comment", {"task_id": made["id"], "text": f"Handoff: state {number}"}))

        written = [f"Handoff: state {number}" for number in range(1, 5)]
        def handovers(data):
            return sorted(row["body"] for row in data["notes"] if row["body"].startswith("Handoff"))
        read = self.agent_read("tasks_get", task_id=made["id"], notes_limit=10)["task"]
        self.assertEqual(handovers(read), ["Handoff: state 1", "Handoff: state 3", "Handoff: state 4"])
        self.assertEqual(read["older_handover_notes"], 1)
        full = self.agent_read("tasks_get", task_id=made["id"], notes_limit=10, response_detail="full")
        self.assertEqual(handovers(full["task"]), written)
        self.assertNotIn("handover_notes", full)
        # Who reads the conversation asks for the notes: these reads leave none out.
        for operation in ("tasks_notes_list", "tasks_thread_get"):
            self.assertEqual(handovers(self.agent_read(operation, task_id=made["id"])), written)
        owner = self.invoke(self.owner, "tasks_get", {"task_id": made["id"], "notes_limit": 10}).data
        self.assertEqual(handovers(owner["task"]), written)
        self.assertNotIn("handover_notes", owner)

    def test_owner_dashboard_read_still_gets_notes(self):
        made = self.commented_task()
        owner = self.ok(self.invoke(self.owner, "tasks_get", {"task_id": made["id"], "notes_limit": 10}))
        self.assertEqual([row["body"] for row in owner["notes"]],
                         ["Third comment", "Second comment", "First comment"])
        self.assertEqual(owner["note_count"], 3)
        self.assertIsNone(owner["notes_next_cursor"])

    def test_notes_list_reads_the_newest_page_and_then_older_comments(self):
        made = self.commented_task()
        first = self.agent_read("tasks_notes_list", task_id=made["id"], limit=2)
        self.assertEqual([row["body"] for row in first["notes"]], ["Second comment", "Third comment"])
        self.assertTrue(first["next_cursor"])
        older = self.agent_read("tasks_notes_list", task_id=made["id"], limit=2, cursor=first["next_cursor"])
        self.assertEqual([row["body"] for row in older["notes"]], ["First comment"])
        self.assertFalse(older.get("next_cursor"))

    def test_agent_task_read_hides_settled_outcomes_until_requested(self):
        made = self.task(None)
        flag = mcp.tool_schema(self.registry, "tasks_get")["properties"]["include_settled_outcomes"]
        self.assertEqual(flag, {"type": "boolean", "default": False,
                                "description": "true also lists outcome checks already satisfied or waived"})
        items = []
        for key in ("confirmed", "waived", "open"):
            updated = self.ok(self.invoke(self.lead, "tasks_outcome_add", {
                "task_id": made["id"], "outcome_key": key, "description": "Verify " + key,
                "source_ref": "submission:owner/clause:" + key, "evidence_key": "provider:" + key,
                "evidence_requirement": "Inspect " + key, "next_actor_id": self.worker,
                "next_check_at": "2099-01-01T00:00:00Z"}))
            items.append(next(row for row in updated["outcomes"] if row["outcome_key"] == key))
        for item, decision in zip(items[:2], ("confirm", "waive")):
            self.ok(self.invoke(self.owner, "tasks_outcome_decide", {
                "task_id": made["id"], "outcome_id": item["id"], "expected_outcome_revision": item["revision"],
                "decision": decision, "reason": "Owner decided " + decision}))

        pointer = {"count": 2, "read_with": "tasks_get(task_id, include_settled_outcomes=true)"}
        for arguments in ({}, {"response_detail": "full"}, {"include_settled_outcomes": False}):
            with self.subTest(arguments=arguments):
                shown = self.agent_read("tasks_get", task_id=made["id"], **arguments)["task"]
                self.assertEqual([(row["description"], row["state"]) for row in shown["outcomes"]],
                                 [("Verify open", "open")])
                self.assertEqual(shown["outcomes"][0]["revision"], items[2]["revision"])
                self.assertEqual(shown["outcomes"][0]["evidence_key"], items[2]["evidence_key"])
                self.assertEqual(shown["outcomes_settled"], pointer if "response_detail" in arguments else 2)
        for arguments in ({}, {"response_detail": "full"}):
            with self.subTest(include_settled_outcomes=True, arguments=arguments):
                shown = self.agent_read("tasks_get", task_id=made["id"], include_settled_outcomes=True, **arguments)["task"]
                self.assertEqual({row["state"] for row in shown["outcomes"]}, {"open", "satisfied", "waived"})
                self.assertNotIn("outcomes_settled", shown)
        owner = self.ok(self.invoke(self.owner, "tasks_get", {"task_id": made["id"], "notes_limit": 10}))
        self.assertEqual({row["state"] for row in owner["outcomes"]}, {"open", "satisfied", "waived"})
        owner_false = self.ok(self.invoke(self.owner, "tasks_get", {
            "task_id": made["id"], "notes_limit": 10, "include_settled_outcomes": False}))
        self.assertEqual(owner_false["outcomes"], owner["outcomes"])

        self.ok(self.invoke(self.owner, "tasks_outcome_decide", {
            "task_id": made["id"], "outcome_id": items[2]["id"], "expected_outcome_revision": items[2]["revision"],
            "decision": "waive", "reason": "Owner waived the remaining result"}))
        only_settled = self.agent_read("tasks_get", task_id=made["id"], response_detail="full")["task"]
        self.assertEqual(only_settled["outcomes"], [])
        self.assertEqual(only_settled["outcomes_settled"], {**pointer, "count": 3})

    def test_outcome_report_followup_reads_the_verified_item(self):
        made = self.task(None)
        updated = self.ok(self.invoke(self.lead, "tasks_outcome_add", {
            "task_id": made["id"], "outcome_key": "delivery", "description": "Verify delivery",
            "source_ref": "submission:owner/clause:delivery", "evidence_key": "provider:delivery",
            "evidence_requirement": "Read the delivery receipt", "next_actor_id": self.worker,
            "next_check_at": "2099-01-01T00:00:00Z"}))
        item = updated["outcomes"][0]
        receipt = self.agent_read("tasks_outcome_report", task_id=made["id"], outcome_id=item["id"],
                                  expected_outcome_revision=item["revision"], evidence_key=item["evidence_key"],
                                  reference="Delivery receipt checked", label="verified", idempotency_key=str(uuid4()))
        self.assertEqual(receipt["task"]["outcomes"][0]["state"], "satisfied")
        task = self.agent_read("tasks_get", task_id=made["id"], response_detail="full", include_settled_outcomes=True)["task"]
        self.assertEqual([(row["state"], row["evidence_reference"]) for row in task["outcomes"]],
                         [("satisfied", "Delivery receipt checked")])


class TaskListPresentationTests(unittest.TestCase):
    def test_the_index_row_carries_state_holders_blocking_and_a_bounded_next_step(self):
        value = {"status": "ok", "data": {"tasks": [task(next_step="step " * 40)], "next_cursor": "cursor-2"}}

        shown = present("tasks_list", value, "compact")["data"]
        row = shown["tasks"][0]

        for key in ("id", "project_id", "project_name", "revision", "title", "status", "work_status", "kind",
                    "assignees", "workers", "blocked_by", "unresolved_blockers", "due", "snoozed_until", "next_step"):
            self.assertIn(key, row)
        self.assertEqual(len(row["next_step"]), 120)
        self.assertTrue(row["next_step"].endswith("…"))
        self.assertTrue(row["next_step_truncated"])
        for key in ("input_requests", "fields", "tags", "status_line", "parent", "children", "notes",
                    "note_count", "blockers", "snoozed"):
            self.assertNotIn(key, row)
        self.assertEqual(shown["next_cursor"], "cursor-2")

    def test_a_short_next_step_is_unchanged(self):
        row = present("tasks_list", {"status": "ok", "data": {"tasks": [task(next_step="short")]}},
                      "compact")["data"]["tasks"][0]

        self.assertEqual(row["next_step"], "short")
        self.assertNotIn("next_step_truncated", row)


class TaskOverviewPresentationTests(unittest.TestCase):
    def holders(self, *sizes):
        return {"status": "ok", "data": {"view": "holders", "counts": {"tasks": sum(sizes)},
                "stale_after_days": {"open": 1}, "next_cursor": "cursor-3",
                "holders": [{"holder": {"id": f"agent-{index}", "name": f"H{index}", "kind": "agent"},
                             "counts": {"open": size, "total": size},
                             "tasks": [{"id": f"task-{index}-{position}", "title": "Work", "status": "open",
                                        "revision": 1} for position in range(size)]}
                            for index, size in enumerate(sizes)]}}

    def test_each_holder_keeps_its_counts_and_first_tasks(self):
        shown = present("tasks_overview", self.holders(6, 2), "compact")["data"]

        first, second = shown["holders"]
        self.assertEqual(first["counts"], {"open": 6, "total": 6})
        self.assertEqual([item["id"] for item in first["tasks"]],
                         [f"task-0-{position}" for position in range(5)])
        self.assertEqual(first["tasks_not_shown"], 1)
        self.assertEqual(second["counts"], {"open": 2, "total": 2})
        self.assertEqual(len(second["tasks"]), 2)
        self.assertNotIn("tasks_not_shown", second)
        self.assertEqual(shown["holders_bounded"]["tasks_per_holder"], 5)
        self.assertEqual(shown["holders_bounded"]["tasks_not_shown"], 1)
        self.assertEqual(shown["next_cursor"], "cursor-3")

    def test_the_assigned_view_is_not_bound(self):
        tasks = [{"id": f"task-{position}", "revision": 1, "title": "Work", "status": "open"}
                 for position in range(8)]
        value = {"status": "ok", "data": {"view": "assigned", "counts": {"active": 8, "snoozed": 0},
                 "assignees": {"owner": "owner-1", "self": "agent-1"}, "next_cursor": None,
                 "scopes": [{"project_id": "project-1", "name": "Project", "active": tasks, "snoozed": []}]}}

        shown = present("tasks_overview", value, "compact")["data"]

        self.assertEqual(shown["scopes"][0]["active"], tasks)
        self.assertNotIn("holders_bounded", shown)


class WorkReviewPresentationTests(unittest.TestCase):
    def review(self):
        def rows(prefix, count):
            return [{"at": f"2026-12-10T00:00:0{position}Z", "id": f"{prefix}-{position}"} for position in range(count)]
        return {"status": "ok", "data": {
            "since": "2026-12-09T00:00:00Z", "until": "2026-12-10T00:00:00Z",
            "carried_out": {"count": 8, "results": {"completed": 8}, "items": rows("sent", 8), "more": 0},
            "tasks": {"created": {"count": 9, "by": [{"id": "agent-1", "name": "Harbor", "count": 9}],
                                  "items": rows("created", 9), "more": 3},
                      "closed": {"count": 0, "by": [], "items": [], "more": 0}},
            "actions": {"count": 5, "by": [], "items": rows("action", 5), "more": 5},
            "signoffs": {"proposed": {"count": 4, "more": 0, "items": rows("proposed", 4)},
                         "decided": {"count": 2, "more": 0, "items": rows("decided", 2)}},
            "owner_facing": {"thread_replies": 0, "notes_for_owner": {"count": 0, "by": []}},
            "standing_now": {"open_work_tasks": 3}}}

    def test_every_list_keeps_its_newest_rows_and_its_counts(self):
        shown = present("work_review_get", self.review(), "compact")["data"]

        # What was carried out is what the review is searched for: it stays whole.
        self.assertEqual(len(shown["carried_out"]["items"]), 8)
        created = shown["tasks"]["created"]
        self.assertEqual(created["count"], 9)
        self.assertEqual(created["by"], [{"id": "agent-1", "name": "Harbor", "count": 9}])
        self.assertEqual(created["more"], 3)
        self.assertEqual([item["id"] for item in created["items"]],
                         ["created-6", "created-7", "created-8"])
        self.assertEqual(created["items_omitted"], 6)
        self.assertEqual([item["id"] for item in shown["actions"]["items"]],
                         ["action-2", "action-3", "action-4"])
        self.assertEqual(shown["actions"]["more"], 5)
        self.assertEqual(len(shown["signoffs"]["proposed"]["items"]), 3)
        self.assertEqual(len(shown["signoffs"]["decided"]["items"]), 2)
        self.assertEqual(shown["items_bounded"]["items_per_list"], 3)
        self.assertEqual(shown["items_bounded"]["items_omitted"], 9)
        self.assertEqual(shown["standing_now"]["open_work_tasks"], 3)

    def test_a_short_review_is_not_marked_bounded(self):
        data = self.review()
        data["data"]["tasks"]["created"]["items"] = data["data"]["tasks"]["created"]["items"][:3]
        data["data"]["actions"]["items"] = data["data"]["actions"]["items"][:2]
        data["data"]["signoffs"] = {"proposed": {"count": 0, "more": 0, "items": []},
                                    "decided": {"count": 0, "more": 0, "items": []}}

        shown = present("work_review_get", data, "compact")["data"]

        self.assertNotIn("items_bounded", shown)
        self.assertNotIn("items_omitted", shown["tasks"]["created"])

    def test_work_review_get_has_full_detail(self):
        arguments, detail = split_detail("work_review_get", {"response_detail": "full"})
        value = self.review()

        self.assertEqual((arguments, detail), ({}, "full"))
        self.assertIs(present("work_review_get", value, "full"), value)


class TaskNotesListPresentationTests(unittest.TestCase):
    def test_a_self_note_keeps_one_identity_and_a_relay_keeps_its_recorder(self):
        notes = [note(1), note(2, author="owner-1", name="Robin", kind="human",
                                  attribution={"kind": "explicit_owner_statement"})]
        notes[1]["recorder_id"], notes[1]["recorder_name"] = "agent-1", "Harbor"

        shown = present("tasks_notes_list", {"status": "ok", "data": {"notes": notes, "next_cursor": None}},
                        "compact")["data"]["notes"]

        self.assertNotIn("recorder_id", shown[0])
        self.assertNotIn("recorder_name", shown[0])
        self.assertEqual(shown[1]["recorder_id"], "agent-1")
        self.assertEqual(shown[1]["recorder_name"], "Harbor")
        self.assertEqual(shown[0]["body"], "note 1")
        self.assertNotIn("attribution", shown[0])
        self.assertEqual(shown[1]["attribution"], {"kind": "explicit_owner_statement"})
        self.assertNotIn("item_type", shown[0])
        self.assertNotIn("item_id", shown[0])


class PresentationPurityTests(unittest.TestCase):
    def test_compaction_never_changes_the_canonical_result(self):
        values = {
            "tasks_get": {"status": "ok", "data": {"task": task()}},
            "tasks_list": {"status": "ok", "data": {"tasks": [task()]}},
            "tasks_overview": {"status": "ok", "data": {"view": "holders", "holders": [
                {"holder": {"id": "agent-1", "name": "Harbor", "kind": "agent"},
                 "counts": {"total": 6}, "tasks": [{"id": f"task-{number}"} for number in range(6)]}]}},
            "work_review_get": {"status": "ok", "data": {"tasks": {"created": {
                "count": 5, "more": 0, "items": [{"id": f"item-{number}"} for number in range(5)]}}}},
            "tasks_notes_list": {"status": "ok", "data": {"notes": [note(1)]}},
        }

        for name, value in values.items():
            with self.subTest(name=name):
                canonical = json.dumps(value, sort_keys=True)
                present(name, value, "compact")
                self.assertEqual(json.dumps(value, sort_keys=True), canonical)


if __name__ == "__main__":
    unittest.main()
