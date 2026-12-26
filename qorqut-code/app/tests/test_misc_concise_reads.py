"""The compact defaults of the capability view, the conversation search, a timeline filing and the agent index.

Each keeps what the next call needs (the ids, the revisions, the owner's words, the item's own state) and bounds the rest,
and response_detail=full returns the operation's whole result unchanged. Invented data only.
"""
import json
import unittest

from qorqut.transport.mcp_presentation import COMPACT_OPERATIONS, present, serialize, split_detail


def capabilities():
    return {"status": "ok", "data": {
        "account_id": "account-1",
        "capabilities": ["urn:example:core", "urn:example:mail"],
        "account_capabilities": ["urn:example:mail"],
        "folder_state": "state-1",
        "actions": ["message_update", "send"],
        "folders": [
            {"id": "folder-inbox", "name": "Inbox", "role": "inbox", "parentId": None, "isSubscribed": True,
             "sortOrder": 1, "totalEmails": 12, "unreadEmails": 3,
             "myRights": {"mayReadItems": True, "maySetSeen": True, "mayDelete": False}},
            {"id": "folder-child", "name": "Clients", "parentId": "folder-inbox", "isSubscribed": False,
             "sortOrder": 2, "myRights": {"mayReadItems": True}},
        ],
        "identities": [
            {"id": "identity-1", "name": "Owner Name", "email": "owner@example.test", "replyTo": None,
             "bcc": "hidden@example.test"},
            {"id": "identity-2", "name": "Alias", "email": "alias@example.test", "replyTo": "reply@example.test"},
        ],
    }}


def conversation():
    def followed(count, reply=True):
        records = [{"at": f"2026-12-02T10:0{index}:00.000000Z",
                    "record": {"type": "task", "id": f"task-{index}", "project_id": None, "title": f"Task {index}"},
                    "change": f"Change {index} " + "x" * 200} for index in range(count)]
        sent = [{"at": f"2026-12-02T10:1{index}:00.000000Z", "id": f"card-{index}", "operation": "whatsapp_send",
                 "about": f"to Person {index}, “Hello”", "result": "completed"} for index in range(count)]
        return {"reply": {"at": "2026-12-02T10:09:00.000Z", "preview": "The reply " + "y" * 180} if reply else None,
                "records": records, "outcomes": sent, **({"more_records": 2} if count else {"note": "Nothing was matched"})}

    return {"status": "ok", "data": {
        "since": "2026-12-02T00:00:00.000000Z", "until": "2026-12-03T00:00:00.000000Z", "channels": ["chat"],
        "items": [
            {"id": "chat:owner-1", "at": "2026-12-02T10:00:00.000000Z", "channel": "chat", "by": "owner",
             "via": "chat", "agent": {"id": "agent-1", "name": "Ordubashy", "role": "ordubashy"}, "text": "Please file the invoice.",
             "chars": 24, "truncated": False, "redacted": False, "followed_by": followed(5)},
            {"id": "chat:owner-2", "at": "2026-12-02T11:00:00.000000Z", "channel": "chat", "by": "owner",
             "via": "telegram", "agent": {"id": "agent-2", "name": "Quotes", "role": "session"}, "text": "Never",
             "chars": 11, "truncated": True, "redacted": False, "followed_by": followed(0, reply=False)},
        ],
        "nothing_matched": 1, "chat_covered_from": "2026-11-13T00:00:00.000000Z", "gaps": [], "next_cursor": None}}


def filing():
    return {"status": "ok", "data": {
        "item": {"type": "task", "id": "task-1", "project_id": None},
        "revision": 42,
        "filed": {"entries": ["entry-1"], "questions": [], "closed": ["question-1"],
                  "skipped": [{"kind": "fact", "text": "Already stands", "stands_as": "entry-0"}]},
        "state": {"item": {"type": "task", "id": "task-1", "project_id": None}, "revision": 42,
                  "goal": {"id": "entry-0", "text": "Ship it", "created_at": "2026-12-01T00:00:00Z", "sequence": 1},
                  "decisions": [{"id": "entry-1", "text": "One decision", "created_at": "2026-12-01T00:00:00Z",
                                 "sequence": 2}],
                  "facts": [], "progress": None,
                  "questions": [{"id": "question-2", "text": "Which one?", "blocking": True, "raised_by": "owner",
                                 "created_at": "2026-12-01T00:00:00Z", "sequence": 3}]},
        "text": "Task \"Ship it\" — what holds now (revision 42)\nDecisions:\n- [entry-1] One decision (1 Dec)",
        "warning": "This item's standing state is now 3100 characters; remove the entries that no longer hold."}}


def activity():
    def session(index):
        return {"session_id": f"session-{index}", "runtime": "claude-code", "state": "idle",
                "last_seen_at": f"2026-12-0{index}T10:00:00.000000Z", "work_updated_at": None,
                "work_reviewed_at": None, "work_revision": index, "items": [{"task_id": f"task-{index}",
                "summary": f"Work {index}", "blocked": False}], "checkpoint": None, "inbox_owner": True,
                "work_stale": False}

    return {"status": "ok", "data": {
        "agents": [
            {"agent_id": "agent-1", "name": "atlas", "display_name": "atlas", "role_id": "session",
             "project_id": None, "project_slug": None, "project_name": "Global", "state": "idle",
             "last_seen_at": "2026-12-05T10:00:00.000000Z", "sessions": [session(index) for index in range(5, 0, -1)],
             "inbox": {"state": "idle"}, "availability": "available"},
            {"agent_id": "agent-2", "name": "folio", "display_name": "folio", "role_id": "session",
             "project_id": None, "project_slug": None, "project_name": "Global", "state": "idle",
             "last_seen_at": "2026-12-02T10:00:00.000000Z", "sessions": [session(1)], "inbox": {"state": "idle"},
             "availability": "available"},
        ],
        "next_cursor": "cursor-1", "as_of": "2026-12-05T10:00:00.000000Z"}}


class CompactTests(unittest.TestCase):
    def test_the_capability_view_keeps_the_ids_and_drops_the_rights(self):
        full = capabilities()
        compact = present("fastmail_capabilities_get", full)["data"]

        self.assertEqual((compact["account_id"], compact["actions"], compact["capabilities"]),
                         ("account-1", ["message_update", "send"], ["urn:example:core", "urn:example:mail"]))
        self.assertEqual(compact["folders"][0],
                         {"id": "folder-inbox", "name": "Inbox", "role": "inbox", "totalEmails": 12, "unreadEmails": 3})
        self.assertEqual(compact["folders"][1], {"id": "folder-child", "name": "Clients"})
        self.assertEqual(compact["identities"][0],
                         {"id": "identity-1", "name": "Owner Name", "email": "owner@example.test"})
        # The rights, parents and ordering and the identity's reply-to and bcc are read through their own lists.
        self.assertNotIn("myRights", json.dumps(compact))
        self.assertEqual(compact["not_included"],
                         ["folder rights, parents and ordering", "identity reply-to and bcc"])
        self.assertIn("fastmail_folders_list", compact["next_read"])
        self.assertEqual(present("fastmail_capabilities_get", full)["response_detail"], "compact")

    def test_the_conversation_keeps_the_hit_and_bounds_what_followed_it(self):
        full = conversation()
        compact = present("conversation_history_search", full)["data"]
        first, second = compact["items"]

        # What every row would repeat, and what the id already says, is not in it.
        self.assertEqual({key: value for key, value in first.items() if key != "followed_by"},
                         {"id": "chat:owner-1", "at": "2026-12-02T10:00Z", "text": "Please file the invoice."})
        source = full["data"]["items"][0]["followed_by"]
        self.assertEqual(first["followed_by"]["reply"], source["reply"]["preview"])
        self.assertEqual(first["followed_by"]["record_count"], 7)
        self.assertEqual(first["followed_by"]["first_change"],
                         {"type": "task", "id": "task-0", "title": "Task 0", "change": source["records"][0]["change"]})
        self.assertEqual((first["followed_by"]["outcome_count"], [line["about"] for line in first["followed_by"]["outcomes"]]),
                         (5, [f"to Person {index}, “Hello”" for index in range(3)]))
        # Nothing matched is said as that, never as a missing reply or a count of none; a cut text names its whole length.
        self.assertEqual(second, {"id": "chat:owner-2", "at": "2026-12-02T11:00Z", "via": "telegram", "text": "Never", "chars": 11,
                                  "agent": {"id": "agent-2", "name": "Quotes"}, "followed_by": {"note": "Nothing was matched"}})
        self.assertEqual(set(compact), {"since", "until", "items"})
        self.assertEqual(present("conversation_history_search", full, "full"), full)

    def test_a_filing_returns_its_ids_and_what_stands_rather_than_the_whole_state(self):
        full = filing()
        # Both filings go through Timeline.file() and answer with the same shape.
        for name in ("timeline_file", "timeline_file_answer"):
            with self.subTest(name=name):
                result = present(name, full)
                receipt = result["data"]
                self.assertEqual(result["response_detail"], "compact")

                # The item the filing names stays; a null project_id is the Global default and is left out.
                self.assertEqual(receipt["item"], {"type": "task", "id": "task-1"})
                self.assertEqual(receipt["revision"], 42)
                self.assertEqual(receipt["filed"]["entries"], ["entry-1"])
                self.assertEqual(receipt["filed"]["closed"], ["question-1"])
                self.assertEqual(receipt["filed"]["skipped"],
                                 [{"kind": "fact", "text": "Already stands", "stands_as": "entry-0"}])
                self.assertEqual(receipt["warning"], full["data"]["warning"])
                self.assertEqual(receipt["standing"], {"goal": True, "decisions": 1, "facts": 0, "progress": False,
                                                       "questions": 1})
                self.assertIn("timeline_get", receipt["next_read"])
                self.assertNotIn("state", receipt)
                self.assertNotIn("text", receipt)
                # The state text itself is gone; only its counts stand.
                self.assertNotIn("One decision", json.dumps(receipt))
                self.assertNotIn("Which one?", json.dumps(receipt))

    def test_the_agent_index_lists_the_newest_sessions_of_each_agent_and_counts_the_rest(self):
        full = activity()
        compact = present("agents_activity_list", full)["data"]
        first, second = compact["agents"]

        self.assertEqual(first["agent_id"], "agent-1")
        self.assertEqual([session["session_id"] for session in first["sessions"]],
                         ["session-5", "session-4", "session-3"])
        self.assertEqual(first["session_count"], 5)
        # The newest session's work revision and items are what an agent passes back, and they stay.
        self.assertEqual(first["sessions"][0]["work_revision"], 5)
        self.assertEqual(first["sessions"][0]["items"][0]["task_id"], "task-5")
        self.assertEqual(second["sessions"][0]["session_id"], "session-1")
        self.assertNotIn("session_count", second)
        self.assertIn("session_count", compact["sessions_bounded"])
        self.assertEqual(compact["next_cursor"], "cursor-1")

    def test_the_summary_view_is_bounded_the_same_way(self):
        summary = present("agents_activity_list", activity(), "summary")["data"]

        self.assertEqual(len(summary["agents"][0]["sessions"]), 3)
        self.assertEqual(summary["agents"][0]["session_count"], 5)
        # The work items stay whole through the elision that keeps them: a replacement payload is never built here.
        self.assertIn("items", summary["agents"][0]["sessions"][0])
        self.assertEqual(summary["agents"][0]["work_items_replacement_safe"], False)

    def test_an_exact_session_read_is_never_cut(self):
        one = activity()
        one["data"]["agents"] = [one["data"]["agents"][0]]
        one["data"]["agents"][0]["sessions"] = one["data"]["agents"][0]["sessions"][:1]
        one["data"]["agents"][0]["sessions"][0].update(item_keys=["key-5"], items_complete=True,
                                                       items_replacement_safe=True)

        compact = present("agents_activity_list", one, arguments={"session_id": "session-5"})["data"]

        self.assertEqual(compact["agents"][0]["sessions"][0]["item_keys"], ["key-5"])
        self.assertNotIn("session_count", compact["agents"][0])
        self.assertNotIn("sessions_bounded", compact)


class FullDetailTests(unittest.TestCase):
    def test_full_detail_returns_the_operation_result_unchanged(self):
        for name, value in (("fastmail_capabilities_get", capabilities()),
                            ("conversation_history_search", conversation()),
                            ("timeline_file", filing()),
                            ("timeline_file_answer", filing()),
                            ("agents_activity_list", activity())):
            with self.subTest(name=name):
                self.assertIs(present(name, value, "full"), value)

    def test_response_detail_is_accepted_by_the_new_compact_operations(self):
        for name in ("fastmail_capabilities_get", "conversation_history_search", "timeline_file",
                     "timeline_file_answer"):
            with self.subTest(name=name):
                self.assertIn(name, COMPACT_OPERATIONS)
                self.assertEqual(split_detail(name, {"response_detail": "full"}), ({}, "full"))
        with self.assertRaises(Exception):
            split_detail("fastmail_capabilities_get", {"response_detail": "summary"})

    def test_the_tool_schema_declares_the_escape_hatch(self):
        from types import SimpleNamespace as NS
        from qorqut.transport import mcp

        registry = NS(get=lambda name: NS(name=name, transport_only=False, effect_kind="read", takes_revision=True,
                                          alias_bindings={}, input_schema={"type": "object", "properties": {}}))
        for name in ("fastmail_capabilities_get", "conversation_history_search", "timeline_file",
                     "timeline_file_answer"):
            with self.subTest(name=name):
                self.assertEqual(mcp.tool_schema(registry, name)["properties"]["response_detail"],
                                 mcp.mcp_presentation.DETAIL_SCHEMA)
        declared = mcp.tool_schema(registry, "timeline_get")
        self.assertNotIn("response_detail", declared["properties"])

    def test_the_compact_result_is_what_is_sent(self):
        sent = json.loads(serialize(present("fastmail_capabilities_get", capabilities())))

        self.assertEqual(sent["data"]["folders"][0], {"id": "folder-inbox", "name": "Inbox", "role": "inbox",
                                                      "totalEmails": 12, "unreadEmails": 3})
        self.assertIn("response_detail", sent)


class ShortRowTests(unittest.TestCase):
    """A list to pick from shows what the pick and the next call need, and says how to read the rest."""

    def shown(self, name, data):
        value = {"status": "ok", "data": data}
        before = json.dumps(value, sort_keys=True)
        shown = present(name, value)["data"]
        self.assertEqual(json.dumps(value, sort_keys=True), before)
        self.assertIs(present(name, value, "full"), value)
        return shown

    def test_a_schedule_row_keeps_what_its_tools_take(self):
        base = {"revision": 3, "scope": "global", "project_id": None, "status": "active", "next_at": "2099-01-20T09:00:00Z",
                "when": {"kind": "once", "at": "2099-01-20T09:00:00Z"}, "created_by": "agent-1", "last_slot": None}
        reminder = {"reminder_id": "r1", "recipient_id": "owner-1", "creator_id": "agent-1", "text": "Pay the invoice " * 20,
                    "time_critical": False, "due": True, "occurrence_id": "o1", "state": "due", "link_available": True,
                    "linked_item": {"type": "task", "id": "t1", "project_id": None, "label": "Invoices"}}
        shown = self.shown("schedules_list", {"next_cursor": None, "schedules": [
            {**base, "id": "r1", "name": "Pay the invoice", "kind": "message", "action": {"reminder_id": "r1", "target": "owner"},
             "approval": None, "reminder": reminder},
            {**base, "id": "s1", "name": "Weekly check", "kind": "session", "approval": {"signoff_id": "g1", "approved_by": "owner-1"},
             "action": {"title": "Weekly check", "type": "general", "model": "m", "brief": "Look at every open item. " * 40}}]})
        first, second = shown["schedules"]
        self.assertEqual((first["id"], first["revision"], first["status"], first["next_at"]),
                         ("r1", 3, "active", "2099-01-20T09:00:00Z"))
        self.assertEqual(first["reminder"], {"recipient_id": "owner-1", "state": "due", "occurrence_id": "o1",
                                             "linked_item": {"type": "task", "id": "t1"}})
        self.assertTrue(first["name"].startswith("Pay the invoice Pay") and first["name"].endswith("…"))
        self.assertEqual((second["action"]["type"], second["action"]["model"], second["approval"]),
                         ("general", "m", {"signoff_id": "g1"}))
        self.assertEqual(len(second["action"]["brief"]), 200)
        self.assertNotIn("title", second["action"])
        self.assertIn("schedules_get", shown["read"])

    def test_a_session_read_keeps_its_brief_and_newest_update_whole(self):
        updates = [{"id": f"u{number}", "session_id": "s1", "kind": "question", "text": "words " * 300, "read_at": None,
                    "output": {"file": "a.md"} if number == 2 else None, "created_at": f"2026-12-0{number}T10:00:00Z"}
                   for number in (3, 2, 1)]
        shown = self.shown("sessions_get", {"session": {"id": "s1", "title": "Film", "state": "question", "manager_id": "agent-1",
            "folder": "operations/x", "brief": "Do this. " * 400, "updates": updates, "last_update": {"kind": "question"}}})["session"]
        self.assertEqual((shown["brief"], shown["folder"]), ("Do this. " * 400, "operations/x"))
        self.assertEqual(shown["updates"][0]["text"], updates[0]["text"])
        self.assertEqual(shown["updates"][1:], [{"kind": "question", "created_at": "2026-12-02T10:00:00Z", "output": {"file": "a.md"}},
                                                {"kind": "question", "created_at": "2026-12-01T10:00:00Z"}])
        self.assertIn("response_detail=full", shown["updates_read"])

    def test_long_cells_are_cut_only_where_many_rows_are_looked_through(self):
        rows = [{"id": str(number), "revision": 1, "position": number, "cells": {"note": "n" * 300, "empty": None, "count": 0}}
                for number in range(11)]
        few = self.shown("tables_rows_list", {"items": rows[:10], "table_revision": 1})
        self.assertEqual([row["cells"] for row in few["items"]], [row["cells"] for row in rows[:10]])
        many = self.shown("tables_rows_list", {"items": rows, "table_revision": 1})
        self.assertEqual(many["items"][0]["cells"], {"note": "n" * 119 + "…", "empty": None, "count": 0})
        self.assertEqual(many["cells_cut"]["count"], 11)


if __name__ == "__main__":
    unittest.main()