"""A Task write's compact result is a receipt: identity, state, the values this call set, and its own
reported side effects. The whole record stays behind response_detail=full, unchanged."""
import copy
import unittest

from qorqut.transport.mcp_presentation import present, serialize

TASK = {
    "id": "task-a1", "revision": 7, "status": "waiting", "work_status": "waiting",
    "title": "Find two suppliers", "project_id": "project-a", "project_name": "Purchasing",
    "due": "2026-12-20", "snoozed_until": "2026-12-18T09:00:00Z", "snoozed": True,
    "snooze_generation": 2, "assignee_ids": ["agent-a"],
    "assignees": [{"id": "agent-a", "kind": "agent", "name": "Scout"}],
    "worker_ids": ["agent-b"],
    "workers": [{"id": "agent-b", "kind": "agent", "display_name": "Scout Two", "is_owner": False, "name": "scout-two"}],
    "parent": {"id": "task-p9", "title": "Purchasing plan", "status": "open"},
    "blocked_by": ["task-b2"], "blockers": [{"id": "task-b2", "title": "Approve the budget", "status": "open"}],
    "unresolved_blockers": ["task-b2"], "blocks": [],
    "children": [{"id": "task-c3", "title": "Ask Acme for a quote", "status": "open"},
                 {"id": "task-c4", "title": "Ask Bolt for a quote", "status": "open"}],
    "children_has_more": False,
    "notes": [{"id": "note-new", "body": "Quotes requested.", "created_at": "2026-12-12T10:00:00Z"},
              {"id": "note-old", "body": "Started.", "created_at": "2026-12-11T10:00:00Z"}],
    "notes_next_cursor": "older", "note_count": 2,
    "plan": ["Ask both for a quote", "Compare"], "plan_template": None, "queue_rank": 4.5,
    "overview": "Two quotes for the pilot order.", "status_line": "Waiting on the budget.",
    "next_step": "Approve the budget, then send Acme the brief.",
    "tags": ["buying"], "fields": {"quote_count": 0, "note": ""}, "archived": False,
    "closed": False, "paused": True, "stalled": False, "following": True, "follow_reason": "assignee",
    "kind": "ordinary", "task_type": "task", "record_type": None, "customer_kind": None,
    "customer_state": None, "customer_profile": None, "email_conversation_id": None,
    "input_needed": False, "input_requests": [], "input_version": 41, "input_request_missing": False,
    "created_by": "agent-a", "created_by_name": "Scout", "created_by_kind": "agent",
    "created_at": "2026-12-10T08:00:00Z", "updated_at": "2026-12-12T10:00:00Z",
    "thread_id": "thread-a1", "user_needed": False, "latest_completed_at": None,
    "related_tasks": [], "related_tasks_next_cursor": None,
}


def value(task=None, **data):
    return {"status": "ok", "data": {"task": copy.deepcopy(task or TASK), **data}}


class TaskWriteReceiptTests(unittest.TestCase):
    def receipt(self, name, arguments, **data):
        shown = present(name, value(**data), "compact", arguments=arguments)
        return shown["data"]

    def test_an_update_receipt_keeps_identity_state_and_the_field_it_set(self):
        stored = copy.deepcopy(TASK)
        stored["next_step"] = "Send the brief."
        data = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {"next_step": "Send the brief."}},
                            task=stored)

        self.assertEqual(data["task"], {
            "id": "task-a1", "revision": 7, "status": "waiting", "work_status": "waiting",
            "due": "2026-12-20", "snoozed_until": "2026-12-18T09:00:00Z", "snoozed": True,
            "unresolved_blockers": ["task-b2"], "next_step": "Send the brief."})
        # The record's history, holders and untouched fields are read back only in full detail.
        for dropped in ("title", "notes", "children", "blockers", "assignees", "workers", "overview",
                        "status_line", "input_version", "note_count", "plan", "tags"):
            self.assertNotIn(dropped, data["task"])

    def test_a_create_receipt_names_the_new_task_its_project_and_holders(self):
        data = self.receipt("tasks_create", {"title": TASK["title"], "project_id": TASK["project_id"]})

        self.assertEqual(data["task"]["id"], "task-a1")
        self.assertEqual((data["task"]["title"], data["task"]["project_id"], data["task"]["project_name"]),
                         ("Find two suppliers", "project-a", "Purchasing"))
        self.assertEqual(data["task"]["assignees"], [{"id": "agent-a", "kind": "agent", "name": "Scout"}])

    def test_a_create_receipt_reports_an_empty_holder_set_as_no_one(self):
        bare = copy.deepcopy(TASK)
        bare["assignees"], bare["worker_ids"], bare["workers"] = [], [], []
        data = self.receipt("tasks_create", {"title": TASK["title"]}, task=bare)

        self.assertNotIn("assignees", data["task"])

    def test_a_comment_receipt_gives_the_new_note_and_the_revision(self):
        data = self.receipt("tasks_comment", {"task_id": TASK["id"], "text": "Quotes requested."})

        self.assertEqual(data["task"]["note"], {"id": "note-new", "created_at": "2026-12-12T10:00:00Z"})
        self.assertEqual(data["task"]["note_count"], 2)
        self.assertEqual(data["task"]["revision"], 7)
        self.assertNotIn("notes", data["task"])

    def test_a_write_without_a_note_reports_no_note(self):
        data = self.receipt("tasks_assign", {"task_id": TASK["id"], "assignee_ids": ["agent-b"]})

        self.assertNotIn("note", data["task"])
        self.assertNotIn("note_count", data["task"])

    def test_assign_and_delegate_receipts_say_who_holds_it_now(self):
        assigned = self.receipt("tasks_assign", {"task_id": TASK["id"], "assignee_ids": ["agent-b"]})
        delegated = self.receipt("tasks_delegate", {"task_id": TASK["id"], "worker_id": "agent-b", "brief": "Ask both."},
                                 handoff={"worker_id": "agent-b", "state": "queued", "inbox_event_id": 12})

        self.assertEqual(assigned["task"]["assignees"], [{"id": "agent-a", "kind": "agent", "name": "Scout"}])
        self.assertEqual(delegated["task"]["workers"][0]["id"], "agent-b")
        self.assertEqual(delegated["handoff"], {"worker_id": "agent-b", "state": "queued", "inbox_event_id": 12})

    def test_a_delegation_that_states_a_plan_receipts_the_plan_it_stored(self):
        handed = copy.deepcopy(TASK)
        handed.update({"plan": ["Ask both for a quote", "Compare"], "plan_template": "Quote round"})
        data = self.receipt("tasks_delegate", {"task_id": TASK["id"], "worker_id": "agent-b", "brief": "Ask both.",
                                               "template": "Quote round"}, task=handed)

        self.assertEqual(data["task"]["plan"], ["Ask both for a quote", "Compare"])
        self.assertEqual(data["task"]["plan_template"], "Quote round")
        self.assertEqual(data["task"]["workers"][0]["id"], "agent-b")

    def test_a_completion_receipt_gives_the_final_state_and_the_children_it_closed(self):
        closed = copy.deepcopy(TASK)
        closed.update({"status": "cancelled", "work_status": "cancelled", "closed": True, "paused": False,
                       "status_line": "Dropped the pilot order.",
                       "children": [{"id": "task-c3", "title": "Ask Acme for a quote", "status": "cancelled"}]})
        data = self.receipt("tasks_complete", {"task_id": TASK["id"], "status": "cancelled",
                                               "result": "Dropped the pilot order.", "children": "close"}, task=closed)

        self.assertEqual((data["task"]["status"], data["task"]["work_status"]), ("cancelled", "cancelled"))
        self.assertEqual(data["task"]["status_line"], "Dropped the pilot order.")
        self.assertEqual(data["task"]["children"], [{"id": "task-c3", "title": "Ask Acme for a quote", "status": "cancelled"}])

    def test_completion_without_a_cascade_names_no_children(self):
        closed = copy.deepcopy(TASK)
        closed.update({"status": "done", "work_status": "done", "closed": True})
        data = self.receipt("tasks_complete", {"task_id": TASK["id"]}, task=closed)

        self.assertEqual(data["task"]["status"], "done")
        self.assertNotIn("children", data["task"])
        self.assertNotIn("status_line", data["task"])

    def test_state_that_decides_the_next_step_is_kept_even_when_unchanged(self):
        blocked = copy.deepcopy(TASK)
        blocked.update({"status": "blocked", "work_status": "blocked", "input_needed": True,
                        "due": "2026-12-21",
                        "input_requests": [{"question": "Which supplier first?", "signoff_id": "signoff-a"}],
                        "input_version": 42})
        data = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {"due": "2026-12-21"}}, task=blocked)

        self.assertEqual(data["task"]["due"], "2026-12-21")
        self.assertEqual(data["task"]["snoozed_until"], "2026-12-18T09:00:00Z")
        self.assertTrue(data["task"]["snoozed"])
        self.assertEqual(data["task"]["unresolved_blockers"], ["task-b2"])
        self.assertTrue(data["task"]["input_needed"])
        self.assertEqual(data["task"]["input_requests"], [{"question": "Which supplier first?", "signoff_id": "signoff-a"}])
        self.assertEqual(data["task"]["input_version"], 42)

    def test_changed_values_are_shown_as_they_were_stored(self):
        stored = copy.deepcopy(TASK)
        stored.update({"snoozed_until": "2026-12-19T00:00:00Z", "due": "2026-12-24",
                       "assignees": [{"id": "agent-c", "kind": "agent", "name": "Harper"}],
                       "tags": ["buying", "urgent"]})
        data = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {
            "snoozed_until": "tomorrow", "due": "2026-12-24", "assignee_ids": ["agent-c"],
            "tags": ["buying", "urgent"], "fields": {"quote_count": 0}}}, task=stored)

        self.assertEqual(data["task"]["snoozed_until"], "2026-12-19T00:00:00Z")
        self.assertEqual(data["task"]["assignees"], [{"id": "agent-c", "kind": "agent", "name": "Harper"}])
        self.assertEqual(data["task"]["tags"], ["buying", "urgent"])
        # Authored custom fields keep their falsy values: zero and blank are answers, not defaults.
        self.assertEqual(data["task"]["fields"], {"quote_count": 0, "note": ""})

    def test_a_parent_and_a_customer_change_are_named_as_the_record_shows_them(self):
        stored = copy.deepcopy(TASK)
        stored.update({"parent": {"id": "task-p7", "title": "Other plan", "status": "open"},
                       "customer_state": "active"})
        data = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {
            "parent_id": "task-p7", "customer_state": "active"}}, task=stored)

        self.assertEqual(data["task"]["parent"], {"id": "task-p7", "title": "Other plan", "status": "open"})
        self.assertEqual(data["task"]["customer_state"], "active")

    def test_a_related_task_edit_says_which_link_moved(self):
        added = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {
            "related_task": {"task_id": "task-z9", "project_id": None, "linked": True}}})
        removed = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {
            "related_task": {"task_id": "task-z9", "project_id": None, "linked": False}}})

        self.assertEqual(added["task"]["related_task"], {"task_id": "task-z9", "linked": True})
        self.assertEqual(removed["task"]["related_task"], {"task_id": "task-z9", "linked": False})

    def test_a_long_authored_value_is_bounded_and_says_how_to_read_it(self):
        long = copy.deepcopy(TASK)
        long["overview"] = "o" * 3000
        data = self.receipt("tasks_update", {"task_id": TASK["id"], "changes": {"overview": "o" * 3000}}, task=long)

        self.assertEqual(data["task"]["overview"], {"characters": 3000, "read": "response_detail=full"})

    def test_side_effects_besides_the_task_are_kept_whole(self):
        data = self.receipt("tasks_delegate", {"task_id": TASK["id"], "worker_id": "agent-b", "brief": "Ask both."},
                            handoff={"worker_id": "agent-b", "state": "recorded"})

        self.assertEqual(data["handoff"], {"worker_id": "agent-b", "state": "recorded"})

    def test_an_idempotent_replay_presents_the_same_receipt(self):
        replay = value()
        arguments = {"task_id": TASK["id"], "changes": {"due": "2026-12-20"}}

        first = present("tasks_update", copy.deepcopy(replay), "compact", arguments=arguments)
        again = present("tasks_update", replay, "compact", arguments=arguments)

        self.assertEqual(first, again)
        self.assertNotIn("replayed", first["data"]["task"])
        self.assertNotIn("replayed", first["data"])

    def test_full_detail_and_failures_are_unchanged(self):
        original = value()
        kept = present("tasks_update", original, "full", arguments={"task_id": TASK["id"]})

        self.assertIs(kept["data"]["task"], original["data"]["task"])
        self.assertEqual(present("tasks_update", original, "full", arguments={"task_id": TASK["id"]}),
                         original)
        failed = {"status": "error", "data": {"task": copy.deepcopy(TASK)}, "error": {"code": "revision_conflict"}}
        self.assertEqual(present("tasks_update", failed, "compact", arguments={"task_id": TASK["id"]}), failed)

    def test_a_missing_or_odd_argument_set_still_produces_the_state_receipt(self):
        for arguments in (None, {}, {"changes": "not-an-object"}, {"task_id": TASK["id"], "changes": {}}):
            with self.subTest(arguments=arguments):
                data = self.receipt("tasks_update", arguments)
                self.assertEqual(data["task"]["id"], "task-a1")
                self.assertEqual(data["task"]["revision"], 7)

    def test_a_task_without_a_work_status_falls_back_to_its_state(self):
        bare = copy.deepcopy(TASK)
        bare.pop("work_status")
        data = self.receipt("tasks_comment", {"task_id": TASK["id"], "text": "Still waiting."}, task=bare)

        self.assertEqual(data["task"]["work_status"], "waiting")

    def test_the_receipt_is_much_smaller_than_the_record(self):
        original = value()

        self.assertLess(len(serialize(present("tasks_update", original, "compact",
                                              arguments={"task_id": TASK["id"], "changes": {"due": "2026-12-20"}}))),
                        len(serialize(original)) / 3)


if __name__ == "__main__":
    unittest.main()