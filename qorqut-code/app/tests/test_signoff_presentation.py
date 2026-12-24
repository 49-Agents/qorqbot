"""The compact MCP Signoff results: decision bindings, the owner's answer and the question it answers, once.

Every value here is invented. ``detail="full"`` stays the canonical result, so the tests compare the compact
result against it rather than restating it.
"""
import asyncio
import copy
import unittest

from qorqut.transport import batches
from qorqut.transport.mcp_presentation import present, serialize, split_detail

HASH = "a" * 64


def envelope(signoff=None, **data):
    body = dict(data)
    if signoff is not None:
        body["signoff"] = signoff
    return {"status": "ok", "data": body}


def attention(**values):
    """One stored ``signoff_attention`` record, as ``_dto`` answers it."""
    return {"signoff_id": "s1", "notify": 1, "urgent": 0, "blocking": 0, "reason": "", "deadline": None,
            "next_notify_at": "2026-12-11T09:00:00.000000Z", "snoozed_until": None, "revision": 3,
            "updated_at": "2026-12-11T08:00:00.000000Z", "priority_updated_by": "a1",
            "priority_updated_at": "2026-12-11T08:00:00.000000Z", "priority_updated_by_name": "Ordubashy",
            **values}


def answers():
    return [{"question_id": "location", "selected_choices": ["yes"], "notes": "", "status": "answered",
             "message_id": "n1"},
            {"question_id": "details", "selected_choices": [], "notes": "", "status": "skipped"}]


def question_form():
    return {"schema_version": 2, "kind": "question", "title": "Plan the workshop",
            "explanation": "Confirm the location and materials together.",
            "response_policy": "owner_only",
            "questions": [
                {"id": "location", "prompt": "Use the main room?", "explanation": "The other room is booked.",
                 "selection_mode": "single", "required": True, "notes_required": False,
                 "choices": [{"id": "yes", "label": "Main room", "explanation": "It seats everyone."},
                             {"id": "no", "label": "Small room", "explanation": "It is quieter."}]},
                {"id": "details", "prompt": "Anything else?", "selection_mode": "none", "required": False,
                 "notes_required": False, "choices": []}]}


def signoff(**values):
    """One answered question Signoff, as ``_dto`` answers it."""
    form = question_form()
    base = {"id": "s1", "review_project_id": "p1", "proposal_revision": 2, "payload_hash": HASH, "status_revision": 3,
            "state": "answered", "operation_name": "signoffs_input_create", "operation_version": 1,
            "proposer_principal_id": "a1", "proposer_agent_id": "a1", "initiated_by_principal_id": "h1",
            "created_at": "2026-12-10T08:00:00.000000Z", "updated_at": "2026-12-11T08:00:00.000000Z",
            "updated_sequence": 9, "supersedes_id": None, "superseded_by_id": None,
            "rejection_requires_message": False, "note_count": 2, "email_context": None,
            "category": "input_request", "request_key": "workshop-plan", "input": form, "input_kind": "question",
            "attention": attention(blocking=1, reason="The workshop waits on this."),
            "decision_state": "answered", "actionable": False, "execution_state": "not_applicable",
            "review_scope": {"kind": "project", "project_id": "p1"},
            "legacy_review_routing": False, "title": "Plan the workshop",
            "affected_scope": {"kind": "project", "project_id": "p1"},
            "decision": {"schema_version": 2, "kind": "respond", "by": "h1", "at": "2026-12-11T07:00:00.000000Z",
                         "message_id": "n1", "answers": answers()},
            "proposer_display_name": "Ordubashy", "initiated_by_display_name": "The owner", "job_id": None,
            "preview": {"title": "Plan the workshop", "explanation": form["explanation"], "input": form},
            "expected_targets": [{"exists": False, "resource": {"resource_id": "t1", "resource_type": "task"}}],
            "applied_at": None, "apply_result": None, "error": None, "execution": None}
    base.update(values)
    return base


class GetTest(unittest.TestCase):
    def compact(self, value):
        return present("signoffs_get", envelope(value), "compact")["data"]["signoff"]

    def test_the_decision_bindings_and_the_owners_answer_stay_whole(self):
        shown = self.compact(signoff())
        for key in ("id", "proposal_revision", "payload_hash", "status_revision", "state", "decision_state",
                    "execution_state", "title", "category", "input_kind", "request_key", "actionable",
                    "note_count", "proposer_agent_id", "proposer_display_name", "initiated_by_display_name"):
            self.assertIn(key, shown)
        self.assertEqual((shown["proposal_revision"], shown["payload_hash"], shown["status_revision"]), (2, HASH, 3))
        self.assertEqual(shown["decision"], signoff()["decision"])

    def test_repeated_identity_spellings_and_the_whole_record_are_left_to_full_detail(self):
        value = signoff()
        shown = self.compact(value)
        for key in ("proposer_principal_id", "initiated_by_principal_id", "review_project_id",
                    "updated_sequence", "operation_version", "affected_scope", "expected_targets"):
            self.assertNotIn(key, shown)
        self.assertEqual(shown["review_scope"], value["review_scope"])
        self.assertEqual((shown["created_at"], shown["updated_at"]), (value["created_at"], value["updated_at"]))
        expected = {**value, "preview": {"title": "Plan the workshop", "same_as_signoff": ["input", "explanation"]}}
        self.assertEqual(present("signoffs_get", envelope(value), "full")["data"]["signoff"], expected)

    def test_full_read_leaves_out_exact_copies_of_the_form_from_preview(self):
        draft = {"revision": 2, "values": {"body": "text"}}
        history = {"items": [draft], "next_before": None}
        submission = {"id": "u1", "payload": {"answers": []}}
        value = signoff(draft_review=draft, draft_history=history)
        value["preview"]["replaces_id"] = "s0"
        saved = envelope(value, submission=submission)
        snapshot = copy.deepcopy(saved)
        full = present("signoffs_get", saved, "full")["data"]
        self.assertEqual(saved, snapshot)
        self.assertEqual(full["signoff"]["input"], value["input"])
        self.assertEqual(full["signoff"]["preview"],
                         {"title": "Plan the workshop", "replaces_id": "s0",
                          "same_as_signoff": ["input", "explanation"]})
        self.assertEqual(full["signoff"]["decision"], value["decision"])
        self.assertEqual(full["signoff"]["draft_review"], draft)
        self.assertEqual(full["signoff"]["draft_history"], history)
        self.assertEqual(full["submission"], submission)

    def test_full_read_keeps_preview_input_when_it_differs_from_signoff_input(self):
        other_form = {**question_form(), "explanation": "Different explanation."}
        value = signoff(preview={"title": "Plan the workshop", "explanation": other_form["explanation"],
                                 "input": other_form})
        saved = envelope(value)
        snapshot = copy.deepcopy(saved)
        full_signoff = present("signoffs_get", saved, "full")["data"]["signoff"]
        self.assertEqual(saved, snapshot)
        self.assertEqual(full_signoff["preview"], value["preview"])
        self.assertNotIn("same_as_signoff", full_signoff["preview"])

    def test_the_question_text_and_choice_labels_are_kept_and_schema_detail_is_not(self):
        shown = self.compact(signoff())["input"]
        self.assertEqual(shown["kind"], "question")
        self.assertEqual(shown["explanation"], question_form()["explanation"])
        self.assertEqual([question["prompt"] for question in shown["questions"]],
                         ["Use the main room?", "Anything else?"])
        self.assertEqual([[choice["label"] for choice in question["choices"]] for question in shown["questions"]],
                         [["Main room", "Small room"], []])
        for key in ("schema_version", "response_policy"):
            self.assertNotIn(key, shown)
        self.assertNotIn("selection_mode", shown["questions"][0])
        self.assertIn("response_detail=full", shown["read"])

    def test_a_request_preview_is_the_form_already_shown_once(self):
        shown = self.compact(signoff())
        self.assertNotIn("preview", shown)

    def test_the_attention_record_is_the_settings_attention_set_takes_back(self):
        shown = self.compact(signoff())["attention"]
        self.assertEqual(shown, {"notify": 1, "urgent": 0, "blocking": 1, "reason": "The workshop waits on this."})
        snoozed = self.compact(signoff(attention=attention(notify=0, snoozed_until="2026-12-20T00:00:00.000000Z")))
        self.assertEqual(snoozed["attention"],
                         {"notify": 0, "urgent": 0, "blocking": 0, "snoozed_until": "2026-12-20T00:00:00.000000Z"})

    def test_a_prepared_proposal_is_a_count_with_one_line_per_change(self):
        changes = [{"kind": "structured", "resource": {"label": "Task", "resource_type": "task", "resource_id": "t1"},
                    "fields": [{"path": "title", "before": "Old", "after": "New"},
                               {"path": "status", "before": "open", "after": "done"}]},
                   {"kind": "text", "resource": {"label": "Draft", "resource_type": "file", "resource_id": "f1"},
                    "before": "one\ntwo", "after": "one\nthree",
                    "diff": "--- a\n+++ b\n-one\n+two\n-one\n+three"}]
        proposal = signoff(category="internal_change", input_kind=None, input=None, decision=None,
                           decision_state="pending", state="pending", actionable=True, request_key=None,
                           attention=attention(), preview={"title": "Change the task", "changes": changes,
                                                           "effects": ["Marks the task done."],
                                                           "resources": [{"label": "Task"}],
                                                           "affected_scope": {"kind": "project", "project_id": "p1"}})
        shown = self.compact(proposal)
        self.assertNotIn("input", shown)
        preview = shown["preview"]
        self.assertEqual(preview["change_count"], 2)
        self.assertEqual(preview["changes"][0]["fields"],
                         [{"path": "title", "after": "New"}, {"path": "status", "after": "done"}])
        self.assertEqual(preview["changes"][0]["resource_type"], "task")
        self.assertEqual(preview["changes"][1]["changed_lines"], 4)
        self.assertEqual(preview["effects"], ["Marks the task done."])
        self.assertIn("response_detail=full", preview["read"])

    def test_more_than_five_changes_are_counted_not_shown(self):
        changes = [{"kind": "structured", "resource": {"label": "Row", "resource_type": "row"},
                    "fields": [{"path": f"cell{index}", "before": "a", "after": "b"}]} for index in range(9)]
        preview = self.compact(signoff(category="internal_change", input_kind=None, input=None,
                                       preview={"title": "Rows", "changes": changes}))["preview"]
        self.assertEqual((preview["change_count"], len(preview["changes"])), (9, 5))

    def test_saved_draft_versions_are_a_count_with_the_next_cursor(self):
        draft = {"revision": 2, "values": {"body": "the owner's text"}, "created_by": "h1",
                 "created_at": "2026-12-11T06:00:00.000000Z"}
        history = {"items": [draft, {"revision": 1, "values": {"body": "first"}}], "next_before": 1}
        shown = self.compact(signoff(input={"kind": "draft_review", "title": "Reply", "explanation": "Return it",
                                            "draft_fields": [{"id": "body", "label": "Reply", "value": "mine"}]},
                                     draft_review=draft, draft_history=history))
        self.assertEqual(shown["draft_review"], draft)
        self.assertEqual(shown["draft_history"], {"count": 2, "next_before": 1,
                                                  "read": "response_detail=full for the saved versions"})
        self.assertEqual(shown["input"]["draft_fields"], [{"id": "body", "label": "Reply", "value": "mine"}])

    def test_structured_field_values_are_bounded_at_three_hundred_characters(self):
        long_text = "a" * 2500
        short_dict = {"chat_name": "Ops", "count": 2}
        long_dict = {"text": "b" * 320}
        fields = [
            {"path": "unchanged", "before": "same", "after": "same"},
            "ignored-non-dict",
            {"path": "short_str", "before": "", "after": "x" * 300},
            {"path": "long_str", "before": "", "after": long_text},
            {"path": "cleared", "before": "2026-12-20", "after": None},
            {"path": "short_dict", "before": {}, "after": short_dict},
            {"path": "long_dict", "before": {}, "after": long_dict},
            {"path": "flag", "before": False, "after": True},
            {"path": "count", "before": 1, "after": 2},
            {"path": "extra1", "before": 0, "after": 1},
            {"path": "extra2", "before": 0, "after": 2},
        ]
        proposal = signoff(category="internal_change", input_kind=None, input=None,
                           preview={"title": "Bounded", "changes": [
                               {"kind": "structured", "resource": {"label": "Msg"}, "fields": fields}]})
        shown_fields = self.compact(proposal)["preview"]["changes"][0]["fields"]
        self.assertEqual(shown_fields, [
            {"path": "short_str", "after": "x" * 300},
            {"path": "long_str", "after": "a" * 300, "after_cut": {"characters": 2500, "read": "response_detail=full"}},
            {"path": "cleared", "after": None},
            {"path": "short_dict", "after": short_dict},
            {"path": "long_dict", "after": {"characters": len('{"text":"' + "b" * 320 + '"}'),
                                            "read": "response_detail=full"}},
            {"path": "flag", "after": True},
            {"path": "count", "after": 2},
            {"path": "extra1", "after": 1},
            "+1 more",
        ])

    def test_draft_field_values_are_bounded_and_explanation_keeps_up_to_1500_chars(self):
        explanation = "e" * 1200
        long_draft = "d" * 420
        shown = self.compact(signoff(input={
            "kind": "draft_review", "title": "Reply", "explanation": explanation,
            "draft_fields": [
                {"id": "recipient", "label": "To", "value": "alice@example.com"},
                {"id": "body", "label": "Body", "value": long_draft},
            ]}))
        self.assertEqual(shown["input"]["explanation"], explanation)
        self.assertNotIn("explanation_cut", shown["input"])
        self.assertEqual(shown["input"]["draft_fields"], [
            {"id": "recipient", "label": "To", "value": "alice@example.com"},
            {"id": "body", "label": "Body", "value": "d" * 300,
             "value_cut": {"characters": 420, "read": "response_detail=full"}},
        ])

    def test_an_owner_submission_is_read_with_every_answer_field(self):
        submission = {"schema_version": 1, "id": "u1", "input_kind": "response",
                      "payload": {"answers": [{"question_id": "details", "selected_choices": [], "notes": "",
                                               "status": "skipped"}]},
                      "decision": {}, "processing": {"status": "handled", "clauses": []}}
        shown = present("signoffs_get", envelope(signoff(), submission=submission), "compact")["data"]["submission"]
        self.assertEqual(shown["payload"], submission["payload"])
        self.assertEqual(shown["processing"], submission["processing"])


class SubmissionReceipts(unittest.TestCase):
    def setUp(self):
        explanation = "background " * 700
        self.full = envelope(submission={
            "id": "s1", "signoff_id": "card1", "proposal": {"preview_json": {"explanation": explanation}},
            "payload": {"notes": "Please call.", "answers": [{"notes": "", "selected_choices": []}]},
            "processing": {"status": "processing", "generation": 3, "lease_until": "tomorrow",
                           "clauses": [{"id": "c1", "kind": "request", "followup_key": "c1", "text": "Call"}]}})
        self.submission = self.full["data"]["submission"]

    def compact(self, suffix):
        name = "signoffs_submission_" + suffix
        saved = copy.deepcopy(self.full)
        args, detail = split_detail(name, {"response_detail": "full", "idempotency_key": "original"})
        self.assertEqual(args, {"idempotency_key": "original"})
        shown = present(name, self.full)
        self.assertEqual(present(name, self.full, detail), saved)
        self.assertLess(len(serialize(shown)), 700)
        self.assertNotIn("proposal", shown["data"]["submission"])
        self.assertEqual(shown["data"]["submission"]["id"], "s1")
        return shown["data"]

    def test_claim_takeover_and_resolution_keep_the_followup_keys(self):
        claim = self.compact("claim")["submission"]
        self.assertEqual(claim["payload"], self.submission["payload"])
        self.assertEqual(claim["processing"], self.submission["processing"])
        result = self.compact("resolve")["submission"]["processing"]
        self.assertEqual(result["generation"], 3)
        self.assertEqual(result["clauses"], [{"id": "c1", "kind": "request", "followup_key": "c1"}])

    def test_tracking_handling_and_blocking(self):
        self.full["data"].update(task={"id": "t1", "revision": 2, "notes": ["long" * 900]}, followup={"task_id": "t1"})
        tracked = self.compact("track")
        self.assertEqual(tracked["task"], {"id": "t1", "revision": 2})
        self.assertEqual(tracked["followup"]["task_id"], "t1")
        del self.full["data"]["task"]
        state = self.submission["processing"]
        state.update(status="blocked", blocker="missing reply", lease_until=None)
        self.assertEqual(self.compact("block")["submission"]["processing"]["blocker"], "missing reply")
        state.update(status="handled", blocker=None, dispositions=[{"clause_id": "c1", "kind": "tracked",
                                                                   "ref": {"type": "task", "id": "t1"}}])
        self.assertEqual(self.compact("handle")["submission"]["processing"]["dispositions"], state["dispositions"])

    def test_get_preserves_owner_input_and_points_to_the_full_frozen_preview(self):
        card = signoff(input={"kind": "question", "explanation": "x" * 4000})
        saved = envelope(card, submission=self.submission)
        shown = present("signoffs_get", saved)["data"]
        self.assertEqual(shown["submission"]["payload"], self.submission["payload"])
        self.assertNotIn("preview_json", shown["submission"]["proposal"])
        self.assertEqual(shown["signoff"]["input"]["explanation_cut"]["characters"], 4000)
        self.assertEqual(len(present("signoffs_get", saved, "full")["data"]["signoff"]["input"]["explanation"]), 4000)
        self.assertIn("preview_json", self.submission["proposal"])

    def test_batch_detail_is_per_entry_and_errors_keep_their_evidence(self):
        error = {"status": "error", "error": {"code": "stale_submission_claim", "message": "Expired"}}

        async def authorize():
            return "worker"

        async def invoke(name, args, actor):
            params, detail = split_detail(name, args)
            return present(name, error if params.get("stale") else self.full, detail)

        entries = [{"id": str(i), "operation": "signoffs_submission_claim", "arguments": args}
                   for i, args in enumerate(({}, {"response_detail": "full"}, {"stale": True}, {}))]
        result = asyncio.run(batches.execute({"operations": entries}, invoke=invoke, authorize=authorize))
        rows = result["data"]["results"]
        self.assertNotIn("proposal", rows[0]["result"]["data"]["submission"])
        self.assertEqual(rows[1]["result"], self.full)
        self.assertEqual(rows[2]["result"], error)
        self.assertEqual(rows[3]["state"], "not_executed")


class ListTest(unittest.TestCase):
    def rows(self, *items, **data):
        value = {"status": "ok", "data": {"review_scope": {"kind": "project", "project_id": "p1"},
                                          "review_project_id": "p1", "items": list(items), "counts": {"pending": 1},
                                          "to_read": 0, "next_cursor": None, "updated_cursor": "c", "has_more": False,
                                          **data}}
        return present("signoffs_list", value, "compact")["data"]["items"]

    def test_a_row_keeps_the_flags_and_both_of_its_timestamps(self):
        row = {"id": "s1", "review_scope": {"kind": "project", "project_id": "p1"}, "proposal_revision": 2,
               "status_revision": 3, "state": "pending", "actionable": True, "category": "input_request",
               "input_kind": "question", "title": "Plan the workshop", "proposer_agent_id": "a1",
               "proposer_display_name": "Ordubashy", "attention": attention(urgent=1, reason="Before Thursday."),
               "created_at": "2026-12-10T08:00:00.000000Z", "updated_at": "2026-12-11T08:00:00.000000Z"}
        shown, = self.rows(row)
        self.assertEqual(shown["attention"], {"notify": 1, "urgent": 1, "blocking": 0, "reason": "Before Thursday."})
        self.assertEqual((shown["created_at"], shown["updated_at"]),
                         ("2026-12-10T08:00:00.000000Z", "2026-12-11T08:00:00.000000Z"))
        for key in ("id", "proposal_revision", "status_revision", "state", "title", "review_scope", "input_kind"):
            self.assertIn(key, shown)
        full = present("signoffs_list", {"status": "ok", "data": {"items": [copy.deepcopy(row)]}}, "full")
        self.assertEqual(full["data"]["items"], [row])


class ReceiptTest(unittest.TestCase):
    def receipt(self, name):
        created = signoff()
        return present(name, envelope(created, link={"id": "l1", "revision": 1, "signoff_id": "s1",
                                                     "source": {"type": "task", "id": "t1", "project_id": "p1"}}),
                       "compact")["data"]

    def test_a_created_request_answers_its_identity_state_scope_and_report_task(self):
        name = "signoffs_input_create"
        data = self.receipt(name)
        self.assertEqual(set(data["signoff"]), {"id", "title", "state", "review_scope"})
        self.assertEqual(data["signoff"]["state"], "answered")
        self.assertEqual(data["link"]["id"], "l1")
        full = present(name, envelope(signoff()), "full")["data"]["signoff"]
        self.assertEqual(full["proposal_revision"], 2)

    def test_a_completion_write_is_already_a_receipt(self):
        # The documented receipt: identity, binding revisions, decision/execution states, the decision message and
        # the execution evidence that may exceed it. Nothing here is redundant with a second read.
        decided = signoff(state="rejected", decision_state="rejected", decision={"kind": "reject", "message_id": "n9"},
                          apply_result={"status": "error"}, error={"code": "x", "message": "m"})
        shown = present("signoffs_reject", envelope(decided), "compact")["data"]["signoff"]
        self.assertEqual(shown, {"id": "s1", "proposal_revision": 2, "status_revision": 3, "state": "rejected",
                                 "decision_state": "rejected", "execution_state": "not_applicable",
                                 "decision_message_id": "n9", "apply_result": {"status": "error"},
                                 "error": {"code": "x", "message": "m"}})


if __name__ == "__main__":
    unittest.main()
