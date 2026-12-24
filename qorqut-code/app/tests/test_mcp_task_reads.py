"""Task-read results answer the next decision by default; full detail stays the canonical record."""
import json
import unittest

from qorqut.transport.mcp_presentation import present, split_detail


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
        "note_count": 20, "notes_next_cursor": "cursor-1", "notes": [note(number) for number in range(1, 8)],
        "plan": ["first", "second"], "plan_template": "template-1",
        "plan_steps": [{"id": "s1", "text": "first", "state": "completed"},
                       {"id": "s2", "text": "second", "state": "pending", "current": True}],
        "tags": ["billing"], "fields": {"budget": 10}, "kind": "request_to_owner",
        "overview": "Long maintained summary.", "outcomes": [{"id": "outcome-1"}],
        "related_tasks": [{"id": "task-9"}], "stalled": False, "created_by_name": "Harbor",
    }
    value.update(overrides)
    return value


class TaskGetPresentationTests(unittest.TestCase):
    def shown(self, value):
        return present("tasks_get", {"status": "ok", "data": {"task": value}}, "compact")["data"]["task"]

    def test_the_decision_fields_survive_and_the_rest_is_full_detail(self):
        shown = self.shown(task())

        for key in ("id", "revision", "project_id", "project_name", "title", "status", "work_status", "kind",
                    "created_by", "created_by_name",
                    "assignee_ids", "assignees", "worker_ids", "workers", "blocked_by", "blockers",
                    "unresolved_blockers", "due", "snoozed_until", "status_line", "next_step",
                    "input_needed", "input_requests", "input_version", "input_request_missing", "parent"):
            self.assertIn(key, shown)
        self.assertEqual(shown["assignees"], [{"id": "agent-1", "kind": "agent", "name": "Harbor"}])
        self.assertEqual(shown["workers"], [{"id": "agent-1", "kind": "agent", "display_name": "Harbor"},
                                            {"id": "owner-1", "kind": "human", "display_name": "Robin"}])
        for key in ("tags", "fields", "overview", "blocks", "outcomes", "related_tasks", "stalled",
                    "follow_up", "plan_steps", "plan_template", "snoozed"):
            self.assertNotIn(key, shown)

    def test_notes_keep_the_newest_three_and_every_note_holding_the_owner_s_words(self):
        notes = [note(1), note(2, author="owner-1", name="Robin", kind="human"),
                 note(3, attribution={"kind": "explicit_owner_statement"}),
                 note(4), note(5), note(6), note(7)]
        shown = self.shown(task(notes=notes))

        self.assertEqual([item["id"] for item in shown["notes"]], ["note-2", "note-3", "note-5", "note-6", "note-7"])
        self.assertEqual([item["body"] for item in shown["notes"]],
                         ["note 2", "note 3", "note 5", "note 6", "note 7"])
        self.assertEqual(shown["notes_omitted"], 2)
        self.assertIn('response_detail="full"', shown["notes_omitted_read"])
        self.assertEqual(shown["note_count"], 20)
        self.assertEqual(shown["notes_next_cursor"], "cursor-1")

    def test_children_are_a_count_and_the_first_five(self):
        shown = self.shown(task())

        self.assertEqual([item["id"] for item in shown["children"]],
                         ["task-2", "task-3", "task-4", "task-5", "task-6"])
        self.assertEqual(shown["children_count"], 7)
        self.assertEqual(shown["children_omitted"], 2)
        self.assertIn("tasks_list", shown["children_read"])

    def test_the_plan_shows_the_current_step_and_its_counts(self):
        shown = self.shown(task())

        self.assertEqual(shown["plan"]["total"], 2)
        self.assertEqual(shown["plan"]["states"], {"completed": 1, "pending": 1})
        self.assertEqual(shown["plan"]["current"]["id"], "s2")

    def test_a_task_without_children_or_notes_does_not_invent_bounds(self):
        shown = self.shown(task(children=[], children_has_more=False, notes=[], note_count=0,
                                notes_next_cursor=None, plan=[], plan_steps=None))

        for key in ("children", "children_count", "children_read", "notes_omitted", "notes_omitted_read",
                    "notes_next_cursor", "plan"):
            self.assertNotIn(key, shown)
        self.assertEqual(shown["note_count"], 0)

    def test_full_detail_is_the_canonical_task(self):
        value = {"status": "ok", "data": {"task": task()}}

        shown = present("tasks_get", value, "full")

        self.assertIs(shown, value)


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
        self.assertEqual(shown[0]["audience"], "working")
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