"""Compaction cannot become owner speech, a delivery, or a unit of owner work."""
from contextlib import contextmanager
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qorqut.domains.learnings import analysis
from qorqut.native_chat import projection, schema, store
from qorqut.native_chat.reader import ConversationReader, MAX_WINDOW
from qorqut.native_chat.captures import Indexer, StepResult


SUMMARY = "This session is being continued from a previous conversation. Keep this context."


def record(value, offset=0):
    return SimpleNamespace(kind="json", value=value, offset=offset, length=10, end=offset + 10)


def claude(kind="user", text=SUMMARY, **metadata):
    return {"type": kind, "sessionId": "session", "uuid": "input", **metadata,
            "message": {"role": kind, "content": text}}


def event(kind, **payload):
    return {"type": "event_msg", "payload": {"type": kind, **payload}}


class CompactionProvenanceTests(unittest.TestCase):
    def projector(self, provider):
        projector = projection.Projector(provider, "session")
        if provider == "codex":
            projector.feed(record({"type": "session_meta", "payload": {"id": "session"}}))
        return projector

    def summaries(self, provider):
        if provider == "claude":
            return [claude(isCompactSummary=True), claude(isCompactSummary=True, isMeta=True),
                    {"type": "summary", "summary": SUMMARY, "sessionId": "session"},
                    {"type": "system", "subtype": "compact_boundary", "sessionId": "session"}]
        return [{"type": "compacted", "payload": {"message": SUMMARY}},
                event("context_compacted"),
                event("item_completed", item={"type": "ContextCompaction", "id": "compact"}),
                event("user_message", message=SUMMARY, isCompactSummary=True),
                event("item_completed", item={"type": "UserMessage", "id": "compact",
                      "isCompactSummary": True, "content": [{"type": "text", "text": SUMMARY}]})]

    def final(self, provider):
        if provider == "claude":
            value = claude("assistant", "Continuing.")
            value["message"]["stop_reason"] = "end_turn"
            return value
        return {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "id": "reply", "channel": "final", "content": [{"type": "output_text", "text": "Continuing."}]}}

    def user(self, provider, text="Please continue."):
        return claude(text=text) if provider == "claude" else event("user_message", message=text)

    def test_summary_never_becomes_a_chat_or_delivery_or_evidence_entry(self):
        # All three consumers use Projector.entries; no text matching is involved.
        for provider in ("claude", "codex"):
            for summary in self.summaries(provider):
                with self.subTest(provider=provider, summary=summary):
                    projector = self.projector(provider)
                    before = projector.state.dump()
                    outcome = projector.feed(record(summary))
                    self.assertEqual(outcome.entries, ())
                    self.assertTrue(outcome.hidden)
                    self.assertIsNone(outcome.completion)
                    self.assertEqual(projector.state.dump(), before)
                    completion = projector.feed(record(self.final(provider), 10)).completion
                    self.assertFalse(completion.user_work)
                    self.assertNotEqual(completion.origin, projection.ORIGIN_USER)

    def test_compaction_preserves_real_work_and_system_origin_across_saved_state(self):
        for provider in ("claude", "codex"):
            for real_input in (False, True):
                projector = self.projector(provider)
                projector.state.origin = projection.ORIGIN_NUDGE
                if real_input:
                    projector.feed(record(self.user(provider)))
                for summary in self.summaries(provider):
                    projector.feed(record(summary, 10))
                projector = projection.Projector(provider, "session", projection.ProjectorState.load(projector.state.dump()))
                completion = projector.feed(record(self.final(provider), 20)).completion
                self.assertEqual(completion.origin, projection.ORIGIN_NUDGE)
                self.assertEqual(completion.user_work, real_input)

    def test_pasted_summary_and_compaction_request_are_still_owner_input(self):
        for provider in ("claude", "codex"):
            for text in (SUMMARY, "Please compact this conversation.", '{"isCompactSummary":true}'):
                projector = self.projector(provider)
                entry = projector.feed(record(self.user(provider, text))).entry
                self.assertEqual(entry.speaker, projection.SPEAKER_USER)
                self.assertEqual(entry.text, text)
                self.assertTrue(projector.feed(record(self.final(provider), 10)).completion.user_work)

    def test_old_archive_window_starting_at_summary_does_not_show_it_as_owner(self):
        records = [record(claude(isCompactSummary=True)), record(claude(text="Actual owner input"), 10)]
        class Archive:
            @contextmanager
            def iter_records(self, receipt, offset=0):
                yield iter(row for row in records if row.offset >= offset)
        entries = ConversationReader._project(Archive(), None, "claude", "session", 0, 20)
        self.assertEqual([entry.text for entry in entries], ["Actual owner input"])

    def test_handoff_index_positions_hide_bounded_windows_for_both_clients(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                conn = sqlite3.connect(':memory:')
                self.addCleanup(conn.close)
                conn.row_factory = sqlite3.Row
                conn.execute('CREATE TABLE principals(id TEXT PRIMARY KEY)')
                for statement in schema.SCHEMA:
                    conn.execute(statement)
                conn.execute("INSERT INTO principals VALUES('agent')")
                session = {'agent_id': 'agent', 'provider': provider, 'conversation_id': 'session',
                           'id': 'binding', 'transcript_path': '/registered/session.jsonl'}
                request = '<qorqut-handoff-request>File now.</qorqut-handoff-request>'

                def user(text, key):
                    if provider == 'claude':
                        value = claude(text=text)
                        value['uuid'] = key
                        return value
                    return event('user_message', message=text)

                def assistant(text, key):
                    if provider == 'claude':
                        value = claude('assistant', text)
                        value['uuid'] = key
                        value['message']['id'] = key
                        value['message']['stop_reason'] = 'end_turn'
                        return value
                    return {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                            'id': key, 'channel': 'final', 'content': [{'type': 'output_text', 'text': text}]}}

                values = [user('Original question.', 'u1'), assistant('Before request.', 'a1'),
                          user(request, 'request'), assistant('Hidden one.', 'a2'), user(request, 'again'),
                          assistant('Hidden two.', 'a3'), user('Next question.', 'u2'), assistant('After owner.', 'a4')]
                if provider == 'codex':
                    values.insert(0, {'type': 'session_meta', 'payload': {'id': 'session'}})
                records = [record(value, number * 10) for number, value in enumerate(values)]
                start = 30 if provider == 'codex' else 20
                end = start + 40

                class Archive:
                    @contextmanager
                    def iter_records(self, receipt, offset=0, **kwargs):
                        yield iter(row for row in records if row.offset >= offset)

                class Database:
                    @contextmanager
                    def transaction(self, **kwargs):
                        with conn:
                            yield SimpleNamespace(connection=conn)

                runtime = SimpleNamespace(database=Database(), application=SimpleNamespace(ensure_writes_open=lambda uow: None))
                receipt = SimpleNamespace(record_boundary=len(records) * 10, length=len(records) * 10, sequence=1,
                                          receipt_id='receipt', archive_id='archive', complete=True)
                store.ensure_capture(conn, session)
                with patch('qorqut.native_chat.captures.BATCH_RECORDS', 1):
                    for _ in records:
                        capture = store.get_capture(conn, 'agent', provider, 'session')
                        Indexer(runtime)._index(Archive(), capture, session, receipt, False, StepResult())
                capture = store.get_capture(conn, 'agent', provider, 'session')
                state = json.loads(capture['index_state_json'])
                self.assertEqual((state['hidden_from'], state['hidden_until']), (start, end))
                self.assertEqual([row[0] for row in conn.execute('SELECT raw_offset FROM native_replies ORDER BY raw_offset')],
                                 [start - 10, end + 10])
                for begin, expected in ((0, ['Original question.', 'Before request.', 'Next question.', 'After owner.']),
                                        (start + 10, ['Next question.', 'After owner.']),
                                        (end, ['Next question.', 'After owner.'])):
                    entries = ConversationReader._project(Archive(), receipt, provider, 'session', begin, receipt.record_boundary,
                                                          hidden_from=start, hidden_until=end)
                    self.assertEqual([entry.text for entry in entries], expected)
                # A capture without stored positions keeps the historical projection.
                old = ConversationReader._project(Archive(), receipt, provider, 'session', start + 10, end)
                self.assertIn('Hidden one.', [entry.text for entry in old])

    def test_handoff_unindexed_tail_tracks_markers_before_the_window_for_both_clients(self):
        for provider in ('claude', 'codex'):
            with self.subTest(provider=provider):
                request = '<qorqut-handoff-request>File now.</qorqut-handoff-request>'
                if provider == 'claude':
                    values = [self.user(provider, 'Earlier.'), self.user(provider, request),
                              self.final(provider), self.user(provider, 'Next question.'), self.final(provider)]
                else:
                    values = [self.user(provider, 'Earlier.'), self.user(provider, request),
                              self.final(provider), self.user(provider, 'Next question.'), self.final(provider)]
                records = [record(value, number * 10) for number, value in enumerate(values)]

                class Archive:
                    @contextmanager
                    def iter_records(self, receipt, offset=0, **kwargs):
                        yield iter(row for row in records if row.offset >= offset)

                reader = ConversationReader
                for begin, expected in ((0, ['Earlier.', 'Next question.', 'Continuing.']),
                                        (20, ['Next question.', 'Continuing.'])):
                    tail = reader._project(Archive(), None, provider, 'session', begin, 50, indexed_offset=10)
                    indexed = reader._project(Archive(), None, provider, 'session', begin, 50, indexed_offset=50,
                                              hidden_from=10, hidden_until=30)
                    self.assertEqual([entry.text for entry in tail], expected)
                    self.assertEqual([entry.text for entry in indexed], expected)

    def test_handoff_large_unindexed_gap_uses_index_state_without_scanning(self):
        start = MAX_WINDOW + 20
        records = [record(self.user('claude', '<qorqut-handoff-request>File.</qorqut-handoff-request>'), 0),
                   record(self.final('claude'), start)]

        class Archive:
            def __init__(self):
                self.offsets = []

            @contextmanager
            def iter_records(self, receipt, offset=0, **kwargs):
                self.offsets.append(offset)
                yield iter(row for row in records if row.offset >= offset)

        archive = Archive()
        shown = ConversationReader._project(archive, None, 'claude', 'session', start, start + 10, indexed_offset=0)
        self.assertEqual([entry.text for entry in shown], ['Continuing.'])
        self.assertEqual(archive.offsets, [start])
        archive = Archive()
        hidden = ConversationReader._project(archive, None, 'claude', 'session', start, start + 10,
                                             indexed_offset=0, hidden_from=0)
        self.assertEqual(hidden, [])
        self.assertEqual(archive.offsets, [start])

    def test_reply_counter_does_not_advance_owner_work_for_summary_only_turn(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE principals(id TEXT PRIMARY KEY)")
        for statement in schema.SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT INTO principals VALUES('agent')")
        for index, real_input in enumerate((False, True)):
            projector = self.projector("claude")
            if real_input:
                projector.feed(record(self.user("claude")))
            projector.feed(record(claude(isCompactSummary=True), 10))
            completion = projector.feed(record(self.final("claude"), 20)).completion
            store.insert_reply(conn, lineage=projection.Lineage("agent", "claude", "session", "archive"),
                kind=completion.identity_kind, key=f"reply-{index}", session_id=None, receipt_id="receipt",
                offset=20, length=10, completed_at="2026-11-09T00:00:00Z", preview=completion.preview,
                origin=completion.origin, user_work=completion.user_work)
            self.assertEqual(conn.execute("SELECT work_sequence FROM native_agent_counters").fetchone()[0], index)

    def core(self, records):
        return analysis.build_core({"source_id": "registered/session.jsonl", "content": "\n".join(map(json.dumps, records))})

    def test_learning_counts_and_owner_evidence_exclude_every_compaction_form(self):
        for provider in ("claude", "codex"):
            for summary in self.summaries(provider):
                with self.subTest(provider=provider, summary=summary):
                    records = [self.user(provider, "Real instruction."), summary, self.final(provider)]
                    if provider == "codex":
                        records.insert(0, {"type": "session_meta", "payload": {"id": "session"}})
                    core = self.core(records)
                    self.assertEqual(core["stats"]["owner_messages"], 1)
                    self.assertEqual(analysis.owner_blocks(core["markdown"]), ["Real instruction."])
                    self.assertIn("(no owner message)", core["markdown"])

    def test_compaction_only_learning_has_no_owner_quotes(self):
        core = self.core([claude(isCompactSummary=True), self.final("claude")])
        self.assertEqual(core["stats"]["owner_messages"], 0)
        self.assertEqual(analysis.owner_blocks(core["markdown"]), [])
        self.assertIn("COMPACTION SUMMARY (harness)", core["markdown"])

    def test_old_inflight_cursor_is_repaired_in_batches_before_counting_new_replies(self):
        for real_input in (False, True):
            with self.subTest(real_input=real_input):
                conn = sqlite3.connect(":memory:")
                self.addCleanup(conn.close)
                conn.row_factory = sqlite3.Row
                conn.execute("CREATE TABLE principals(id TEXT PRIMARY KEY)")
                for statement in schema.SCHEMA:
                    conn.execute(statement)
                conn.execute("INSERT INTO principals VALUES('agent')")
                session = {"agent_id": "agent", "provider": "claude", "conversation_id": "session",
                           "id": "binding", "transcript_path": "/registered/session.jsonl"}
                capture = store.ensure_capture(conn, session)
                stale = json.dumps({"origin": "user", "work": True})
                store.update_capture(conn, capture, indexed_offset=20, captured_length=30, index_state_json=stale)
                records = [record(self.user("claude") if real_input else self.final("claude")),
                           record(claude(isCompactSummary=True), 10), record(self.final("claude"), 20)]
                class Archive:
                    @contextmanager
                    def iter_records(self, receipt, offset=0):
                        yield iter(row for row in records if row.offset >= offset)
                class Database:
                    @contextmanager
                    def transaction(self, **kwargs):
                        with conn:
                            yield SimpleNamespace(connection=conn)
                runtime = SimpleNamespace(database=Database(), application=SimpleNamespace(ensure_writes_open=lambda uow: None))
                receipt = SimpleNamespace(record_boundary=30, length=30, sequence=1, receipt_id="receipt",
                                          archive_id="archive", complete=True)
                # Restart the indexer after every bounded batch, including halfway
                # through repair. Replayed historical completions have no effects.
                with patch("qorqut.native_chat.captures.BATCH_RECORDS", 1):
                    for batch in range(3):
                        capture = store.get_capture(conn, "agent", "claude", "session")
                        result = StepResult()
                        Indexer(runtime)._index(Archive(), capture, session, receipt, False, result)
                        self.assertEqual(result.completions, 1 if batch == 2 else 0)
                        if batch < 2:
                            self.assertTrue(result.more)
                            self.assertEqual(conn.execute("SELECT count(*) FROM native_replies").fetchone()[0], 0)
                current = store.get_capture(conn, "agent", "claude", "session")
                self.assertEqual(current["indexed_offset"], 30)
                self.assertEqual(json.loads(current["index_state_json"])["provenance_version"], projection.PROVENANCE_VERSION)
                self.assertEqual(conn.execute("SELECT user_work FROM native_replies").fetchone()[0], int(real_input))
                self.assertEqual(store.counters(conn, "agent")["work_sequence"], int(real_input))


class SetUpArgDigest(unittest.TestCase):
    """A value handed in for an extension's set-up never reaches the Learning Applier's digest."""

    VALUES = {"key": "key-value-1a2b3c", "token": "token-value-4d5e6f"}

    def test_the_field_ids_are_named_and_no_value_is(self):
        text = analysis.arg_digest("mcp__qorqut__extensions_setup",
                                   {"action": "give", "extension": "keyed", "values": dict(self.VALUES)}, None)
        for name in ("give", "keyed", "key", "token"):
            self.assertIn(name, text)
        for value in self.VALUES.values():
            self.assertNotIn(value, text)

    def test_an_input_that_is_not_an_object_shows_nothing(self):
        self.assertEqual(analysis.arg_digest("mcp__qorqut__extensions_setup", "key-value-1a2b3c", None), "not shown")


if __name__ == "__main__":
    unittest.main()
