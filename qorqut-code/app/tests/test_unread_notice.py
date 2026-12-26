"""An inbox notice that still waited in the client when the process stopped is announced again; one that was read is not."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace
import unittest

from qorqut_operations.inbox_nudges import InboxNudges, Outcome, Reservation, Waiting, schema as nudge_schema

from qorqut.composition import inbox_deliveries
from qorqut.native_chat import schema, store
from qorqut.native_chat.arbiter import system_marker
from qorqut.native_chat.captures import Indexer, StepResult
from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_SUBMITTING, TYPE_NUDGE
from qorqut.native_chat.nudges import binding_of
from qorqut.native_chat.projection import marker_text

AGENT = "agent"


class UnreadNoticeTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        for statement in ("CREATE TABLE principals(id TEXT PRIMARY KEY)", "CREATE TABLE agent_profiles(agent_id TEXT PRIMARY KEY)",
                          "CREATE TABLE inbox_events(id INTEGER PRIMARY KEY)",
                          "CREATE TABLE inbox_deliveries(agent_id TEXT, event_id INTEGER, acknowledged_at TEXT)",
                          "CREATE TABLE public_ids(id TEXT, kind TEXT, target TEXT)", *inbox_deliveries.SCHEMA,
                          "INSERT INTO principals VALUES('agent')", "INSERT INTO agent_profiles VALUES('agent')",
                          *schema.SCHEMA, *nudge_schema.SCHEMA):
            self.conn.execute(statement)
        unit = SimpleNamespace(connection=self.conn, require_write=lambda: None)

        @contextmanager
        def work(**_):
            yield unit

        self.minutes = 0
        self.database = SimpleNamespace(read=work, transaction=work)
        everything = SimpleNamespace(authorized=lambda uow, agent_id, rows: {row["id"] for row in rows},
                                     given=lambda *_: set(), urgent=lambda *_: set())
        self.engine = InboxNudges(self.database, everything, clock=self.clock)

    def clock(self):
        self.minutes += 2          # past the spacing between two notices
        return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=self.minutes)

    def bind(self, generation, provider="claude"):
        session = {"id": f"binding-{generation}", "agent_id": AGENT, "provider": provider, "conversation_id": "session",
                   "generation": generation, "transport": "managed", "process_pid": generation, "process_started": "started",
                   "observed_at": "2026-01-01T00:00:00.000000Z", "transcript_path": "/registered/session.jsonl",
                   "final_captured_at": None, "ended_at": None}
        self.conn.execute("INSERT INTO native_sessions(id,agent_id,provider,conversation_id,generation,transport,process_pid,"
                          "process_started,observed_at,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (*(session[key] for key in ("id", "agent_id", "provider", "conversation_id", "generation", "transport",
                                                      "process_pid", "process_started", "observed_at", "observed_at")),))
        return session

    def notice(self, session, event_id):
        """A notice of one new event, accepted by the client of ``session``. Returns its text as it was sent."""
        self.conn.execute("INSERT INTO inbox_events VALUES(?)", (event_id,))
        self.conn.execute("INSERT INTO inbox_deliveries VALUES(?,?,NULL)", (AGENT, event_id))
        self.conn.execute("INSERT INTO public_ids VALUES(?,'inbox_event',?)", (f"row-{event_id}", str(event_id)))
        self.conn.execute("INSERT INTO inbox_conversation_deliveries VALUES(?,'session',?,1,'pending','now')",
                          (AGENT, f"row-{event_id}"))
        reserved = self.engine.prepare(AGENT, binding_of(session))
        self.assertEqual(reserved.event_ids, (event_id,))
        request = InputRequest(AGENT, TYPE_NUDGE, reserved.source_key, "Read your inbox.")
        row = store.insert_input(self.conn, session, request, store.request_hash(request), state=STATE_SUBMITTING,
                                 marker=system_marker(request))
        store.settle_input(self.conn, row["id"], STATE_SUBMITTED, "queued_mid_turn", {}, (STATE_SUBMITTING,))
        self.engine.settle(reserved.attempt_id, Outcome("submitted", "queued_mid_turn"))
        return marker_text(store.get_input(self.conn, row["id"])["marker"], TYPE_NUDGE, "Read your inbox.")

    def end(self, session, values):
        """The final capture of the ended session, whose transcript holds ``values``."""
        records = [SimpleNamespace(kind="json", value=value, offset=place * 10, length=10, end=place * 10 + 10)
                   for place, value in enumerate(values)]

        @contextmanager
        def iter_records(receipt, offset=0):
            yield iter(row for row in records if row.offset >= offset)

        self.conn.execute("UPDATE native_sessions SET ended_at='2026-01-02T00:00:00Z' WHERE id=?", (session["id"],))
        runtime = SimpleNamespace(database=self.database, application=SimpleNamespace(ensure_writes_open=lambda uow: None))
        receipt = SimpleNamespace(record_boundary=len(records) * 10, length=len(records) * 10, sequence=session["generation"],
                                  receipt_id="receipt", archive_id="archive", complete=True, final=object())
        capture = store.get_capture(self.conn, AGENT, session["provider"], "session") or store.ensure_capture(self.conn, session)
        result = StepResult()
        Indexer(runtime)._index(SimpleNamespace(iter_records=iter_records), capture, session, receipt, True, result)
        self.assertTrue(result.finalized)

    def test_only_the_notice_the_client_never_read_is_announced_again(self):
        first = self.bind(1)
        read, lost = self.notice(first, 1), self.notice(first, 2)
        attachment = {"type": "queued_command", "prompt": read, "commandMode": "prompt", "origin": {"kind": "human"}}
        self.end(first, [{"type": "queue-operation", "operation": "enqueue", "sessionId": "session", "content": read},
                         {"type": "attachment", "sessionId": "session", "uuid": "a", "attachment": attachment},
                         {"type": "queue-operation", "operation": "enqueue", "sessionId": "session", "content": lost}])
        # The rows of the notice that was read stay delivered; those of the lost one are shown whole again.
        self.assertEqual([row[0] for row in self.conn.execute("SELECT event_id FROM inbox_conversation_deliveries")], ["row-1"])
        second = self.bind(2)
        again = self.engine.prepare(AGENT, binding_of(second))
        self.assertIsInstance(again, Reservation)
        self.assertEqual(again.event_ids, (2,))
        self.engine.settle(again.attempt_id, Outcome("submitted", "processing_confirmed"))
        self.assertEqual(self.engine.prepare(AGENT, binding_of(second)).reason, "coalesced")

    def test_a_notice_codex_read_is_not_repeated(self):
        session = self.bind(1, "codex")
        text = self.notice(session, 1)
        self.end(session, [{"type": "session_meta", "payload": {"id": "session"}},
                           {"type": "event_msg", "payload": {"type": "user_message", "message": text}}])
        verdict = self.engine.prepare(AGENT, binding_of(self.bind(2, "codex")))
        self.assertIsInstance(verdict, Waiting)
        self.assertEqual(verdict.reason, "coalesced")


if __name__ == "__main__":
    unittest.main()
