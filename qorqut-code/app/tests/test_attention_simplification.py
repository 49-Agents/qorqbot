"""Attention work stays scoped; membership mutations return durable small receipts."""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from qorqut.agents.attention import Attention
from qorqut.agents.attention_delivery import AttentionRuntime, clock_advice
from qorqut.composition.attention import SCHEMA
from qorqut.instance_paths import InstancePaths
from qorqut_operations.application.registry import OperationRegistry
from qorqut_operations.contracts import DomainError, Principal, new_id
import test_signoff_sources as sources

NOW = '2026-11-09T12:00:00.000000Z'
EARLIER = '2026-11-09T11:00:00.000000Z'


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        for statement in SCHEMA:
            self.connection.execute(statement)
        self.connection.executescript('''
            CREATE TABLE native_session_owners (agent_id TEXT PRIMARY KEY, consumer_id TEXT, generation INTEGER);
            CREATE TABLE agent_activity (agent_id TEXT, session_id TEXT, registration_id TEXT);
            CREATE TABLE inbox_events (id INTEGER PRIMARY KEY, actor_id TEXT, created_at TEXT);
            CREATE TABLE inbox_deliveries (agent_id TEXT, event_id INTEGER, required INTEGER);
        ''')

    def observe(self, operation, *_, **__):
        """What ``storage.database.labelled`` names a unit's reads with; a stand-in records nothing."""
        return nullcontext()

    @contextmanager
    def transaction(self, **_):
        with self.connection:
            yield NS(connection=self.connection)

    read = transaction

    def write_if_needed(self, body, **_):
        with self.transaction() as uow:
            return body(uow)


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.database = Database()
        self.addCleanup(self.database.connection.close)
        self.conn = self.database.connection
        self.runtime = NS(database=self.database, application=NS(ensure_writes_open=lambda _: None,
            writer_admission=NS(writer=nullcontext)), focus=NS(inbox=NS()),
            native_chat=NS(arbiter=NS(locks=lambda _: nullcontext())))
        self.attention = Attention(self.runtime)
        self.runtime.application.ordubashy_attention = self.attention
        self.delivery = AttentionRuntime(self.runtime)
        self.delivery._now = lambda: NOW
        self.delivery._verified_consumer = Mock(return_value=True)
        self.delivery._text = lambda *_: 'Current task reminder'
        self.attention.board_mode = Mock(return_value='normal')
        def counted(uow, agent):
            mode = self.attention.board_mode(uow, agent)
            return [] if mode == 'empty' else [{'ref': {'id': 'task'}, 'task': {'status': 'open'}, 'mode': mode}]
        self.attention.counted_tasks = Mock(side_effect=counted)
        self.attention.reminder_eligible = lambda *_a, **_k: True
        self.addCleanup(patch.stopall)
        patch('qorqut.agents.attention.enrolled_board', return_value=True).start()
        patch('qorqut.management.identity.configured_ordubashy', return_value='coordinator').start()

    def agent(self, agent):
        self.conn.execute('INSERT INTO agent_attention(agent_id,focus_generation,updated_at) VALUES(?,1,?)', (agent, EARLIER))
        self.conn.execute('INSERT INTO native_session_owners VALUES(?,?,1)', (agent, 'session-' + agent))
        self.conn.execute('INSERT INTO agent_activity VALUES(?,?,?)', (agent, 'session-' + agent, 'reg-' + agent))

    def due(self, agent):
        self.conn.execute("UPDATE agent_attention SET board_mode='normal',board_due_at=? WHERE agent_id=?",
                          (EARLIER, agent))
        self.conn.execute("INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,"
                          "state,created_at,updated_at) VALUES(?,?,'board_normal',1,0,?,?,'pending',?,?)",
                          (str(uuid4()), agent, EARLIER, EARLIER, EARLIER, EARLIER))

    def expired(self, agent, sequence, begun=False):
        identifier = f'{agent}-{sequence}'
        self.conn.execute('INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,'
            'state,route,claim_token,claim_consumer_id,claim_binding_generation,claim_expires_at,emission_started_at,'
            'created_at,updated_at) VALUES(?,?,\'board_normal\',1,?,?,?,\'claimed\',\'hook\',?,?,1,?,?,?,?)',
            (identifier, agent, sequence, EARLIER, EARLIER, 'token-' + identifier, 'session-' + agent,
             EARLIER, EARLIER if begun else None, EARLIER, EARLIER))

    def row(self, identifier):
        return dict(self.conn.execute('SELECT * FROM attention_reminders WHERE id=?', (identifier,)).fetchone())

    def independent_writer_renderer(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = directory.name + '/operations.sqlite3'
        self.conn.commit()
        connection = sqlite3.connect(path, timeout=.05)
        connection.row_factory = sqlite3.Row
        self.conn.backup(connection)
        connection.execute('CREATE TABLE independent_write (value TEXT)')
        connection.commit()
        self.database.connection = self.conn = connection
        self.addCleanup(connection.close)

        def render(*_, **__):
            # This is a separate connection to the same real SQLite database.
            # Before the fix, the reminder claim still held its writer lock.
            with closing(sqlite3.connect(path, timeout=.05)) as other:
                other.execute("INSERT INTO independent_write VALUES ('unblocked')")
                other.commit()
            message = 'Current task reminder'
            return (message, 'board-key') if __.get('with_board_key') else message
        self.delivery._text = render

    def test_chat_rendering_does_not_hold_database_writer(self):
        self.agent('first')
        self.due('first')
        self.expired('first', 1)
        self.conn.execute("UPDATE attention_reminders SET state='pending',route=NULL,claim_token=NULL,"
                          "claim_consumer_id=NULL,claim_binding_generation=NULL,claim_expires_at=NULL")
        self.conn.execute("ALTER TABLE native_session_owners ADD COLUMN desired_state TEXT DEFAULT 'running'")
        self.conn.execute('CREATE TABLE native_inputs (id TEXT, agent_id TEXT, source_key TEXT, state TEXT, '
                          'reason TEXT, evidence_json TEXT, attempt INTEGER)')
        self.independent_writer_renderer()
        session = {'id': 'binding', 'conversation_id': 'session-first'}
        chat = self.runtime.native_chat
        chat.probe = NS(observe=Mock(return_value=object()))
        chat.registry = NS(reconcile=Mock(return_value=NS(live=True, session=session)))
        chat.arbiter.admit_nudge = Mock(return_value={})
        self.delivery._settle_chat = Mock()
        advice = {'chat_eligible': True, 'kind': 'board_normal', 'due_at': EARLIER, 'reminder_sequence': 1}
        with patch('qorqut.agents.attention_delivery.clock_advice', return_value=advice), \
                patch('qorqut.native_chat.store.waiting_inputs', return_value=[]), \
                patch('qorqut.native_chat.store.live_session', return_value=session), \
                patch('qorqut.native_chat.store.input_by_key', return_value=None):
            self.delivery.send_due({'agent_id': 'first'})
        self.assertEqual(self.conn.execute('SELECT count(*) FROM independent_write').fetchone()[0], 1)
        chat.arbiter.admit_nudge.assert_called_once()

    def test_hook_only_reconciles_requesting_board_and_its_expired_claims(self):
        self.agent('requesting')
        self.due('requesting')
        self.expired('requesting', 10)
        self.expired('requesting', 11, begun=True)
        for index in range(60):
            agent = f'unrelated-{index}'
            self.agent(agent)
            self.expired(agent, 10)
            self.expired(agent, 11, begun=True)
        before = [dict(row) for row in self.conn.execute("SELECT * FROM agent_attention WHERE agent_id<>'requesting'")]
        claim = self.delivery.hook_claim('requesting', 'reg-requesting', 'session-requesting')
        self.assertIsNone(claim)
        self.assertEqual(self.row('requesting-10')['state'], 'pending')
        self.assertEqual(self.row('requesting-11')['state'], 'uncertain')
        self.assertEqual(self.conn.execute("SELECT count(*) FROM attention_reminders WHERE agent_id<>'requesting' "
                                          "AND state='claimed'").fetchone()[0], 120)
        after = [dict(row) for row in self.conn.execute("SELECT * FROM agent_attention WHERE agent_id<>'requesting'")]
        self.assertEqual(before, after)
        self.assertEqual({call.args[1] for call in self.attention.board_mode.call_args_list} - {'requesting'}, set())

    def test_background_pass_still_recovers_every_board(self):
        for agent in ('first', 'idle'):
            self.agent(agent)
            self.expired(agent, 10)
            self.expired(agent, 11, begun=True)
        with patch('qorqut.agents.attention.enrolled_boards', return_value=['first', 'idle']):
            with self.database.transaction() as uow:
                self.delivery.reconcile(uow)
        for agent in ('first', 'idle'):
            self.assertEqual(self.row(agent + '-10')['state'], 'pending')
            self.assertEqual(self.row(agent + '-11')['state'], 'uncertain')
            self.assertIsNotNone(self.conn.execute('SELECT 1 FROM attention_reminders WHERE agent_id=? AND sequence=0',
                                                   (agent,)).fetchone())

    def test_background_pass_skips_a_board_that_cannot_be_read(self):
        # One board whose mode could not be derived used to raise out of the write unit that every board and every
        # timed duty shares, on every pass. It is now rolled back and skipped alone.
        for agent in ('broken', 'idle'):
            self.agent(agent)
        self.conn.execute('UPDATE agent_attention SET focus_generation=2')
        self.conn.commit()

        def mode(_uow, agent):
            if agent == 'broken':
                self.conn.execute("UPDATE agent_attention SET board_mode='reassess' WHERE agent_id='broken'")
                raise DomainError('project_archived', 'This project is archived')
            return 'normal'
        self.attention.board_mode = Mock(side_effect=mode)
        with patch('qorqut.agents.attention.enrolled_boards', return_value=['broken', 'idle']):
            with self.assertLogs('qorqut.native_chat.nudges', 'WARNING') as logs:
                with self.database.transaction() as uow:
                    self.delivery.reconcile(uow)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ['Board reminder reconcile for broken failed and was skipped: project_archived'])
        reminders = {row['agent_id']: row['kind'] for row in self.conn.execute('SELECT agent_id,kind FROM attention_reminders')}
        self.assertEqual(reminders, {'idle': 'board_normal'})
        modes = dict(self.conn.execute('SELECT agent_id,board_mode FROM agent_attention').fetchall())
        self.assertEqual(modes, {'broken': 'empty', 'idle': 'normal'})    # the failed board's partial write is undone

    def test_background_pass_still_stops_when_writes_are_closed(self):
        self.agent('first')
        self.conn.execute('UPDATE agent_attention SET focus_generation=2')
        self.attention.board_mode = Mock(side_effect=DomainError('maintenance', 'Writes are unavailable'))
        with patch('qorqut.agents.attention.enrolled_boards', return_value=['first']):
            with self.assertRaises(DomainError):
                self.delivery.reconcile(NS(connection=self.conn))

    def test_archiving_a_project_takes_its_tasks_off_every_board(self):
        for agent in ('first', 'second'):
            self.agent(agent)
        entries = (('m1', 'first', 'acme', 'one'), ('m2', 'first', 'acme', 'two'), ('m3', 'first', 'other', 'one'),
                   ('m4', 'first', None, 'one'), ('m5', 'second', 'acme', 'one'))
        for identifier, agent, project, task in entries:
            self.conn.execute('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,'
                              'created_at) VALUES(?,?,?,?,?,?)', (identifier, agent, project, task, EARLIER, EARLIER))
        work = json.dumps({'type': 'task', 'id': 'one', 'project_id': 'acme'})
        other_work = json.dumps({'type': 'task', 'id': 'one', 'project_id': 'other'})
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='first'", (work, work))
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='second'",
                          (other_work, other_work))
        self.conn.execute('INSERT INTO attention_workflows(agent_id,run_id,consumer_id,work_task_json,workflow_ref,'
                          "workflow_name,updated_at) VALUES('first','run','session-first',?,'ref','Example',?)", (work, EARLIER))
        before = {row['agent_id']: row['revision'] for row in self.conn.execute('SELECT * FROM agent_attention')}
        with self.database.transaction() as uow:
            self.assertEqual(self.attention.release_project(uow, 'acme', 'owner'), 3)
        left = [row[0] for row in self.conn.execute('SELECT id FROM attention_memberships ORDER BY id')]
        self.assertEqual(left, ['m3', 'm4'])
        history = [tuple(row) for row in self.conn.execute('SELECT membership_id,agent_id,task_project_id,task_id,actor_id,'
            'event_type,rationale FROM attention_membership_events ORDER BY membership_id')]
        self.assertEqual(history, [(identifier, agent, 'acme', task, 'owner', 'removed', 'Project archived')
                                   for identifier, agent, project, task in entries if project == 'acme'])
        first, second = (self.attention.state(NS(connection=self.conn), agent) for agent in ('first', 'second'))
        self.assertTrue(all(state['revision'] > before[state['agent_id']] for state in (first, second)))
        legacy = self.conn.execute("SELECT agent_id,focus_json,work_task_json FROM agent_attention ORDER BY agent_id").fetchall()
        self.assertEqual([tuple(row) for row in legacy], [
            ('first', work, work), ('second', other_work, other_work)])
        self.assertIsNone(self.conn.execute("SELECT detached_at FROM attention_workflows WHERE run_id='run'").fetchone()[0])
        with self.database.transaction() as uow:
            self.assertEqual(self.attention.release_project(uow, 'acme', 'owner'), 0)   # nothing left to remove

    def test_registration_and_native_consumer_checks_still_precede_work(self):
        self.agent('first')
        self.assertIsNone(self.delivery.hook_claim('first', 'wrong', 'session-first'))
        self.assertIsNone(self.delivery.hook_claim('first', 'reg-first', 'wrong-session'))
        self.delivery._verified_consumer.return_value = False
        self.assertIsNone(self.delivery.hook_claim('first', 'reg-first', 'session-first'))
        self.attention.board_mode.assert_not_called()
        # The clock was not advanced and no occurrence recorded for a caller that is not this board's session.
        self.assertEqual(self.conn.execute('SELECT count(*) FROM attention_reminders').fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT board_due_at FROM agent_attention WHERE agent_id='first'").fetchone()[0])

    def chat_session(self, agent):
        if 'desired_state' not in {row[1] for row in self.conn.execute('PRAGMA table_info(native_session_owners)')}:
            self.conn.execute("ALTER TABLE native_session_owners ADD COLUMN desired_state TEXT DEFAULT 'running'")
            self.conn.executescript('''
                CREATE TABLE native_sessions (id TEXT, agent_id TEXT, conversation_id TEXT, generation INTEGER, ended_at TEXT);
                CREATE TABLE native_inputs (id TEXT, agent_id TEXT, source_key TEXT, state TEXT, reason TEXT,
                    evidence_json TEXT, attempt INTEGER, sequence INTEGER, settled_at TEXT, updated_at TEXT);
            ''')
        session = {'id': 'binding-' + agent, 'conversation_id': 'session-' + agent}
        self.conn.execute('INSERT INTO native_sessions VALUES(?,?,?,1,NULL)',
                          (session['id'], agent, session['conversation_id']))
        chat = self.runtime.native_chat
        chat.probe = NS(observe=Mock(return_value=object()))
        chat.registry = NS(reconcile=Mock(return_value=NS(live=True, session=session)))
        return session

    def test_due_board_reminder_is_not_claimed_by_hook_and_stays_available_to_chat(self):
        self.agent('first')
        self.due('first')
        session = self.chat_session('first')
        board_key = ['board-key']
        self.delivery._text = lambda *_, with_board_key=False, **__: (
            ('Current task reminder', board_key[0]) if with_board_key else 'Current task reminder')
        sent = []
        def admit(agent, source_key, text, expected_binding=None, metadata=None, on_checkpoint=None):
            if on_checkpoint:
                on_checkpoint()
            sent.append((agent, source_key, text, expected_binding))
            self.conn.execute('INSERT INTO native_inputs VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (str(uuid4()), agent, source_key, 'submitted', None, None, 1, 1, self.delivery._now(), self.delivery._now()))
            return {}
        self.runtime.native_chat.arbiter.admit_nudge = Mock(side_effect=admit)
        self.assertIsNone(self.delivery.hook_claim('first', 'reg-first', 'session-first'))
        rows = [dict(row) for row in self.conn.execute("SELECT id,state,route FROM attention_reminders WHERE agent_id='first'")]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['state'], rows[0]['route']), ('pending', None))
        self.delivery.send_due({'agent_id': 'first'})
        self.assertEqual(sent, [('first', 'attention:' + rows[0]['id'], 'Current task reminder', session['id'])])
        self.assertEqual(self.row(rows[0]['id'])['state'], 'submitted')
        self.assertEqual(self.attention.state(NS(connection=self.conn), 'first')['board_reminded_key'], 'board-key')
        # An unchanged board is not reminded again by chat or hook.
        self.assertIsNone(self.delivery.hook_claim('first', 'reg-first', 'session-first'))
        self.delivery.send_due({'agent_id': 'first'})
        self.assertEqual(len(sent), 1)

    def test_legacy_focus_receipt_does_not_advance_board_clock(self):
        self.agent('first')
        self.due('first')
        session = self.chat_session('first')
        self.conn.execute('CREATE TABLE agent_profiles(agent_id TEXT PRIMARY KEY, status TEXT)')
        self.conn.execute("INSERT INTO agent_profiles VALUES('first', 'active')")
        legacy_id, token = str(uuid4()), str(uuid4())
        legacy_claim = {'id': legacy_id, 'claim_token': token, 'claim_consumer_id': 'session-first',
                        'claim_binding_generation': 1, 'focus_generation': 1, 'revision': 2}
        self.conn.execute(
            "INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,state,"
            "route,claim_token,claim_consumer_id,claim_binding_generation,claim_expires_at,emission_started_at,"
            "created_at,updated_at,revision) VALUES(?,'first','focus',1,0,?,?,'claimed','hook',?,?,1,?,?,?, ?,2)",
            (legacy_id, EARLIER, EARLIER, token, 'session-first', NOW, EARLIER, EARLIER, EARLIER))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = InstancePaths(Path(directory.name) / 'instance', {})
        receipts = paths.agent_workspace('first') / '.qorqut' / 'attention-receipts'
        receipts.mkdir(parents=True, mode=0o700)
        receipt_path = receipts / f'{legacy_id}-{token}.json'
        receipt_path.write_text(json.dumps({**legacy_claim, 'registration_id': 'reg-first', 'delivered_at': NOW}))
        receipt_path.chmod(0o600)
        self.runtime.paths = paths
        self.assertTrue(self.delivery.hook_settle('first', 'reg-first', legacy_claim))
        self.assertEqual(self.row(legacy_id)['state'], 'submitted')
        state = self.attention.state(NS(connection=self.conn), 'first')
        self.assertEqual(state['reminder_sequence'], 0)
        self.assertEqual(state['board_due_at'], EARLIER)
        # The pending board_normal row at sequence 0 stays claimable by chat.
        self.delivery._text = lambda *_, with_board_key=False, **__: (
            ('Current task reminder', 'board-key') if with_board_key else 'Current task reminder')
        sent = []
        def admit(agent, source_key, text, expected_binding=None, metadata=None, on_checkpoint=None):
            if on_checkpoint:
                on_checkpoint()
            sent.append(source_key)
            self.conn.execute('INSERT INTO native_inputs VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (str(uuid4()), agent, source_key, 'submitted', None, None, 1, 1, NOW, NOW))
            return {}
        self.runtime.native_chat.arbiter.admit_nudge = Mock(side_effect=admit)
        self.delivery.send_due({'agent_id': 'first'})
        board_row = self.conn.execute("SELECT id,sequence,state FROM attention_reminders WHERE agent_id='first' "
                                      "AND kind='board_normal'").fetchone()
        self.assertEqual(sent, ['attention:' + board_row['id']])
        self.assertEqual((board_row['sequence'], board_row['state']), (0, 'submitted'))

    def test_an_unconfirmed_reminder_counts_as_not_sent_and_is_sent_again(self):
        # A reminder whose chat submission stays uncertain counts as not sent when the board still owes a reminder.
        self.agent('first')
        self.due('first')
        self.chat_session('first')
        board_key = ['board-key-1']
        self.delivery._text = lambda *_, with_board_key=False, **__: (
            ('Current task reminder', board_key[0]) if with_board_key else 'Current task reminder')
        outcome = ['uncertain']
        sent = []
        def admit(agent, source_key, text, expected_binding=None, metadata=None, on_checkpoint=None):
            if on_checkpoint:
                on_checkpoint()
            sent.append(source_key)
            self.conn.execute('INSERT INTO native_inputs VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (str(uuid4()), agent, source_key, outcome[0], 'transport_uncertain', None, 1,
                               len(sent), self.delivery._now(), self.delivery._now()))
            return {}
        self.runtime.native_chat.arbiter.admit_nudge = Mock(side_effect=admit)
        self.delivery.send_due({'agent_id': 'first'})
        first_id = sent[0].removeprefix('attention:')
        first = self.row(first_id)
        self.assertEqual(first['state'], 'uncertain')
        board_key[0] = 'board-key-2'
        self.delivery._now = lambda: '2026-11-09T12:02:00.000000Z'
        with patch('qorqut.agents.attention.enrolled_boards', return_value=['first']):
            with self.database.transaction() as uow:
                self.delivery.reconcile(uow)
                self.delivery.reconcile(uow)                                    # a second pass changes nothing
        self.assertEqual(self.row(first_id)['state'], 'uncertain')              # kept as the record of what happened
        uow = NS(connection=self.conn)
        self.assertEqual(self.attention.state(uow, 'first')['reminder_sequence'], first['sequence'] + 1)
        following = [dict(row) for row in self.conn.execute(
            "SELECT id,state,due_at FROM attention_reminders WHERE agent_id='first' AND sequence>?", (first['sequence'],))]
        # The next board occurrence follows its normal three-minute interval.
        self.assertEqual([(row['state'], row['due_at']) for row in following],
                         [('pending', '2026-11-09T12:05:00.000000Z')])
        # A confirmation of the first one that arrives late is recorded and moves nothing.
        self.conn.execute("UPDATE native_inputs SET state='submitted',settled_at=? WHERE source_key=?",
                          (NOW, 'attention:' + first_id))
        self.delivery._now = lambda: '2026-11-09T12:05:00.000000Z'
        outcome[0] = 'submitted'
        self.delivery.send_due({'agent_id': 'first'})
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(sent[1], sent[0])
        self.assertEqual(self.row(first_id)['state'], 'submitted')
        self.assertEqual(self.row(following[0]['id'])['state'], 'submitted')
        self.assertEqual(self.attention.state(uow, 'first')['reminder_sequence'], first['sequence'] + 2)

    def test_a_claim_whose_receipt_is_missing_settles_nothing(self):
        # The begin writes a receipt file and the settle reads it back. A receipt that is gone (or a claim that never
        # had one) settles nothing and leaves the transaction alone; it is not an error.
        self.agent('first')
        self.conn.execute('CREATE TABLE agent_profiles(agent_id TEXT PRIMARY KEY, status TEXT)')
        self.conn.execute("INSERT INTO agent_profiles VALUES('first', 'active')")
        claim = {'id': str(uuid4()), 'claim_token': str(uuid4()), 'claim_consumer_id': 'session-first'}
        self.conn.execute(
            "INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,state,"
            "claim_token,claim_consumer_id,claim_binding_generation,claim_expires_at,created_at,updated_at) "
            "VALUES(?,?,'board_normal',1,1,?,?,'claimed',?,?,1,?,?,?)",
            (claim['id'], 'first', EARLIER, EARLIER, claim['claim_token'], 'session-first', EARLIER, EARLIER, EARLIER))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = InstancePaths(Path(directory.name) / 'instance', {})
        paths.agent_workspace('first').mkdir(parents=True)
        self.runtime.paths = paths
        self.assertFalse(self.delivery.hook_settle('first', 'reg-first', claim))

    def test_clock_poll_does_not_write_unchanged_values_but_records_real_events(self):
        self.agent('first')
        uow = NS(connection=self.conn)
        first = clock_advice(uow, 'first', self.attention, NOW)
        before = self.conn.total_changes
        again = clock_advice(uow, 'first', self.attention, NOW)
        self.assertEqual(again, first)
        self.assertEqual(self.conn.total_changes, before)
        event = clock_advice(uow, 'first', self.attention, NOW, event='agent_activity', event_at=NOW)
        self.assertGreater(self.conn.total_changes, before)
        self.assertEqual(self.attention.state(uow, 'first')['last_agent_activity_at'], NOW)
        before = self.conn.total_changes
        self.assertEqual(clock_advice(uow, 'first', self.attention, NOW,
                                     event='agent_activity', event_at=NOW), event)
        self.assertEqual(self.conn.total_changes, before)
        delivered = clock_advice(uow, 'first', self.attention, NOW,
                                 event='delivered', delivered_kind='board_normal')
        self.assertEqual(delivered['reminder_sequence'], first['reminder_sequence'] + 1)
        self.assertEqual(self.attention.state(uow, 'first')['board_due_at'], delivered['board_due_at'])

    def test_legacy_focus_pointer_does_not_suppress_board_reminders(self):
        self.agent('first')
        legacy = json.dumps({'type': 'task', 'id': 'old-task'})
        self.conn.execute("UPDATE agent_attention SET focus_json=?,board_mode='reassess' WHERE agent_id='first'", (legacy,))
        uow = NS(connection=self.conn)
        advice = clock_advice(uow, 'first', self.attention, NOW)
        self.assertEqual((advice['kind'], advice['board_mode']), ('board_normal', 'normal'))
        self.assertEqual(advice['board_due_at'], '2026-11-09T12:03:00.000000Z')
        self.attention.board_mode.assert_called_once_with(uow, 'first')
        self.assertEqual(tuple(self.conn.execute("SELECT focus_json,focus_generation FROM agent_attention WHERE agent_id='first'").fetchone()),
                         (legacy, 1))
        with patch('qorqut.agents.attention.enrolled_board', return_value=True):
            self.delivery.reconcile_board(uow, 'first', NOW)
        kinds = [row[0] for row in self.conn.execute("SELECT kind FROM attention_reminders WHERE agent_id='first'")]
        self.assertEqual(kinds, ['board_normal'])







    def test_a_parked_board_reminder_never_requests_a_wake(self):
        self.agent('first')
        uow = NS(connection=self.conn)
        for kind in ('board_reassess', 'board_normal'):
            self.conn.execute("INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,"
                "state,created_at,updated_at) VALUES(?,'first',?,1,0,?,?,'pending',?,?)", (kind, kind, EARLIER, EARLIER, EARLIER, EARLIER))
            advice = {'chat_eligible': True, 'kind': kind, 'due_at': EARLIER, 'reminder_sequence': 0}
            with self.subTest(kind=kind), patch('qorqut.agents.attention_delivery.clock_advice', return_value=advice):
                self.assertEqual(self.delivery._due_for_chat(uow, 'first', NOW), kind != 'board_reassess')




class NoticeVisibilityTests(unittest.TestCase):
    def test_visible_notices_are_not_filtered_by_a_legacy_focus_pointer(self):
        from qorqut.native_chat.nudges import HostVisibility
        attention = NS(state=Mock(return_value={'focus_json': {'type': 'task', 'id': 'old-task'}}),
                       related_event=Mock(return_value=False))
        ctx = NS(project_id=None)
        inbox = NS(
            resolver=NS(runtime_context=lambda principal: principal),
            context=lambda *_: ctx,
            app=NS(registry=NS(get=lambda _name: object()),
                   policy=NS(resolve=lambda *_: NS(mode='allow')),
                   ordubashy_attention=attention),
            event_visible=Mock(side_effect=lambda _ctx, row, _uow: row['id'] == 1),
        )
        events = [
            {'id': 1, 'project_id': None, 'source_type': 'tasks', 'source_id': 'visible', 'event_type': 'updated',
             'visibility_json': '{}'},
            {'id': 2, 'project_id': None, 'source_type': 'documents', 'source_id': 'hidden', 'event_type': 'updated',
             'visibility_json': '{}'},
        ]
        self.assertEqual(HostVisibility(inbox).authorized(NS(), str(uuid4()), events), {1})
        attention.state.assert_not_called()
        attention.related_event.assert_not_called()


class TodoSummaryTests(unittest.TestCase):
    invoke = sources.SignoffSourceTests.invoke

    def setUp(self):
        sources.SignoffSourceTests.setUp(self)
        registry = OperationRegistry(self.registry.entries())
        for descriptor in self.registry.installed():
            registry.register(descriptor)
        self.app.registry = registry
        self.board = Attention(NS(application=self.app, focus=NS(inbox=NS()))).register()
        registry.freeze()
        coordinator, self.worker = new_id(), new_id()
        agent = replace(self.ctx, principal=Principal(coordinator, 'agent'), source='mcp', profile_revision=1)
        self.policy.context_for = lambda identity, **_: agent if identity == coordinator else self.ctx
        with self.db.transaction() as uow:
            for identity, role in ((coordinator, 'ordubashy'), (self.worker, 'session')):
                uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': role})
                uow.repository('agent_profiles', project_id=None).insert({'agent_id': identity, 'principal_id': identity,
                    'name': role, 'workspace': role, 'profile_json': {'status': 'active', 'role': {'id': role},
                        'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute("UPDATE installation SET management_coordinator_id=?", (coordinator,))
            uow.repository('principals').insert({'id': 'retained', 'kind': 'agent', 'display_name': 'Former worker'})
            workers = [self.worker, self.owner, 'missing']
            uow.connection.execute("UPDATE tasks SET worker_ids_json=? WHERE project_id IS NULL", (json.dumps(workers),))
            uow.connection.execute("UPDATE tasks SET worker_ids_json=? WHERE project_id=?", (json.dumps([*workers, 'retained']), self.project))
            uow.repository('tasks', project_id=None).insert({'id': 'later', 'title': 'Later', 'status': 'waiting',
                'worker_ids_json': ['off-page'], 'created_by': self.owner})
            uow.connection.execute('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) '
                                   'SELECT id,?,project_id,id,created_at,created_at FROM tasks', (coordinator,))

    def test_worker_lookups_are_shared_only_on_the_selected_summary_page(self):
        request = sources.SignoffSourceTests.create(self)['signoff']
        args = {'scope': 'global', 'projection': 'summary', 'limit': 2}
        with self.db.read() as uow:
            statements = []
            uow.connection.set_trace_callback(statements.append)
            try:
                first = self.board.read(self.ctx, args, uow)
            finally:
                uow.connection.set_trace_callback(None)
        tasks = [item['task'] for item in first['items']]
        self.assertEqual([task['id'] for task in tasks], ['work', 'project-work'])
        self.assertEqual(tasks[0]['status'], 'needs_input')
        self.assertEqual(tasks[0]['input_requests'][0]['id'], request['id'])
        self.assertTrue(all(task['user_needed'] for task in tasks))
        self.assertEqual([worker['id'] for worker in tasks[0]['workers']], [self.worker, self.owner])
        self.assertEqual(tasks[1]['workers'], [*tasks[0]['workers'],
            {'id': 'retained', 'kind': 'agent', 'display_name': 'Former worker', 'is_owner': False}])
        for table, identity, count in (('principals', self.worker, 1), ('agent_profiles', self.worker, 1),
                                       ('principals', 'missing', 1), ('agent_profiles', 'retained', 1),
                                       ('principals', 'off-page', 0)):
            self.assertEqual(sum(f'FROM "{table}"' in sql and identity in sql for sql in statements), count)
        # Compare the whole result, including the cursor, with projecting each row independently.
        with patch.object(self.board, 'task_summary', lambda task, uow, *_: Attention.task_summary(task, uow)):
            self.assertEqual(self.invoke('todo_get', args), first)
        second = self.invoke('attention_get', {**args, 'cursor': first['next_cursor']})
        self.assertEqual([item['task']['id'] for item in second['items']], ['later'])
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE principals SET display_name='Renamed' WHERE id=?", (self.worker,))
        fresh = self.invoke('todo_get', args)
        self.assertEqual(fresh['items'][0]['task']['workers'][0]['display_name'], 'Renamed')

    def test_unassigned_tasks_do_not_inherit_workers(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET worker_ids_json='[]' WHERE id='later'")
        last = self.invoke('todo_get', {'projection': 'summary'})['items'][-1]['task']
        self.assertEqual((last['worker_ids'], last['workers'], last['user_needed']), ([], [], False))

    def test_legacy_queue_rank_is_ignored_when_ordering(self):
        with self.db.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET fields_json=? WHERE id='project-work'",
                                   (json.dumps({'$task': {'queue_rank': -5}}),))
        items = self.invoke('attention_get', {'projection': 'summary'})['items']
        self.assertEqual([item['task']['id'] for item in items], ['work', 'project-work', 'later'])

    def test_detail_and_unreadable_tasks_do_not_load_summary_workers(self):
        with patch('qorqut.agents.attention.People') as people:
            detail = self.invoke('attention_get', {'projection': 'detail', 'limit': 1})
            self.assertEqual(len(detail['items']), 1)
            self.assertEqual(len(self.invoke('todo_get', {})['items']), 3)
            self.policy.modes['tasks_get'] = 'deny'
            self.assertEqual(self.invoke('todo_get', {'projection': 'summary'})['items'], [])
            people.assert_not_called()
            projection = self.app.registry.get('attention_get').input_schema['properties']['projection']['enum']
            self.assertEqual(tuple(projection), ('detail', 'summary'))


class TodoReceiptTests(unittest.TestCase):
    def setUp(self):
        self.database = Database()
        self.addCleanup(self.database.connection.close)
        self.uow = NS(connection=self.database.connection)
        self.ctx = NS(principal_id='owner', principal_kind='owner')
        self.runtime = NS(application=NS(), focus=NS(inbox=NS()), database=self.database)
        self.attention = Attention(self.runtime)
        self.attention.clock = lambda: datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
        self.attention.context = lambda ctx, args, uow: (ctx, 'board')
        self.attention.alias_authorize = Mock()
        self.attention.read = Mock(side_effect=AssertionError('full board read inside mutation'))
        # The board's agent is already the Task's recorded worker, so adding writes the entry and nothing on the Task.
        self.task = {'created_at': EARLIER, 'revision': 3, 'worker_ids': ['board'], 'archived': False}
        self.attention.board_task = Mock(return_value=self.task)
        self.ref = {'type': 'task', 'id': 'selected', 'project_id': None}
        self.addCleanup(patch.stopall)
        self.event = patch('qorqut.agents.attention.emit_event').start()

    def apply(self, name='todo_add', **extra):
        return self.attention.apply(self.ctx, NS(operation_name=name, arguments={'task': self.ref, **extra}), self.uow)

    def test_large_board_add_and_duplicate_only_return_selected_membership(self):
        for index in range(60):
            self.uow.connection.execute('INSERT INTO attention_memberships(id,agent_id,task_id,task_created_at,created_at) '
                'VALUES(?,\'board\',?,?,?)', (str(index), f'unrelated-{index}', EARLIER, EARLIER))
        result = self.apply()
        self.assertEqual(set(result), {'agent_id', 'membership_id', 'membership_revision', 'task', 'revision'})
        self.assertEqual(result['task'], self.ref)
        self.assertEqual(result['revision'], 1)
        self.assertEqual(result['membership_revision'], 1)
        self.assertEqual(self.apply('attention_add'), result)
        self.assertEqual(self.uow.connection.execute('SELECT count(*) FROM attention_membership_events').fetchone()[0], 1)
        self.event.assert_called_once()
        self.assertTrue(all(call.args[2] == self.ref for call in self.attention.board_task.call_args_list))
        self.attention.read.assert_not_called()

    def test_expected_revision_and_task_authorization_remain_enforced(self):
        self.apply()
        with self.assertRaises(DomainError) as raised:
            self.apply(expected_revision=0)
        self.assertEqual(raised.exception.code, 'revision_conflict')
        self.attention.board_task.side_effect = DomainError('forbidden', 'Task is unavailable')
        with self.assertRaises(DomainError) as raised:
            self.apply()
        self.assertEqual(raised.exception.code, 'forbidden')
        self.event.assert_called_once()

    def test_agent_guidance_is_preserved_without_loading_the_board(self):
        self.ctx = NS(principal_kind='agent', principal_id='board')
        instructions = NS(render=Mock(side_effect=lambda name: name + '\n'))
        self.runtime.resolver = NS(require_agentic_view=lambda: NS(runtime_instructions=lambda: instructions))
        result = self.apply()
        self.assertNotIn('agent_hint', result)
        instructions.render.assert_not_called()
        self.task['worker_ids'] = []
        hint = self.attention.mutation_hint(self.ctx, {'task': self.ref}, 'todo_add')
        self.assertIn('attention-board-transition', hint)
        self.assertIn('attention-next-actor', hint)
        self.attention.read.assert_not_called()

    def test_advisory_reads_current_authorized_task_and_skips_owner_calls(self):
        self.assertIsNone(self.attention.mutation_hint(self.ctx, {}, 'todo_add'))
        self.ctx = NS(principal_kind='agent', principal_id='board')
        self.attention.board_task.side_effect = DomainError('forbidden', 'Task no longer available')
        with self.assertRaises(DomainError):
            self.attention.mutation_hint(self.ctx, {'task': self.ref}, 'todo_add')
        # No resolver exists in this fixture: denied task reads precede rendering.


if __name__ == '__main__':
    unittest.main()
