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
from qorqut.agents.attention_delivery import AttentionRuntime, HookClaims, clock_advice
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
        self.conn.execute('INSERT INTO agent_attention(agent_id,focus_json,focus_generation,focus_started_at,updated_at) '
                          'VALUES(?,?,1,?,?)', (agent, json.dumps({'type': 'task', 'id': 'task'}), EARLIER, EARLIER))
        self.conn.execute('INSERT INTO native_session_owners VALUES(?,?,1)', (agent, 'session-' + agent))
        self.conn.execute('INSERT INTO agent_activity VALUES(?,?,?)', (agent, 'session-' + agent, 'reg-' + agent))

    def expired(self, agent, sequence, begun=False):
        identifier = f'{agent}-{sequence}'
        self.conn.execute('INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,'
            'state,route,claim_token,claim_consumer_id,claim_binding_generation,claim_expires_at,emission_started_at,'
            'created_at,updated_at) VALUES(?,?,\'focus\',1,?,?,?,\'claimed\',\'hook\',?,?,1,?,?,?,?)',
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

        def render(*_):
            # This is a separate connection to the same real SQLite database.
            # Before the fix, the reminder claim still held its writer lock.
            with closing(sqlite3.connect(path, timeout=.05)) as other:
                other.execute("INSERT INTO independent_write VALUES ('unblocked')")
                other.commit()
            return 'Current task reminder'
        self.delivery._text = render

    def test_hook_rendering_does_not_hold_database_writer(self):
        self.agent('first')
        self.independent_writer_renderer()
        claim = self.delivery.hook_claim('first', 'reg-first', 'session-first')
        self.assertEqual(claim['text'], 'Current task reminder')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM independent_write').fetchone()[0], 1)

    def test_claim_invalidated_during_render_cannot_begin_emission(self):
        self.agent('first')
        def render(*_):
            self.conn.execute("UPDATE attention_reminders SET state='cancelled' WHERE agent_id='first'")
            return 'Superseded reminder'
        self.delivery._text = render
        claim = self.delivery.hook_claim('first', 'reg-first', 'session-first')
        self.assertFalse(self.delivery.hook_begin('first', 'reg-first', claim))

    def test_chat_rendering_does_not_hold_database_writer(self):
        self.agent('first')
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
        advice = {'chat_eligible': True, 'kind': 'focus', 'due_at': EARLIER, 'reminder_sequence': 1}
        with patch('qorqut.agents.attention_delivery.clock_advice', return_value=advice), \
                patch('qorqut.native_chat.store.waiting_inputs', return_value=[]), \
                patch('qorqut.native_chat.store.live_session', return_value=session), \
                patch('qorqut.native_chat.store.input_by_key', return_value=None):
            self.delivery.send_due({'agent_id': 'first'})
        self.assertEqual(self.conn.execute('SELECT count(*) FROM independent_write').fetchone()[0], 1)
        chat.arbiter.admit_nudge.assert_called_once()

    def test_hook_only_reconciles_requesting_board_and_its_expired_claims(self):
        self.agent('requesting')
        self.expired('requesting', 10)
        self.expired('requesting', 11, begun=True)
        for index in range(60):
            agent = f'unrelated-{index}'
            self.agent(agent)
            self.expired(agent, 10)
            self.expired(agent, 11, begun=True)
        before = [dict(row) for row in self.conn.execute("SELECT * FROM agent_attention WHERE agent_id<>'requesting'")]
        claim = self.delivery.hook_claim('requesting', 'reg-requesting', 'session-requesting')
        self.assertEqual(claim['text'], 'Current task reminder')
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
        self.conn.execute('UPDATE agent_attention SET focus_json=NULL,focus_generation=2,focus_started_at=NULL')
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
        self.conn.execute('UPDATE agent_attention SET focus_json=NULL,focus_generation=2,focus_started_at=NULL')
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
        self.conn.execute("UPDATE agent_attention SET work_task_json=? WHERE agent_id='first'", (work,))
        self.conn.execute("UPDATE agent_attention SET work_task_json=? WHERE agent_id='second'",
                          (json.dumps({'type': 'task', 'id': 'one', 'project_id': 'other'}),))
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
        self.assertEqual((first['focus_json'], first['work_task_json']), (None, None))     # its focus was on that project
        self.assertIsNotNone(second['focus_json'])                                         # a focus elsewhere is kept
        self.assertTrue(all(state['revision'] > before[state['agent_id']] for state in (first, second)))
        self.assertIsNotNone(self.conn.execute("SELECT detached_at FROM attention_workflows WHERE run_id='run'").fetchone()[0])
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
        self.assertIsNone(self.conn.execute("SELECT focus_due_at FROM agent_attention WHERE agent_id='first'").fetchone()[0])

    def test_begun_expired_claim_settles_exactly_once_from_durable_receipt(self):
        self.agent('first')
        claim = self.delivery.hook_claim('first', 'reg-first', 'session-first')
        delivered = Mock()
        claims = HookClaims(lambda *_: True, delivered)
        with self.database.transaction() as uow:
            self.assertTrue(claims.begin(uow, claim, NOW))
            claims.recover_expired(uow, '2026-11-09T12:02:00Z', agent_id='first')
            receipt = {**claim, 'delivered_at': NOW}
            self.assertFalse(claims.settle(uow, {**receipt, 'claim_token': 'different'}, '2026-11-09T12:03:00Z'))
            self.assertTrue(claims.settle(uow, receipt, '2026-11-09T12:03:00Z'))
            self.assertTrue(claims.settle(uow, receipt, '2026-11-09T12:04:00Z'))
        delivered.assert_called_once()

    def test_an_unconfirmed_reminder_counts_as_not_sent_and_is_sent_again(self):
        # A reminder handed to a session that ended before confirming it stays uncertain. It used to keep its place
        # for ever, so no later reminder was recorded until the focus changed.
        self.agent('first')
        claim = self.delivery.hook_claim('first', 'reg-first', 'session-first')
        self.assertTrue(self.delivery.hook_begin('first', 'reg-first', claim))
        first = self.row(claim['id'])
        self.delivery._now = lambda: '2026-11-09T12:02:00.000000Z'              # the claim expired a minute ago
        with patch('qorqut.agents.attention.enrolled_boards', return_value=['first']):
            with self.database.transaction() as uow:
                self.delivery.reconcile(uow)
                self.delivery.reconcile(uow)                                    # a second pass changes nothing
        self.assertEqual(self.row(claim['id'])['state'], 'uncertain')            # kept as the record of what happened
        uow = NS(connection=self.conn)
        self.assertEqual(self.attention.state(uow, 'first')['reminder_sequence'], first['sequence'] + 1)
        following = [dict(row) for row in self.conn.execute(
            "SELECT state,due_at FROM attention_reminders WHERE agent_id='first' AND sequence>?", (first['sequence'],))]
        # Still owed from the same moment, so it goes out at the next opportunity rather than an interval later.
        self.assertEqual(following, [{'state': 'pending', 'due_at': first['due_at']}])
        again = self.delivery.hook_claim('first', 'reg-first', 'session-first')
        self.assertEqual(again['text'], 'Current task reminder')
        self.assertNotEqual(again['id'], claim['id'])
        # A confirmation of the first one that arrives late is recorded and moves nothing.
        self.assertTrue(self.delivery.hooks.settle(uow, {**claim, 'delivered_at': NOW}, '2026-11-09T12:03:00.000000Z'))
        self.assertEqual(self.row(claim['id'])['state'], 'submitted')
        self.assertEqual(self.attention.state(uow, 'first')['reminder_sequence'], first['sequence'] + 1)
        self.assertEqual(self.row(again['id'])['state'], 'claimed')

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
            "VALUES(?,?,'focus',1,1,?,?,'claimed',?,?,1,?,?,?)",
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
                                 event='delivered', delivered_kind='focus')
        self.assertEqual(delivered['reminder_sequence'], first['reminder_sequence'] + 1)
        self.assertEqual(self.attention.state(uow, 'first')['focus_due_at'], delivered['focus_due_at'])

    def test_board_mode_is_derived_only_for_an_unfocused_board(self):
        # Deriving the mode authorizes and reads every Task on the board. A Focused board's clock takes nothing from
        # it, so it is not derived; the mode stored meanwhile may be out of date, and leaving focus must not trust it.
        self.agent('first')
        self.conn.execute("UPDATE agent_attention SET board_mode='reassess' WHERE agent_id='first'")
        uow = NS(connection=self.conn)
        focused = clock_advice(uow, 'first', self.attention, NOW)
        self.assertEqual((focused['kind'], focused['board_due_at']), ('focus', None))
        self.attention.board_mode.assert_not_called()
        self.assertEqual(self.attention.state(uow, 'first')['board_mode'], 'reassess')
        self.conn.execute("UPDATE agent_attention SET focus_json=NULL,focus_generation=2,focus_started_at=NULL "
                          "WHERE agent_id='first'")
        unfocused = clock_advice(uow, 'first', self.attention, NOW)
        self.attention.board_mode.assert_called_once_with(uow, 'first')
        self.assertEqual((unfocused['kind'], unfocused['board_mode']), ('board_normal', 'normal'))
        self.assertEqual(unfocused['board_due_at'], '2026-11-09T12:03:00.000000Z')   # armed from now, in the real mode
        self.assertEqual(self.attention.state(uow, 'first')['board_mode'], 'normal')

    def test_claim_checks_the_deadline_before_establishing_authority(self):
        # Both must hold for a claim. The deadline is a few reads; authority resolves policy and reads the Task.
        self.agent('first')
        self.attention.reminder_eligible = Mock(return_value=True)
        uow = NS(connection=self.conn)
        self.delivery.reconcile_board(uow, 'first', NOW)
        row = self.conn.execute("SELECT * FROM attention_reminders WHERE agent_id='first'").fetchone()
        self.assertFalse(self.delivery._hook_eligible(uow, row, 'session-first', 1, '2026-11-09T11:04:00.000000Z'))
        self.attention.reminder_eligible.assert_not_called()
        self.assertTrue(self.delivery._hook_eligible(uow, row, 'session-first', 1, NOW))
        self.attention.reminder_eligible.assert_called_once()
        self.attention.reminder_eligible.return_value = False
        self.assertFalse(self.delivery._hook_eligible(uow, row, 'session-first', 1, NOW))
        with patch('qorqut.agents.attention.enrolled_board', return_value=False):
            before = self.conn.total_changes
            self.assertFalse(self.delivery._hook_eligible(uow, row, 'session-first', 1, NOW))
            self.assertEqual(self.conn.total_changes, before)       # a board that is gone has no clock to advance

    def test_a_task_written_as_paused_clears_a_plain_focus_on_it(self):
        task = {'type': 'task', 'id': 'one', 'project_id': 'acme'}
        for agent in ('first', 'second', 'third'):
            self.agent(agent)
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='first'",
                          (json.dumps(task), json.dumps(task)))
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='second'",
                          (json.dumps({'type': 'workflow', 'id': 'run', 'project_id': None}), json.dumps(task)))
        other = json.dumps({'type': 'task', 'id': 'two', 'project_id': 'acme'})
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='third'", (other, other))
        row = {'id': 'one', 'project_id': 'acme', 'created_at': EARLIER, 'worker_ids_json': '[]', 'archived': 0}
        uow = NS(connection=self.conn)
        focus = lambda agent: self.attention.state(uow, agent)['focus_json']
        with self.database.transaction() as uow:
            self.attention.follow_task(uow, None, {'row': {**row, 'status': 'working'}}, 'first')
        self.assertEqual(focus('first'), task)                           # a Task being worked keeps its focus
        for status in ('waiting', 'blocked', 'needs_input'):
            self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='first'",
                              (json.dumps(task), json.dumps(task)))
            with self.database.transaction() as uow:
                self.attention.follow_task(uow, None, {'row': {**row, 'status': status}}, 'first')
            self.assertIsNone(focus('first'), status)
        self.assertEqual(focus('second')['type'], 'workflow')            # a workflow focus keeps its own rules
        self.assertEqual(focus('third')['id'], 'two')                    # a focus on another Task is untouched

    def test_a_task_needing_input_cannot_take_a_plain_task_focus(self):
        task = {'type': 'task', 'id': 'one', 'project_id': 'acme'}
        self.agent('first')
        attention = self.attention
        ctx = NS(principal_kind='agent', principal_id='first')
        attention.context = lambda *_: (ctx, 'first')
        stored = {'created_at': EARLIER, 'archived': False, 'status': 'working'}
        attention.board_task = lambda *_a, **_k: stored
        attention.task_membership = lambda *_: {'task_created_at': EARLIER}
        attention.board_context = Mock()
        attention.resolve = Mock()
        patch('qorqut.agents.attention.configured_ordubashy', return_value='coordinator').start()
        uow = NS(connection=self.conn)
        validate = lambda focus: attention.validate('attention_focus_set', ctx, {'focus': focus, 'task': task}, uow)
        validate(task)                                                   # a Task being worked takes focus
        for status in ('blocked', 'waiting'):
            stored['status'] = status
            validate(task)
        stored['status'] = 'needs_input'
        for requests, message in (
                ([], 'This Task needs input: it waits for the owner\'s answer on a request you cannot read. '
                     'It can be worked on again when that is answered.'),
                ([{'title': 'Choose a date'}], 'This Task needs input: it waits for the owner\'s answer on "Choose a date". '
                                              'It can be worked on again when that is answered.'),
                ([{'title': 'Choose a date'}, {'title': 'Confirm details'}, {'unavailable': True}],
                 'This Task needs input: it waits for the owner\'s answer on "Choose a date" and 2 more. '
                 'It can be worked on again when that is answered.'),
                ([{'unavailable': True}], 'This Task needs input: it waits for the owner\'s answer on a request you cannot read. '
                                          'It can be worked on again when that is answered.')):
            stored['input_requests'] = requests
            with self.assertRaises(DomainError) as raised:
                validate(task)
            self.assertEqual(raised.exception.code, 'validation_error')
            self.assertEqual(str(raised.exception), message)

    def test_focus_tools_offer_optional_revision_and_explain_their_behavior(self):
        descriptors = {}
        self.runtime.application.registry = NS(register=lambda desc: descriptors.update({desc.name: desc}),
                                               get=lambda name: descriptors[name])
        self.runtime.application.signoffs = None
        self.attention.register()
        for name in ('attention_focus_set', 'attention_focus_clear'):
            self.assertNotIn('expected_revision', descriptors[name].input_schema['required'])
        self.assertEqual(descriptors['attention_focus_set'].description,
            'Point your todo_focus at the Task you are working on: pass the same Task reference as focus and task. '
            'An open, waiting or blocked Task is marked working in the same write; a Task that needs input cannot take a '
            'focus until its request is answered. expected_revision is optional: when given, the call is refused only if '
            'your own todo_focus changed since that revision.')
        self.assertEqual(descriptors['attention_focus_clear'].description,
            'Clear your todo_focus. expected_revision is optional: when given, the call is refused only if your own '
            'todo_focus changed since that revision.')

    def test_focus_revisions_track_pointer_changes_not_unrelated_board_writes(self):
        self.agent('first')
        self.conn.execute("UPDATE agent_attention SET focus_json=NULL,focus_generation=0 WHERE agent_id='first'")
        task = {'type': 'task', 'id': 'one', 'project_id': None}
        stored = {'created_at': EARLIER, 'archived': False, 'status': 'working'}
        ctx = NS(principal_kind='agent', principal_id='first')
        attention = self.attention
        attention.context = lambda *_: (ctx, 'first')
        attention.board_task = lambda *_a, **_k: stored
        attention.task_membership = lambda *_: {'task_created_at': EARLIER}
        attention.board_context = Mock()
        attention.resolve = Mock()
        attention.start_work = Mock()
        uow = NS(connection=self.conn)
        attention.read = lambda *_: attention.state(uow, 'first')
        patch('qorqut.agents.attention.configured_ordubashy', return_value='coordinator').start()
        patch('qorqut.agents.attention.board_agent', return_value=True).start()
        def apply(operation, **args):
            return attention.apply(ctx, NS(operation_name=operation, arguments=args), uow)
        first = apply('attention_focus_set', focus=task, task=task)
        self.assertEqual(first['focus_revision'], first['revision'])
        read_revision = first['revision']
        other = {'id': 'other', 'project_id': None, 'created_at': EARLIER, 'archived': 0, 'status': 'open'}
        attention.follow_task(uow, {'row': {**other, 'worker_ids_json': '[]'}},
                              {'row': {**other, 'worker_ids_json': '["first"]'}}, 'second')
        same = apply('attention_focus_set', focus=task, task=task, intent='Continue', expected_revision=read_revision)
        self.assertGreater(same['revision'], read_revision)
        self.assertEqual(same['focus_revision'], read_revision)
        cleared = apply('attention_focus_clear', expected_revision=read_revision)
        self.assertEqual(cleared['focus_revision'], cleared['revision'])
        with self.assertRaises(DomainError) as raised:
            apply('attention_focus_set', focus=task, task=task, expected_revision=read_revision)
        self.assertEqual(raised.exception.code, 'revision_conflict')
        self.assertEqual(str(raised.exception), 'Your todo_focus changed since you last read your Todo; reread it')
        self.assertEqual(raised.exception.to_dict()['current_revision'], cleared['revision'])
        apply('attention_focus_set', focus=task, task=task)
        apply('attention_focus_clear')

    def test_a_pause_clears_focus_and_invalidates_a_stale_focus_write(self):
        self.agent('first')
        task = {'type': 'task', 'id': 'one', 'project_id': None}
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=?,revision=7 WHERE agent_id='first'",
                          (json.dumps(task), json.dumps(task)))
        uow = NS(connection=self.conn)
        row = {'id': 'one', 'project_id': None, 'created_at': EARLIER, 'worker_ids_json': '[]',
               'archived': 0, 'status': 'waiting'}
        self.attention.follow_task(uow, None, {'row': row}, 'second')
        state = self.attention.state(uow, 'first')
        self.assertIsNone(state['focus_json'])
        self.assertEqual(state['focus_revision'], state['revision'])
        ctx = NS(principal_kind='agent', principal_id='first')
        self.attention.context = lambda *_: (ctx, 'first')
        with self.assertRaises(DomainError) as raised:
            self.attention.validate('attention_focus_set', ctx, {'focus': task, 'task': task, 'expected_revision': 7}, uow)
        self.assertEqual(raised.exception.code, 'revision_conflict')

    def test_focusing_open_waiting_or_blocked_marks_only_status_working(self):
        ref = {'type': 'task', 'id': 'one', 'project_id': None}
        uow = NS(connection=self.conn)
        ctx = NS(principal_kind='agent', principal_id='first')
        for status in ('open', 'waiting', 'blocked'):
            with self.subTest(status=status):
                stored = {'status': status, 'revision': 3, 'snoozed_until': 'later', 'due': 'later', 'blocked_by': ['other']}
                self.attention.task = Mock(return_value=stored)
                self.attention.write_task = Mock()
                self.attention.start_work(ctx, uow, ref)
                self.attention.write_task.assert_called_once_with(ctx, uow, ref, 3, {'status': 'working'})

    def test_a_parked_board_reminder_never_requests_a_wake(self):
        self.agent('first')
        uow = NS(connection=self.conn)
        for kind in ('board_reassess', 'board_normal', 'focus'):
            self.conn.execute("INSERT INTO attention_reminders(id,agent_id,kind,focus_generation,sequence,due_at,not_before,"
                "state,created_at,updated_at) VALUES(?,'first',?,1,0,?,?,'pending',?,?)", (kind, kind, EARLIER, EARLIER, EARLIER, EARLIER))
            advice = {'chat_eligible': True, 'kind': kind, 'due_at': EARLIER, 'reminder_sequence': 0}
            with self.subTest(kind=kind), patch('qorqut.agents.attention_delivery.clock_advice', return_value=advice):
                self.assertEqual(self.delivery._due_for_chat(uow, 'first', NOW), kind != 'board_reassess')

    def test_a_manager_clears_a_boards_stale_focus_but_never_sets_it(self):
        self.agent('first')
        attention = self.attention
        manager = NS(principal_kind='agent', principal_id='coordinator')
        attention.context = lambda *_: (manager, 'first')
        uow = NS(connection=self.conn)
        task = {'type': 'task', 'id': 'task', 'project_id': None}
        # The focus stays the board agent's own declaration; a manager only lifts one a stopped worker left behind.
        for operation, arguments in (('attention_focus_set', {'focus': task, 'task': task}),
                                     ('attention_workflow_update', {'run_id': 'run', 'state': 'ready'})):
            with self.assertRaises(DomainError) as raised:
                attention.validate(operation, manager, arguments, uow)
            self.assertEqual(raised.exception.code, 'forbidden')
        attention.validate('attention_focus_clear', manager, {}, uow)
        attention.read = Mock(return_value={})                          # the returned board is not what is tested
        attention.apply(manager, NS(operation_name='attention_focus_clear', arguments={}), uow)
        self.assertIsNone(self.conn.execute("SELECT focus_json FROM agent_attention WHERE agent_id='first'").fetchone()[0])

    def test_a_snoozed_focused_task_holds_its_focus_reminder(self):
        task = {'type': 'task', 'id': 'task', 'project_id': None}
        self.agent('first')
        self.conn.execute("UPDATE agent_attention SET focus_json=?,work_task_json=? WHERE agent_id='first'",
                          (json.dumps(task), json.dumps(task)))
        self.conn.execute('ALTER TABLE native_session_owners ADD COLUMN desired_state TEXT')
        self.conn.execute('ALTER TABLE native_session_owners ADD COLUMN binding_json TEXT')
        self.conn.execute("UPDATE native_session_owners SET binding_json=? WHERE agent_id='first'", (json.dumps(
            {'registration_id': 'reg-first', 'agent_id': 'first', 'session_id': 'session-first', 'workspace': 'w'}),))
        registration = {'principal_id': 'first', 'workspace': 'w'}
        uow = NS(connection=self.conn, repository=lambda _name: NS(get=lambda _id: registration))
        attention = self.attention
        attention.clock = lambda: datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
        attention.inbox.resolver = NS(runtime_context=lambda principal: principal)
        attention.inbox.context = lambda ctx, _uow: NS(principal=ctx)
        attention.inbox.session_owner = lambda *_: None
        self.runtime.application.registry = NS(get=lambda name: name)
        self.runtime.application.policy = NS(resolve=lambda *_: NS(mode='allow'))
        attention.board_context = Mock()
        attention.resolve = Mock()
        work = {'snoozed_until': None}
        attention.authorized_task = Mock(side_effect=lambda *_: {'task': work})
        patch('qorqut.agents.attention.configured_ordubashy', return_value='coordinator').start()
        patch('qorqut.agents.attention.replace', side_effect=lambda ctx, **_: ctx).start()
        patch('qorqut.agents.attention.Principal', side_effect=lambda *args: args).start()
        eligible = lambda kind='focus': Attention.reminder_eligible(attention, uow, 'first', consumer_id='session-first',
            binding_generation=1, focus_generation=1, kind=kind)
        self.assertTrue(eligible())
        work['snoozed_until'] = '2026-11-09T13:00:00.000000Z'
        self.assertFalse(eligible())                                     # held until the snooze ends
        work['snoozed_until'] = '2026-11-09T11:59:00.000000Z'
        self.assertTrue(eligible())                                      # an expired snooze no longer holds it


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

    def test_no_summary_lookups_for_focus_detail_or_unreadable_tasks(self):
        with patch('qorqut.agents.attention.People') as people:
            self.assertEqual(self.invoke('attention_get', {'projection': 'focus'})['items'], [])
            self.assertEqual(len(self.invoke('todo_get', {})['items']), 3)
            self.policy.modes['tasks_get'] = 'deny'
            self.assertEqual(self.invoke('todo_get', {'projection': 'summary'})['items'], [])
            people.assert_not_called()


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
