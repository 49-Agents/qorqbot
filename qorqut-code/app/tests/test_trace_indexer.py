"""The paced Trace indexing step over real archived transcripts: incremental by byte offset, bounded per step, isolated per
transcript, idempotent; and the capture change that keeps a conversation's tool-result files next to its payload."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from qorqut.instance_paths import InstancePaths
from zoneinfo import ZoneInfo

from qorqut_operations.contracts import DomainError

from qorqut.native_archive import CaptureBinding, TranscriptArchive
from qorqut.native_archive._types import encode_component
from qorqut.native_chat import captures, store as chat_store
from qorqut.native_chat.service import NativeBackend
from qorqut.trace import indexer, read, store, transcripts

AGENT = "11111111-1111-4111-8111-111111111111"
CONV = "aaaaaaaa-0000-4000-8000-000000000001"
CONV2 = "bbbbbbbb-0000-4000-8000-000000000002"
TOOL_RESULTS_NAME = "tool-results"
CODEX = "cccccccc-0000-4000-8000-000000000003"


def stamp(second):
    return f"2026-12-03T12:{second // 60:02d}:{second % 60:02d}.000Z"


class Instance:
    """A temporary installation: real archived transcripts, an operations database with the tables the indexer reads."""

    def __init__(self, case):
        self.temp = tempfile.TemporaryDirectory()
        case.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "workspace"
        (self.root / "operations" / ".runtime").mkdir(parents=True)
        (self.root / "operations" / "agents" / AGENT).mkdir(parents=True)
        self.workspace.mkdir()
        (self.root / "source").mkdir()
        self.db = sqlite3.connect(":memory:")
        case.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE native_captures (agent_id TEXT, provider TEXT, conversation_id TEXT, receipt_id TEXT,
                captured_length INTEGER, updated_at TEXT);
            CREATE TABLE native_sessions (id TEXT, agent_id TEXT, conversation_id TEXT, transcript_path TEXT, observed_at TEXT);
            CREATE TABLE native_inputs (id TEXT, agent_id TEXT, session_id TEXT, input_type TEXT, source_key TEXT, marker TEXT,
                metadata_json TEXT, evidence_json TEXT, created_at TEXT, state TEXT);
            CREATE TABLE native_replies (id TEXT, agent_id TEXT, provider TEXT, conversation_id TEXT, identity_kind TEXT,
                identity_key TEXT, origin TEXT, user_work INTEGER);
            CREATE TABLE compactions (id TEXT, agent_id TEXT, requested_at TEXT, request_json TEXT, opened_json TEXT);
            CREATE TABLE inbox_nudge_attempts (id TEXT, kind TEXT, event_ids_json TEXT);
            CREATE TABLE agent_profiles (agent_id TEXT, name TEXT);
        """)
        instance = self

        class Database:
            @contextmanager
            def read(self):
                yield SimpleNamespace(connection=instance.db)

            def observe(self, name):
                return nullcontext()

        self.runtime = SimpleNamespace(paths=InstancePaths(self.root, {}), database=Database())
        self.archive = TranscriptArchive(str(self.root / "operations" / "agents" / AGENT / "transcripts"),
                                         clock=lambda: datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc))
        self.clock = [1000.0]
        self.wall = [None]       # the wall time the indexer is told; None = the real one
        self.indexer = indexer.TraceIndexer(self.runtime, clock=lambda: self.clock[0], records=None,
                                            now=lambda: self.wall[0] or store.now_ts())
        case.addCleanup(self.indexer.close)
        self.sources = {}

    def source(self, conversation):
        return self.root / "source" / f"{conversation}.jsonl"

    def write(self, conversation, lines, *, append=True, newline=True):
        """Add records (dicts, or raw strings) to the conversation's native transcript file."""
        mode = "a" if append else "w"
        with open(self.source(conversation), mode, encoding="utf-8") as handle:
            for index, line in enumerate(lines):
                text = line if isinstance(line, str) else json.dumps(line)
                handle.write(text + ("\n" if newline or index < len(lines) - 1 else ""))

    def capture(self, conversation, provider="claude"):
        binding = CaptureBinding(AGENT, provider, conversation, 1, str(self.workspace), str(self.source(conversation)))
        receipt = self.archive.capture(binding)
        self.db.execute("DELETE FROM native_captures WHERE conversation_id=?", (conversation,))
        self.db.execute("INSERT INTO native_captures VALUES (?,?,?,?,?,?)",
                        (AGENT, provider, conversation, receipt.receipt_id, receipt.length, f"2026-12-03T12:00:{len(self.sources):02d}Z"))
        self.sources[conversation] = receipt
        return receipt

    def trace(self):
        conn = store.open_trace(self.root, readonly=True)
        conn.create_function("sub_first", 1, lambda refs: 1 if json.loads(refs).get("sub") == "first" else 0)
        return conn

    def events(self, where="1=1"):
        """The indexed events, without the plain "conversation started" event of a Claude conversation (every synthetic
        conversation here is old enough to get one; its own test is in test_trace_transcripts)."""
        conn = self.trace()
        try:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM events WHERE ({where}) AND NOT (kind='session_start' AND source LIKE 'archive:claude/%' AND sub_first(refs_json)) "
                "ORDER BY ts, source, id")]
        finally:
            conn.close()

    def drain(self, **kwargs):
        """Step until there is nothing left; returns the list of results."""
        results = []
        for _ in range(200):
            results.append(self.indexer.step(**kwargs))
            if not results[-1].more and results[-1].transcripts == 0:
                return results
        raise AssertionError("indexing does not finish")


class Records:
    """Claude records of one conversation, with the workspace the archive checks as identity evidence."""

    def __init__(self, workspace, conversation=CONV):
        self.workspace, self.conversation = str(workspace), conversation

    def base(self, kind, ts, **values):
        return {"type": kind, "sessionId": self.conversation, "cwd": self.workspace, "timestamp": stamp(ts), **values}

    def user(self, body, ts, prompt="p1", uuid=None):
        return self.base("user", ts, uuid=uuid or f"u{ts}", promptId=prompt, origin={"kind": "human"},
                         message={"role": "user", "content": body})

    def assistant(self, blocks, ts, mid=None, stop=None):
        return self.base("assistant", ts, uuid=f"a{ts}", message={"id": mid or f"m{ts}", "model": "claude", "stop_reason": stop,
                                                                  "content": blocks})

    def use(self, call, ts, name="Bash", arguments=None):
        return self.assistant([{"type": "tool_use", "id": call, "name": name, "input": arguments or {"command": "ls"}}], ts)

    def result(self, call, ts, content="ok", prompt="p1"):
        return self.base("user", ts, uuid=f"r{ts}", promptId=prompt,
                         message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": call, "content": content}]})


class IndexerCase(unittest.TestCase):
    def setUp(self):
        self.instance = Instance(self)
        self.records = Records(self.instance.workspace)

    def basic(self, conversation=CONV):
        records = Records(self.instance.workspace, conversation)
        self.instance.write(conversation, [records.user("Please list the files", 2), records.use("c1", 3),
                                           records.result("c1", 4, "a.txt"),
                                           records.assistant([{"type": "text", "text": "Here they are"}], 5, stop="end_turn")])
        self.instance.capture(conversation)
        return records


class IncrementalTests(IndexerCase):
    def test_the_first_step_indexes_a_transcript_and_an_idle_step_reads_nothing(self):
        self.basic()
        first = self.instance.indexer.step()
        self.assertEqual((first.transcripts, first.errors, first.more, first.records), (1, 0, False, 4))
        kinds = sorted(event["kind"] for event in self.instance.events())
        self.assertEqual(kinds, ["assistant_text", "owner_message", "tool_call"])
        calls = []
        real = self.instance.indexer.archive
        self.instance.indexer.archive = lambda agent: calls.append(agent) or real(agent)
        idle = self.instance.indexer.step()
        self.assertEqual((idle.transcripts, idle.records, idle.events, idle.more), (0, 0, 0, False))
        self.assertEqual(calls, [])

    def test_indexing_again_from_the_start_adds_no_rows_and_changes_no_id(self):
        self.basic()
        self.instance.indexer.step()
        before = self.instance.events()
        conn = self.instance.indexer.connection()
        conn.execute("DELETE FROM index_state")
        conn.commit()
        self.instance.indexer._seen = None
        again = self.instance.indexer.step()
        self.assertEqual((again.transcripts, again.records), (1, 4))
        self.assertEqual(self.instance.events(), before)
        trace = self.instance.trace()
        self.assertEqual([trace.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("events", "events_text")],
                         [4, 4])   # the three events and the conversation's plain start
        trace.close()

    def test_a_state_of_an_older_version_makes_the_conversation_start_over_without_duplicates(self):
        self.basic()
        self.instance.indexer.step()
        before = self.instance.events()
        conn = self.instance.indexer.connection()
        conn.execute("UPDATE index_state SET position=?", ('{"v":0,"off":999999}',))
        conn.commit()
        self.instance.indexer._seen = None
        self.instance.indexer.step()
        self.assertEqual(self.instance.events(), before)

    def test_a_transcript_that_grows_is_indexed_from_where_it_ended(self):
        records = self.basic()
        self.instance.indexer.step()
        self.instance.write(CONV, [records.user("And the folders", 6, prompt="p2"),
                                   records.assistant([{"type": "text", "text": "Two folders"}], 7, stop="end_turn")])
        self.instance.capture(CONV)
        grown = self.instance.indexer.step()
        self.assertEqual((grown.transcripts, grown.records, grown.events), (1, 2, 2))
        self.assertEqual(len(self.instance.events()), 5)
        position = json.loads(store.get_position(self.instance.indexer.connection(), "transcript", f"archive:claude/{CONV}"))
        self.assertEqual(position["off"], self.instance.sources[CONV].record_boundary)
        self.assertEqual(position["seen"], self.instance.sources[CONV].length)

    def test_a_tool_call_split_across_two_steps_is_completed_in_place(self):
        records = Records(self.instance.workspace)
        self.instance.write(CONV, [records.user("Run it", 2), records.use("c1", 3, "mcp__qorqut__tasks_get", {"task_id": "t-1"})])
        self.instance.capture(CONV)
        self.instance.indexer.step()
        (waiting,) = self.instance.events("kind='tool_call'")
        self.assertEqual(json.loads(waiting["refs_json"])["status"], "pending")
        self.assertIsNone(waiting["ts_end"])
        self.instance.write(CONV, [records.result("c1", 5, json.dumps({"status": "ok", "data": {"task": {"id": "t-1", "title": "Linden"}}}))])
        self.instance.capture(CONV)
        self.instance.indexer.step()
        (done,) = self.instance.events("kind='tool_call'")
        self.assertEqual(done["id"], waiting["id"])
        self.assertEqual(done["source"], waiting["source"])
        refs = json.loads(done["refs_json"])
        self.assertEqual((refs["status"], refs["task_title"], done["ts_end"]), ("ok", "Linden", "2026-12-03T12:00:05.000000Z"))
        self.assertEqual(len(self.instance.events()), 2)

    def test_an_unterminated_last_line_waits_for_the_rest_of_the_line(self):
        records = Records(self.instance.workspace)
        whole = json.dumps(records.user("first", 2))
        tail = json.dumps(records.user("second", 3, prompt="p2"))
        self.instance.write(CONV, [whole, tail[:30]], newline=False)
        # one newline after the first record only: the second line is unterminated
        text = Path(self.instance.source(CONV)).read_text()
        Path(self.instance.source(CONV)).write_text(text.replace(tail[:30], "\n" + tail[:30], 1) if "\n" not in text else text)
        receipt = self.instance.capture(CONV)
        self.assertGreater(receipt.length, receipt.record_boundary)
        result = self.instance.indexer.step()
        self.assertEqual((result.errors, result.records), (0, 1))
        self.assertEqual(len(self.instance.events()), 1)
        idle = self.instance.indexer.step()
        self.assertEqual(idle.transcripts, 0)
        with open(self.instance.source(CONV), "a") as handle:
            handle.write(tail[30:] + "\n")
        self.instance.capture(CONV)
        later = self.instance.indexer.step()
        self.assertEqual((later.errors, later.records), (0, 1))
        self.assertEqual([e["kind"] for e in self.instance.events()], ["owner_message", "owner_message"])

    def test_a_codex_conversation_is_indexed_beside_the_claude_ones(self):
        self.basic()
        lines = [{"type": "session_meta", "timestamp": stamp(1), "payload": {"id": CODEX, "cwd": str(self.instance.workspace)}},
                 {"type": "event_msg", "timestamp": stamp(2), "payload": {
                     "type": "item_completed", "turn_id": "t1", "completed_at_ms": 1796299202000, "item": {
                         "type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "Hello codex"}]}}},
                 {"type": "event_msg", "timestamp": stamp(3), "payload": {
                     "type": "item_completed", "turn_id": "t1", "completed_at_ms": 1796299203000, "item": {
                         "type": "AgentMessage", "id": "a1", "content": [{"type": "text", "text": "Hi"}]}}},
                 {"type": "event_msg", "timestamp": stamp(4), "payload": {"type": "task_complete", "turn_id": "t1",
                                                                          "last_agent_message": "Hi"}}]
        self.instance.write(CODEX, lines)
        self.instance.capture(CODEX, "codex")
        self.instance.drain()
        found = self.instance.events(f"conversation_id='{CODEX}'")
        self.assertEqual(sorted(e["kind"] for e in found), ["assistant_text", "owner_message", "session_start"])
        for event in found:
            self.assertTrue(event["source"].startswith(f"archive:codex/{CODEX}#"))
        reply = next(e for e in found if e["kind"] == "assistant_text")
        self.assertEqual((reply["full"], json.loads(reply["refs_json"])["final"]), (1, True))
        self.assertEqual(len(self.instance.events(f"conversation_id='{CONV}'")), 3)

    def made_with(self, where):
        keys = ("model", "effort", "provider", "account")
        return [tuple(json.loads(event["refs_json"]).get(key) for key in keys) for event in self.instance.events(where)]

    def test_claude_events_say_what_made_them_through_a_change_of_account_and_effort(self):
        records = Records(self.instance.workspace)

        def client(account, provider="anthropic"):
            return [{"type": "session-owner", "sessionId": CONV, "accountUuid": account, "via": "login"},
                    {"type": "api-request-route", "sessionId": CONV, "provider": provider, "credential": "login"}]

        self.instance.write(CONV, [*client("account-1"), records.user("Run it", 2), {**records.use("c1", 3), "effort": "high"}])
        self.instance.capture(CONV)
        self.instance.indexer.step()
        first = ("claude", "high", "anthropic", "account-1")
        self.assertEqual(self.made_with("kind='tool_call'"), [first])
        # the result arrives in a later step, and the account changes after it
        self.instance.write(CONV, [records.result("c1", 5), {**records.use("c2", 6), "effort": "high"}, records.result("c2", 7),
                                   *client("account-2"), {**records.use("c3", 8), "effort": "medium"}, records.result("c3", 9),
                                   *client("account-2", "unrecorded"),
                                   {**records.assistant([{"type": "text", "text": "Done"}], 10), "effort": "medium"}])
        self.instance.capture(CONV)
        self.instance.indexer.step()
        self.assertEqual(self.made_with("kind='tool_call'"), [first, first, ("claude", "medium", "anthropic", "account-2")])
        self.assertEqual(self.made_with("kind='assistant_text'"), [("claude", "medium", None, "account-2")])
        self.assertEqual(self.made_with("kind='owner_message'"), [(None,) * 4])

    def test_codex_events_take_model_and_effort_from_their_turn(self):
        def command(second, turn):
            return {"type": "event_msg", "timestamp": stamp(second), "payload": {
                "type": "item_completed", "turn_id": turn, "started_at_ms": 1796299200000 + second * 1000,
                "completed_at_ms": 1796299200000 + second * 1000,
                "item": {"type": "CommandExecution", "id": f"call-{second}", "command": "ls", "exit_code": 0}}}

        def turn(second, name, effort):
            return {"type": "turn_context", "timestamp": stamp(second), "payload": {"turn_id": name, "model": "gpt", "effort": effort}}

        self.instance.write(CODEX, [{"type": "session_meta", "timestamp": stamp(1), "payload": {
            "id": CODEX, "cwd": str(self.instance.workspace), "model_provider": "openai"}}, turn(2, "t1", "low"), command(3, "t1")])
        self.instance.capture(CODEX, "codex")
        self.instance.drain()
        self.instance.write(CODEX, [command(4, "t1"), turn(5, "t2", "high"), command(6, "t2")])
        self.instance.capture(CODEX, "codex")
        self.instance.drain()
        self.assertEqual(self.made_with("kind='tool_call'"),
                         [("gpt", "low", "openai", None), ("gpt", "low", "openai", None), ("gpt", "high", "openai", None)])

    def test_every_event_can_be_read_back_from_its_source(self):
        self.basic()
        self.instance.indexer.step()
        for event in self.instance.events():
            body = store.read_body(self.instance.root, event["source"])
            self.assertIsNotNone(body, event["kind"])
            self.assertEqual(json.loads(body)["sessionId"], CONV)
        tool = self.instance.events("kind='tool_call'")[0]
        parts = transcripts.event_parts(self.instance.root, tool)
        self.assertEqual((json.loads(parts["input"]), parts["result"]), ({"command": "ls"}, "a.txt"))
        owner = self.instance.events("kind='owner_message'")[0]
        self.assertEqual(transcripts.event_parts(self.instance.root, owner), {"text": "Please list the files"})

    def test_the_agent_directory_gives_agent_messages_their_recipient(self):
        records = Records(self.instance.workspace)
        self.instance.db.execute("INSERT INTO agent_profiles VALUES ('22222222-2222-4222-8222-222222222222', 'Atlas')")
        self.instance.write(CONV, [records.user("Ask Atlas", 2),
                                   records.use("c1", 3, "mcp__qorqut__agents_message_send", {"to": "Atlas", "message": "hi"}),
                                   records.result("c1", 4, "boom")])
        self.instance.capture(CONV)
        self.instance.indexer.step()
        conn = self.instance.trace()
        row = conn.execute("SELECT id, target FROM events WHERE kind='agent_message_sent'").fetchone()
        agents = {r[0] for r in conn.execute("SELECT agent_id FROM event_agents WHERE event_id=?", (row["id"],))}
        conn.close()
        self.assertEqual(row["target"], "agent:22222222-2222-4222-8222-222222222222")
        self.assertEqual(agents, {AGENT, "22222222-2222-4222-8222-222222222222"})


class SliceTests(IndexerCase):
    def many(self, count=40, conversation=CONV):
        records = Records(self.instance.workspace, conversation)
        lines = []
        for index in range(count):
            lines.append(records.assistant([{"type": "text", "text": f"line {index}"}], 2 + index % 50, mid=f"m{index}"))
        self.instance.write(conversation, lines)
        self.instance.capture(conversation)

    def test_one_step_reads_at_most_its_record_bound_and_the_rest_waits(self):
        self.many(40)
        first = self.instance.indexer.step(max_records=10)
        self.assertEqual((first.records, first.more, first.transcripts), (10, True, 1))
        self.assertEqual(len(self.instance.events()), 10)
        results = self.instance.drain(max_records=10)
        self.assertEqual(sum(r.records for r in results), 30)
        self.assertTrue(all(r.records <= 10 for r in results))
        self.assertEqual(len(self.instance.events()), 40)
        self.assertFalse(results[-1].more)

    def test_the_byte_bound_slices_too(self):
        self.many(40)
        first = self.instance.indexer.step(max_bytes=1500)
        self.assertTrue(first.more)
        self.assertLess(first.records, 40)
        self.instance.drain(max_bytes=1500)
        self.assertEqual(len(self.instance.events()), 40)

    def test_the_time_bound_stops_a_step_and_the_next_one_goes_on(self):
        self.many(600)
        ticks = iter(range(10_000))
        self.instance.indexer._clock = lambda: next(ticks) * 0.1   # every look at the clock is 0.1 s later
        first = self.instance.indexer.step(max_seconds=1.0, max_records=100_000)
        self.assertTrue(first.more)
        self.assertLess(first.records, 600)
        self.instance.drain(max_seconds=1.0, max_records=100_000)
        self.assertEqual(len(self.instance.events()), 600)

    def test_a_sliced_build_gives_the_same_events_as_one_unbounded_step(self):
        self.many(60)
        self.instance.indexer.step(max_records=7)
        self.instance.drain(max_records=7)
        sliced = self.instance.events()
        again = Instance(self)
        again.workspace = self.instance.workspace
        conn = self.instance.indexer.connection()
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM event_agents")
        conn.execute("DELETE FROM events_text")
        conn.execute("DELETE FROM index_state")
        conn.commit()
        self.instance.indexer._seen = None
        self.instance.drain()
        self.assertEqual(self.instance.events(), sliced)

    def test_the_newest_conversation_is_indexed_first(self):
        self.basic(CONV)
        self.basic(CONV2)
        self.instance.db.execute("UPDATE native_captures SET updated_at='2026-12-03T13:00:00Z' WHERE conversation_id=?", (CONV2,))
        self.instance.indexer.step(max_records=4)
        self.assertEqual({e["conversation_id"] for e in self.instance.events()}, {CONV2})

    def test_a_tool_call_cut_between_slices_is_still_paired(self):
        records = Records(self.instance.workspace)
        self.instance.write(CONV, [records.user("go", 2), records.use("c1", 3), records.assistant([{"type": "text", "text": "x"}], 4),
                                   records.result("c1", 5, "done"), records.assistant([{"type": "text", "text": "y"}], 6, stop="end_turn")])
        self.instance.capture(CONV)
        self.instance.drain(max_records=2)
        (call,) = self.instance.events("kind='tool_call'")
        self.assertEqual((json.loads(call["refs_json"])["status"], call["ts_end"]), ("ok", "2026-12-03T12:00:05.000000Z"))
        self.assertEqual(len(self.instance.events()), 4)


class IsolationTests(IndexerCase):
    def test_one_bad_transcript_does_not_stop_the_others_and_is_tried_again_later(self):
        self.basic(CONV)
        self.basic(CONV2)
        good = self.instance.db.execute("SELECT receipt_id FROM native_captures WHERE conversation_id=?", (CONV2,)).fetchone()[0]
        self.instance.db.execute("UPDATE native_captures SET receipt_id=? WHERE conversation_id=?",
                                 (f"claude:{CONV}:99", CONV))
        result = self.instance.indexer.step()
        self.assertEqual((result.errors, result.transcripts), (1, 1))
        self.assertEqual({e["conversation_id"] for e in self.instance.events()}, {CONV2})
        paused = self.instance.indexer.step()
        self.assertEqual((paused.errors, paused.transcripts), (0, 0))
        self.instance.db.execute("UPDATE native_captures SET receipt_id=? WHERE conversation_id=?",
                                 (self.instance.sources[CONV].receipt_id, CONV))
        self.instance.clock[0] += indexer.FAILURE_PAUSE[0] + 1
        later = self.instance.indexer.step()
        self.assertEqual((later.errors, later.transcripts), (0, 1))
        self.assertEqual({e["conversation_id"] for e in self.instance.events()}, {CONV, CONV2})
        self.assertIsNotNone(good)

    def test_one_odd_record_does_not_stop_its_transcript(self):
        records = Records(self.instance.workspace)
        original = transcripts.ClaudeParser.assistant

        def broken(parser, at, value):
            if (value.get("message") or {}).get("id") == "m-bad":
                raise RuntimeError("odd record")
            return original(parser, at, value)

        self.instance.write(CONV, [records.user("one", 2), records.assistant([{"type": "text", "text": "bad"}], 3, mid="m-bad"),
                                   records.assistant([{"type": "text", "text": "fine"}], 4, mid="m-fine", stop="end_turn")])
        self.instance.capture(CONV)
        with mock.patch.object(transcripts.ClaudeParser, "assistant", broken):
            result = self.instance.indexer.step()
        self.assertEqual((result.record_errors, result.errors, result.transcripts), (1, 0, 1))
        self.assertEqual(sorted(e["kind"] for e in self.instance.events()), ["assistant_text", "owner_message"])

    def test_a_deleted_trace_file_is_rebuilt_from_the_archive(self):
        self.basic()
        self.instance.indexer.step()
        before = self.instance.events()
        for name in ("trace.sqlite3", "trace.sqlite3-wal", "trace.sqlite3-shm"):
            path = self.instance.root / "operations" / ".runtime" / name
            if path.exists():
                path.unlink()
        rebuilt = self.instance.indexer.step()
        self.assertEqual((rebuilt.transcripts, rebuilt.records), (1, 4))
        self.assertEqual(self.instance.events(), before)

    def test_a_trace_file_of_another_schema_version_is_rebuilt(self):
        self.basic()
        self.instance.indexer.step()
        self.instance.indexer.close()
        raw = sqlite3.connect(store.trace_path(self.instance.root))
        raw.execute("PRAGMA user_version=0")
        raw.commit()
        raw.close()
        self.instance.indexer._file = None
        rebuilt = self.instance.indexer.step()
        self.assertEqual(rebuilt.transcripts, 1)
        self.assertEqual(len(self.instance.events()), 3)

    def test_without_any_capture_the_step_does_nothing(self):
        result = self.instance.indexer.step()
        self.assertEqual((result.transcripts, result.records, result.more, result.errors), (0, 0, False, 0))
        self.assertTrue(store.trace_path(self.instance.root).exists())


class BackfillTests(IndexerCase):
    """Once per Claude conversation the files of its native ``tool-results/`` folder are copied into its archive folder."""

    def native(self, files, *, conversation=CONV, bind=True):
        folder = self.instance.root / "native" / "projects" / "p"
        results = folder / conversation / TOOL_RESULTS_NAME
        results.mkdir(parents=True)
        for name, text in files.items():
            (results / name).write_text(text)
        if bind:
            self.instance.db.execute("INSERT INTO native_sessions VALUES (?,?,?,?,?)",
                                     (f"s-{conversation}", AGENT, conversation, str(folder / f"{conversation}.jsonl"),
                                      "2026-12-03T12:00:00Z"))
        return results

    def big_call(self, records, name="abc.txt"):
        stub = ("<persisted-output>\nFull output saved to: "
                f"/home/x/.claude/projects/p/{CONV}/tool-results/{name}\n\nPreview\n</persisted-output>")
        self.instance.write(CONV, [records.user("Run the big one", 2), records.use("c1", 3), records.result("c1", 4, stub)])
        self.instance.capture(CONV)

    def archived(self, name="abc.txt"):
        return self.instance.root / "operations" / "agents" / AGENT / "transcripts" / "claude" / encode_component(CONV) / "tool-results" / name

    def test_the_files_are_copied_before_the_first_slice_and_the_call_finds_its_result(self):
        self.native({"abc.txt": "the whole result " * 500})
        self.big_call(self.records)
        first = self.instance.indexer.step()
        self.assertEqual((first.backfilled, first.errors), (1, 0))
        self.assertEqual(self.archived().read_text(), "the whole result " * 500)
        (call,) = self.instance.events("kind='tool_call'")
        refs = json.loads(call["refs_json"])
        self.assertEqual(refs["result_persisted"], "abc.txt")
        self.assertNotIn("result_persisted_missing", refs)
        parts = transcripts.event_parts(self.instance.root, call)
        self.assertEqual(parts["result"], "the whole result " * 500)
        conn = self.instance.indexer.connection()
        recorded = json.loads(store.get_position(conn, "transcript", f"tool-results:claude/{CONV}"))
        self.assertEqual(recorded["copied"], 1)
        self.assertEqual(self.instance.indexer.step().backfilled, 0)

    def test_a_conversation_indexed_before_its_files_were_copied_is_read_again(self):
        self.big_call(self.records)
        self.instance.indexer.step()
        (before,) = self.instance.events("kind='tool_call'")
        self.assertIn("result_persisted_missing", json.loads(before["refs_json"]))
        # an older Trace never looked for the files: forget that it did, and let the native folder exist
        conn = self.instance.indexer.connection()
        conn.execute("DELETE FROM index_state WHERE source LIKE 'tool-results:%'")
        conn.commit()
        self.native({"abc.txt": "late file"})
        self.instance.indexer.close()
        self.instance.indexer._file = None
        again = self.instance.indexer.step()
        self.assertEqual(again.backfilled, 1)
        (after,) = self.instance.events("kind='tool_call'")
        self.assertEqual(after["id"], before["id"])
        refs = json.loads(after["refs_json"])
        self.assertEqual(refs["result_persisted"], "abc.txt")
        self.assertNotIn("result_persisted_missing", refs)
        self.assertEqual(len(self.instance.events()), 2)

    def test_a_conversation_whose_native_folder_is_gone_is_marked_done_without_error(self):
        self.big_call(self.records)
        self.instance.db.execute("INSERT INTO native_sessions VALUES (?,?,?,?,?)",
                                 ("s1", AGENT, CONV, str(self.instance.root / "native" / "gone" / f"{CONV}.jsonl"), "2026-12-03T12:00:00Z"))
        result = self.instance.indexer.step()
        self.assertEqual((result.backfilled, result.errors), (0, 0))
        self.assertFalse(self.archived().parent.exists())
        self.assertIsNotNone(store.get_position(self.instance.indexer.connection(), "transcript", f"tool-results:claude/{CONV}"))
        self.assertEqual(self.instance.indexer.step().transcripts, 0)

    def test_codex_conversations_have_no_tool_results_to_copy(self):
        self.instance.write(CODEX, [{"type": "session_meta", "timestamp": stamp(1),
                                     "payload": {"id": CODEX, "cwd": str(self.instance.workspace)}}])
        self.instance.capture(CODEX, "codex")
        self.instance.indexer.step()
        self.assertIsNone(store.get_position(self.instance.indexer.connection(), "transcript", f"tool-results:codex/{CODEX}"))


class RejoinTests(IndexerCase):
    """An input whose ``native_inputs`` row came after its record was indexed gets its time and ids in the next 48 hours."""

    def setUp(self):
        super().setUp()
        self.instance.wall[0] = "2026-12-03T12:05:00.000000Z"
        self.instance.db.execute("INSERT INTO native_sessions VALUES ('s1', ?, ?, NULL, NULL)", (AGENT, CONV))
        self.instance.write(CONV, [self.records.user("Please send the file", 5, uuid="u5"),
                                   self.records.assistant([{"type": "text", "text": "On it"}], 6, stop="end_turn")])
        self.instance.capture(CONV)

    def owner(self):
        (event,) = self.instance.events("kind='owner_message'")
        return event, json.loads(event["refs_json"])

    def add_row(self):
        self.instance.db.execute("INSERT INTO native_inputs VALUES ('in-1', ?, 's1', 'chat', 'chat:1', NULL, '{}', ?, "
                                 "'2026-12-03T12:00:04.500000Z', 'submitted')", (AGENT, json.dumps({"message_uuid": "u5"})))

    def test_a_late_input_row_completes_the_event_in_place(self):
        self.instance.indexer.step()
        before, refs = self.owner()
        self.assertEqual((refs["via"], before["ts"]), ("typed", "2026-12-03T12:00:05.000000Z"))
        self.add_row()
        self.instance.clock[0] += indexer.REJOIN_EVERY + 1
        later = self.instance.indexer.step()
        self.assertEqual((later.rejoined, later.transcripts), (1, 0))
        after, refs = self.owner()
        self.assertEqual(after["id"], before["id"])
        self.assertEqual((refs["via"], refs["native_input_id"], after["ts"]), ("chat", "in-1", "2026-12-03T12:00:04.500000Z"))
        self.assertEqual(refs["entered_session_at"], "2026-12-03T12:00:05.000000Z")
        self.assertEqual(after["turn_id"], before["turn_id"])
        self.assertEqual(len(self.instance.events()), 2)
        self.instance.clock[0] += indexer.REJOIN_EVERY + 1
        self.assertEqual(self.instance.indexer.step().rejoined, 0)

    def test_an_input_that_never_gets_a_row_is_looked_for_at_growing_intervals(self):
        self.instance.indexer.step()
        calls = []
        real = self.instance.indexer._rejoin_conversation
        self.instance.indexer._rejoin_conversation = lambda *args: calls.append(1) or real(*args)
        for _ in range(3):
            self.instance.clock[0] += indexer.REJOIN_EVERY + 1
            self.instance.indexer.step()
        self.assertEqual(len(calls), 1)               # the first look; the next waits out its pause
        self.instance.clock[0] += indexer.REJOIN_PAUSE[1] + 1
        self.instance.indexer.step()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.owner()[1]["via"], "typed")

    def test_an_event_older_than_48_hours_is_left_alone(self):
        self.instance.indexer.step()
        self.add_row()
        self.instance.wall[0] = "2026-12-06T12:05:00.000000Z"
        self.instance.clock[0] += indexer.REJOIN_EVERY + 1
        self.assertEqual(self.instance.indexer.step().rejoined, 0)
        self.assertEqual(self.owner()[1]["via"], "typed")

    def test_a_late_row_does_not_disturb_events_that_never_needed_one(self):
        self.instance.indexer.step()
        before = [e for e in self.instance.events() if e["kind"] != "owner_message"]
        self.add_row()
        self.instance.clock[0] += indexer.REJOIN_EVERY + 1
        self.instance.indexer.step()
        self.assertEqual([e for e in self.instance.events() if e["kind"] != "owner_message"], before)


class RecordsInStepTests(IndexerCase):
    """The records producer runs in the same step, after the transcript slice, within the same budget."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.more = False

        def fake(database, conn, *, budget_seconds=None):
            self.calls.append((budget_seconds, self.instance.trace().execute("SELECT count(*) FROM events").fetchone()[0]))
            return SimpleNamespace(written=3, errors={"db:x": "boom"}, more=self.more)

        self.instance.indexer._records = fake

    def test_it_runs_after_the_transcript_slice_with_the_time_that_is_left(self):
        self.basic()
        result = self.instance.indexer.step(max_seconds=2.0)
        (budget, events_then), = self.calls
        self.assertEqual(events_then, 4)           # the transcript events were already written
        self.assertLessEqual(budget, 2.0)
        self.assertGreaterEqual(budget, indexer.RECORDS_MIN_SECONDS)
        self.assertEqual((result.db_events, result.db_errors, result.more), (3, {"db:x": "boom"}, False))

    def test_a_used_up_budget_still_gives_it_a_minimum(self):
        self.basic()
        ticks = iter(range(10_000))
        self.instance.indexer._clock = lambda: next(ticks) * 10.0
        self.instance.indexer.step(max_seconds=0.5)
        self.assertEqual(self.calls[0][0], indexer.RECORDS_MIN_SECONDS)

    def test_it_runs_at_most_every_interval_unless_a_cycle_was_cut_short(self):
        self.instance.indexer.step()
        self.instance.indexer.step()
        self.assertEqual(len(self.calls), 1)
        self.instance.clock[0] += indexer.RECORDS_EVERY + 1
        self.more = True
        first = self.instance.indexer.step()
        self.assertEqual((len(self.calls), first.more), (2, True))
        self.instance.indexer.step()                   # cut short: it goes on at once
        self.assertEqual(len(self.calls), 3)
        self.more = False
        self.instance.indexer.step()
        self.instance.indexer.step()
        self.assertEqual(len(self.calls), 4)

    def test_a_failing_producer_never_stops_the_step(self):
        self.basic()

        def broken(database, conn, *, budget_seconds=None):
            raise RuntimeError("records are unwell")
        self.instance.indexer._records = broken
        result = self.instance.indexer.step()
        self.assertEqual((result.transcripts, result.errors), (1, 0))
        self.assertEqual(len(self.instance.events()), 3)

    def test_without_a_producer_nothing_runs(self):
        self.instance.indexer._records = None
        self.basic()
        self.assertEqual(self.instance.indexer.step().db_events, 0)


class ReadBindingTests(IndexerCase):
    """The read side (``trace.read``) opens the store through ``trace.store`` and shows bodies from the archived transcript."""

    def setUp(self):
        super().setUp()
        self.basic()
        self.instance.indexer.step()
        self.trace = read.open_trace(self.instance.root)
        self.addCleanup(self.trace.close)
        root = self.instance.root
        self.ctx = read.Ctx(ZoneInfo("UTC"), lambda agent: agent, lambda source: None,
                            lambda event, trace: read.read_event_body(root, event, trace)).bound(self.trace)

    def event(self, kind):
        (found,) = read.fetch(self.trace, f"SELECT {read.COLUMNS} FROM events e WHERE e.kind=?", (kind,))
        return found

    def test_the_store_is_opened_read_only_and_a_missing_or_foreign_file_is_unavailable(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.trace.execute("DELETE FROM events")
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(empty, ignore_errors=True))
        with self.assertRaises(DomainError) as caught:
            read.open_trace(empty)
        self.assertEqual(caught.exception.code, "trace_unavailable")
        self.instance.indexer.close()
        raw = sqlite3.connect(store.trace_path(self.instance.root))
        raw.execute("PRAGMA user_version=0")
        raw.commit()
        raw.close()
        with self.assertRaises(DomainError):
            read.open_trace(self.instance.root)

    def test_a_tool_call_opens_with_its_input_and_result_from_the_transcript(self):
        opened = read.open_event(self.trace, self.ctx, self.event("tool_call").id)
        self.assertEqual(opened["parts"], ["input", "result"])
        self.assertIn('"command": "ls"', opened["text"])
        self.assertIn("a.txt", opened["text"])
        result = read.open_event(self.trace, self.ctx, self.event("tool_call").id, part="result")
        self.assertEqual(result["text"], "a.txt")

    def test_messages_open_with_their_text(self):
        self.assertEqual(read.open_event(self.trace, self.ctx, self.event("owner_message").id)["text"], "Please list the files")
        self.assertEqual(read.open_event(self.trace, self.ctx, self.event("assistant_text").id)["text"], "Here they are")

    def test_an_event_of_the_records_producer_shows_its_events_text(self):
        store.upsert(self.instance.indexer.connection(), [{
            "ts": "2026-12-03T12:10:00Z", "actor": "owner", "kind": "signoff_answered", "summary": "answered: Pay Linden",
            "source": "db:signoffs#s-1", "producer": "records", "agent_id": AGENT, "full": 1,
            "text": "answered: Pay Linden\nChoice: Yes. Note: go ahead."}])
        found = read.fetch(self.trace, f"SELECT {read.COLUMNS} FROM events e WHERE e.kind='signoff_answered'")[0]
        opened = read.open_event(self.trace, self.ctx, found.id)
        self.assertIn("Choice: Yes. Note: go ahead.", opened["text"])

    def test_an_event_whose_transcript_is_gone_says_so(self):
        for path in (self.instance.root / "operations" / "agents" / AGENT / "transcripts" / "claude").rglob("payload.raw"):
            path.unlink()
        opened = read.open_event(self.trace, self.ctx, self.event("owner_message").id)
        self.assertEqual((opened["text"], opened["parts"]), ("", []))

    def test_the_tools_use_the_store_bodies_by_default(self):
        from qorqut.trace.tools import Trace
        trace = Trace(SimpleNamespace(application=SimpleNamespace(), registry=None, paths=SimpleNamespace(instance_root=self.instance.root)))
        view = trace.context(None, {})
        self.assertIsNotNone(view.event_body)
        injected = Trace(SimpleNamespace(application=SimpleNamespace(), registry=None, paths=None), root=self.instance.root,
                         body=lambda root, source: None)
        self.assertIsNone(injected.context(None, {}).event_body)


class BackendHookTests(unittest.TestCase):
    """The Trace step runs on the native Chat backend's pass, and nothing it does can stop Chat."""

    def backend(self, step):
        @contextmanager
        def unit(**kwargs):
            yield SimpleNamespace(connection=None)

        runtime = SimpleNamespace(require_authority=lambda: None, application=SimpleNamespace(ensure_writes_open=lambda uow: None),
                                  database=SimpleNamespace(transaction=unit, read=unit, observe=lambda _name: nullcontext()),
                                  trace=SimpleNamespace(step=step), paths=None)
        return NativeBackend(runtime, None, None, None, SimpleNamespace(wake=None), None)

    def run_pass(self, backend):
        with mock.patch.object(backend, "undeliver_ineligible"), mock.patch.object(backend, "finish_ended"), \
                mock.patch.object(chat_store, "observed_agents", return_value=[]), \
                mock.patch.object(chat_store, "open_sessions", return_value=[]), \
                mock.patch.object(chat_store, "held_agents", return_value=set()), \
                mock.patch.object(chat_store, "recover_claimed"):
            backend.run_once()

    def test_the_pass_steps_the_trace_and_asks_for_another_pass_while_work_is_left(self):
        calls = []
        backend = self.backend(lambda: calls.append(1) or SimpleNamespace(more=True))
        self.run_pass(backend)
        self.assertEqual(calls, [1])
        self.assertTrue(backend._wake.is_set())
        quiet = self.backend(lambda: SimpleNamespace(more=False))
        self.run_pass(quiet)
        self.assertFalse(quiet._wake.is_set())

    def test_a_failing_trace_step_never_stops_the_pass(self):
        def broken():
            raise RuntimeError("trace is unwell")
        self.run_pass(self.backend(broken))


class ToolResultCaptureTests(unittest.TestCase):
    """Capture keeps a Claude conversation's ``tool-results/`` files beside its ``payload.raw``."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.projects = self.root / "native" / "projects" / "p"
        self.results = self.projects / CONV / "tool-results"
        self.results.mkdir(parents=True)
        self.archive_root = self.root / "archive"
        self.lineage = self.archive_root / "claude" / encode_component(CONV)
        self.lineage.mkdir(parents=True)
        self.session = {"provider": "claude", "conversation_id": CONV, "transcript_path": str(self.projects / f"{CONV}.jsonl")}
        self.copy = self.lineage / "tool-results"

    def run_capture(self, session=None):
        return captures.archive_tool_results(str(self.archive_root), session or self.session)

    def test_new_files_are_copied_beside_the_payload_once(self):
        (self.results / "abc.txt").write_text("big output")
        (self.results / "def.json").write_text('[{"type":"text","text":"x"}]')
        self.assertEqual(self.run_capture(), 2)
        self.assertEqual((self.copy / "abc.txt").read_text(), "big output")
        self.assertEqual(sorted(os.listdir(self.copy)), ["abc.txt", "def.json"])
        self.assertEqual(oct((self.copy / "abc.txt").stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.run_capture(), 0)

    def test_a_changed_file_is_copied_again(self):
        source = self.results / "abc.txt"
        source.write_text("one")
        self.run_capture()
        source.write_text("one and more")
        self.assertEqual(self.run_capture(), 1)
        self.assertEqual((self.copy / "abc.txt").read_text(), "one and more")
        os.utime(source, ns=(1_000_000_000, 2_000_000_000))
        self.assertEqual(self.run_capture(), 1)
        self.assertEqual(self.run_capture(), 0)

    def test_what_is_not_a_plain_small_file_is_not_copied(self):
        outside = self.root / "outside.txt"
        outside.write_text("secret")
        (self.results / "link.txt").symlink_to(outside)
        (self.results / "sub").mkdir()
        (self.results / ".hidden").write_text("x")
        (self.results / "big.txt").write_text("y" * 50)
        (self.results / "ok.txt").write_text("fine")
        with mock.patch.object(captures, "MAX_TOOL_RESULT_BYTES", 10):
            self.assertEqual(self.run_capture(), 1)
        self.assertEqual(os.listdir(self.copy), ["ok.txt"])

    def test_a_file_that_changes_while_it_is_read_is_left_for_the_next_capture_and_no_temporary_file_stays(self):
        source = self.results / "abc.txt"
        source.write_text("first")
        real = captures.private_files.open_read

        def open_and_grow(folder, name, **more):
            descriptor = real(folder, name, **more)
            with open(source, "ab") as grown:
                grown.write(b" and more")
            return descriptor

        with mock.patch.object(captures.private_files, "open_read", open_and_grow):
            self.assertEqual(self.run_capture(), 0)
        self.assertEqual(os.listdir(self.copy), [])
        self.assertEqual(self.run_capture(), 1)
        self.assertEqual((self.copy / "abc.txt").read_text(), "first and more")
        self.assertEqual(os.listdir(self.copy), ["abc.txt"])

    def test_a_copy_folder_that_is_a_link_is_not_written_through(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.copy.symlink_to(outside, target_is_directory=True)
        (self.results / "abc.txt").write_text("x")
        self.assertEqual(self.run_capture(), 0)
        self.assertEqual(os.listdir(outside), [])

    def test_a_copy_replaces_an_older_copy_whole_and_keeps_the_source_times(self):
        source = self.results / "abc.txt"
        source.write_text("old")
        self.run_capture()
        source.write_text("a much newer and longer text")
        os.utime(source, ns=(3_000_000_000, 4_000_000_000))
        self.assertEqual(self.run_capture(), 1)
        copied = self.copy / "abc.txt"
        times = copied.stat()                      # before the read below touches the access time
        self.assertEqual((times.st_atime_ns, times.st_mtime_ns), (3_000_000_000, 4_000_000_000))
        self.assertEqual(copied.read_text(), "a much newer and longer text")
        self.assertEqual(os.listdir(self.copy), ["abc.txt"])

    def test_nothing_is_copied_without_a_source_an_archive_or_for_codex(self):
        self.assertEqual(self.run_capture(), 0)
        self.assertFalse(self.copy.exists())
        (self.results / "abc.txt").write_text("x")
        self.assertEqual(captures.archive_tool_results(str(self.root / "no-archive"), self.session), 0)
        self.assertEqual(self.run_capture({**self.session, "provider": "codex"}), 0)
        self.assertEqual(self.run_capture({**self.session, "conversation_id": "no-such-conversation"}), 0)
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.run_capture({"provider": "claude"}), 0)   # an incomplete session never raises

    def test_a_copied_result_opens_through_read_body(self):
        (self.results / "abc.txt").write_text("the full result")
        self.run_capture()
        instance = self.root / "instance"
        target = instance / "operations" / "agents" / AGENT / "transcripts"
        target.parent.mkdir(parents=True)
        os.rename(self.archive_root, target)
        (target / "claude" / encode_component(CONV) / "payload.raw").write_text('{"type":"user"}\n')
        source = store.archive_source("claude", CONV, 0, 15)
        self.assertEqual(store.read_body(instance, source, persisted="abc.txt"), "the full result")


if __name__ == "__main__":
    unittest.main()
