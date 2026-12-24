"""Naming a worker as a Task's Worker lists it on that worker's Todo; a board reminds only about work its agent must
move; a result or blocker on delegated work still reaches Ordubashy."""
import json
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import qorqut_agentic
from qorqut.agents.attention import Attention, acts_on
from qorqut.agents.attention_delivery import AttentionRuntime
from qorqut.composition.attention import SCHEMA
from qorqut.domains.tasks.ports import HostBoards, HostRouting
from qorqut_operations.contracts import DomainError, InvocationContext, Principal
from qorqut_agentic.behavior import attention as prompt
from qorqut_agentic.behavior.instructions import from_catalog

# Fixed canonical UUIDs in sorted order, so listings by agent id read COORDINATOR, OWNER, SCOUT, COMPASS, GUEST.
COORDINATOR, OWNER, SCOUT, COMPASS, GUEST = (f'00000000-0000-4000-8000-00000000000{n}' for n in range(1, 6))
WORKERS = {SCOUT, COMPASS}
CREATED = '2026-11-10T09:00:00.000000Z'
REF = {'type': 'task', 'id': 'task-1', 'project_id': None}


def context(identity, kind='agent', **extra):
    return InvocationContext(Principal(identity, kind), global_capabilities={'read_global_context'}, **extra)


def task(status='open', workers=(), identity='task-1', **extra):
    return {'id': identity, 'status': status, 'archived': 0, 'created_at': CREATED, 'title': 'Find suppliers',
            'worker_ids_json': list(workers), 'fields_json': {}, **extra}


class DelegatedWorkBoardTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        for statement in SCHEMA:
            self.conn.execute(statement)
        self.conn.executescript('''
            CREATE TABLE tasks (id TEXT, project_id TEXT, status TEXT, archived INTEGER);
            CREATE TABLE relationships (project_id TEXT, from_type TEXT, from_id TEXT,
                                        to_type TEXT, to_id TEXT, role TEXT);
        ''')
        self.tasks = {}
        self.uow = NS(connection=self.conn, repository=lambda name, project_id=None: NS(
            get=lambda identity, *a, **k: self.tasks.get(identity) if name == 'tasks' else None))
        self.app = NS(current_context=lambda ctx, uow: ctx, authorize=Mock(), registry=NS(get=lambda name: NS(name=name)),
                      policy=NS(context_for=lambda agent, **_: context(agent)),
                      signoffs=NS(sources=NS(project_tasks=lambda ctx, tasks, uow: tasks)))
        self.runtime = NS(application=self.app, focus=NS(inbox=NS()))
        self.attention = Attention(self.runtime)
        self.app.ordubashy_attention = self.attention
        self.attention.task = Mock(side_effect=lambda ctx, ref, uow, **_: self.tasks.get(ref['id']) or task())
        for target, value in (
                ('qorqut.agents.attention.configured_ordubashy', lambda uow: COORDINATOR),
                ('qorqut.management.identity.configured_ordubashy', lambda uow: COORDINATOR),
                ('qorqut.agents.attention.is_active_installation_owner', lambda uow, identity, kind: identity == OWNER),
                ('qorqut.agents.worker_access.is_worker', lambda connection, agent: agent in WORKERS),
                ('qorqut.domains.tasks.ports.ordubashies', lambda uow: {COORDINATOR}),
                ('qorqut_operations.tasks.scope.task_context', lambda ctx, args, uow: ctx)):
            patch(target, value).start()
        self.addCleanup(patch.stopall)

    def boards(self):
        return sorted(row[0] for row in self.conn.execute('SELECT agent_id FROM attention_memberships'))

    def member(self, agent, identity='task-1'):
        self.conn.execute('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) '
                          'VALUES(?,?,NULL,?,?,?)', (agent + ':' + identity, agent, identity, CREATED, CREATED))

    def reminder_runtime(self):
        self.conn.executescript('''
            CREATE TABLE native_session_owners (agent_id TEXT, consumer_id TEXT, generation INTEGER, desired_state TEXT);
            CREATE TABLE agent_activity (agent_id TEXT, session_id TEXT, registration_id TEXT);
            CREATE TABLE native_inputs (id TEXT, agent_id TEXT, source_key TEXT, state TEXT, reason TEXT,
                                        evidence_json TEXT, attempt INTEGER);
            CREATE TABLE inbox_events (id INTEGER PRIMARY KEY, actor_id TEXT, created_at TEXT);
            CREATE TABLE inbox_deliveries (agent_id TEXT, event_id INTEGER, required INTEGER);
        ''')
        self.conn.execute("INSERT INTO agent_attention(agent_id,updated_at) VALUES(?,?)", (SCOUT, CREATED))
        self.conn.execute("INSERT INTO native_session_owners VALUES(?, 'session', 1, 'running')", (SCOUT,))
        self.conn.execute("INSERT INTO agent_activity VALUES(?, 'session', 'registration')", (SCOUT,))
        self.now = '2026-11-18T12:00:00.000000Z'
        self.attention.clock = lambda: datetime.fromisoformat(self.now.replace('Z', '+00:00'))
        database = NS(read=lambda **_: nullcontext(self.uow), transaction=lambda **_: nullcontext(self.uow),
                      write_if_needed=lambda body, **_: body(self.uow), observe=lambda *_, **__: nullcontext())
        self.runtime.database = database
        self.app.ensure_writes_open = lambda _: None
        catalog = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
        instructions = from_catalog(lambda name: (catalog / name).read_text())
        view = NS(read_snapshot=nullcontext, runtime_instructions=lambda: instructions)
        self.app.policy.agent_resolver = NS(require_agentic_view=lambda: view)
        self.attention.reminder_eligible = Mock(return_value=True)
        session = {'id': 'binding', 'conversation_id': 'session'}
        self.native, self.sent, self.outcome = {}, [], 'submitted'
        def admit(agent, source_key, text, **kwargs):
            kwargs['on_checkpoint']()
            self.sent.append(text)
            self.native[source_key] = {'id': source_key, 'state': self.outcome,
                'reason': 'not_typed:test' if self.outcome == 'failed' else None,
                'evidence_json': '{}', 'settled_at': self.now, 'updated_at': self.now}
            return {}
        arbiter = NS(locks=lambda _: nullcontext(), admit_nudge=admit)
        self.runtime.native_chat = NS(arbiter=arbiter, probe=NS(observe=lambda _: object()),
                                      registry=NS(reconcile=lambda *_: NS(live=True, session=session)))
        patch('qorqut.native_chat.store.live_session', return_value=session).start()
        patch('qorqut.native_chat.store.waiting_inputs', return_value=[]).start()
        patch('qorqut.native_chat.store.input_by_key', side_effect=lambda _conn, _agent, key: self.native.get(key)).start()
        delivery = AttentionRuntime(self.runtime)
        delivery._now = lambda: self.now
        return delivery

    def board_rows(self):
        return [dict(row) for row in self.conn.execute("SELECT * FROM attention_reminders WHERE agent_id=? "
                                                       "AND kind IN ('board_normal','board_reassess') ORDER BY sequence", (SCOUT,))]

    # -- assignment lists the Task on the worker's Todo ----------------------------------------------------------

    def test_coordinator_naming_a_worker_fills_only_that_workers_board(self):
        filled = self.attention.workers_named(context(COORDINATOR), REF, task(), [COMPASS, COORDINATOR, GUEST, SCOUT], self.uow)
        self.assertEqual(filled, [COMPASS, SCOUT])
        self.assertEqual(self.boards(), [SCOUT, COMPASS])
        events = [dict(row) for row in self.conn.execute('SELECT * FROM attention_membership_events ORDER BY agent_id')]
        self.assertEqual([(row['agent_id'], row['actor_id'], row['event_type'], row['rationale']) for row in events],
                         [(SCOUT, COORDINATOR, 'added', 'Named as Worker'), (COMPASS, COORDINATOR, 'added', 'Named as Worker')])
        # The first listing enrols the worker's board, which is what arms its reminders.
        self.assertEqual({row[0]: row[1] for row in self.conn.execute('SELECT agent_id,revision FROM agent_attention')},
                         {COMPASS: 1, SCOUT: 1})
        # Naming the same worker again changes nothing.
        self.assertEqual(self.attention.workers_named(context(COORDINATOR), REF, task(), [SCOUT], self.uow), [])
        self.assertEqual(len(self.boards()), 2)

    def test_only_the_owner_ordubashy_or_the_worker_itself_fills_a_board(self):
        self.assertEqual(self.attention.workers_named(context(SCOUT), REF, task(), [COMPASS, SCOUT], self.uow), [SCOUT])
        self.assertEqual(self.attention.workers_named(context(OWNER, 'human'), REF, task(), [COMPASS], self.uow), [COMPASS])
        self.assertEqual(self.boards(), [SCOUT, COMPASS])

    def test_closed_archived_and_delegated_writes_fill_nothing(self):
        named = lambda ctx, row: self.attention.workers_named(ctx, REF, row, [SCOUT], self.uow)
        self.assertEqual(named(context(COORDINATOR), task('done')), [])
        self.assertEqual(named(context(COORDINATOR), task('cancelled')), [])
        self.assertEqual(named(context(COORDINATOR), task(archived=1)), [])
        self.assertEqual(named(context(COORDINATOR, delegation_binding_id=GUEST, delegation_assignment_id=GUEST, delegation_generation=1), task()), [])
        self.assertEqual(self.boards(), [])

    def test_board_write_policy_and_the_workers_read_access_still_decide(self):
        self.app.authorize.side_effect = DomainError('policy_denied', 'Todo is denied for this caller')
        self.assertEqual(self.attention.workers_named(context(COORDINATOR), REF, task(), [SCOUT], self.uow), [])
        self.app.authorize.side_effect = None

        def read(ctx, ref, uow, **_):
            if ctx.principal_id == SCOUT:
                raise DomainError('forbidden', 'This worker cannot read the Task')
            return task()
        self.attention.task = Mock(side_effect=read)
        self.assertEqual(self.attention.workers_named(context(COORDINATOR), REF, task(), [SCOUT, COMPASS], self.uow), [COMPASS])
        self.assertEqual(self.boards(), [COMPASS])
        # Anything that is not an access refusal is a real fault and fails the write.
        self.attention.task = Mock(side_effect=DomainError('conflict', 'Unexpected'))
        with self.assertRaises(DomainError):
            self.attention.workers_named(context(COORDINATOR), {**REF, 'id': 'task-2'}, task(identity='task-2'), [SCOUT], self.uow)

    def test_host_port_reaches_the_installed_board_and_tolerates_none(self):
        HostBoards(NS()).workers_named(context(COORDINATOR), REF, task(), [SCOUT], self.uow)
        self.assertEqual(self.boards(), [])
        HostBoards(self.app).workers_named(context(COORDINATOR), REF, task(), [SCOUT], self.uow)
        self.assertEqual(self.boards(), [SCOUT])

    # -- a board reminds only about work its agent must move -----------------------------------------------------

    def test_acts_on_reads_who_must_act_next(self):
        self.assertTrue(acts_on(task(workers=[SCOUT, OWNER]), SCOUT, COORDINATOR))
        self.assertFalse(acts_on(task(), SCOUT, COORDINATOR))            # nobody named: not assigned work
        self.assertFalse(acts_on(task(workers=[COORDINATOR]), SCOUT, COORDINATOR))
        self.assertFalse(acts_on({'worker_ids_json': json.dumps([OWNER])}, SCOUT, COORDINATOR))
        # Ordubashy answers for everything on his own board, whoever is named.
        self.assertTrue(acts_on(task(workers=[SCOUT]), COORDINATOR, COORDINATOR))

    def test_worker_board_mode_ignores_tasks_waiting_on_someone_else(self):
        def mode(agent, *rows):
            self.conn.execute('DELETE FROM attention_memberships')
            self.tasks = {row['id']: row for row in rows}
            for row in rows:
                self.member(agent, row['id'])
            return self.attention.board_mode(self.uow, agent)
        self.assertEqual(mode(SCOUT, task('open', [COORDINATOR])), 'empty')
        self.assertEqual(mode(SCOUT, task('blocked', [OWNER])), 'empty')
        self.assertEqual(mode(SCOUT, task('open', [SCOUT])), 'normal')
        self.assertEqual(mode(SCOUT, task('open')), 'empty')               # nobody named: not assigned work
        self.assertEqual(mode(SCOUT, task('working', [COORDINATOR]), task('waiting', [SCOUT], 'task-2')), 'reassess')
        self.assertEqual(mode(SCOUT, task('done', [SCOUT])), 'empty')
        self.assertEqual(mode(COORDINATOR, task('open', [SCOUT])), 'normal')

    def test_board_mode_only_counts_work_that_needs_attention_now(self):
        self.attention.clock = lambda: datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        def mode(row, blocker=None):
            self.conn.execute('DELETE FROM attention_memberships')
            self.conn.execute('DELETE FROM relationships')
            self.conn.execute('DELETE FROM tasks')
            self.tasks = {row['id']: row}
            self.member(SCOUT, row['id'])
            if blocker:
                self.conn.execute("INSERT INTO relationships VALUES(NULL,'task',?,'task','blocker','blocked_by')", (row['id'],))
                if blocker != 'missing':
                    status, archived = blocker
                    self.conn.execute("INSERT INTO tasks VALUES('blocker',NULL,?,?)", (status, archived))
            return self.attention.board_mode(self.uow, SCOUT)
        cases = (
            (task('open', [SCOUT], snoozed_until='2026-11-18T13:00:00.000000Z'), None, 'empty'),
            (task('working', [SCOUT], snoozed_until='2026-11-18T11:00:00.000000Z'), None, 'normal'),
            (task('waiting', [SCOUT], snoozed_until='2026-11-18T13:00:00.000000Z'), None, 'empty'),
            (task('waiting', [SCOUT], due='2026-11-19'), None, 'empty'),
            (task('waiting', [SCOUT], due='2026-11-18'), None, 'reassess'),
            (task('blocked', [SCOUT]), ('open', 0), 'empty'),
            (task('waiting', [SCOUT]), ('working', 0), 'empty'),
            (task('blocked', [SCOUT]), ('done', 0), 'reassess'),
            (task('blocked', [SCOUT]), ('cancelled', 0), 'reassess'),
            (task('blocked', [SCOUT]), ('open', 1), 'reassess'),
            (task('blocked', [SCOUT]), 'missing', 'reassess'),
            (task('needs_input', [SCOUT]), None, 'empty'),
            (task('waiting', [SCOUT]), None, 'reassess'),
        )
        for row, blocker, expected in cases:
            with self.subTest(task=row, blocker=blocker):
                self.assertEqual(mode(row, blocker), expected)

    def test_reminder_candidates_list_only_the_workers_own_tasks(self):
        self.tasks = {'mine': task('open', [SCOUT], 'mine'), 'unnamed': task('working', (), 'unnamed'),
                      'theirs': task('open', [COORDINATOR], 'theirs'), 'held': task('blocked', [SCOUT], 'held')}
        for identity in self.tasks:
            self.member(SCOUT, identity)
            self.member(COORDINATOR, identity)
        delivery = AttentionRuntime.__new__(AttentionRuntime)
        delivery.runtime, delivery.attention = self.runtime, self.attention
        listed = lambda agent: sorted(row['id'] for row in delivery._snapshot(self.uow, agent, {}, None)['candidates'])
        self.assertEqual(listed(SCOUT), ['mine'])
        # Ordubashy is offered what he could hand over: his own and unnamed Tasks, not one a worker already holds.
        with patch.object(self.attention, 'team', return_value={'available': [], 'stalled': [], 'stalled_count': 0}):
            self.assertEqual(listed(COORDINATOR), ['theirs', 'unnamed'])

    def test_board_reminder_names_counted_active_and_parked_tasks_with_a_total_limit(self):
        self.attention.clock = lambda: datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        rows = [task('open', [SCOUT], f'active-{index:02}', title=f'Active {index}') for index in range(9)]
        rows += [task('waiting', [SCOUT], f'parked-{index:02}', title=f'Parked {index}') for index in range(3)]
        rows += [task('open', [SCOUT], 'snoozed', title='Snoozed', snoozed_until='2026-11-19T12:00:00.000000Z'),
                 task('waiting', [SCOUT], 'future', title='Future', due='2026-11-19')]
        self.tasks = {row['id']: row for row in rows}
        for row in rows:
            self.member(SCOUT, row['id'])
        delivery = AttentionRuntime.__new__(AttentionRuntime)
        delivery.runtime, delivery.attention = self.runtime, self.attention
        snapshot = delivery._snapshot(self.uow, SCOUT, {}, None)
        catalog = Path(qorqut_agentic.__file__).parent / 'resources/defaults/operations/runtime-instructions'
        text = prompt.render('board_normal', snapshot, instructions=from_catalog(lambda name: (catalog / name).read_text()))
        for index in range(9):
            self.assertIn(f'"title":"Active {index}"', text)
        self.assertIn('Parked with nothing set to bring it back (set a snooze, a due time or a dependency, or resume it):', text)
        self.assertIn('"title":"Parked 0"', text)
        self.assertIn('"id":"parked-00"', text)
        self.assertIn('and 2 more', text)
        for title in ('Parked 1', 'Parked 2', 'Snoozed', 'Future'):
            self.assertNotIn(f'"title":"{title}"', text)

    def test_coordinator_board_reminder_keeps_other_workers_tasks_out_of_both_lists(self):
        self.tasks = {'own': task('open', [COORDINATOR], 'own'), 'mine': task('waiting', [COORDINATOR], 'mine'),
                      'theirs': task('open', [SCOUT], 'theirs'), 'their-parked': task('blocked', [SCOUT], 'their-parked')}
        for identity in self.tasks:
            self.member(COORDINATOR, identity)
        delivery = AttentionRuntime.__new__(AttentionRuntime)
        delivery.runtime, delivery.attention = self.runtime, self.attention
        with patch.object(self.attention, 'team', return_value={'available': [], 'stalled': [], 'stalled_count': 0}):
            snapshot = delivery._snapshot(self.uow, COORDINATOR, {}, None)
        self.assertEqual([item['id'] for item in snapshot['candidates']], ['own'])
        self.assertEqual([item['id'] for item in snapshot['parked']], ['mine'])
        self.assertEqual({item['ref']['id'] for item in self.attention.counted_tasks(self.uow, COORDINATOR)},
                         {'own', 'mine', 'theirs', 'their-parked'})

    def test_board_reminders_only_rearm_when_the_counted_set_changes(self):
        self.tasks = {'first': task('open', [SCOUT], 'first', title='First')}
        self.member(SCOUT, 'first')
        delivery = self.reminder_runtime()
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-11-18T12:03:00.000000Z')
        self.now = '2026-11-18T12:03:00.000000Z'
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(len(self.sent), 1)       # the checkpoint accepts the key stored before sending
        self.assertIsNotNone(self.attention.state(self.uow, SCOUT)['board_reminded_key'])
        self.now = '2026-12-01T12:00:00.000000Z'
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertFalse(any(row['state'] == 'pending' for row in self.board_rows()))
        self.tasks['added'] = task('open', [SCOUT], 'added', title='Added')
        self.member(SCOUT, 'added')
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-12-01T12:03:00.000000Z')
        self.now = '2026-12-01T12:03:00.000000Z'
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(len(self.sent), 2)
        self.tasks['snoozed'] = task('open', [SCOUT], 'snoozed', snoozed_until='2026-12-01T13:00:00.000000Z')
        self.tasks['due'] = task('waiting', [SCOUT], 'due', due='2026-12-02')
        self.member(SCOUT, 'snoozed')
        self.member(SCOUT, 'due')
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertFalse(any(row['state'] == 'pending' for row in self.board_rows()))
        self.now = '2026-12-01T13:00:00.000000Z'
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-12-01T13:03:00.000000Z')
        self.now = '2026-12-01T13:03:00.000000Z'
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(len(self.sent), 3)
        self.now = '2026-12-02T00:00:00.000000Z'
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-12-02T00:03:00.000000Z')
        self.now = '2026-12-02T00:03:00.000000Z'
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(len(self.sent), 4)

    def test_a_task_the_agent_creates_for_itself_lands_on_its_board_and_arms_the_clock(self):
        delivery = self.reminder_runtime()
        own = task('open', [SCOUT], 'own-work', title='Own work', project_id=None)
        self.tasks['own-work'] = own
        # The create records the acting agent among the Task's Workers, and a board follows the recorded Workers.
        self.attention.follow_task(self.uow, None, {'row': own}, SCOUT)
        self.assertEqual(self.boards(), [SCOUT])
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-11-18T12:03:00.000000Z')

    def test_a_later_change_is_not_recorded_as_part_of_the_rendered_reminder(self):
        self.tasks = {'first': task('open', [SCOUT], 'first', title='First')}
        self.member(SCOUT, 'first')
        delivery = self.reminder_runtime()
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.now = '2026-11-18T12:03:00.000000Z'
        snapshot = delivery._snapshot
        def add_after_snapshot(*args):
            result = snapshot(*args)
            self.tasks['later'] = task('open', [SCOUT], 'later', title='Later')
            self.member(SCOUT, 'later')
            delivery._snapshot = snapshot
            return result
        delivery._snapshot = add_after_snapshot
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn('"title":"Later"', self.sent[0])
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.board_rows()[-1]['due_at'], '2026-11-18T12:06:00.000000Z')
        self.assertEqual(self.board_rows()[-1]['state'], 'pending')

    def test_failed_board_delivery_clears_the_key_but_uncertain_delivery_keeps_it(self):
        self.tasks = {'first': task('open', [SCOUT], 'first')}
        self.member(SCOUT, 'first')
        delivery = self.reminder_runtime()
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.now = '2026-11-18T12:03:00.000000Z'
        self.outcome = 'failed'
        delivery.send_due({'agent_id': SCOUT})
        self.assertIsNone(self.attention.state(self.uow, SCOUT)['board_reminded_key'])
        self.assertEqual(self.board_rows()[-1]['state'], 'pending')
        self.native.clear()
        self.outcome = 'uncertain'
        delivery.send_due({'agent_id': SCOUT})
        key = self.attention.state(self.uow, SCOUT)['board_reminded_key']
        self.assertIsNotNone(key)
        self.assertEqual(self.board_rows()[-1]['state'], 'uncertain')
        self.now = '2026-12-18T12:03:00.000000Z'
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.assertEqual(self.attention.state(self.uow, SCOUT)['board_reminded_key'], key)
        self.assertFalse(any(row['state'] == 'pending' for row in self.board_rows()))

    def test_an_empty_rendered_board_is_not_sent_and_keeps_the_previous_key(self):
        self.tasks = {'first': task('open', [SCOUT], 'first')}
        self.member(SCOUT, 'first')
        delivery = self.reminder_runtime()
        self.conn.execute("UPDATE agent_attention SET board_reminded_key='previous' WHERE agent_id=?", (SCOUT,))
        delivery.reconcile_board(self.uow, SCOUT, self.now)
        self.now = '2026-11-18T12:03:00.000000Z'
        snapshot = delivery._snapshot
        def empty_before_snapshot(*args):
            self.tasks.clear()
            return snapshot(*args)
        delivery._snapshot = empty_before_snapshot
        delivery.send_due({'agent_id': SCOUT})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.attention.state(self.uow, SCOUT)['board_reminded_key'], 'previous')
        self.assertFalse(any(row['state'] in ('pending', 'claimed') for row in self.board_rows()))

    # -- results and blockers on delegated work reach Ordubashy --------------------------------------------------

    def test_oversight_routes_results_and_blockers_on_delegated_work(self):
        route = lambda row, actor=SCOUT: HostRouting.oversight(self.uow, row, actor)
        for status in ('done', 'cancelled', 'blocked'):
            self.assertEqual(route(task(status, [SCOUT])), {COORDINATOR}, status)
        self.assertEqual(route({'status': 'done', 'worker_ids_json': json.dumps([OWNER, COMPASS])}), {COORDINATOR})
        # Progress on open delegated work, his own change, and work no worker holds add no route.
        for status in ('open', 'working', 'waiting'):
            self.assertEqual(route(task(status, [SCOUT])), set(), status)
        self.assertEqual(route(task('done', [SCOUT]), actor=COORDINATOR), set())
        self.assertEqual(route(task('done', [COORDINATOR, OWNER])), set())
        self.assertEqual(route(task('blocked')), set())

    def test_routes_add_oversight_to_the_mandatory_recipients(self):
        with patch.object(HostRouting, 'mandatory', staticmethod(lambda *a: {COMPASS})), \
                patch('qorqut.domains.tasks.ports.related_subscribers', lambda *a: ['follower']):
            required, optional = HostRouting().routes(self.uow, None, task('blocked', [SCOUT]), SCOUT)
            quiet, _ = HostRouting().routes(self.uow, None, task('working', [SCOUT]), SCOUT)
        self.assertEqual((required, optional), ({COMPASS, COORDINATOR}, ['follower']))
        self.assertEqual(quiet, {COMPASS})


if __name__ == '__main__':
    unittest.main()
