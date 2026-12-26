"""The transcript producer: every kind of event from synthetic Claude Code and Codex records, tool call pairing across slices, and
the bodies that ``event_parts`` reads back."""
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest

from qorqut.native_archive._types import encode_component
from qorqut.trace import store, transcripts

AGENT = "11111111-1111-4111-8111-111111111111"
PEER = "22222222-2222-4222-8222-222222222222"
CONV = "aaaaaaaa-0000-4000-8000-000000000001"
NOW = "2026-12-03T12:00:30.000000Z"   # shortly after the first synthetic records: too young for a plain start
ME = f"agent:{AGENT}"


def stamp(second):
    return f"2026-12-03T12:00:{second:02d}.000Z"


def user(text, ts=1, *, uuid=None, origin="human", prompt="p1", **extra):
    value = {"type": "user", "sessionId": CONV, "uuid": uuid or f"u{ts}", "timestamp": stamp(ts), "promptId": prompt,
             "message": {"role": "user", "content": text}}
    if origin:
        value["origin"] = {"kind": origin}
    return {**value, **extra}


def queued(text, ts=1, *, uuid=None, origin="human", **attachment):
    return {"type": "attachment", "sessionId": CONV, "uuid": uuid or f"q{ts}", "timestamp": stamp(ts),
            "attachment": {"type": "queued_command", "prompt": text, "origin": {"kind": origin}, "commandMode": "prompt",
                           **attachment}}


def assistant(blocks, ts=2, *, mid="m1", stop=None, model="claude-sonnet", **extra):
    return {"type": "assistant", "sessionId": CONV, "uuid": f"a{ts}", "timestamp": stamp(ts), "requestId": "req1", **extra,
            "message": {"id": mid, "model": model, "stop_reason": stop, "content": blocks}}


def text(value):
    return {"type": "text", "text": value}


def use(call, name, arguments=None):
    return {"type": "tool_use", "id": call, "name": name, "input": arguments if arguments is not None else {}}


def result(call, content, ts=3, *, error=False, prompt="p1"):
    block = {"type": "tool_result", "tool_use_id": call, "content": content}
    if error:
        block["is_error"] = True
    return {"type": "user", "sessionId": CONV, "uuid": f"r{ts}", "timestamp": stamp(ts), "promptId": prompt,
            "message": {"role": "user", "content": [block]}}


def marker(kind, text_="body", ident="marker-12345678"):
    return f'<qorqut-system-input id="{ident}" type="{kind}">\n{text_}\n</qorqut-system-input>'


def envelope(**data):
    return json.dumps({"status": "ok", "data": data})


class Feed:
    """One parser run over synthetic records, each at its own offset."""

    def __init__(self, provider="claude", *, joins=None, state=None, fetch=None, persisted=None, now=NOW, base=0):
        self.records, self.next = [], base
        self.state = state or transcripts.State()
        self.parser = transcripts.new_parser(provider, AGENT, CONV, joins, self.state, fetch=fetch, persisted=persisted, now=now)

    def feed(self, *values):
        for value in values:
            length = 200 + len(json.dumps(value))
            record = SimpleNamespace(kind="json", value=value, offset=self.next, length=length, end=self.next + length)
            self.records.append(record)
            self.next += length
            self.parser.feed(record)
        return self

    def done(self):
        self.parser.finish()
        return self.parser.rows, self.parser.state_after(self.next, 1)

    def rows(self):
        return self.done()[0]

    def kinds(self):
        return [row["kind"] for row in self.rows()]


def one(rows, kind):
    found = [row for row in rows if row["kind"] == kind]
    assert len(found) == 1, (kind, [row["kind"] for row in rows])
    return found[0]


class FakeDatabase:
    """The operations tables the joins read, as an in-memory database."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript("""
            CREATE TABLE native_sessions (id TEXT, agent_id TEXT, provider TEXT, conversation_id TEXT,
                generation INTEGER, ended_at TEXT);
            CREATE TABLE native_captures (agent_id TEXT, provider TEXT, conversation_id TEXT, finalized INTEGER);
            CREATE TABLE native_inputs (id TEXT, agent_id TEXT, session_id TEXT, input_type TEXT, source_key TEXT, marker TEXT,
                metadata_json TEXT, evidence_json TEXT, created_at TEXT, state TEXT);
            CREATE TABLE native_replies (id TEXT, agent_id TEXT, provider TEXT, conversation_id TEXT, identity_kind TEXT,
                identity_key TEXT, origin TEXT, user_work INTEGER);
            CREATE TABLE compactions (id TEXT, agent_id TEXT, requested_at TEXT, request_json TEXT, opened_json TEXT);
            CREATE TABLE inbox_nudge_attempts (id TEXT, kind TEXT, event_ids_json TEXT);
        """)
        self.conn.execute("INSERT INTO native_sessions VALUES ('s1', ?, 'claude', ?, 1, NULL)", (AGENT, CONV))

    def input(self, ident, input_type, *, message_uuid=None, marker_=None, created="2026-12-03T11:59:50.500000Z",
              source_key="chat:1", metadata=None, state="submitted"):
        self.conn.execute("INSERT INTO native_inputs VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (ident, AGENT, "s1", input_type, source_key, marker_, json.dumps(metadata or {}),
                           json.dumps({"message_uuid": message_uuid, "queued": False}), created, state))
        return self

    def joins(self, directory=None):
        return transcripts.Joins(self.conn, AGENT, "claude", CONV, directory=directory)


class ClaudeInputTests(unittest.TestCase):
    def test_an_owner_message_typed_in_chat_joins_its_input_row_and_takes_its_time(self):
        db = FakeDatabase().input("in-1", "chat", message_uuid="u5")
        rows = Feed(joins=db.joins()).feed(user("Please send the file", 5)).rows()
        row = one(rows, "owner_message")
        self.assertEqual((row["actor"], row["target"], row["agent_id"], row["full"], row["producer"]),
                         ("owner", ME, AGENT, 1, "transcript"))
        self.assertEqual(row["ts"], "2026-12-03T11:59:50.500000Z")
        self.assertEqual(row["refs"]["via"], "chat")
        self.assertEqual((row["refs"]["native_input_id"], row["refs"]["source_key"]), ("in-1", "chat:1"))
        self.assertEqual(row["refs"]["entered_session_at"], "2026-12-03T12:00:05.000000Z")
        self.assertEqual(row["summary"], "Please send the file")
        self.assertEqual(row["text"], "Please send the file")
        self.assertTrue(row["source"].startswith(f"archive:claude/{CONV}#0+"))
        self.assertEqual(row["conversation_id"], CONV)

    def test_an_owner_message_without_an_input_row_was_typed_in_the_terminal(self):
        row = one(Feed().feed(user("hello", 5)).rows(), "owner_message")
        self.assertEqual(row["refs"]["via"], "typed")
        self.assertEqual(row["ts"], "2026-12-03T12:00:05.000000Z")
        self.assertNotIn("native_input_id", row["refs"])

    def test_a_telegram_owner_message_names_its_message_and_keeps_the_reply_context(self):
        body = ("Qorqut owner message via Telegram (correlation c-9)\n\n[Telegram message 77]\n"
                "[In reply to Linden]\nNo, the other one")
        row = one(Feed().feed(user(body, 4)).rows(), "owner_message")
        self.assertEqual(row["refs"]["via"], "telegram")
        self.assertEqual((row["refs"]["telegram_message_id"], row["refs"]["correlation"]), ("77", "c-9"))
        self.assertEqual(row["refs"]["telegram_context"], ["[In reply to Linden]"])
        self.assertEqual(row["summary"], "No, the other one")

    def test_a_telegram_reply_on_a_signoff_is_an_owner_message_with_the_signoff_title(self):
        body = 'Qorqut owner reply via Telegram on your Signoff "Pay Linden" (note n-3)\n\nApproved, go ahead'
        row = one(Feed().feed(user(body, 4)).rows(), "owner_message")
        self.assertEqual((row["refs"]["via"], row["refs"]["signoff_title"], row["refs"]["signoff_note_id"]),
                         ("telegram", "Pay Linden", "n-3"))
        self.assertEqual(row["summary"], "Approved, go ahead")

    def test_a_queued_prompt_is_an_owner_message_flagged_as_queued(self):
        row = one(Feed().feed(queued("one more thing", 6, source_uuid="u-src")).rows(), "owner_message")
        self.assertTrue(row["refs"]["queued_mid_turn"])
        self.assertEqual(row["refs"]["source_uuid"], "u-src")

    def test_an_interrupt_is_the_owners(self):
        rows = Feed().feed(user("[Request interrupted by user for tool use]", 7, droppedPromptUuids=["x1"])).rows()
        row = one(rows, "owner_interrupt")
        self.assertEqual((row["actor"], row["full"], row["summary"]), ("owner", 1, "interrupted the request (during a tool call)"))
        self.assertEqual(row["refs"]["dropped_prompt_uuids"], ["x1"])

    def test_an_interrupt_before_a_claude_session_end_is_a_system_cut_but_an_owner_stop_stays_an_interrupt(self):
        cut = FakeDatabase()
        cut.conn.execute("UPDATE native_sessions SET ended_at=?", (stamp(15),))
        row = one(Feed(joins=cut.joins()).feed(user("[Request interrupted by user for tool use]", 7)).rows(), "session_cut")
        self.assertEqual((row["actor"], row["summary"]), ("system", "cut off when Qorqbot ended the session"))

        for ended_at in (None, stamp(60)):
            with self.subTest(ended_at=ended_at):
                owner_stop = FakeDatabase()
                if ended_at is not None:
                    owner_stop.conn.execute("UPDATE native_sessions SET ended_at=?", (ended_at,))
                row = one(Feed(joins=owner_stop.joins()).feed(
                    user("[Request interrupted by user for tool use]", 7)).rows(), "owner_interrupt")
                self.assertEqual(row["actor"], "owner")

    def test_an_earlier_cut_still_matches_when_a_later_session_of_the_conversation_ended(self):
        db = FakeDatabase()
        db.conn.execute("UPDATE native_sessions SET ended_at=? WHERE id='s1'", (stamp(15),))
        db.conn.execute("INSERT INTO native_sessions VALUES ('s2', ?, 'claude', ?, 2, ?)", (AGENT, CONV, stamp(60)))
        row = one(Feed(joins=db.joins()).feed(user("[Request interrupted by user for tool use]", 7)).rows(), "session_cut")
        self.assertEqual(row["actor"], "system")

    def test_a_nudge_joins_its_attempt_and_its_inbox_events(self):
        db = FakeDatabase().input("in-2", "inbox_nudge", marker_="marker-12345678", message_uuid="u8",
                                  source_key="inbox-nudge:att-1", metadata={"nudge_attempt": "att-1"})
        db.conn.execute("INSERT INTO inbox_nudge_attempts VALUES ('att-1', 'follow_up', '[11, 12, 13]')")
        row = one(Feed(joins=db.joins()).feed(user(marker("inbox_nudge", "You have 3 unread"), 8, origin="human")).rows(), "nudge")
        self.assertEqual((row["actor"], row["target"], row["full"]), ("system", ME, 0))
        self.assertEqual(row["summary"], "inbox nudge (3 pending)")
        self.assertEqual(row["refs"]["inbox_event_ids"], [11, 12, 13])
        self.assertEqual((row["refs"]["nudge_attempt_id"], row["refs"]["nudge_kind"]), ("att-1", "follow_up"))
        self.assertEqual(row["ts"], "2026-12-03T11:59:50.500000Z")

    def test_an_attention_reminder_and_an_extension_note_say_what_they_are(self):
        db = FakeDatabase().input("in-3", "inbox_nudge", marker_="marker-aaaaaaaa", source_key="attention:t1")
        db.input("in-4", "inbox_nudge", marker_="marker-bbbbbbbb", source_key="extension-timed:x")
        rows = Feed(joins=db.joins()).feed(user(marker("inbox_nudge", "check the board", "marker-aaaaaaaa"), 8),
                                           user(marker("inbox_nudge", "weekly note", "marker-bbbbbbbb"), 9, prompt="p2")).rows()
        self.assertEqual([r["summary"] for r in rows], ["attention reminder: check the board", "extension note: weekly note"])

    def test_bootstrap_recovery_wake_and_handoff_request_are_system_inputs(self):
        rows = Feed().feed(user(marker("bootstrap_recovery", "re-read your role"), 2),
                           user("<qorqut-wake>input is waiting</qorqut-wake>", 3, prompt="p2"),
                           user("<qorqut-handoff-request>file your handoff</qorqut-handoff-request>", 4, prompt="p3")).rows()
        self.assertEqual([(r["kind"], r["actor"], r["full"]) for r in rows],
                         [("bootstrap_recovery", "system", 0), ("wake", "system", 0), ("handoff_request", "system", 0)])
        self.assertEqual(rows[0]["text"], "re-read your role")

    def test_the_fixed_line_a_started_session_is_given_is_a_wake_not_an_owner_message(self):
        from qorqut.managed_runtime import clients
        self.assertEqual(transcripts.TAKE_UP_WORK, clients.TAKE_UP_WORK)
        rows = Feed().feed(user(clients.TAKE_UP_WORK, 2, origin="human", prompt="p2"),
                           user(f"<qorqut-wake>\n{clients.TAKE_UP_WORK}\n</qorqut-wake>", 3, prompt="p3"),
                           user(clients.TAKE_UP_WORK + " Then tell me what you found.", 4, prompt="p4")).rows()
        self.assertEqual([(r["kind"], r["actor"]) for r in rows], [("wake", "system"), ("wake", "system"), ("owner_message", "owner")])
        self.assertEqual(transcripts.classify_input(clients.TAKE_UP_WORK, "human")[0], "wake")      # the Codex path asks the same question

    def test_one_record_that_merges_several_inputs_gives_an_event_for_each(self):
        merged = marker("inbox_nudge", "first", "marker-11111111") + "\n" + marker("bootstrap_recovery", "second", "marker-22222222")
        rows = Feed().feed(user(merged + "\nand the owner adds this", 3)).rows()
        self.assertEqual([(r["kind"], r["sub"]) for r in rows], [("nudge", "s0"), ("bootstrap_recovery", "s1"), ("owner_message", "s2")])
        self.assertEqual(len({store.event_id(r["source"], r["kind"], r["sub"]) for r in rows}), 3)

    def test_notices_are_system_notices_and_a_peer_session_is_a_peer(self):
        rows = Feed().feed(
            user("<task-notification><task-id>t9</task-id><status>completed</status><summary>Build finished</summary>"
                 "</task-notification>", 2, origin="task-notification", prompt="p2"),
            user("Qorqbot was just updated on 2026-12-03", 3, prompt="p3"),
            user('<cross-session-message from="/tmp/s.sock" from-name="Atlas" from-mode="bridge">\nplease check\n'
                 "</cross-session-message>", 4, origin="peer", prompt="p4", isMeta=True)).rows()
        notice, update, peer = rows
        self.assertEqual((notice["kind"], notice["actor"], notice["summary"], notice["refs"]["task_id"]),
                         ("system_notice", "system", "Build finished", "t9"))
        self.assertEqual((update["kind"], update["actor"], update["refs"]["notice"]), ("system_notice", "system", "update"))
        self.assertEqual((peer["kind"], peer["actor"], peer["refs"]["peer_name"], peer["summary"]),
                         ("system_notice", "peer:Atlas", "Atlas", "please check"))
        self.assertEqual(peer["target"], ME)

    def test_an_error_line_claude_wrote_itself_is_a_system_notice(self):
        rows = Feed().feed(assistant([text("Login expired. Please run /login")], 3, model="<synthetic>", error="auth")).rows()
        row = one(rows, "system_notice")
        self.assertEqual((row["actor"], row["refs"]["notice"], row["refs"]["error"]), ("system", "api_error", "auth"))

    def test_commands_reminders_compaction_summaries_other_sessions_and_sidechains_are_not_events(self):
        feed = Feed().feed(
            user("<command-name>/role</command-name>", 2, prompt="p2"), user("<system-reminder>x</system-reminder>", 3, prompt="p3"),
            user("This session is being continued from a previous conversation", 4, prompt="p4", isCompactSummary=True),
            user("[Image #1]", 5, prompt="p5"), user("hello from the terminal", 6, origin=None, prompt="p6"),
            {**user("copied from another session", 7, prompt="p7"), "sessionId": "other"},
            {**user("subagent talking", 8, prompt="p8"), "isSidechain": True},
            {"type": "last-prompt", "sessionId": CONV}, {"type": "summary", "summary": "x"},
            user("meta", 9, prompt="p9", isMeta=True))
        self.assertEqual(feed.kinds(), [])
        stats = feed.parser.stats
        self.assertEqual(stats["skipped:foreign_or_sidechain"], 2)
        self.assertEqual(stats["skipped:origin=None"], 1)

    def test_an_input_without_a_time_is_skipped_not_fatal(self):
        value = user("no time", 3)
        del value["timestamp"]
        self.assertEqual(Feed().feed(value).kinds(), [])


class ClaudeAgentRecordTests(unittest.TestCase):
    def test_assistant_text_is_final_at_the_end_of_a_turn_and_full_only_then(self):
        rows = Feed().feed(assistant([text("Working on it")], 2, mid="m1"), assistant([text("Done: sent")], 3, mid="m2", stop="end_turn")).rows()
        first, second = rows
        self.assertEqual((first["refs"]["final"], first["full"], second["refs"]["final"], second["full"]), (False, 0, True, 1))
        self.assertEqual((second["actor"], second["target"], second["summary"], second["text"]), (ME, None, "Done: sent", "Done: sent"))
        self.assertEqual(second["sub"], "b0")

    def test_a_reply_the_app_indexed_is_final_even_without_a_stop_reason(self):
        db = FakeDatabase()
        db.conn.execute("INSERT INTO native_replies VALUES ('r1', ?, 'claude', ?, 'native_id', 'm1', 'user', 1)", (AGENT, CONV))
        row = one(Feed(joins=db.joins()).feed(assistant([text("Answer")], 2, mid="m1")).rows(), "assistant_text")
        self.assertTrue(row["refs"]["final"])
        self.assertEqual((row["refs"]["native_reply_id"], row["refs"]["reply_origin"]), ("r1", "user"))

    def test_thinking_says_how_long_and_how_many_tokens(self):
        value = assistant([{"type": "thinking", "thinking": ""}], 2, thinkingDurationMs=3200)
        value["message"]["usage"] = {"output_tokens_details": {"thinking_tokens": 150}}
        row = one(Feed().feed(value).rows(), "thinking")
        self.assertEqual((row["summary"], row["full"]), ("thinking · 3.2 s · 150 tokens", 0))
        self.assertEqual((row["refs"]["thinking_ms"], row["refs"]["thinking_tokens"]), (3200, 150))
        plain = one(Feed().feed(assistant([{"type": "redacted_thinking"}], 2)).rows(), "thinking")
        self.assertEqual(plain["summary"], "thinking")
        text_row = one(Feed().feed(assistant([{"type": "thinking", "thinking": "weigh the options"}], 2)).rows(), "thinking")
        self.assertEqual(text_row["text"], "weigh the options")

    def test_a_tool_call_is_paired_with_its_result(self):
        rows = Feed().feed(
            assistant([use("c1", "mcp__qorqut__tasks_get", {"task_id": "t-1"})], 2),
            result("c1", envelope(task={"id": "t-1", "title": "Linden", "project_id": "p-1"}), 4)).rows()
        row = one(rows, "tool_call")
        self.assertEqual((row["actor"], row["full"], row["sub"]), (ME, 0, "c1"))
        self.assertEqual((row["ts"], row["ts_end"]), ("2026-12-03T12:00:02.000000Z", "2026-12-03T12:00:04.000000Z"))
        refs = row["refs"]
        self.assertEqual((refs["tool"], refs["tool_use_id"], refs["status"], refs["duration_ms"], refs["server"]),
                         ("tasks_get", "c1", "ok", 2000, "qorqut"))
        self.assertEqual((refs["task_id"], refs["task_title"], refs["project_id"]), ("t-1", "Linden", "p-1"))
        self.assertEqual(refs["result_source"].split("#")[0], f"archive:claude/{CONV}")
        self.assertEqual(row["summary"], 'tasks_get task_id=t-1 "Linden" · 2.0 s')
        self.assertIn("t-1", row["text"])

    def test_the_source_of_a_tool_call_is_the_record_that_holds_its_tool_use(self):
        feed = Feed().feed(assistant([use("c1", "Bash", {"command": "ls"})], 2), result("c1", "a.txt", 3))
        row = one(feed.rows(), "tool_call")
        use_record, result_record = feed.records
        self.assertEqual(row["source"], f"archive:claude/{CONV}#{use_record.offset}+{use_record.length}")
        self.assertEqual(row["refs"]["result_source"], f"archive:claude/{CONV}#{result_record.offset}+{result_record.length}")

    def test_an_error_result_sets_the_status_and_the_error_flag(self):
        failed = one(Feed().feed(assistant([use("c1", "Bash", {"command": "false"})], 2),
                                 result("c1", "exit 1", 3, error=True)).rows(), "tool_call")
        self.assertEqual((failed["refs"]["status"], failed["refs"]["is_error"]), ("error", True))
        self.assertIn("→ error", failed["summary"])
        coded = json.dumps({"status": "error", "error": {"code": "forbidden", "message": "no"}})
        row = one(Feed().feed(assistant([use("c1", "mcp__qorqut__tasks_get", {})], 2), result("c1", coded, 3)).rows(), "tool_call")
        self.assertEqual(row["refs"]["status"], "error")
        self.assertIn("→ error: forbidden", row["summary"])

    def test_batch_and_browser_outcome_leads_keep_the_effect_status(self):
        lead = [{"id": str(i) * 30, "status": "succeeded"} for i in range(20)]
        lead[-1]["status"] = "failed"
        batch = json.dumps({"operation_statuses": lead, "request_id": "correlation", "status": "error",
                            "data": {"long": "x" * 900}, "error": {"code": "batch_incomplete"}})
        tool = use("c1", "mcp__qorqut__operations_batch", {})
        row = one(Feed().feed(assistant([tool], 2), result("c1", batch, 3, error=True)).rows(), "tool_call")
        self.assertEqual(row["refs"]["status"], "error")
        self.assertIn("→ error: batch_incomplete", row["summary"])
        for operation, lead, tool_kind in (
                ("operations_batch", {"operation_statuses": [{"id": "b", "status": "failed"}]}, "tool_call"),
                ("browser_turn", {"browser_outcome": {"status": "failed", "reason": "exit_code"}}, "browser_action")):
            tool = use("c1", "mcp__qorqut__" + operation, {})
            reply = json.dumps({**lead, "status": "ok", "data": {"stdout": "x" * 800}})[:-500]
            row = one(Feed().feed(assistant([tool], 2), result("c1", reply, 3)).rows(), tool_kind)
            self.assertEqual(row["refs"]["status"], "failed")

    def test_parallel_calls_in_one_record_each_get_an_event_and_a_result(self):
        rows = Feed().feed(assistant([use("c1", "Read", {"file_path": "/a"}), use("c2", "Read", {"file_path": "/b"})], 2),
                           result("c2", "B", 3), result("c1", "A", 4)).rows()
        by_id = {row["sub"]: row for row in rows}
        self.assertEqual(set(by_id), {"c1", "c2"})
        self.assertEqual((by_id["c1"]["ts_end"], by_id["c2"]["ts_end"]),
                         ("2026-12-03T12:00:04.000000Z", "2026-12-03T12:00:03.000000Z"))

    def test_a_call_still_waiting_is_provisional_and_the_next_slice_completes_it(self):
        records = {}
        first = Feed()
        first.feed(assistant([use("c1", "mcp__qorqut__tasks_get", {"task_id": "t-1"})], 2))
        provisional, state = first.done()
        row = one(provisional, "tool_call")
        self.assertEqual((row["refs"]["status"], row["ts_end"]), ("pending", None))
        self.assertIn("no result yet", row["summary"])
        saved = transcripts.State.loads(state.dumps())
        self.assertEqual(list(saved.pending), ["c1"])
        use_record = first.records[0]
        records[use_record.offset] = use_record.value
        # The next slice starts where the first ended and is told how to re-read the call's record.
        second = Feed(state=saved, base=first.next, fetch=lambda off, length: records.get(off))
        second.feed(result("c1", envelope(task={"id": "t-1", "title": "Linden"}), 5))
        completed = one(second.rows(), "tool_call")
        self.assertEqual(store.event_id(completed["source"], "tool_call", completed["sub"]),
                         store.event_id(row["source"], "tool_call", row["sub"]))
        self.assertEqual((completed["source"], completed["sub"]), (row["source"], row["sub"]))
        self.assertEqual((completed["refs"]["status"], completed["ts_end"]), ("ok", "2026-12-03T12:00:05.000000Z"))
        self.assertEqual(completed["ts"], row["ts"])
        self.assertEqual(second.parser.pending, {})

    def test_a_call_that_never_gets_a_result_is_reported_when_a_new_turn_begins(self):
        rows = Feed().feed(assistant([use("c1", "Bash", {"command": "sleep 99"})], 2),
                           user("never mind", 5, prompt="p2")).rows()
        call = one(rows, "tool_call")
        self.assertEqual((call["refs"]["status"], call["ts_end"]), ("no_result", None))
        self.assertEqual(len([r for r in rows if r["kind"] == "tool_call"]), 1)

    def test_a_result_without_its_call_is_not_an_event(self):
        feed = Feed().feed(result("ghost", "x", 3))
        self.assertEqual(feed.kinds(), [])
        self.assertEqual(feed.parser.stats["skipped:orphan_tool_result"], 1)

    def test_a_result_moved_to_a_file_is_read_from_the_archive_folder(self):
        full = "Line one\n" + "x" * 5000
        stub = ("<persisted-output>\nOutput too large (50 KB). Full output saved to: "
                f"/home/x/.claude/projects/p/{CONV}/tool-results/abc.txt\n\nPreview\n</persisted-output>")
        names = []

        def persisted(name, limit):
            names.append(name)
            return full if name == "abc.txt" else None
        row = one(Feed(persisted=persisted).feed(assistant([use("c1", "Bash", {"command": "big"})], 2),
                                                  result("c1", stub, 3)).rows(), "tool_call")
        self.assertEqual(names, ["abc.txt"])
        self.assertEqual(row["refs"]["result_persisted"], "abc.txt")
        self.assertIn("Line one", row["text"])
        self.assertLessEqual(len(row["text"]), 2400)
        missing = one(Feed(persisted=lambda n, l: None).feed(assistant([use("c1", "Bash", {})], 2), result("c1", stub, 3)).rows(),
                      "tool_call")
        self.assertIn("result_persisted_missing", missing["refs"])
        self.assertNotIn("result_persisted", missing["refs"])

    def test_a_too_large_error_whose_output_was_saved_is_not_an_error(self):
        text_ = f"Error: result (94,405 characters) exceeds maximum allowed tokens. Output has been saved to /h/p/{CONV}/tool-results/big.json."
        saved = json.dumps([{"type": "text", "text": envelope(items=[])}])
        row = one(Feed(persisted=lambda n, l: saved if n == "big.json" else None).feed(
            assistant([use("c1", "mcp__qorqut__inbox_list", {})], 2), result("c1", text_, 3, error=True)).rows(), "tool_call")
        self.assertNotIn("is_error", row["refs"])
        self.assertTrue(row["refs"]["result_too_large_for_model"])
        self.assertEqual(row["refs"]["status"], "ok")

    def test_a_persisted_file_of_another_conversation_is_not_read(self):
        stub = "<persisted-output>\nsaved to: x\nFull output saved to: /h/p/other-session/tool-results/abc.txt\n</persisted-output>"
        called = []
        row = one(Feed(persisted=lambda n, l: called.append(n)).feed(assistant([use("c1", "Bash", {})], 2), result("c1", stub, 3)).rows(),
                  "tool_call")
        self.assertEqual(called, [])
        self.assertIn("result_persisted_missing", row["refs"])


class ClaudeSpecialToolTests(unittest.TestCase):
    def rows_for(self, name, arguments, content, joins=None):
        return Feed(joins=joins).feed(assistant([use("c1", name, arguments)], 2), result("c1", content, 3)).rows()

    def test_an_agent_message_names_its_recipient_and_belongs_to_both_agents(self):
        content = envelope(message={"id": "msg-1", "thread_id": "th-1", "event_id": 5, "recipient_id": PEER,
                                    "recipient_name": "Atlas", "created_at": "x"})
        row = one(self.rows_for("mcp__qorqut__agents_message_send", {"to": "Atlas", "message": "Please look at Linden", "reply_to": "m0"},
                                content), "agent_message_sent")
        self.assertEqual((row["actor"], row["target"], row["full"], row["agents"]), (ME, f"agent:{PEER}", 1, [PEER]))
        self.assertEqual((row["refs"]["to_agent_id"], row["refs"]["agent_message_id"], row["refs"]["thread_id"],
                          row["refs"]["inbox_event_id"], row["refs"]["reply_to"]), (PEER, "msg-1", "th-1", 5, "m0"))
        self.assertEqual(row["summary"], "→ Atlas: Please look at Linden · 1.0 s")

    def test_a_recipient_known_only_by_name_is_found_in_the_agent_directory(self):
        joins = FakeDatabase().joins(directory={"atlas": PEER})
        row = one(self.rows_for("mcp__qorqut__agents_message_send", {"to": "Atlas", "message": "hi"}, "boom", joins), "agent_message_sent")
        self.assertEqual((row["target"], row["agents"]), (f"agent:{PEER}", [PEER]))
        unknown = one(self.rows_for("mcp__qorqut__agents_message_send", {"to": "Nobody", "message": "hi"}, "boom"), "agent_message_sent")
        self.assertEqual((unknown["target"], unknown["agents"]), ("peer:Nobody", []))

    def test_a_signoff_raised_names_its_title_and_is_full(self):
        content = envelope(signoff={"id": "so-1", "title": "Pay Linden", "input_kind": "approval"})
        row = one(self.rows_for("mcp__qorqut__signoffs_input_create", {"form": {"title": "Pay Linden", "kind": "approval"}}, content),
                  "signoff_raised")
        self.assertEqual((row["full"], row["refs"]["signoff_id"], row["refs"]["signoff_title"]), (1, "so-1", "Pay Linden"))
        self.assertTrue(row["summary"].startswith("Signoff raised: Pay Linden"))

    def test_mail_reading_tools_are_email_reads_with_subject_and_sender(self):
        content = envelope(message={"id": "m-1", "subject": "Linden invoice",
                                    "from": {"emailAddress": {"name": "Ada", "address": "ada@example.com"}},
                                    "toRecipients": [{"emailAddress": {"address": "me@example.com"}}], "body": {"content": "hi"}})
        row = one(self.rows_for("mcp__qorqut__fastmail_message_get", {"message_id": "m-1"}, content), "email_read")
        self.assertEqual((row["full"], row["refs"]["email_subject"], row["refs"]["email_from"]),
                         (0, "Linden invoice", "Ada <ada@example.com>"))
        self.assertEqual(row["summary"], "read email: Linden invoice · from Ada <ada@example.com> · 1.0 s")
        for tool in ("fastmail_thread_get", "gmail_message_get", "gmail_thread_get", "gmail_messages_search"):
            self.assertEqual(Feed().feed(assistant([use("c1", f"mcp__qorqut__{tool}", {})], 2), result("c1", "{}", 3)).kinds(), ["email_read"], tool)
        # a Fastmail search lists mail; it is not one of the "get" reads of section 2
        self.assertEqual(Feed().feed(assistant([use("c1", "mcp__qorqut__fastmail_messages_search", {})], 2),
                                     result("c1", "{}", 3)).kinds(), ["tool_call"])

    def test_the_gmail_connector_reads_are_email_reads_and_its_sends_are_not(self):
        thread = json.dumps({"id": "th", "messages": [{"id": "g1", "subject": "Quote", "sender": "bo@example.com",
                                                       "toRecipients": ["me@example.com"], "date": "2026-12-01"}]})
        row = one(self.rows_for("mcp__claude_ai_Gmail__get_thread", {"threadId": "th"}, thread), "email_read")
        self.assertEqual((row["refs"]["email_subject"], row["refs"]["email_from"], row["refs"]["email_thread_id"]),
                         ("Quote", "bo@example.com", "th"))
        self.assertEqual(Feed().feed(assistant([use("c1", "mcp__claude_ai_Gmail__create_draft", {})], 2), result("c1", "{}", 3)).kinds(),
                         ["tool_call"])

    def test_browser_tools_are_browser_actions_that_list_their_commands(self):
        content = envelope(handle="b-1", action={"action_id": "act-1"})
        row = one(self.rows_for("mcp__qorqut__browser_turn", {"handle": "b-1", "commands": [["open", "https://x.test"], ["click", "#go"]]},
                                content), "browser_action")
        self.assertEqual((row["full"], row["refs"]["handle"], row["refs"]["browser_action_id"]), (0, "b-1", "act-1"))
        self.assertTrue(row["summary"].startswith("open https://x.test; click #go"))

    def test_a_whatsapp_read_is_an_ordinary_tool_call_that_keeps_its_counts(self):
        content = json.dumps({"messages": [{"id": 1}, {"id": 2}], "chats": [{"name": "Linden"}]})
        row = one(self.rows_for("mcp__whatsapp-personal__whatsapp_read", {"action": "messages", "chat_id": "c1"}, content), "tool_call")
        self.assertEqual(row["refs"]["tool"], "whatsapp_read")
        self.assertIn("→ 1 chats, 2 messages", row["summary"])
        row = one(self.rows_for("mcp__qorqut__imessage_read", {"action": "messages", "chat_id": "c1"}, content), "tool_call")
        self.assertEqual((row["refs"]["tool"], row["refs"]["imessage_chat_id"]), ("imessage_read", "c1"))
        self.assertIn("→ 1 chats, 2 messages", row["summary"])

    def test_inbox_calls_carry_the_inbox_event_ids(self):
        listed = one(self.rows_for("mcp__qorqut__inbox_list", {}, envelope(items=[{"id": 4}, {"id": 5}])), "tool_call")
        acked = one(self.rows_for("mcp__qorqut__inbox_acknowledge", {"event_ids": [4, 5]}, envelope()), "tool_call")
        self.assertEqual((listed["refs"]["inbox_event_ids"], acked["refs"]["inbox_event_ids"]), ([4, 5], [4, 5]))

    def test_the_old_server_name_is_the_same_server(self):
        row = one(self.rows_for("mcp__bazarlyk__tasks_get", {"task_id": "t-1"}, envelope()), "tool_call")
        self.assertEqual((row["refs"]["server"], row["refs"]["tool"]), ("qorqut", "tasks_get"))

    def test_the_handoff_tool_points_at_the_next_conversation(self):
        db = FakeDatabase()
        db.conn.execute("INSERT INTO compactions VALUES ('cmp-1', ?, '2026-12-03T11:00:00Z', ?, ?)",
                        (AGENT, json.dumps({"session_id": CONV}), json.dumps({"closed": CONV, "session": "next-conv"})))
        row = one(self.rows_for("mcp__qorqut__compaction_handoff_file", {}, envelope(), db.joins()), "tool_call")
        self.assertEqual((row["refs"]["next_conversation"], row["refs"]["compaction_id"]), ("next-conv", "cmp-1"))


class ClaudeSessionStartTests(unittest.TestCase):
    def test_a_conversation_opened_from_a_handoff_starts_with_that_handoff(self):
        db = FakeDatabase()
        db.conn.execute("INSERT INTO compactions VALUES ('cmp-1', ?, '2026-12-03T11:00:00Z', ?, ?)",
                        (AGENT, json.dumps({"session_id": "prev-conversation-id"}),
                         json.dumps({"closed": "prev-conversation-id", "session": CONV})))
        feed = Feed(joins=db.joins()).feed(user("<qorqut-handoff>\nWhat I was doing\n</qorqut-handoff>", 2, uuid="h1"),
                                           assistant([text("Understood")], 3))
        rows = feed.rows()
        start = one(rows, "session_start")
        self.assertEqual((start["actor"], start["target"], start["sub"], start["full"]), ("system", ME, "handoff", 0))
        self.assertEqual(start["summary"], "new conversation, continuing prev-con from the agent's handoff")
        self.assertEqual((start["refs"]["prev_conversation"], start["refs"]["compaction_id"], start["refs"]["record_uuid"]),
                         ("prev-conversation-id", "cmp-1", "h1"))
        self.assertIn("What I was doing", start["text"])
        self.assertEqual(start["source"], f"archive:claude/{CONV}#0+{feed.records[0].length}")

    def test_a_handoff_without_a_compaction_row_is_still_a_start(self):
        row = one(Feed().feed(user("<qorqut-handoff>x</qorqut-handoff>", 2)).rows(), "session_start")
        self.assertEqual(row["summary"], "new conversation opened from a handoff")

    def test_an_old_conversation_with_no_handoff_gets_a_plain_start_at_its_first_record(self):
        feed = Feed(now="2026-12-03T14:00:00.000000Z").feed(user("hello", 2), assistant([text("hi")], 3))
        start = one(feed.rows(), "session_start")
        self.assertEqual((start["summary"], start["sub"], start["ts"]), ("conversation started", "first", "2026-12-03T12:00:02.000000Z"))
        self.assertEqual(start["source"], f"archive:claude/{CONV}#0+{feed.records[0].length}")

    def test_a_young_conversation_waits_for_a_possible_handoff_and_decides_in_a_later_slice(self):
        young = "2026-12-03T12:00:30.000000Z"
        first = Feed(now=young).feed(user("hello", 2), assistant([text("hi")], 3))
        rows, state = first.done()
        self.assertEqual([r["kind"] for r in rows], ["owner_message", "assistant_text"])
        saved = transcripts.State.loads(state.dumps())
        self.assertIsNotNone(saved.start)
        later = Feed(state=saved, base=first.next, now="2026-12-03T12:10:00.000000Z").feed(assistant([text("more")], 9, mid="m2"))
        start = one(later.rows(), "session_start")
        self.assertEqual(start["ts"], "2026-12-03T12:00:02.000000Z")

    def test_a_conversation_that_grows_long_enough_is_decided_without_waiting(self):
        feed = Feed(now="2026-12-03T12:00:05.000000Z")
        for index in range(transcripts.START_AFTER_RECORDS):
            feed.feed(assistant([text(f"line {index}")], 2, mid=f"m{index}"))
        self.assertEqual(feed.kinds().count("session_start"), 1)


class CodexTests(unittest.TestCase):
    TURN = "turn-1"

    @staticmethod
    def event(payload, ts="2026-12-03T12:00:05.000Z"):
        return {"type": "event_msg", "timestamp": ts, "payload": payload}

    def item(self, item, started=1796299201000, completed=1796299202000, turn=TURN):
        return self.event({"type": "item_completed", "turn_id": turn, "started_at_ms": started, "completed_at_ms": completed,
                           "item": item})

    def user_item(self, ident, body, **kwargs):
        return self.item({"type": "UserMessage", "id": ident, "content": [{"type": "text", "text": body}]}, **kwargs)

    def test_a_codex_turn_abort_is_a_session_cut_when_the_process_ends_within_the_window(self):
        db = FakeDatabase()
        db.conn.execute("UPDATE native_sessions SET provider='codex', ended_at=?", (stamp(15),))
        joins = transcripts.Joins(db.conn, AGENT, "codex", CONV)
        row = one(Feed("codex", joins=joins).feed(self.event({"type": "turn_aborted", "turn_id": self.TURN}, stamp(7))).rows(),
                  "session_cut")
        self.assertEqual((row["actor"], row["summary"]), ("system", "cut off when Qorqbot ended the session"))

        no_end = FakeDatabase()
        no_end.conn.execute("UPDATE native_sessions SET provider='codex'")
        joins = transcripts.Joins(no_end.conn, AGENT, "codex", CONV)
        row = one(Feed("codex", joins=joins).feed(self.event({"type": "turn_aborted", "turn_id": self.TURN}, stamp(7))).rows(),
                  "owner_interrupt")
        self.assertEqual(row["actor"], "owner")

    def test_a_final_codex_call_without_output_is_a_cut_record_after_final_capture(self):
        db = FakeDatabase()
        db.conn.execute("UPDATE native_sessions SET provider='codex', ended_at=?", (stamp(15),))
        db.conn.execute("INSERT INTO native_captures VALUES (?, 'codex', ?, 1)", (AGENT, CONV))
        joins = transcripts.Joins(db.conn, AGENT, "codex", CONV)
        call = {"type": "response_item", "timestamp": stamp(7),
                "payload": {"type": "function_call", "call_id": "c1", "name": "tasks_get", "arguments": "{}"}}
        rows = Feed("codex", joins=joins).feed(call).rows()
        row = one(rows, "session_cut")
        self.assertEqual(row["actor"], "system")

        db.conn.execute("DELETE FROM native_captures")
        db.conn.execute("INSERT INTO native_captures VALUES (?, 'codex', ?, 1)", (AGENT, CONV))
        joins = transcripts.Joins(db.conn, AGENT, "codex", CONV)
        rows = Feed("codex", joins=joins).feed(call, self.user_item("u2", "Keep going", started=1796299208000,
                                                                       completed=1796299209000)).rows()
        self.assertNotIn("session_cut", [row["kind"] for row in rows])

    @staticmethod
    def said(role, body, seconds):
        return {"type": "response_item", "timestamp": stamp(seconds),
                "payload": {"type": "message", "role": role, "content": [{"type": "input_text", "text": body}]}}

    @staticmethod
    def call(ident, seconds):
        return {"type": "response_item", "timestamp": stamp(seconds),
                "payload": {"type": "function_call", "call_id": ident, "name": "tasks_get", "arguments": "{}"}}

    def finalized(self, ended_at=None):
        db = FakeDatabase()
        db.conn.execute("UPDATE native_sessions SET provider='codex', ended_at=?", (ended_at,))
        db.conn.execute("INSERT INTO native_captures VALUES (?, 'codex', ?, 1)", (AGENT, CONV))
        return transcripts.Joins(db.conn, AGENT, "codex", CONV)

    def test_a_user_message_after_an_unanswered_call_means_the_call_was_not_the_cut(self):
        cut = Feed("codex", joins=self.finalized(stamp(15))).feed(self.said("user", "Look it up", 5), self.call("c1", 7))
        self.assertEqual(cut.kinds(), ["session_cut"])
        self.assertEqual(cut.parser.last_input_offset, 0)
        later = Feed("codex", joins=self.finalized(stamp(15))).feed(self.call("c1", 7), self.said("user", "Keep going", 9))
        self.assertEqual(later.kinds(), [])

    def test_a_codex_abort_written_as_a_message_and_as_an_event_is_one_interrupt(self):
        marker = self.said("developer", "<turn_aborted>\nThe user interrupted the previous turn.\n</turn_aborted>", 7)
        aborted = self.event({"type": "turn_aborted", "turn_id": self.TURN}, stamp(7))
        started = self.event({"type": "task_started", "turn_id": "turn-2"}, stamp(20))
        for values, expected in (((marker,), 1), ((marker, aborted), 1), ((marker, aborted, aborted), 2),
                                 ((marker, started, aborted), 2),
                                 ((self.said("developer", "<permissions instructions>", 1),), 0)):
            with self.subTest(values=[value["payload"]["type"] for value in values]):
                rows = Feed("codex").feed(*values).rows()
                self.assertEqual([(row["kind"], row["actor"]) for row in rows], [("owner_interrupt", "owner")] * expected)
        row = one(Feed("codex", joins=self.finalized(stamp(15))).feed(self.call("c1", 6), marker, aborted).rows(), "session_cut")
        self.assertEqual((row["actor"], row["summary"]), ("system", "cut off when Qorqbot ended the session"))

    def test_what_tells_a_cut_apart_is_kept_for_the_next_codex_slice(self):
        marker = self.said("developer", "<turn_aborted>", 8)
        output = {"type": "response_item", "timestamp": stamp(9), "payload": {"type": "function_call_output", "call_id": "c1"}}
        aborted = self.event({"type": "turn_aborted", "turn_id": self.TURN}, stamp(9))
        for first, second, expected in ((self.call("c1", 7), self.said("assistant", "", 8), ["session_cut"]),
                                        (self.call("c1", 7), output, []),
                                        (self.call("c1", 7), self.said("user", "Keep going", 9), []),
                                        (marker, aborted, [])):
            with self.subTest(second=second["payload"]):
                before = Feed("codex").feed(first)
                saved = transcripts.State.loads(before.done()[1].dumps())
                after = Feed("codex", joins=self.finalized(stamp(15)), state=saved, base=before.next).feed(second)
                self.assertEqual(after.kinds(), expected)

    def agent_item(self, ident, body, **kwargs):
        return self.item({"type": "AgentMessage", "id": ident, "content": [{"type": "text", "text": body}]}, **kwargs)

    def test_a_codex_thread_gives_its_start_messages_thinking_and_tools(self):
        feed = Feed("codex").feed(
            {"type": "session_meta", "timestamp": "2026-12-03T12:00:00.000Z",
             "payload": {"id": CONV, "model_provider": "openai", "cli_version": "0.9", "cwd": "/w", "timestamp": "2026-12-03T12:00:00.000Z"}},
            self.event({"type": "task_started", "turn_id": self.TURN}),
            self.user_item("u1", "Please send the file"),
            self.user_item("u2", marker("inbox_nudge", "inbox waiting", "marker-aaaaaaaa")),
            self.user_item("u3", "$role"),
            self.item({"type": "Reasoning", "id": "r1", "summary_text": ["weighing it"], "raw_content": []}),
            self.item({"type": "McpToolCall", "id": "t1", "server": "bazarlyk", "tool": "tasks_get", "arguments": {"task_id": "t-1"},
                       "status": "completed", "result": {"content": [{"type": "text", "text": envelope(task={"id": "t-1"})}]}}),
            self.item({"type": "CommandExecution", "id": "t2", "command": ["bash", "-lc", "ls"], "cwd": "/w", "exit_code": 2,
                       "aggregated_output": "boom"}),
            self.item({"type": "FileChange", "id": "t3", "changes": {"/w/a.txt": {}}}),
            self.item({"type": "ImageView", "id": "x"}),
            self.agent_item("a1", "Sent"),
            self.event({"type": "task_complete", "turn_id": self.TURN, "last_agent_message": "Sent"}),
            {"type": "response_item", "payload": {"type": "message"}})
        rows = feed.rows()
        by_kind = {}
        for row in rows:
            by_kind.setdefault(row["kind"], []).append(row)
        start = by_kind["session_start"][0]
        self.assertEqual((start["actor"], start["target"], start["summary"]), ("system", ME, "Codex session started (openai, cli 0.9)"))
        owner = by_kind["owner_message"][0]
        self.assertEqual((owner["actor"], owner["refs"]["via"], owner["ts"], owner["turn_id"]),
                         ("owner", "chat", "2026-12-03T12:00:02.000000Z", self.TURN))
        self.assertEqual(by_kind["nudge"][0]["actor"], "system")
        self.assertEqual(len(by_kind["owner_message"]), 1)   # the "$role" command is not a message
        self.assertEqual(by_kind["thinking"][0]["text"], "weighing it")
        tools = {row["sub"]: row for row in by_kind["tool_call"]}
        self.assertEqual(set(tools), {"t1", "t2", "t3"})
        self.assertEqual((tools["t1"]["refs"]["tool"], tools["t1"]["refs"]["server"], tools["t1"]["refs"]["task_id"]),
                         ("tasks_get", "qorqut", "t-1"))
        self.assertEqual((store.norm_ts(tools["t1"]["ts"]), store.norm_ts(tools["t1"]["ts_end"])),
                         ("2026-12-03T12:00:01.000000Z", "2026-12-03T12:00:02.000000Z"))
        self.assertEqual((tools["t2"]["refs"]["tool"], tools["t2"]["refs"]["status"], tools["t2"]["refs"]["is_error"]),
                         ("shell", "exit 2", True))
        self.assertEqual(tools["t3"]["refs"]["tool"], "file_change")
        reply = by_kind["assistant_text"][0]
        self.assertEqual((reply["refs"]["final"], reply["full"]), (True, 1))
        self.assertEqual(feed.parser.stats["skipped:codex:ImageView"], 1)

    def test_the_last_agent_message_of_a_turn_is_final_only_when_it_is_the_one_the_turn_ended_with(self):
        feed = Feed("codex").feed(self.agent_item("a1", "Working"), self.agent_item("a2", "All done"),
                                  self.event({"type": "task_complete", "turn_id": self.TURN, "last_agent_message": "All done"}))
        self.assertEqual({row["sub"]: row["refs"]["final"] for row in feed.rows()}, {"a1": False, "a2": True})

    def test_a_turn_that_ends_in_a_later_slice_still_marks_its_reply_final(self):
        records = {}
        first = Feed("codex")
        first.feed(self.agent_item("a1", "All done"))
        rows, state = first.done()
        self.assertFalse(rows[0]["refs"]["final"])
        records[first.records[0].offset] = first.records[0].value
        saved = transcripts.State.loads(state.dumps())
        self.assertEqual(list(saved.last_agent), [self.TURN])
        second = Feed("codex", state=saved, base=first.next, fetch=lambda off, length: records.get(off))
        second.feed(self.event({"type": "task_complete", "turn_id": self.TURN, "last_agent_message": "All done"}))
        again = second.rows()
        self.assertEqual(len(again), 1)
        self.assertEqual((again[0]["source"], again[0]["sub"], again[0]["refs"]["final"]), (rows[0]["source"], "a1", True))

    def test_compaction_records_are_not_events(self):
        feed = Feed("codex").feed({"type": "compacted", "payload": {"message": "summary"}},
                                  self.event({"type": "context_compacted"}),
                                  self.item({"type": "ContextCompaction", "id": "c"}))
        self.assertEqual(feed.kinds(), [])


class StateTests(unittest.TestCase):
    def test_state_round_trips_and_an_older_version_is_not_read(self):
        state = transcripts.State(500, "turn-1", {"c1": [10, 20, "turn-1"]}, [0, 30, "2026-12-03T12:00:00.000Z", 3],
                                  {"turn-1": [5, 6]}, 900)
        loaded = transcripts.State.loads(state.dumps())
        self.assertEqual((loaded.off, loaded.turn, loaded.pending, loaded.start, loaded.last_agent, loaded.seen),
                         (500, "turn-1", {"c1": [10, 20, "turn-1"]}, [0, 30, "2026-12-03T12:00:00.000Z", 3], {"turn-1": [5, 6]}, 900))
        for text_ in (None, "", "garbage", "12", json.dumps({"v": 0, "off": 5}), json.dumps({"off": 5})):
            self.assertIsNone(transcripts.State.loads(text_), text_)


class EventPartsTests(unittest.TestCase):
    """What the Trace's open tool needs: the bodies of an event, read from the captured transcript by its source."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def archive(self, values, provider="claude"):
        folder = self.root / "operations" / "agents" / "ordubashy" / "transcripts" / provider / encode_component(CONV)
        folder.mkdir(parents=True)
        (folder / "payload.raw").write_bytes(b"".join(json.dumps(v).encode() + b"\n" for v in values))
        return folder

    def indexed(self, values, provider="claude", **kwargs):
        """Rows for ``values`` as the parser makes them, with the offsets the archive file really has."""
        folder = self.archive(values, provider)
        feed = Feed(provider, **kwargs)
        offset = 0
        for value in values:
            line = json.dumps(value).encode() + b"\n"
            record = SimpleNamespace(kind="json", value=value, offset=offset, length=len(line), end=offset + len(line))
            feed.parser.feed(record)
            offset += len(line)
        feed.next = offset
        return feed.rows(), folder

    def test_a_message_a_nudge_and_thinking_return_their_text(self):
        values = [user("Please send the file", 2), assistant([text("Sent it"), {"type": "thinking", "thinking": "plan"}], 3, stop="end_turn"),
                  user(marker("inbox_nudge", "two unread"), 4, prompt="p2")]
        rows, _ = self.indexed(values)
        parts = {r["kind"] + r["sub"]: transcripts.event_parts(self.root, r) for r in rows}
        self.assertEqual(parts["owner_message"], {"text": "Please send the file"})
        self.assertEqual(parts["assistant_textb0"], {"text": "Sent it"})
        self.assertEqual(parts["thinkingb1"], {"text": "plan"})
        self.assertEqual(parts["nudge"], {"text": "two unread"})

    def test_a_tool_call_returns_its_input_and_its_result(self):
        values = [assistant([use("c1", "mcp__qorqut__tasks_get", {"task_id": "t-1"})], 2), result("c1", envelope(task={"id": "t-1"}), 3)]
        rows, _ = self.indexed(values)
        parts = transcripts.event_parts(self.root, one(rows, "tool_call"))
        self.assertEqual(json.loads(parts["input"]), {"task_id": "t-1"})
        self.assertEqual(json.loads(parts["result"]), {"status": "ok", "data": {"task": {"id": "t-1"}}})

    def test_a_persisted_result_returns_the_whole_file(self):
        stub = f"<persisted-output>\nFull output saved to: /h/p/{CONV}/tool-results/abc.txt\n</persisted-output>"
        values = [assistant([use("c1", "Bash", {"command": "big"})], 2), result("c1", stub, 3)]
        rows, folder = self.indexed(values, persisted=lambda n, l: "FULL " * 10)
        (folder / "tool-results").mkdir()
        (folder / "tool-results" / "abc.txt").write_text("the whole output " * 1000)
        parts = transcripts.event_parts(self.root, one(rows, "tool_call"))
        self.assertTrue(parts["result"].startswith("the whole output"))
        self.assertEqual(len(parts["result"]), len("the whole output ") * 1000)

    def test_a_handoff_start_returns_the_handoff_text(self):
        values = [user("<qorqut-handoff>\nWhere I stopped\n</qorqut-handoff>", 2)]
        rows, _ = self.indexed(values)
        self.assertIn("Where I stopped", transcripts.event_parts(self.root, one(rows, "session_start"))["handoff"])

    def test_one_segment_of_a_merged_record_returns_only_its_own_text(self):
        merged = marker("inbox_nudge", "first", "marker-11111111") + "\n" + marker("bootstrap_recovery", "second", "marker-22222222")
        rows, _ = self.indexed([user(merged, 3)])
        self.assertEqual({r["kind"]: transcripts.event_parts(self.root, r)["text"] for r in rows},
                         {"nudge": "first", "bootstrap_recovery": "second"})

    def test_codex_bodies(self):
        item = {"type": "item_completed", "turn_id": "t", "started_at_ms": 1796299201000, "completed_at_ms": 1796299202000}
        values = [{"type": "event_msg", "payload": {**item, "item": {"type": "McpToolCall", "id": "t1", "server": "qorqut",
                                                                      "tool": "tasks_get", "arguments": {"task_id": "t-1"},
                                                                      "result": {"content": [{"type": "text", "text": "R"}]}}}},
                  {"type": "event_msg", "payload": {**item, "item": {"type": "AgentMessage", "id": "a1",
                                                                      "content": [{"type": "text", "text": "Done"}]}}}]
        rows, _ = self.indexed(values, "codex")
        parts = transcripts.event_parts(self.root, one(rows, "tool_call"))
        self.assertEqual((json.loads(parts["input"]), parts["result"]), ({"task_id": "t-1"}, "R"))
        self.assertEqual(transcripts.event_parts(self.root, one(rows, "assistant_text")), {"text": "Done"})

    def test_what_is_missing_gives_nothing(self):
        self.assertEqual(transcripts.event_parts(self.root, {"source": f"archive:claude/{CONV}#0+5", "kind": "owner_message",
                                                              "refs_json": "{}"}), {})
        self.assertEqual(transcripts.event_parts(self.root, {"source": "nonsense", "kind": "owner_message", "refs_json": "{}"}), {})


if __name__ == "__main__":
    unittest.main()
