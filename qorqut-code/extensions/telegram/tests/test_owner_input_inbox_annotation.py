"""Synthetic tests for owner-input annotation; no live transport."""
import json
import random
import sqlite3
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from qorqut.native_chat import store as native_store
from qorqut.native_chat.contracts import (InputResult, NativeChatError, RESULT_DEFERRED, STATE_FAILED, STATE_SUBMITTED,
                                            STATE_UNCERTAIN)
from qorqut_operations.contracts import DomainError
from qorqut_telegram.owner_input import Final, OwnerInputs

BODY = 'Full instruction: ' + ('detail / ' * 80) + '\nKeep this exact correction: café 🧭'


class Rows:
    def __init__(self, conn): self.conn = conn
    def get(self, identity):
        row = self.conn.execute('SELECT * FROM telegram_owner_inputs WHERE id=?', (identity,)).fetchone()
        return dict(row) if row else None
    def update(self, identity, changes, expected_revision):
        values = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in changes.items()}
        columns = ', '.join(f'{k}=?' for k in values)
        result = self.conn.execute(f'UPDATE telegram_owner_inputs SET {columns}, revision=revision+1 WHERE id=? AND revision=?',
                                   (*values.values(), identity, expected_revision))
        if result.rowcount != 1:
            raise DomainError('revision_conflict', 'Resource changed')


class Arbiter:
    def __init__(self, conn):
        self.conn = conn
        self.submitted = []
        self.typed = []
        self.inputs = self.typed
        self.actions = []
        self._seq = 0

    def submit(self, request, on_checkpoint=None):
        digest = native_store.request_hash(request)
        self.submitted.append(SimpleNamespace(source_key=request.source_key, text=request.text, request_hash=digest, request=request))
        prior = native_store.input_by_key(self.conn, request.agent_id, request.source_key)
        if prior is not None:
            if prior['request_hash'] != digest:
                raise NativeChatError('idempotency_conflict', 'This source key was already used for a different input')
            if not (not request.wait and prior['state'] == STATE_FAILED and (prior['reason'] or '').startswith('not_typed')):
                return InputResult(state=prior['state'], input_id=prior['id'], origin=request.origin,
                                   input_type=request.input_type, reason=prior['reason'],
                                   evidence=json.loads(prior['evidence_json']), created=False)
            attempt = prior['attempt'] + 1
        else:
            attempt = 1

        action = self.actions.pop(0) if self.actions else ('submitted', {'transport': 'managed'})
        kind = action[0]
        if kind == 'pre_claim_defer':
            return InputResult(state=RESULT_DEFERRED, reason=action[1], origin=request.origin, input_type=request.input_type)
        if on_checkpoint is not None:
            on_checkpoint()
        self._seq += 1
        row_id = f'native-{self._seq}'
        body = None if request.sensitive else (request.body if request.body is not None else request.text)
        if kind == 'claimed_defer':
            reason = action[1]
            self.conn.execute(
                "INSERT INTO native_inputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, request.agent_id, request.input_type, request.source_key, attempt, digest,
                 request.principal_id, body, 1 if request.sensitive else 0, STATE_FAILED, f'not_typed:{reason}', '{}'))
            return InputResult(state=RESULT_DEFERRED, reason=reason, origin=request.origin, input_type=request.input_type)
        if kind == 'uncertain':
            reason, evidence = action[1], action[2]
            self.conn.execute(
                "INSERT INTO native_inputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, request.agent_id, request.input_type, request.source_key, attempt, digest,
                 request.principal_id, body, 1 if request.sensitive else 0, STATE_UNCERTAIN, reason, json.dumps(evidence)))
            return InputResult(state=STATE_UNCERTAIN, reason=reason, evidence=evidence, origin=request.origin,
                               input_type=request.input_type)
        evidence = action[1]
        self.conn.execute(
            "INSERT INTO native_inputs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row_id, request.agent_id, request.input_type, request.source_key, attempt, digest,
             request.principal_id, None, 1 if request.sensitive else 0, STATE_SUBMITTED, None, json.dumps(evidence)))
        self.typed.append(request.text)
        return InputResult(state=STATE_SUBMITTED, evidence=evidence, origin=request.origin, input_type=request.input_type)


class Bridge:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:', isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript('''
        CREATE TABLE inbox_events(id INTEGER PRIMARY KEY,project_id TEXT,source_type TEXT,source_id TEXT,actor_id TEXT,event_type TEXT);
        CREATE TABLE inbox_deliveries(agent_id TEXT,event_id INTEGER,acknowledged_at TEXT,PRIMARY KEY(agent_id,event_id));
        CREATE TABLE agent_messages(id TEXT PRIMARY KEY,event_id INTEGER,sender_id TEXT,recipient_id TEXT,current_sender_id TEXT,current_recipient_id TEXT,body TEXT);
        CREATE TABLE signoff_notes(id TEXT,signoff_id TEXT,body TEXT);
        CREATE TABLE signoffs(id TEXT,preview_json TEXT);
        CREATE TABLE telegram_owner_inputs(id TEXT PRIMARY KEY,purpose TEXT,correlation_id TEXT,message_id TEXT,agent_id TEXT,
          inbox_event_id TEXT,owner_principal_id TEXT,signoff_id TEXT,sensitive INTEGER,state TEXT,revision INTEGER,attempts INTEGER,
          expires_at TEXT,spool_id TEXT,error_code TEXT,deferral_reason TEXT,next_attempt_at TEXT,notice_sent_at TEXT,
          receipt_json TEXT,submitted_at TEXT,created_at TEXT);
        CREATE TABLE telegram_messages(id TEXT PRIMARY KEY,chat_name TEXT);
        CREATE TABLE telegram_cleanup_jobs(id TEXT PRIMARY KEY,message_id TEXT);
        CREATE TABLE telegram_outbox(id TEXT PRIMARY KEY,source_kind TEXT,source_key TEXT);
        CREATE TABLE native_inputs(id TEXT PRIMARY KEY,agent_id TEXT NOT NULL,input_type TEXT NOT NULL,source_key TEXT NOT NULL,
          attempt INTEGER NOT NULL DEFAULT 1,request_hash TEXT NOT NULL,principal_id TEXT,body TEXT,sensitive INTEGER NOT NULL DEFAULT 0,
          state TEXT NOT NULL,reason TEXT,evidence_json TEXT NOT NULL DEFAULT '{}',UNIQUE(agent_id,source_key,attempt));
        ''')
        self.connection.execute("INSERT INTO inbox_events VALUES (7,NULL,'agent_messages','message-1','owner','direct_message')")
        self.connection.execute("INSERT INTO inbox_deliveries VALUES ('agent',7,NULL)")
        self.connection.execute("INSERT INTO agent_messages VALUES ('message-1',7,'owner','agent','owner','agent',?)", (BODY,))
        self.connection.execute("INSERT INTO telegram_messages VALUES ('tg-1','ordubashy')")
        self.connection.execute(
            "INSERT INTO telegram_owner_inputs (id,purpose,correlation_id,message_id,agent_id,inbox_event_id,owner_principal_id,sensitive,state,revision,attempts,created_at) "
            "VALUES ('input-1','owner_message','message-1','tg-1','agent','7','owner',0,'queued',1,0,'2026-01-02T00:00:00.000000Z')")
        self.rng = random.Random(0)
        self._now = '2026-01-02T00:00:00.000000Z'
        self.notices = []
        self.arbiter = Arbiter(self.connection)
        self.runtime = SimpleNamespace(native_chat=SimpleNamespace(arbiter=self.arbiter))
        self.spool = SimpleNamespace(take=lambda _id, _now: 'SECRET-BYTES', delete=lambda _id: None)
    def now(self): return self._now
    def wake(self): pass
    def has_work(self, probe): return bool(probe(self))
    def repository(self, _name): return Rows(self.connection)
    @contextmanager
    def read(self): yield self
    @contextmanager
    def write(self, _operation):
        self.connection.execute('BEGIN IMMEDIATE')
        try: yield self
        except BaseException:
            self.connection.execute('ROLLBACK')
            raise
        self.connection.execute('COMMIT')


class OwnerInputInboxAnnotationTests(unittest.TestCase):
    def setUp(self):
        self.bridge = Bridge()
        self.addCleanup(self.bridge.connection.close)
        self._authorize = lambda _uow, _row: {'profile': 'same'}
        for patcher in (patch('qorqut_telegram.owner_input.store.target_fingerprint', return_value='same'),
                        patch('qorqut_telegram.owner_input.store.message', return_value={'id': 'tg-1', 'chat_name': 'ordubashy'}),
                        patch('qorqut_telegram.owner_input.enqueue_notice',
                              side_effect=lambda _b, _u, chat, text, key: self.bridge.notices.append((chat, text, key)))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.worker = self.new_worker()

    def new_worker(self):
        worker = OwnerInputs(self.bridge)
        worker._authorize = lambda uow, row: self._authorize(uow, row)
        worker._after = lambda _uow, _row, _now: None
        return worker

    def row(self): return self.bridge.repository('telegram_owner_inputs').get('input-1')
    def ack(self): self.bridge.connection.execute("UPDATE inbox_deliveries SET acknowledged_at='2026-01-02T00:00:00.000000Z' WHERE agent_id='agent' AND event_id=7")
    def load(self): return self.worker._load(self.row(), self.bridge.now())[0]
    def advance(self): self.bridge._now = '2026-01-02T01:00:00.000000Z'
    def seed_native_attempt(self, text, *, state=STATE_FAILED, reason='not_typed:host_busy', body=None):
        req = SimpleNamespace(input_type='telegram', source_key='telegram:input-1', text=text,
                              body=None, principal_id=None, expected_binding=None, sensitive=False)
        digest = native_store.request_hash(req)
        self.bridge.connection.execute(
            "INSERT INTO native_inputs VALUES ('native-seed','agent','telegram','telegram:input-1',1,?,NULL,?,0,?,?,'{}')",
            (digest, text if body is None else body, state, reason))
        return digest

    def test_ack_annotation_contains_exact_ids_but_keeps_full_body(self):
        self.ack()
        text = self.load()
        self.assertIn('correlation message-1', text)
        self.assertIn('Inbox event 7', text)
        self.assertIn('acknowledged, but that does not prove', text)
        self.assertTrue(text.endswith('\n\n' + BODY))
        self.assertEqual(text.rsplit('\n\n', 1)[1].encode('utf-8'), BODY.encode('utf-8'))

    def test_attempt_delivers_entire_body_even_when_acknowledged(self):
        self.ack()
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertEqual(len(self.bridge.arbiter.inputs), 1)
        self.assertTrue(self.bridge.arbiter.inputs[0].endswith('\n\n' + BODY))
        self.assertIn('Inbox event 7', self.bridge.arbiter.inputs[0])
        self.assertIsNotNone(self.bridge.connection.execute('SELECT acknowledged_at FROM inbox_deliveries').fetchone()[0])

    def test_optional_lookup_error_still_delivers_the_entire_owner_message(self):
        self.bridge.connection.execute("DROP TABLE inbox_deliveries")
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertEqual(len(self.bridge.arbiter.inputs), 1)
        self.assertTrue(self.bridge.arbiter.inputs[0].endswith('\n\n' + BODY))
        self.assertNotIn('Inbox event 7', self.bridge.arbiter.inputs[0])

    def test_first_delivery_is_unaltered(self):
        text = self.load()
        self.assertNotIn('Inbox event 7', text)
        self.assertTrue(text.endswith('\n\n' + BODY))

    def test_unrelated_identity_or_event_is_not_annotated(self):
        self.ack()
        variations = [
            ("UPDATE telegram_owner_inputs SET inbox_event_id='8'", "UPDATE telegram_owner_inputs SET inbox_event_id='7'"),
            ("UPDATE telegram_owner_inputs SET agent_id='other'", "UPDATE telegram_owner_inputs SET agent_id='agent'"),
            ("UPDATE telegram_owner_inputs SET owner_principal_id='other'", "UPDATE telegram_owner_inputs SET owner_principal_id='owner'"),
            ("UPDATE agent_messages SET current_recipient_id='other'", "UPDATE agent_messages SET current_recipient_id='agent'"),
            ("UPDATE inbox_events SET actor_id='other'", "UPDATE inbox_events SET actor_id='owner'"),
        ]
        for change, undo in variations:
            with self.subTest(change=change):
                self.bridge.connection.execute(change)
                text = self.load()
                self.assertNotIn('Inbox event 7', text)
                self.assertTrue(text.endswith('\n\n' + BODY))
                self.bridge.connection.execute(undo)

    def test_late_ack_cannot_suppress_the_full_wrapper(self):
        original = self.worker._load
        def load_then_ack(row, now):
            result = original(row, now)
            self.ack()
            return result
        self.worker._load = load_then_ack
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertTrue(self.bridge.arbiter.inputs[0].endswith('\n\n' + BODY))

    def test_invalid_event_id_does_not_annotate_or_fail(self):
        self.ack()
        for event in ('007', '99999999999999999999', 'not-an-id'):
            with self.subTest(event=event):
                self.bridge.connection.execute('UPDATE telegram_owner_inputs SET inbox_event_id=?', (event,))
                text = self.load()
                self.assertNotIn('Inbox event', text)
                self.assertTrue(text.endswith('\n\n' + BODY))

    def test_signoff_reply_is_not_annotated_or_suppressed(self):
        self.ack()
        self.bridge.connection.execute("INSERT INTO signoffs VALUES ('signoff',?)", (json.dumps({'title':'Decision'}),))
        self.bridge.connection.execute("INSERT INTO signoff_notes VALUES ('note','signoff',?)", ('Owner additional request',))
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET purpose='signoff_reply', correlation_id='note', signoff_id='signoff'")
        text = self.load()
        self.assertNotIn('Inbox event 7', text)
        self.assertTrue(text.endswith('\n\nOwner additional request'))

    def test_secret_input_is_not_annotated_or_suppressed(self):
        self.ack()
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET sensitive=1,spool_id='spool-1',expires_at='2026-01-03'")
        text = self.load()
        self.assertNotIn('Inbox event 7', text)
        self.assertTrue(text.endswith('\n\n' + BODY + '\nSECRET-BYTES'))

    def test_claimed_deferral_keeps_initial_wrapper_across_ack_change_and_restart(self):
        cases = [
            ('plain_then_ack', False, True),
            ('annotated_then_unavailable', True, False),
        ]
        for label, start_ack, drop_after in cases:
            with self.subTest(case=label):
                self.setUp()
                if start_ack:
                    self.ack()
                self.bridge.arbiter.actions = [('claimed_defer', 'host_busy'), ('submitted', {'transport': 'managed'})]
                self.worker.attempt(self.row(), self.bridge.now())

                row = self.row()
                self.assertEqual(row['state'], 'queued')
                self.assertEqual(row['deferral_reason'], 'host_busy')
                self.assertEqual(row['attempts'], 1)
                self.assertIsNotNone(row['notice_sent_at'])
                self.assertEqual(len(self.bridge.notices), 1)
                self.assertEqual(self.bridge.arbiter.typed, [])
                native = native_store.input_by_key(self.bridge.connection, 'agent', 'telegram:input-1')
                self.assertEqual((native['state'], native['reason']), (STATE_FAILED, 'not_typed:host_busy'))
                expected_ack = '7' if start_ack else None
                self.assertEqual(json.loads(row['receipt_json']), {'telegram_preface_v1': {'ack_event': expected_ack}})

                if drop_after:
                    self.ack()
                else:
                    self.bridge.connection.execute('DROP TABLE inbox_deliveries')
                self.advance()
                restarted = self.new_worker()
                self.assertTrue(restarted.deliver_next())

                first, second = self.bridge.arbiter.submitted
                self.assertEqual(first.source_key, second.source_key)
                self.assertEqual(first.text.encode('utf-8'), second.text.encode('utf-8'))
                self.assertEqual(first.request_hash, second.request_hash)
                self.assertEqual(len(self.bridge.arbiter.typed), 1)
                self.assertEqual(self.bridge.arbiter.typed[0], first.text)
                self.assertTrue(self.bridge.arbiter.typed[0].endswith('\n\n' + BODY))
                if start_ack:
                    self.assertIn('Inbox event 7', self.bridge.arbiter.typed[0])
                else:
                    self.assertNotIn('Inbox event 7', self.bridge.arbiter.typed[0])
                settled = self.row()
                self.assertEqual(settled['state'], 'submitted')
                self.assertEqual(json.loads(settled['receipt_json']), {'transport': 'managed'})

    def test_authorization_is_still_checked_at_checkpoint(self):
        calls = []
        def authorize_then_fail(_uow, _row):
            calls.append(len(calls) + 1)
            if len(calls) > 1:
                raise Final('failed', 'binding_changed')
            return {'profile': 'same'}
        self._authorize = authorize_then_fail
        self.worker.attempt(self.row(), self.bridge.now())
        row = self.row()
        self.assertEqual(len(calls), 2)
        self.assertEqual((row['state'], row['error_code']), ('failed', 'binding_changed'))
        self.assertIsNone(row['receipt_json'])
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.assertIsNone(native_store.input_by_key(self.bridge.connection, 'agent', 'telegram:input-1'))

    def test_pre_claim_deferral_keeps_wrapper_and_handles_lookup_recovery(self):
        cases = [
            ('plain_then_ack', 'plain_then_ack'),
            ('ack_then_unavailable', 'ack_then_unavailable'),
            ('lookup_error_then_recovered_ack', 'lookup_error_then_recovered_ack'),
        ]
        for label, mode in cases:
            with self.subTest(case=label):
                self.setUp()
                if mode == 'ack_then_unavailable':
                    self.ack()
                elif mode == 'lookup_error_then_recovered_ack':
                    self.bridge.connection.execute('DROP TABLE inbox_deliveries')

                self.bridge.arbiter.actions = [('pre_claim_defer', 'session_closed'), ('submitted', {'transport': 'managed'})]
                self.worker.attempt(self.row(), self.bridge.now())

                row = self.row()
                self.assertEqual(row['state'], 'queued')
                self.assertEqual(row['attempts'], 1)
                self.assertIsNone(native_store.input_by_key(self.bridge.connection, 'agent', 'telegram:input-1'))
                self.assertEqual(self.bridge.arbiter.typed, [])

                if mode == 'plain_then_ack':
                    self.ack()
                elif mode == 'ack_then_unavailable':
                    self.bridge.connection.execute('DROP TABLE inbox_deliveries')
                elif mode == 'lookup_error_then_recovered_ack':
                    self.bridge.connection.execute(
                        'CREATE TABLE inbox_deliveries(agent_id TEXT,event_id INTEGER,acknowledged_at TEXT,PRIMARY KEY(agent_id,event_id))')
                    self.bridge.connection.execute(
                        "INSERT INTO inbox_deliveries VALUES ('agent',7,'2026-01-02T00:00:00.000000Z')")

                self.advance()
                restarted = self.new_worker()
                self.assertTrue(restarted.deliver_next())

                first, second = self.bridge.arbiter.submitted
                self.assertEqual(first.text.encode('utf-8'), second.text.encode('utf-8'))
                self.assertEqual(first.request_hash, second.request_hash)
                self.assertEqual(self.bridge.arbiter.typed, [first.text])
                if mode == 'ack_then_unavailable':
                    self.assertIn('Inbox event 7', self.bridge.arbiter.typed[0])
                else:
                    self.assertNotIn('Inbox event 7', self.bridge.arbiter.typed[0])
                self.assertEqual(self.row()['state'], 'submitted')

    def test_already_queued_at_upgrade_honors_prior_native_attempt(self):
        plain_text = OwnerInputs._format_owner_message('message-1', BODY, None)
        annotated_text = OwnerInputs._format_owner_message('message-1', BODY, '7')
        cases = [
            ('seeded_plain_with_live_ack', plain_text, True),
            ('seeded_annotated_without_live_ack', annotated_text, False),
        ]
        for label, seeded_text, live_ack in cases:
            with self.subTest(case=label):
                self.setUp()
                self.seed_native_attempt(seeded_text)
                if live_ack:
                    self.ack()
                self.worker.attempt(self.row(), self.bridge.now())
                self.assertEqual(self.bridge.arbiter.typed, [seeded_text])
                settled = self.row()
                self.assertEqual(settled['state'], 'submitted')
                self.assertEqual(json.loads(settled['receipt_json']), {'transport': 'managed'})

    def test_already_queued_at_upgrade_rejects_genuinely_different_body(self):
        other_text = OwnerInputs._format_owner_message('message-1', 'Completely different body', None)
        self.seed_native_attempt(other_text)
        self.worker.attempt(self.row(), self.bridge.now())
        row = self.row()
        self.assertEqual((row['state'], row['error_code']), ('failed', 'idempotency_conflict'))
        self.assertIsNone(row['receipt_json'])
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.assertEqual(self.bridge.arbiter.submitted, [])

    def test_attempt_count_without_native_row_does_not_infer_prior_wrapper(self):
        self.bridge.connection.execute('UPDATE telegram_owner_inputs SET attempts=3')
        self.ack()
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(len(self.bridge.arbiter.typed), 1)
        self.assertIn('Inbox event 7', self.bridge.arbiter.typed[0])
        self.assertEqual(self.row()['state'], 'submitted')

    def test_decision_persistence_failure_defers_and_delivers_after_recovery(self):
        for exc in (DomainError('busy', 'database busy'), sqlite3.OperationalError('transient failure')):
            with self.subTest(exc=type(exc).__name__):
                self.setUp()
                real_write = self.bridge.write
                fail_once = {'active': True}

                @contextmanager
                def flaky_write(operation):
                    if operation == 'input.preface' and fail_once['active']:
                        fail_once['active'] = False
                        raise exc
                    with real_write(operation) as uow:
                        yield uow

                self.bridge.write = flaky_write
                self.worker.attempt(self.row(), self.bridge.now())

                row = self.row()
                self.assertEqual(row['state'], 'queued')
                self.assertIsNone(row['receipt_json'])
                self.assertEqual(self.bridge.arbiter.submitted, [])
                self.assertEqual(self.bridge.arbiter.typed, [])

                self.advance()
                restarted = self.new_worker()
                self.assertTrue(restarted.deliver_next())
                self.assertEqual(len(self.bridge.arbiter.typed), 1)
                self.assertEqual(self.row()['state'], 'submitted')

    def test_uncertain_delivery_never_treats_marker_as_receipt_or_retypes(self):
        self.ack()
        self.bridge.arbiter.actions = [('uncertain', 'submit_unconfirmed', {})]
        self.worker.attempt(self.row(), self.bridge.now())

        row = self.row()
        self.assertEqual((row['state'], row['error_code']), ('uncertain', 'submit_unconfirmed'))
        self.assertIsNone(row['submitted_at'])
        self.assertIsNone(row['receipt_json'])
        self.assertFalse(OwnerInputs._managed(row))
        self.assertEqual(self.bridge.arbiter.typed, [])

        self.advance()
        restarted = self.new_worker()
        self.assertFalse(restarted.deliver_next())
        self.assertEqual(len(self.bridge.arbiter.submitted), 1)
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.assertEqual(self.row()['state'], 'uncertain')

    def test_interrupted_uncertain_row_with_pending_marker_is_not_managed_or_retyped(self):
        self.bridge.connection.execute(
            "UPDATE telegram_owner_inputs SET state='uncertain', error_code='interrupted', "
            "receipt_json='{\"telegram_preface_v1\":{\"ack_event\":\"7\"}}'")
        self.bridge.connection.execute(
            "INSERT INTO telegram_outbox VALUES ('out-1','notice','input:input-1:uncertain')")
        row = self.row()
        self.assertFalse(OwnerInputs._managed(row))
        restarted = self.new_worker()
        self.assertFalse(restarted.run())
        self.assertEqual(self.bridge.arbiter.submitted, [])
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.assertEqual(self.row()['state'], 'uncertain')

    def test_decodes_both_repository_mapping_and_raw_sqlite_json(self):
        self.assertEqual(OwnerInputs._read_preface_decision({'receipt_json': {'telegram_preface_v1': {'ack_event': None}}}),
                         (True, None))
        self.assertEqual(OwnerInputs._read_preface_decision({'receipt_json': '{"telegram_preface_v1":{"ack_event":"7"}}'}),
                         (True, '7'))
        self.assertEqual(OwnerInputs._read_preface_decision({'receipt_json': '{"transport":"managed"}'}),
                         (False, None))

    def test_stale_nonqueued_worker_does_not_submit_or_overwrite(self):
        for later_state in ('submitting', 'submitted'):
            with self.subTest(later_state=later_state):
                self.setUp()
                stale = self.row()
                if later_state == 'submitted':
                    self.bridge.connection.execute(
                        "UPDATE telegram_owner_inputs SET state='submitted', submitted_at='2026-01-02T00:00:01Z', "
                        "receipt_json='{\"transport\":\"managed\"}', revision=revision+1")
                else:
                    self.bridge.connection.execute(
                        "UPDATE telegram_owner_inputs SET state='submitting', attempts=1, revision=revision+1")
                self.worker.attempt(stale, self.bridge.now())
                row = self.row()
                self.assertEqual(row['state'], later_state)
                self.assertEqual(self.bridge.arbiter.submitted, [])
                self.assertEqual(self.bridge.arbiter.typed, [])

    def test_concurrent_preface_race_uses_winning_decision(self):
        real_write = self.bridge.write
        raced = {'done': False}

        @contextmanager
        def racing_write(operation):
            if operation == 'input.preface' and not raced['done']:
                raced['done'] = True
                try:
                    with real_write(operation) as uow:
                        yield uow
                finally:
                    # Simulate the concurrent winner committing its plain decision while this worker rolled back.
                    self.bridge.connection.execute(
                        "UPDATE telegram_owner_inputs SET receipt_json='{\"telegram_preface_v1\":{\"ack_event\":null}}', "
                        "revision=revision+1 WHERE id='input-1'")
                return
            with real_write(operation) as uow:
                yield uow

        class ConflictingRows(Rows):
            def update(self, identity, changes, expected_revision):
                if isinstance(changes.get('receipt_json'), dict) and 'telegram_preface_v1' in changes['receipt_json']:
                    raise DomainError('revision_conflict', 'Concurrent winner committed')
                super().update(identity, changes, expected_revision)

        real_repo = self.bridge.repository
        self.bridge.write = racing_write
        self.bridge.repository = lambda _name: ConflictingRows(self.bridge.connection)
        try:
            self.ack()
            self.worker.attempt(self.row(), self.bridge.now())
        finally:
            self.bridge.write = real_write
            self.bridge.repository = real_repo

        self.assertEqual(len(self.bridge.arbiter.typed), 1)
        self.assertNotIn('Inbox event 7', self.bridge.arbiter.typed[0])
        self.assertEqual(self.row()['state'], 'submitted')

    def test_sensitive_and_signoff_bypass_preface_decision_storage(self):
        self.ack()
        self.bridge.arbiter.actions = [('claimed_defer', 'host_busy'), ('submitted', {'transport': 'managed'})]
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET sensitive=1,spool_id='spool-1',expires_at='2026-01-03'")
        self.worker.attempt(self.row(), self.bridge.now())
        row = self.row()
        self.assertEqual(row['state'], 'queued')
        self.assertIsNone(row['receipt_json'])
        self.advance()
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertTrue(self.bridge.arbiter.typed[0].endswith('\n\n' + BODY + '\nSECRET-BYTES'))

        self.setUp()
        self.ack()
        self.bridge.connection.execute("INSERT INTO signoffs VALUES ('signoff',?)", (json.dumps({'title': 'Decision'}),))
        self.bridge.connection.execute("INSERT INTO signoff_notes VALUES ('note','signoff',?)", ('Owner additional request',))
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET purpose='signoff_reply', correlation_id='note', signoff_id='signoff'")
        self.bridge.arbiter.actions = [('claimed_defer', 'host_busy'), ('submitted', {'transport': 'managed'})]
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertIsNone(self.row()['receipt_json'])
        self.advance()
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertTrue(self.bridge.arbiter.typed[0].endswith('\n\nOwner additional request'))


if __name__ == '__main__': unittest.main()
