"""An owner message is typed once and whole, and not at all when the agent already acknowledged its inbox copy; no live transport."""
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
        CREATE TABLE inbox_events(id INTEGER PRIMARY KEY,project_id TEXT,source_type TEXT,source_id TEXT,actor_id TEXT,event_type TEXT,
          visibility_json TEXT NOT NULL DEFAULT '{}');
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
        self.connection.execute("INSERT INTO inbox_events VALUES (7,NULL,'agent_messages','message-1','owner','direct_message','{}')")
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


class OwnerInputInboxAcknowledgedTests(unittest.TestCase):
    def setUp(self):
        self.bridge = Bridge()
        self.addCleanup(self.bridge.connection.close)
        self._authorize = lambda _uow, _row: {'profile': 'same'}
        for patcher in (patch('qorqut_telegram.owner_input.store.target_fingerprint', return_value='same'),
                        patch('qorqut_telegram.owner_input.event_names', side_effect=lambda _uow, events: {e: f'e{e}' for e in events}),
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

    def assert_not_typed(self):
        row = self.row()
        self.assertEqual((row['state'], row['error_code'], row['next_attempt_at']), ('cancelled', 'inbox_acknowledged', None))
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.advance()
        self.assertFalse(self.new_worker().deliver_next())

    def test_a_message_already_acknowledged_in_the_inbox_is_not_typed(self):
        self.ack()
        del self.worker._after
        self.worker.attempt(self.row(), self.bridge.now())
        self.assert_not_typed()
        self.assertEqual(self.bridge.arbiter.submitted, [])     # so it opens no sleeping agent either
        self.assertEqual(self.bridge.notices, [])

    def test_an_acknowledgement_that_comes_while_the_message_waits_counts_up_to_the_typing(self):
        self.bridge.arbiter.actions = [('claimed_defer', 'turn_running')]
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'queued')
        original = self.worker._load
        def load_then_ack(row, now):
            result = original(row, now)
            self.ack()
            return result
        self.worker._load = load_then_ack
        self.worker.attempt(self.row(), self.bridge.now())
        self.assert_not_typed()

    def test_a_message_that_is_only_listed_is_typed_whole_with_the_same_text_on_every_attempt(self):
        self.bridge.arbiter.actions = [('claimed_defer', 'host_busy'), ('submitted', {'transport': 'managed'})]
        self.worker.attempt(self.row(), self.bridge.now())
        self.advance()
        self.assertTrue(self.new_worker().deliver_next())
        first, second = self.bridge.arbiter.submitted
        self.assertEqual(first.request_hash, second.request_hash)
        self.assertEqual(self.bridge.arbiter.typed, [first.text])
        self.assertIn('correlation message-1', first.text)
        # It enters a running turn, and says which inbox event it is: the notices do not tell it again.
        self.assertEqual((first.request.steer, first.request.metadata['inbox_event']), (True, 7))
        self.assertIn('It is inbox event e7;', first.text)
        self.assertTrue(first.text.endswith('\n\n' + BODY))
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertEqual(json.loads(self.row()['receipt_json']), {'transport': 'managed'})

    def test_optional_lookup_error_still_delivers_the_entire_owner_message(self):
        self.bridge.connection.execute("DROP TABLE inbox_deliveries")
        self.worker.attempt(self.row(), self.bridge.now())
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertEqual(len(self.bridge.arbiter.inputs), 1)
        self.assertTrue(self.bridge.arbiter.inputs[0].endswith('\n\n' + BODY))

    def test_an_acknowledgement_of_anything_else_does_not_count(self):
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
                self.assertTrue(self.load().endswith('\n\n' + BODY))
                self.bridge.connection.execute(undo)

    def test_an_invalid_event_id_still_delivers(self):
        self.ack()
        for event in ('007', '99999999999999999999', 'not-an-id'):
            with self.subTest(event=event):
                self.bridge.connection.execute('UPDATE telegram_owner_inputs SET inbox_event_id=?', (event,))
                self.assertTrue(self.load().endswith('\n\n' + BODY))

    def test_a_signoff_reply_is_typed_even_when_acknowledged(self):
        self.ack()
        self.bridge.connection.execute("INSERT INTO signoffs VALUES ('signoff',?)", (json.dumps({'title':'Decision'}),))
        self.bridge.connection.execute("INSERT INTO signoff_notes VALUES ('note','signoff',?)", ('Owner additional request',))
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET purpose='signoff_reply', correlation_id='note', signoff_id='signoff'")
        self.assertTrue(self.load().endswith('\n\nOwner additional request'))

    def test_a_secret_input_is_typed_even_when_acknowledged(self):
        self.ack()
        self.bridge.connection.execute("UPDATE telegram_owner_inputs SET sensitive=1,spool_id='spool-1',expires_at='2026-01-03'")
        self.assertTrue(self.load().endswith('\n\n' + BODY + '\nSECRET-BYTES'))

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

    def test_an_uncertain_delivery_stays_uncertain_and_is_never_typed_again(self):
        self.bridge.arbiter.actions = [('uncertain', 'submit_unconfirmed', {})]
        self.worker.attempt(self.row(), self.bridge.now())

        row = self.row()
        self.assertEqual((row['state'], row['error_code']), ('uncertain', 'submit_unconfirmed'))
        self.assertIsNone(row['submitted_at'])
        self.assertIsNone(row['receipt_json'])

        self.ack()
        self.advance()
        restarted = self.new_worker()
        self.assertFalse(restarted.deliver_next())
        self.assertEqual(len(self.bridge.arbiter.submitted), 1)
        self.assertEqual(self.bridge.arbiter.typed, [])
        self.assertEqual(self.row()['state'], 'uncertain')

    def test_a_stale_worker_types_and_overwrites_nothing(self):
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
                self.assertEqual(self.bridge.arbiter.typed, [])


if __name__ == '__main__': unittest.main()
