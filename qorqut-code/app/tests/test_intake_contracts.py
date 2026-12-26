"""The intake contracts (``qorqut/intake_contracts.py``), checked against the shapes they were planned with.

The shapes asserted here come from:
- The agreed interface: ``inbox_resolve`` takes exactly one of ``event_id`` or ``source``; the receipt names
  ``saved``/``remaining``/``missing``/``conflicts``; ``inbox_list`` rows and the detail read; the Watcher opening
  (``window``, ``reads``, ``now``, ``ordubashy``) and report (items 0..12, ``summary`` 1..4000, no run ID).
- Today's names and bounds: ``signoffs/submissions.py:117-145`` (disposition refs and clause text), ``tasks/outcomes.py``
  (outcome fields), ``inbox/service.py`` (the list window) and ``watcher/operations.py`` (the opening fields).

The JSON Schema snapshot is ``fixtures/intake-contract/contracts-v1.json``. A schema change is a new version, so the
comparison names the file to regenerate instead of rewriting it. Version 1 was still unreleased when the key pattern
and the row kind were corrected, so the snapshot was regenerated in place; after release a change is a new file.

Every example is invented text in the real ID forms: source IDs use the ``<prefix>:<row id>`` form
``conversation_history_search`` returns, with an invented row number. No private text, no real record.
"""
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as SchemaValidationError
from pydantic import ValidationError

from qorqut import intake_contracts as contracts
from qorqut.intake_contracts import (
    Ask, ClauseRule, ClauseVerdict, CompactReceipt, FullInboxDetail, FullReceipt, FullSavedItem, InboxDetail,
    InboxListRequest, InboxListRow, InboxResolveRequest, StaleVersion, WatcherOpening, WatcherReport, ask_from_clause,
    json_schemas,
)

# The real ID forms ``conversation_history_search`` and ``conversation_history_get`` return: a prefix and a row ID
# joined by a colon (``domains/owner_inputs.py:123-139``). The row numbers are invented.
NOTE_ID, THREAD_ID, CHAT_ID = "task-note:42", "thread:42", "chat:42"

SNAPSHOT = Path(__file__).parent / "fixtures/intake-contract" / f"contracts-v{contracts.SCHEMA_VERSION}.json"

RESOLVE = {
    "event_id": "2b3c4d",
    "expected_version": 3,
    "items": [
        {"kind": "result", "clause": "c1", "evidence": {"kind": "reply", "id": "9x8y7z"}},
        {"kind": "answer", "clause": "c2", "reply_id": "9x8y7z"},
        {"kind": "track", "clause": "c3", "task_id": "4k5m6n",
         "description": "Send the revised page.", "evidence_requirement": "The sent message ID.",
         "next_actor_id": "7p8q9r", "next_check_at": "2026-12-13T09:00:00Z"},
        {"kind": "dependency", "text": "Waiting on the vendor contract",
         "ref": {"type": "signoff", "id": "2b3c4d"}, "task": {"title": "Vendor contract"},
         "description": "Waiting on the signature.", "evidence_requirement": "The signed contract.",
         "next_actor_id": "7p8q9r", "next_check_at": "2026-12-14T09:00:00Z"},
        {"kind": "blocker", "clause": "c4", "task_id": "4k5m6n", "blocker": "The owner has not chosen a date.",
         "description": "Blocked on the date.", "evidence_requirement": "The owner's chosen date.",
         "next_actor_id": "7p8q9r", "next_check_at": "2026-12-15T09:00:00Z"},
        {"kind": "information", "clause": "c5"},
    ],
}
ROW = {"id": "2b3c4d", "kind": "signoff_submission", "status": "open", "source_version": 3, "schema_version": 1,
       "owner_note": False, "submission_id": "2b3c4d", "event_type": "signoff"}
DETAIL = {
    "input": {"submission": "2b3c4d", "clause": "c1"},
    "source_version": 3,
    "asks": [{"clause": "c1", "kind": "result", "text": "Send the revised page.", "text_cut": False}],
    "links": [{"type": "task", "id": "4k5m6n"}],
    "receipt_ids": ["9x8y7z"],
    "missing_evidence": [{"clause": "c1", "kind": "result", "fields": ["evidence"]}],
    "next_action": {"tool": "inbox_resolve", "arguments": {"event_id": "2b3c4d"}},
}
RECEIPT = {
    "saved": [{"clause": "c1", "kind": "result", "id": "9x8y7z"}, {"clause": "c5", "kind": "information"}],
    "remaining": ["c2"],
    "missing": [{"clause": "c3", "kind": "track", "fields": ["next_check_at"]}],
    "conflicts": [{"clause": "c4", "kind": "blocker", "reason": "An outcome with this key exists."}],
    "event_state": "partial",
    "run_state": "running",
}
OPENING = {"run_id": "2b3c4d", "window": {"start": "2026-12-12T04:00:00Z", "end": "2026-12-12T12:00:00Z"},
           "reads": ["inbox_list", "tasks_get"], "now": "2026-12-12T04:01:00Z",
           "ordubashy": {"agent_id": "7p8q9r", "name": "Ordubashy"}}


def round_trip(model, value):
    """Validate ``value``, serialise it, and validate the JSON text again; both dumps must be equal."""
    first = model.model_validate(value)
    text = json.dumps(first.model_dump(mode="json"))
    second = model.model_validate(json.loads(text))
    return first, second.model_dump(mode="json") == first.model_dump(mode="json")


def parse_key(key):
    """Read a stable key from the right: optional ``n``, item kind, ordinal, then source kind and source ID.

    A source ID may itself contain colons, so only the trailing segments are fixed: an all-digit last segment is ``n``,
    the item kind is a closed non-numeric vocabulary and the ordinal is digits, so everything between the source kind
    and the ordinal is the source ID.
    """
    parts = key.split(":")
    n = None
    if parts[-1].isdigit():
        n = int(parts.pop())
    item_kind = parts.pop()
    ordinal = int(parts.pop())
    source_kind = parts.pop(0)
    return source_kind, ":".join(parts), ordinal, item_kind, n


class RoundTripTest(unittest.TestCase):
    def test_the_resolve_request_with_one_item_of_each_kind_round_trips(self):
        request, same = round_trip(InboxResolveRequest, RESOLVE)
        self.assertTrue(same)
        self.assertEqual([item["kind"] for item in request.model_dump(mode="json")["items"]],
                         ["result", "answer", "track", "dependency", "blocker", "information"])
        self.assertEqual(request.schema_version, contracts.SCHEMA_VERSION)

    def test_an_ordinary_notification_round_trips_with_no_items(self):
        request, same = round_trip(InboxResolveRequest, {"event_id": "2b3c4d"})
        self.assertTrue(same)
        self.assertIsNone(request.items)

    def test_every_source_kind_round_trips_first_class(self):
        """All four owner channels are in scope; a chat, thread or note source carries only its ID."""
        for kind, source_id in (("signoff_submission", "2b3c4d"), ("owner_note", NOTE_ID),
                                ("owner_thread", THREAD_ID), ("owner_chat", CHAT_ID)):
            request, same = round_trip(InboxResolveRequest, {"source": {"kind": kind, "id": source_id}})
            self.assertTrue(same)
            self.assertEqual(request.source.kind, kind)
            self.assertEqual(set(request.model_dump(mode="json")["source"]), {"kind", "id"})
        self.assertNotIn("pending_q2", json.dumps(json_schemas()))

    def test_the_list_request_round_trips_with_todays_paging_defaults(self):
        request, same = round_trip(InboxListRequest, {})
        self.assertTrue(same)
        self.assertEqual((request.after, request.limit), (0, 20))
        request, same = round_trip(InboxListRequest, {"event_id": "42", "response_detail": "full"})
        self.assertTrue(same)

    def test_the_list_row_round_trips(self):
        row, same = round_trip(InboxListRow, ROW)
        self.assertTrue(same)
        self.assertEqual(row.status, "open")

    def test_a_notification_row_round_trips_with_kind_present(self):
        """An event with no owner input is ``notification``; ``event_type`` says which."""
        value = {"id": "2b3c4d", "kind": "notification", "status": "open", "schema_version": 1,
                 "event_type": "agent_message"}
        row, same = round_trip(InboxListRow, value)
        self.assertTrue(same)
        self.assertEqual(row.kind, "notification")
        self.assertEqual(sorted(json_schemas()["inbox_list_row"]["properties"]["kind"]["enum"]),
                         sorted([*contracts.SOURCE_KINDS, "notification"]))

    def test_the_detail_read_round_trips(self):
        detail, same = round_trip(InboxDetail, DETAIL)
        self.assertTrue(same)
        self.assertEqual(detail.next_action.tool, "inbox_resolve")

    def test_the_full_detail_round_trips_and_returns_the_whole_legacy_clause(self):
        long_text = "x" * 300
        detail, same = round_trip(FullInboxDetail, {**DETAIL, "asks": [{"clause": "c1", "kind": "result",
                                                                       "text": long_text}]})
        self.assertTrue(same)
        self.assertEqual(detail.asks[0].text, long_text)

    def test_the_compact_receipt_round_trips(self):
        receipt, same = round_trip(CompactReceipt, RECEIPT)
        self.assertTrue(same)
        self.assertEqual(receipt.event_state, "partial")

    def test_the_full_receipt_round_trips_with_the_stable_key(self):
        value = {**RECEIPT, "saved": [{"clause": "c1", "kind": "result", "id": "9x8y7z",
                                       "key": "signoff_submission:2b3c4d:1:result"}]}
        receipt, same = round_trip(FullReceipt, value)
        self.assertTrue(same)
        self.assertEqual(receipt.saved[0].key, "signoff_submission:2b3c4d:1:result")

    def test_a_key_whose_source_id_has_a_colon_round_trips_for_each_owner_kind(self):
        """The real IDs of owner_note, owner_thread and owner_chat contain a colon; the key keeps all of it."""
        for source_kind, source_id in (("owner_note", NOTE_ID), ("owner_thread", THREAD_ID),
                                       ("owner_chat", CHAT_ID)):
            key = f"{source_kind}:{source_id}:1:track"
            item, same = round_trip(FullSavedItem, {"clause": "c1", "kind": "track", "id": "9x8y7z", "key": key})
            self.assertTrue(same)
            self.assertEqual(item.key, key)
            self.assertEqual(parse_key(key), (source_kind, source_id, 1, "track", None))

    def test_a_key_with_a_colon_and_the_optional_n_parses_back_from_the_right(self):
        item = FullSavedItem.model_validate({"clause": "c1", "kind": "track", "id": "9x8y7z",
                                             "key": "owner_chat:chat:42:1:track:2"})
        self.assertEqual(parse_key(item.key), ("owner_chat", CHAT_ID, 1, "track", 2))
        # The ordinal is the first all-digit segment read from the right after the item kind, never part of the ID.
        self.assertEqual(parse_key("owner_note:task-note:42:12:information"), ("owner_note", NOTE_ID, 12,
                                                                              "information", None))

    def test_the_stale_version_refusal_round_trips(self):
        stale, same = round_trip(StaleVersion, {"current_version": 4, "receipt": {"event_state": "open"},
                                                "cause": "revision_conflict"})
        self.assertTrue(same)
        self.assertEqual(stale.code, "stale_version")

    def test_the_watcher_opening_round_trips_and_takes_no_schema_version(self):
        opening, same = round_trip(WatcherOpening, OPENING)
        self.assertTrue(same)
        self.assertEqual(opening.window.start, "2026-12-12T04:00:00Z")
        self.assertNotIn("schema_version", WatcherOpening.model_json_schema()["properties"])

    def test_the_watcher_report_round_trips_with_no_run_id(self):
        value = {"items": [{"kind": "stalled_work", "text": "The offer page is still not sent.",
                            "evidence": "Owner, 2026-12-11 09:14: \"send it before Friday\""}],
                 "summary": "One thing is stalled."}
        report, same = round_trip(WatcherReport, value)
        self.assertTrue(same)
        self.assertEqual(report.schema_version, contracts.SCHEMA_VERSION)
        self.assertNotIn("run_id", WatcherReport.model_json_schema()["properties"])
        # v2.6, additive: what the tool sends now; a report without them, as above, is still a valid payload.
        report, same = round_trip(WatcherReport, {**value, "window_receipt": "0f1e2d3c4b5a6978", "items": [
            {**value["items"][0], "record": "4k5m6n", "check_receipt": "9a8b7c6d5e4f3021"}]})
        self.assertTrue(same)
        self.assertEqual((report.items[0].record, report.items[0].check_receipt, report.window_receipt),
                         ("4k5m6n", "9a8b7c6d5e4f3021", "0f1e2d3c4b5a6978"))

    def test_an_empty_watcher_report_round_trips(self):
        report, same = round_trip(WatcherReport, {"summary": "Nothing needs you this hour."})
        self.assertTrue(same)
        self.assertEqual(report.items, [])


class RefusalTest(unittest.TestCase):
    def refused(self, model, value):
        with self.assertRaises(ValidationError):
            model.model_validate(value)

    def test_the_resolve_request_needs_exactly_one_of_event_id_and_source(self):
        self.refused(InboxResolveRequest, {})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "source": {"kind": "owner_note", "id": NOTE_ID}})

    def test_an_event_id_is_a_public_short_id_or_the_internal_integer(self):
        InboxResolveRequest.model_validate({"event_id": "42"})
        self.refused(InboxResolveRequest, {"event_id": "0"})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4"})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d0"})

    def test_a_source_kind_is_one_of_the_four(self):
        self.refused(InboxResolveRequest, {"source": {"kind": "email", "id": "x1"}})
        # ``notification`` is a row value only: a notification is resolved by event_id, not by a source.
        self.refused(InboxResolveRequest, {"source": {"kind": "notification", "id": "2b3c4d"}})

    def test_a_row_kind_is_required_and_one_of_the_five(self):
        row = {key: value for key, value in ROW.items() if key != "kind"}
        self.refused(InboxListRow, row)
        self.refused(InboxListRow, {**ROW, "kind": "email"})
        InboxListRow.model_validate({**ROW, "kind": "notification"})

    def test_expected_version_is_refused_beside_source_and_kept_with_event_id(self):
        """Owner messages are immutable, so a source carries no version to fence."""
        self.refused(InboxResolveRequest, {"source": {"kind": "owner_chat", "id": CHAT_ID}, "expected_version": 1})
        request, same = round_trip(InboxResolveRequest, {"source": {"kind": "owner_thread", "id": THREAD_ID}})
        self.assertTrue(same)
        self.assertIsNone(request.expected_version)
        request, same = round_trip(InboxResolveRequest, {"event_id": "2b3c4d", "expected_version": 3})
        self.assertTrue(same)
        self.assertEqual(request.expected_version, 3)
        # An event that shows no source version (a direct message, a dispatch) still resolves without one.
        self.assertIsNone(InboxResolveRequest.model_validate({"event_id": "2b3c4d"}).expected_version)

    def test_a_result_needs_its_evidence(self):
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [{"kind": "result", "clause": "c1"}]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{"kind": "result", "clause": "c1",
                                                      "evidence": {"kind": "email", "id": "x1"}}]})

    def test_an_answer_needs_its_reply_id(self):
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [{"kind": "answer", "clause": "c1"}]})

    def test_a_track_needs_an_existing_or_new_task_and_its_outcome_fields(self):
        base = {"kind": "track", "clause": "c1", "description": "Send it.",
                "evidence_requirement": "The sent message ID.", "next_actor_id": "7p8q9r",
                "next_check_at": "2026-12-13T09:00:00Z"}
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [base]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{**base, "task_id": "4k5m6n", "task": {"title": "T"}}]})
        missing = dict(base, task_id="4k5m6n")
        missing.pop("next_check_at")
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [missing]})
        missing = dict(base, task_id="4k5m6n")
        missing.pop("next_actor_id")
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [missing]})

    def test_a_dependency_needs_its_ref_and_a_blocker_its_text(self):
        base = {"description": "Waiting.", "evidence_requirement": "The signed contract.",
                "next_actor_id": "7p8q9r", "next_check_at": "2026-12-13T09:00:00Z", "task_id": "4k5m6n"}
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [{"kind": "dependency", **base}]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{"kind": "dependency", **base,
                                                      "ref": {"type": "email", "id": "x1"}}]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [{"kind": "blocker", **base}]})

    def test_a_new_clause_carries_its_text(self):
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "items": [{"kind": "information"}]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{"kind": "information", "text": "x" * 201}]})
        InboxResolveRequest.model_validate({"event_id": "2b3c4d",
                                            "items": [{"kind": "information", "text": "x" * 200}]})

    def test_a_clause_name_is_c_followed_by_digits(self):
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{"kind": "information", "clause": "zzz"}]})
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d",
                                           "items": [{"kind": "information", "clause": "c0"}]})

    def test_an_unknown_field_is_refused_everywhere(self):
        self.refused(InboxResolveRequest, {"event_id": "2b3c4d", "priority": 1})
        self.refused(InboxListRequest, {"page": 2})
        self.refused(InboxListRow, {**ROW, "owner_text": "x"})
        self.refused(CompactReceipt, {**RECEIPT, "keys": []})
        self.refused(WatcherOpening, {**OPENING, "period": {"start": "a", "end": "b"}})
        self.refused(WatcherReport, {"summary": "x", "run_id": "2b3c4d"})
        self.refused(StaleVersion, {"current_version": 4, "receipt": {"event_state": "open"},
                                    "cause": "revision_conflict", "retryable": True})

    def test_a_receipt_state_is_one_of_todays_states(self):
        self.refused(CompactReceipt, {"event_state": "done"})
        self.refused(CompactReceipt, {"event_state": "open", "run_state": "started"})

    def test_the_report_takes_at_most_twelve_items_and_a_summary_up_to_4000(self):
        item = {"kind": "stalled_work", "text": "t", "evidence": "e"}
        WatcherReport.model_validate({"items": [item] * 12, "summary": "s"})
        self.refused(WatcherReport, {"items": [item] * 13, "summary": "s"})
        self.refused(WatcherReport, {"summary": ""})
        self.refused(WatcherReport, {"summary": "x" * 4001})
        self.refused(WatcherReport, {"items": [{"kind": "stalled_work", "text": "t"}], "summary": "s"})
        self.refused(WatcherReport, {"items": [{**item, "kind": "reminder"}], "summary": "s"})

    def test_the_opening_run_id_is_a_public_short_id(self):
        self.refused(WatcherOpening, {**OPENING, "run_id": "3f2a1b0c-9d8e-4f70-8a61-5b4c3d2e1f00"})


class AskTextTest(unittest.TestCase):
    """The request keeps 1..200; a stored legacy clause is cut in the compact detail."""

    def test_a_legacy_clause_longer_than_two_hundred_is_cut_and_marked(self):
        ask = ask_from_clause("c1", "information", "x" * 250)
        self.assertEqual(len(ask.text), contracts.CLAUSE_TEXT_MAX)
        self.assertTrue(ask.text_cut)

    def test_a_clause_up_to_two_hundred_keeps_its_text_unmarked(self):
        ask = ask_from_clause("c1", "information", "x" * 200)
        self.assertEqual(len(ask.text), 200)
        self.assertFalse(ask.text_cut)

    def test_the_legacy_bound_still_holds_for_a_stored_clause(self):
        self.assertEqual(contracts.LEGACY_CLAUSE_TEXT_MAX, 8000)
        Ask.model_validate({"clause": "c1", "kind": "information", "text": "x" * 200})
        with self.assertRaises(ValidationError):
            Ask.model_validate({"clause": "c1", "kind": "information", "text": "x" * 201})


class ReceiptBudgetTest(unittest.TestCase):
    def test_a_ten_item_compact_receipt_fits_four_thousand_characters(self):
        receipt = CompactReceipt(
            saved=[{"clause": f"c{index}", "kind": contracts.ITEM_KINDS[index % len(contracts.ITEM_KINDS)],
                    "id": "9x8y7z"} for index in range(1, 11)],
            remaining=[f"c{index}" for index in range(11, 21)],
            missing=[{"clause": "c21", "kind": "result", "fields": ["evidence"]},
                     {"clause": "c22", "kind": "track", "fields": ["next_check_at", "next_actor_id"]},
                     {"clause": "c23", "kind": "dependency", "fields": ["ref"]}],
            conflicts=[{"clause": "c24", "kind": "answer", "reason": "The reply ID belongs to another event."},
                       {"clause": "c25", "kind": "blocker", "reason": "An outcome with this key exists."}],
            event_state="partial", run_state="done")
        text = json.dumps(receipt.model_dump(mode="json"))
        self.assertLess(len(text), 4000)


class ClauseRuleTest(unittest.TestCase):
    def test_the_interface_takes_an_item_and_its_context_and_returns_a_verdict(self):
        class Accepts(ClauseRule):
            def judge(self, item, context):
                return ClauseVerdict(status="accepted")

        verdict = Accepts().judge({"kind": "information"}, {"input": {}})
        self.assertEqual((verdict.status, verdict.reasons), ("accepted", ()))
        missing = ClauseVerdict(status="missing", reasons=("the reply ID is not visible to you",))
        self.assertEqual(missing.reasons, ("the reply ID is not visible to you",))


class SchemaSnapshotTest(unittest.TestCase):
    def test_the_exported_resolve_schema_refuses_a_version_beside_source(self):
        """The half of the version rule a schema can carry: forbidden beside source. The rest is server-side."""
        schema = json_schemas()["inbox_resolve_request"]
        validator = Draft202012Validator(schema)
        validator.validate({"source": {"kind": "owner_chat", "id": CHAT_ID}})
        validator.validate({"event_id": "2b3c4d"})
        validator.validate({"event_id": "2b3c4d", "expected_version": 3})
        with self.assertRaises(SchemaValidationError):
            validator.validate({"source": {"kind": "owner_note", "id": NOTE_ID}, "expected_version": 1})

    def test_the_schema_snapshot_matches_the_committed_file(self):
        self.assertTrue(SNAPSHOT.is_file(), f"missing snapshot {SNAPSHOT}")
        committed = json.loads(SNAPSHOT.read_text())
        current = json.loads(json.dumps(json_schemas()))
        if committed != current:
            changed = sorted(name for name in set(committed) | set(current)
                             if committed.get(name) != current.get(name))
            self.fail(f"the exported schemas changed: {changed}. A schema change is a new SCHEMA_VERSION: write "
                      f"{SNAPSHOT.name} beside the old one and point this test at it, never edit the old file.")
        self.assertEqual(sorted(current), ["compact_receipt", "full_inbox_detail", "full_receipt", "inbox_detail",
                                           "inbox_list_request", "inbox_list_response", "inbox_list_row",
                                           "inbox_resolve_request", "stale_version", "task_evidence",
                                           "watcher_opening", "watcher_promises", "watcher_report"])

    def test_every_exported_object_is_closed(self):
        for name, schema in json_schemas().items():
            self.assertIs(schema.get("additionalProperties"), False, name)
            for definition, part in schema.get("$defs", {}).items():
                self.assertIs(part.get("additionalProperties"), False, f"{name}:{definition}")


class VersionTwoTest(unittest.TestCase):
    """The additive v2 changes."""

    def test_version_one_stays_frozen_beside_version_two(self):
        self.assertEqual(contracts.SCHEMA_VERSION, 2)
        self.assertTrue((SNAPSHOT.parent / "contracts-v1.json").is_file())
        self.assertEqual(InboxResolveRequest.model_validate({**RESOLVE, "schema_version": 1}).schema_version, 1)

    def test_complete_is_allowed_with_a_source_and_no_items(self):
        request = InboxResolveRequest.model_validate({"source": {"kind": "owner_chat", "id": CHAT_ID},
                                                      "complete": True})
        self.assertTrue(request.complete)
        self.assertFalse(InboxResolveRequest.model_validate(RESOLVE).complete)

    def test_the_list_response_carries_the_five_status_counts(self):
        status = {"new": 1, "needs_owner": 0, "unaccounted": 2, "needs_attention": 0, "blank_acknowledged": 3}
        response = contracts.InboxListResponse.model_validate({"items": [{**ROW, "summary": ""}], "next_cursor": 7,
                                                               "status": status})
        self.assertEqual(response.status.unaccounted, 2)
        other_caller = contracts.InboxListResponse.model_validate({"items": [], "status": {"new": 4}})
        self.assertIsNone(other_caller.status.needs_owner)
        with self.assertRaises(ValidationError):
            contracts.InboxListResponse.model_validate({"items": [], "status": {"needs_owner": 1}})
        with self.assertRaises(ValidationError):
            contracts.InboxListResponse.model_validate({"items": [], "status": {**status, "new": -1}})
        with self.assertRaises(ValidationError):
            InboxListRow.model_validate({**ROW, "summary": "x" * 201})

    def test_a_task_receipt_names_outcomes_and_never_both(self):
        receipt = CompactReceipt.model_validate({
            "saved": [{"outcome": "2b3c4d", "kind": "result", "id": "9x8y7z"}],
            "missing": [{"outcome": "4k5m6n", "kind": "result", "fields": ["evidence"]}],
            "event_state": "partial"})
        self.assertEqual(receipt.saved[0].outcome, "2b3c4d")
        for entry in ({"kind": "result"}, {"clause": "c1", "outcome": "2b3c4d", "kind": "result"}):
            with self.assertRaises(ValidationError):
                CompactReceipt.model_validate({"saved": [entry], "event_state": "open"})
        evidence = contracts.TaskEvidence.model_validate({"outcome_id": "2b3c4d",
                                                          "evidence": {"kind": "receipt", "id": "9x8y7z"}})
        self.assertEqual(evidence.evidence.kind, "receipt")
        moved = contracts.TaskEvidence.model_validate({"outcome_id": "2b3c4d", "evidence": {"kind": "action", "id": "9x8y7z"},
                                                       "next_actor_id": "7p8q9r", "next_check_at": "2026-12-16T09:00:00Z"})
        self.assertEqual(moved.next_check_at, "2026-12-16T09:00:00Z")
        self.assertIsNone(evidence.next_actor_id)

    def test_a_watcher_report_receipt_takes_the_report_kinds_by_position_without_an_id(self):
        receipt = CompactReceipt.model_validate({"saved": [{"clause": "c1", "kind": "unrecorded_ask"},
                                                           {"clause": "c2", "kind": "someone_waiting"}],
                                                 "event_state": "handled", "run_state": "done"})
        self.assertEqual([item.kind for item in receipt.saved], ["unrecorded_ask", "someone_waiting"])
        with self.assertRaises(ValidationError):
            CompactReceipt.model_validate({"saved": [{"clause": "c1", "kind": "stalled_work", "id": "2b3c4d"}],
                                           "event_state": "handled"})
        with self.assertRaises(ValidationError):
            CompactReceipt.model_validate({"missing": [{"clause": "c1", "kind": "stalled_work", "fields": ["text"]}],
                                           "event_state": "handled"})

    def test_the_detail_shows_at_most_five_readable_tasks_with_their_workers(self):
        task = {"id": "4k5m6n", "title": "Venue booking", "status": "done", "closed_at": "2026-11-27T18:02:27Z",
                "archived": True, "workers": [{"id": "7p8q9r", "name": "Folio", "inactive": True},
                                              {"id": "2b3c4d", "name": "Owner"}]}
        detail = InboxDetail.model_validate({**DETAIL, "tasks": [task], "tasks_total": 1})
        self.assertTrue(detail.tasks[0].workers[0].inactive)
        self.assertIsNone(InboxDetail.model_validate(DETAIL).tasks)
        with self.assertRaises(ValidationError):
            InboxDetail.model_validate({**DETAIL, "tasks": [task] * 6, "tasks_total": 6})
        with self.assertRaises(ValidationError):
            InboxDetail.model_validate({**DETAIL, "tasks": [{**task, "archived": False}], "tasks_total": 1})

    def test_the_promise_read_lists_clause_rows_and_outcome_rows(self):
        clause_row = {"reason": "no_disposition", "text": "Book the venue", "at": "2026-12-13T08:00:00Z",
                      "source": {"kind": "owner_chat", "id": CHAT_ID}, "clause": "c3"}
        outcome_row = {"reason": "unsettled_on_closed_task", "text": "Venue confirmation", "at": "2026-12-13T08:00:00Z",
                       "task_id": "4k5m6n", "outcome_id": "2b3c4d"}
        read = contracts.WatcherPromises.model_validate({"window": {"start": "2026-12-13T04:00:00Z",
                                                                    "end": "2026-12-13T12:00:00Z"},
                                                         "items": [clause_row, outcome_row], "total": 2})
        self.assertEqual(read.items[1].reason, "unsettled_on_closed_task")
        for broken in ({**clause_row, "clause": None}, {**outcome_row, "item_kind": "track"},
                       {**clause_row, "reason": "open"}):
            with self.assertRaises(ValidationError):
                contracts.Promise.model_validate(broken)


class PendingReplyTest(unittest.TestCase):
    """v2.2: a same-turn chat answer before its reply row exists."""

    def test_an_answer_takes_exactly_one_of_reply_id_or_pending_reply(self):
        request = InboxResolveRequest.model_validate({"source": {"kind": "owner_chat", "id": CHAT_ID}, "items": [
            {"kind": "answer", "text": "Which room last year", "pending_reply": True}]})
        self.assertTrue(request.items[0].pending_reply)
        for item in ({"kind": "answer", "clause": "c1"},
                     {"kind": "answer", "clause": "c1", "reply_id": "9x8y7z", "pending_reply": True}):
            with self.assertRaises(ValidationError):
                InboxResolveRequest.model_validate({"source": {"kind": "owner_chat", "id": CHAT_ID}, "items": [item]})

    def test_the_receipt_keeps_a_pending_answer_in_remaining_and_lists_it_as_pending(self):
        receipt = CompactReceipt.model_validate({"remaining": ["c1"], "pending": [{"clause": "c1", "kind": "answer"}],
                                                 "event_state": "partial"})
        self.assertEqual(receipt.pending[0].clause, "c1")
        self.assertIsNone(CompactReceipt.model_validate({"event_state": "open"}).pending)
        closing = CompactReceipt.model_validate({"event_state": "open", "next_action": {
            "tool": "inbox_resolve", "arguments": {"event_id": "2b3c4d", "complete": True,
                                                   "items": [{"kind": "information", "text": "Noted"}]}}})
        self.assertEqual(closing.next_action.tool, "inbox_resolve")
        with self.assertRaises(ValidationError):
            CompactReceipt.model_validate({"pending": [{"clause": "c1", "kind": "track"}], "event_state": "partial"})


class ShortDependencyTest(unittest.TestCase):
    """v2.5: a dependency on a Signoff with no Task, the form other recipients may send."""

    def resolve(self, item):
        return InboxResolveRequest.model_validate({"event_id": "2b3c4d", "items": [item]})

    def test_the_short_form_is_a_signoff_ref_alone(self):
        item = self.resolve({"kind": "dependency", "clause": "c2", "ref": {"type": "signoff", "id": "2b3c4d"}}).items[0]
        self.assertIsNone(item.task_id)

    def test_the_short_form_refuses_other_refs_and_outcome_fields(self):
        for item in ({"kind": "dependency", "clause": "c2", "ref": {"type": "task", "id": "4k5m6n"}},
                     {"kind": "dependency", "clause": "c2", "ref": {"type": "signoff", "id": "2b3c4d"},
                      "description": "Waiting."}):
            with self.assertRaises(ValidationError):
                self.resolve(item)

    def test_the_full_form_still_needs_its_outcome_fields(self):
        with self.assertRaises(ValidationError):
            self.resolve({"kind": "dependency", "clause": "c2", "task_id": "4k5m6n",
                          "ref": {"type": "signoff", "id": "2b3c4d"}})


if __name__ == "__main__":
    unittest.main()