"""The Trace store: schema and rebuild, ids and times, writing events with their agents and search text, and reading a body."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from qorqut.native_archive._types import encode_component
from qorqut.trace import store

AGENT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
CONVERSATION = "aaaaaaaa-0000-4000-8000-000000000001"


def event(**values):
    row = {"ts": "2026-12-03T12:00:00Z", "actor": f"agent:{AGENT}", "kind": "assistant_text", "summary": "hello there",
           "source": f"archive:claude/{CONVERSATION}#0+10", "producer": "transcript", "agent_id": AGENT,
           "conversation_id": CONVERSATION}
    row.update(values)
    return row


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / "operations" / ".runtime").mkdir(parents=True)
        self.conn = store.open_trace(self.root)
        self.addCleanup(self.conn.close)

    def count(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


class SchemaTests(StoreCase):
    def test_a_new_file_has_the_contract_tables_and_the_code_version(self):
        self.assertEqual(store.trace_path(self.root), self.root / "operations" / ".runtime" / "trace.sqlite3")
        names = {row[0] for row in self.conn.execute("SELECT name FROM sqlite_master")}
        for name in ("events", "event_agents", "events_text", "index_state", "events_ts", "events_kind_ts", "events_conv",
                     "event_agents_agent"):
            self.assertIn(name, names)
        columns = [row[1] for row in self.conn.execute("PRAGMA table_info(events)")]
        self.assertEqual(columns, ["id", "ts", "ts_end", "agent_id", "actor", "target", "kind", "summary", "full",
                                   "conversation_id", "turn_id", "refs_json", "source", "producer"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_a_file_of_another_version_is_dropped_and_rebuilt_empty(self):
        store.upsert(self.conn, [event()])
        store.set_position(self.conn, "transcript", "archive:claude/x", "{}")
        self.conn.close()
        raw = sqlite3.connect(store.trace_path(self.root))
        raw.execute(f"PRAGMA user_version={store.SCHEMA_VERSION - 1}")
        raw.commit()
        raw.close()
        self.conn = store.open_trace(self.root)
        self.assertEqual([self.count(t) for t in ("events", "event_agents", "events_text", "index_state")], [0, 0, 0, 0])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
        store.upsert(self.conn, [event()])
        self.assertEqual(self.count("events"), 1)

    def test_a_file_written_by_newer_code_is_rebuilt_too(self):
        store.upsert(self.conn, [event()])
        self.conn.close()
        raw = sqlite3.connect(store.trace_path(self.root))
        raw.execute(f"PRAGMA user_version={store.SCHEMA_VERSION + 1}")
        raw.commit()
        raw.close()
        self.conn = store.open_trace(self.root)
        self.assertEqual(self.count("events"), 0)

    def test_reopening_the_same_version_keeps_the_events(self):
        store.upsert(self.conn, [event()])
        self.conn.close()
        self.conn = store.open_trace(self.root)
        self.assertEqual(self.count("events"), 1)

    def test_a_read_only_open_never_creates_or_repairs(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(other, ignore_errors=True))
        with self.assertRaises(store.TraceUnavailable):
            store.open_trace(other, readonly=True)
        self.assertFalse((other / "operations").exists())
        store.upsert(self.conn, [event()])
        reader = store.open_trace(self.root, readonly=True)
        self.addCleanup(reader.close)
        self.assertEqual(reader.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        with self.assertRaises(sqlite3.OperationalError):
            reader.execute("DELETE FROM events")
        self.conn.execute("PRAGMA user_version=0")
        with self.assertRaises(store.TraceUnavailable):
            store.open_trace(self.root, readonly=True)


class FolderNameTests(unittest.TestCase):
    def test_an_installation_folder_with_signs_of_an_address_in_its_name_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("a#b", "a?b", "a%20b"):
                with self.subTest(name):
                    root = Path(folder) / name
                    store.open_trace(root).close()
                    reader = store.open_trace(root, readonly=True)
                    self.assertEqual(reader.execute("SELECT count(*) FROM events").fetchone()[0], 0)
                    reader.close()
                    with closing(sqlite3.connect(root / "operations/.runtime/operations.sqlite3")) as database, database:
                        database.execute("CREATE TABLE signoffs(id TEXT)")
                        database.execute("INSERT INTO signoffs VALUES('one')")
                    self.assertEqual(store._read_row(root, "signoffs", "one"), {"id": "one"})


class IdAndTimeTests(unittest.TestCase):
    def test_event_id_is_the_first_32_hex_of_the_source_kind_and_sub(self):
        source = f"archive:claude/{CONVERSATION}#10+20"
        expected = hashlib.sha256(f"{source}|tool_call|toolu_1".encode()).hexdigest()[:32]
        self.assertEqual(store.event_id(source, "tool_call", "toolu_1"), expected)
        self.assertEqual(store.event_id(source, "tool_call"), hashlib.sha256(f"{source}|tool_call|".encode()).hexdigest()[:32])
        self.assertEqual(store.event_id(source, "tool_call", None), store.event_id(source, "tool_call", ""))
        ids = {store.event_id(source, "tool_call", "a"), store.event_id(source, "tool_call", "b"),
               store.event_id(source, "thinking", "a"), store.event_id(source + "0", "tool_call", "a")}
        self.assertEqual(len(ids), 4)

    def test_every_time_form_in_the_app_becomes_one_utc_form(self):
        expected = "2026-12-03T12:34:56.789000Z"
        for value in ("2026-12-03T12:34:56.789Z", "2026-12-03T12:34:56.789+00:00", "2026-12-03T14:34:56.789+02:00",
                      "2026-12-03 12:34:56.789", "2026-12-03T12:34:56.789", 1796301296.789, "1796301296.789",
                      1796301296789, "1796301296789", datetime(2026, 12, 3, 12, 34, 56, 789000, tzinfo=timezone.utc),
                      datetime(2026, 12, 3, 14, 34, 56, 789000, tzinfo=timezone(timedelta(hours=2))),
                      datetime(2026, 12, 3, 12, 34, 56, 789000)):
            self.assertEqual(store.norm_ts(value), expected, value)
        self.assertEqual(store.norm_ts("2026-12-03T12:34:56Z"), "2026-12-03T12:34:56.000000Z")
        self.assertEqual(store.norm_ts(1796301296), "2026-12-03T12:34:56.000000Z")
        self.assertEqual(store.norm_ts("2026-12-03"), "2026-12-03T00:00:00.000000Z")
        self.assertEqual(store.norm_ts("2026-12-03T12:34:56.1234567Z"), "2026-12-03T12:34:56.123456Z")
        self.assertIsNone(store.norm_ts(None))
        self.assertIsNone(store.norm_ts("  "))

    def test_unreadable_times_are_refused(self):
        for value in ("yesterday", True, object(), "12:00", float("inf")):
            with self.assertRaises(ValueError, msg=repr(value)):
                store.norm_ts(value)

    def test_one_line_collapses_and_cuts(self):
        self.assertEqual(store.one_line("a\n  b\tc"), "a b c")
        self.assertEqual(store.one_line(None), "")
        cut = store.one_line("x" * 500)
        self.assertEqual(len(cut), store.SUMMARY_MAX)
        self.assertTrue(cut.endswith("…"))


class WriteTests(StoreCase):
    def test_upsert_fills_events_agents_and_search_text(self):
        written = store.upsert(self.conn, [event(agents=[OTHER, AGENT], refs={"tool": "x", "n": 1}, text="the lamp is lit",
                                                 full=1, ts_end="2026-12-03T12:00:01Z", target=f"agent:{OTHER}")])
        self.assertEqual(written, 1)
        row = self.conn.execute("SELECT * FROM events").fetchone()
        self.assertEqual(row["id"], store.event_id(row["source"], "assistant_text", ""))
        self.assertEqual((row["ts"], row["ts_end"], row["full"]), ("2026-12-03T12:00:00.000000Z", "2026-12-03T12:00:01.000000Z", 1))
        self.assertEqual(json.loads(row["refs_json"]), {"n": 1, "tool": "x"})
        self.assertEqual({r[0] for r in self.conn.execute("SELECT agent_id FROM event_agents")}, {AGENT, OTHER})
        found = self.conn.execute("SELECT id FROM events_text WHERE events_text MATCH 'lamp'").fetchall()
        self.assertEqual([r[0] for r in found], [row["id"]])

    def test_text_defaults_to_the_summary_and_the_summary_is_one_short_line_never_empty(self):
        store.upsert(self.conn, [event(summary="first\nsecond  line", source="archive:claude/c#1+1"),
                                 event(summary="", source="archive:claude/c#2+1"),
                                 event(summary="y" * 900, source="archive:claude/c#3+1")])
        rows = {r["source"]: r["summary"] for r in self.conn.execute("SELECT source, summary FROM events")}
        self.assertEqual(rows["archive:claude/c#1+1"], "first second line")
        self.assertEqual(rows["archive:claude/c#2+1"], "assistant_text")
        self.assertEqual(len(rows["archive:claude/c#3+1"]), 200)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events_text WHERE events_text MATCH 'second'").fetchone()[0], 1)

    def test_writing_the_same_event_again_replaces_it_everywhere(self):
        first = event(sub="b0", agents=[OTHER], text="old words", summary="old")
        store.upsert(self.conn, [first])
        store.upsert(self.conn, [{**first, "summary": "new", "text": "new words", "agents": []}])
        self.assertEqual([self.count(t) for t in ("events", "event_agents", "events_text")], [1, 1, 1])
        self.assertEqual(self.conn.execute("SELECT summary FROM events").fetchone()[0], "new")
        self.assertEqual(self.conn.execute("SELECT agent_id FROM event_agents").fetchone()[0], AGENT)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events_text WHERE events_text MATCH 'old'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events_text WHERE events_text MATCH 'new'").fetchone()[0], 1)

    def test_a_batch_that_names_an_event_twice_keeps_the_last(self):
        store.upsert(self.conn, [event(summary="provisional"), event(summary="final")])
        self.assertEqual([r[0] for r in self.conn.execute("SELECT summary FROM events")], ["final"])

    def test_sub_tells_events_of_one_source_apart(self):
        store.upsert(self.conn, [event(sub="b0"), event(sub="b1")])
        self.assertEqual(self.count("events"), 2)

    def test_wrong_rows_are_refused_and_write_nothing(self):
        for bad in (event(kind="nonsense"), event(producer="db"), event(ts=None), event(ts="soon"), event(actor=""),
                    event(source="")):
            with self.assertRaises(ValueError, msg=bad):
                store.upsert(self.conn, [event(sub="ok"), bad])
        self.assertEqual(self.count("events"), 0)

    def test_commit_false_leaves_the_transaction_to_the_caller(self):
        store.upsert(self.conn, [event()], commit=False)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.count("events"), 0)
        with store.transaction(self.conn):
            store.upsert(self.conn, [event()], commit=False)
        self.assertEqual(self.count("events"), 1)
        with self.assertRaises(RuntimeError):
            with store.transaction(self.conn):
                store.upsert(self.conn, [event(sub="x")], commit=False)
                raise RuntimeError("stop")
        self.assertEqual(self.count("events"), 1)

    def test_positions(self):
        self.assertIsNone(store.get_position(self.conn, "transcript", "archive:claude/a"))
        store.set_position(self.conn, "transcript", "archive:claude/a", 5)
        store.set_position(self.conn, "transcript", "archive:claude/a", '{"off":9}')
        self.assertEqual(store.get_position(self.conn, "transcript", "archive:claude/a"), '{"off":9}')
        self.assertIsNone(store.get_position(self.conn, "records", "archive:claude/a"))

    def test_delete_conversation_forgets_events_agents_text_and_positions(self):
        store.upsert(self.conn, [event(sub="a", agents=[OTHER]), event(sub="b"),
                                 event(sub="c", conversation_id="other", source="archive:claude/other#0+1")])
        store.set_position(self.conn, "transcript", f"archive:claude/{CONVERSATION}", "{}")
        store.set_position(self.conn, "transcript", "archive:claude/other", "{}")
        self.assertEqual(store.delete_conversation(self.conn, "transcript", CONVERSATION), 2)
        self.assertEqual([self.count(t) for t in ("events", "events_text", "index_state")], [1, 1, 1])
        self.assertEqual({r[0] for r in self.conn.execute("SELECT agent_id FROM event_agents")}, {AGENT})
        self.assertEqual(self.conn.execute("SELECT conversation_id FROM events").fetchone()[0], "other")


class SourceTests(unittest.TestCase):
    def test_sources_round_trip(self):
        source = store.archive_source("codex", CONVERSATION, 120, 45)
        self.assertEqual(source, f"archive:codex/{CONVERSATION}#120+45")
        self.assertEqual(store.parse_source(source), ("archive", "codex", CONVERSATION, 120, 45))
        self.assertEqual(store.parse_source("db:inbox_events#17"), ("db", "inbox_events", "17"))

    def test_other_text_is_not_a_source(self):
        for bad in ("", "archive:claude/x", "archive:other/x#1+2", "archive:claude/#1+2", "archive:claude/x#a+2",
                    "db:#5", "db:Bad-Table#5", "db:inbox_events#", "file:/etc/passwd", None):
            with self.assertRaises(ValueError, msg=bad):
                store.parse_source(bad)


class ReadBodyTests(StoreCase):
    def lineage(self, folder="ordubashy", conversation=CONVERSATION, lines=()):
        path = self.root / "operations" / "agents" / folder / "transcripts" / "claude" / encode_component(conversation)
        path.mkdir(parents=True)
        payload = "".join(line + "\n" for line in lines).encode()
        (path / "payload.raw").write_bytes(payload)
        return path, payload

    def test_a_record_is_read_by_offset_and_length(self):
        _, payload = self.lineage(lines=['{"type":"user","text":"first"}', '{"type":"assistant","text":"second é"}'])
        second = payload.index(b'{"type":"assistant"')
        source = store.archive_source("claude", CONVERSATION, second, len(payload) - second)
        self.assertEqual(store.read_body(self.root, source), '{"type":"assistant","text":"second é"}')
        self.assertEqual(store.read_body(self.root, store.archive_source("claude", CONVERSATION, 0, second)),
                         '{"type":"user","text":"first"}')

    def test_the_agent_folder_is_found_by_a_mapped_name_or_by_searching(self):
        _, payload = self.lineage(folder="ordubashy", lines=['{"type":"user"}'])
        source = store.archive_source("claude", CONVERSATION, 0, len(payload))
        (self.root / "config").mkdir()
        (self.root / "config" / "global-agent-workspaces.json").write_text(
            json.dumps({"version": 1, "agents": {AGENT: "ordubashy"}}))
        self.assertEqual(store.read_body(self.root, source, agent_id=AGENT), '{"type":"user"}')
        self.assertEqual(store.read_body(self.root, source), '{"type":"user"}')
        self.assertEqual(store.read_body(self.root, source, agent_id="../escape"), '{"type":"user"}')

    def test_what_cannot_be_read_is_none(self):
        _, payload = self.lineage(lines=['{"type":"user"}'])
        n = len(payload)
        for source in (store.archive_source("claude", CONVERSATION, 0, n + 5),      # beyond the end
                       store.archive_source("claude", CONVERSATION, n + 1, 3),
                       store.archive_source("claude", "missing-conversation", 0, 3),  # no such archive
                       store.archive_source("codex", CONVERSATION, 0, n),             # other provider
                       "not a source"):
            self.assertIsNone(store.read_body(self.root, source), source)

    def test_a_persisted_result_is_read_from_the_archived_tool_results_folder(self):
        folder, payload = self.lineage(lines=['{"type":"user"}'])
        (folder / "tool-results").mkdir()
        (folder / "tool-results" / "abc123.txt").write_text("the whole result ü")
        source = store.archive_source("claude", CONVERSATION, 0, len(payload))
        self.assertEqual(store.read_body(self.root, source, persisted="abc123.txt"), "the whole result ü")
        for name in ("missing.txt", "../payload.raw", ".hidden", "a/b", "", "x" * 300):
            self.assertIsNone(store.read_body(self.root, source, persisted=name), name)

    def test_a_symlinked_persisted_file_is_not_followed(self):
        folder, payload = self.lineage(lines=['{"type":"user"}'])
        (folder / "tool-results").mkdir()
        secret = self.root / "secret.txt"
        secret.write_text("secret")
        (folder / "tool-results" / "link.txt").symlink_to(secret)
        source = store.archive_source("claude", CONVERSATION, 0, len(payload))
        self.assertIsNone(store.read_body(self.root, source, persisted="link.txt"))

    def test_only_a_regular_file_is_opened_for_a_body(self):
        folder, payload = self.lineage(lines=['{"type":"user"}'])
        (folder / "tool-results").mkdir()
        (folder / "tool-results" / "dir.txt").mkdir()
        source = store.archive_source("claude", CONVERSATION, 0, len(payload))
        self.assertIsNone(store.read_body(self.root, source, persisted="dir.txt"))
        self.assertIsNone(store._open_plain(folder / "no-such-file"))
        self.assertIsNone(store._open_plain(folder / "no-such-folder" / "payload.raw"))
        with store._open_plain(folder / "payload.raw") as opened:
            self.assertEqual(opened.read(len(payload)), payload)

    def test_a_database_source_returns_the_table_row(self):
        path = self.root / "operations" / ".runtime" / "operations.sqlite3"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE inbox_events (id INTEGER PRIMARY KEY, agent_id TEXT, payload TEXT)")
        db.execute("CREATE TABLE signoffs (id TEXT PRIMARY KEY, title TEXT)")
        db.execute("INSERT INTO inbox_events VALUES (17, 'a', 'hello')")
        db.execute("INSERT INTO signoffs VALUES ('s-1', 'Pay it')")
        db.commit()
        db.close()
        self.assertEqual(store.read_body(self.root, "db:inbox_events#17"), {"id": 17, "agent_id": "a", "payload": "hello"})
        self.assertEqual(store.read_body(self.root, "db:signoffs#s-1"), {"id": "s-1", "title": "Pay it"})
        self.assertIsNone(store.read_body(self.root, "db:inbox_events#99"))
        self.assertIsNone(store.read_body(self.root, "db:no_such_table#1"))
        # read only: the helper cannot change the database
        self.assertEqual(sqlite3.connect(path).execute("SELECT count(*) FROM inbox_events").fetchone()[0], 1)

    def test_a_database_source_without_a_database_is_none(self):
        self.assertIsNone(store.read_body(self.root, "db:inbox_events#17"))


if __name__ == "__main__":
    unittest.main()
