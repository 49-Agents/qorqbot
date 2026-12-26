"""The last lean pass: what it leaves out can still be read from what stays, and what others need is never touched. Invented data only."""
import copy
import json
from types import SimpleNamespace
import unittest

from qorqut.domains.owner_inputs import moment
from qorqut.native_chat.projection import _send_receipt, _user_input
from qorqut.transport.lean import compact


def shape(operation, data, **envelope):
    value = {"status": "ok", "data": data, "response_detail": "compact", **envelope}
    before = copy.deepcopy(value)
    result = compact.shape(SimpleNamespace(operation=operation, arguments={}), value)
    assert value == before, "the pass must not change the result it was given"
    return json.loads(json.dumps(result))


class LeanCompactTests(unittest.TestCase):
    def test_what_all_rows_say_is_said_once_and_every_row_can_be_read_whole(self):
        rows = [{"id": f"task-{n}", "revision": 1, "title": "Same title", "status": "open", "work_status": "open", "due": None,
                 "project_name": "Garden", "kind": "ordinary", "note_count": n} for n in range(3)]
        data = shape("tasks_list", {"tasks": rows, "next_cursor": None})["data"]
        self.assertEqual(data["same_in_all_tasks"], {"project_name": "Garden", "kind": "ordinary"})   # each keeps its revision
        self.assertEqual(list(data), ["same_in_all_tasks", "tasks"])
        for row, short in zip(rows, data["tasks"]):
            whole = {**data["same_in_all_tasks"], **short}
            self.assertEqual(whole, {key: value for key, value in row.items() if key not in ("due", "work_status")})
        two = shape("tasks_list", {"tasks": rows[:2]})["data"]
        self.assertNotIn("same_in_all_tasks", two)
        self.assertEqual(two["tasks"][0]["project_name"], "Garden")

    def test_an_answer_stays_when_it_is_no_false_zero_or_nothing_found(self):
        data = shape("agent_context_get", {"tasks": [], "complete": False, "count": 0, "next_cursor": None})["data"]
        self.assertEqual(data, {"tasks": [], "complete": False, "count": 0})

    def test_what_somebody_wrote_is_never_entered(self):
        row = {"cells": {"note": "", "done": False, "seen_at": "2026-12-22T14:05:33.120000Z"}}
        rows = [{"id": str(n), "position": n, **row} for n in range(3)]
        self.assertEqual(shape("tables_get", {"rows": rows})["data"]["rows"], rows)
        note = {"id": "n1", "body": "2026-12-22T14:05:33.120000Z", "author_id": "p1", "attribution": {
            "kind": "explicit_owner_statement", "owner_id": "p1", "statement_text": "Other words"}}
        self.assertEqual(shape("tasks_notes_list", {"notes": [note]})["data"]["notes"], [note])

    def test_a_card_keeps_what_a_decision_sends_back_until_it_is_decided(self):
        card = {"id": "s1", "proposal_revision": 1, "status_revision": 2, "payload_hash": "abc", "state": "pending", "actionable": True}
        self.assertEqual(shape("signoffs_get", {"signoff": card})["data"]["signoff"], card)
        decided = shape("signoffs_get", {"signoff": {**card, "state": "answered", "actionable": False}})["data"]["signoff"]
        self.assertNotIn("payload_hash", decided)
        self.assertEqual(decided["status_revision"], 2)

    def test_an_inbox_page_keeps_what_its_delivery_record_and_its_size_cut_read(self):
        rows = [{"id": n, "kind": "notification", "status": "open", "source_version": 4, "schema_version": 1, "owner_note": False,
                 "created_at": "2026-12-22T14:05:33.120000Z"} for n in (7, 8, 9)]
        known = {"id": 10, "kind": "notification", "status": "open", "unchanged_since": "2026-12-22T14:05:33.120000Z"}
        self.assertIn("unchanged_since", shape("inbox_list", {"items": [known]})["data"]["items"][0])
        result = shape("inbox_list", {"items": rows})
        self.assertEqual(result["response_detail"], "compact")
        self.assertEqual([(row["id"], row["status"], row["source_version"]) for row in result["data"]["items"]],
                         [(7, "open", 4), (8, "open", 4), (9, "open", 4)])

    def test_a_time_that_may_bound_the_next_read_is_exact_and_a_short_one_is_taken_back(self):
        data = shape("work_review_get", {"until": "2026-12-22T08:00:00.000000Z", "items": [
            {"id": "a", "at": "2026-12-22T03:55:56.399776Z", "created_at": "2026-12-22T03:55:56.399776Z"}]})["data"]
        self.assertEqual(data["items"][0]["at"], "2026-12-22T03:55:56.399776Z")
        self.assertEqual(data["items"][0]["created_at"], "2026-12-22T03:55Z")
        self.assertEqual(moment(data["until"], "until"), moment("2026-12-22T08:00:00.000000Z", "until"))

    def test_results_chat_reads_and_results_of_writes_and_extensions_keep_their_data(self):
        message = {"message": {"id": "m1", "event_id": 3, "thread_id": "m1", "created_at": "2026-12-22T14:05:33.120000Z",
                               "recipient_id": "a2", "summary": None}}
        sent = shape("agents_message_send", message)
        self.assertEqual(sent["data"], message)
        self.assertEqual(_send_receipt(json.dumps(sent)), "m1")
        form = {"user_input": {"version": 1, "message": "Shall I send it?", "references": [
            {"type": "browser", "id": "a2", "project_id": None}]}}
        asked = shape("request_user_input", form)
        self.assertEqual(asked["data"], form)
        self.assertEqual(_user_input(asked), form["user_input"])
        for operation in ("tasks_update", "an_extension_read"):
            data = {"items": [{"id": n, "state": "sent", "schema_version": 1, "note": None} for n in range(3)]}
            self.assertEqual(shape(operation, data)["data"], data)


if __name__ == "__main__":
    unittest.main()
