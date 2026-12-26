"""Session schema, offline migration and non-overridable role boundaries."""
from pathlib import Path
import json
import sqlite3
import sys
import tempfile
import unittest

from types import SimpleNamespace as NS

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import REPEATABLE_GLOBAL_ROLES, SUPPORTED_GLOBAL_ROLES
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.sqlfunctions import install_sql_functions

from qorqut.composition.catalog import builtin_registry
from qorqut.composition.policy import SESSION_MANAGER_OPERATIONS, SESSION_SIGNOFF_OPERATIONS, resolve_operation_policy
from qorqut.migration import upgrade


class SessionMigrationTests(unittest.TestCase):
    def test_upgrade_closes_only_pending_cards_for_removed_tools(self):
        from qorqut.retired_operations import REMOVED

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'operations.sqlite3'
            before = upgrade.chain(tables=())[upgrade.STATES.index('schedules')][0]
            database = Database(path, assembly=before).initialize_target()
            database.close()
            with sqlite3.connect(path, isolation_level=None) as connection:
                install_sql_functions(connection)
                connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                                   "VALUES('manager','agent','Manager','now','now')")
                names = ('workflow_schedule_set', 'workflow_schedule_pause', 'workflow_schedule_remove',
                         'workflow_schedules_list', 'schedules_workflow_set', 'cloudflare_api_request')
                self.assertTrue(set(names) <= REMOVED)
                cards = [(name, name, 'pending') for name in names]
                cards += [('pending-kept', 'schedules_pause', 'pending'), ('approved-kept', 'workflow_schedule_set', 'approved')]
                for sequence, (identity, name, state) in enumerate(cards, 1):
                    connection.execute(
                        "INSERT INTO signoffs(id,review_scope_kind,proposer_principal_id,operation_name,operation_version,"
                        "proposal_revision,payload_hash,change_set,preview_json,expected_targets_json,policy_binding_json,"
                        "affected_scope_json,state,updated_sequence,created_at,updated_at) "
                        "VALUES(?,'global','manager',?,1,1,'hash',x'00','{}','[]','{}','{}',?,?,'old','old')",
                        (identity, name, state, sequence))
                connection.execute("UPDATE change_sequences SET value=? WHERE name='signoffs'", (len(cards),))
                upgrade.apply(connection)
                for name in names:
                    state, revision, sequence, error, execution = connection.execute(
                        'SELECT state,status_revision,updated_sequence,error_json,execution_json FROM signoffs WHERE id=?', (name,)).fetchone()
                    self.assertEqual((state, revision), ('conflicted', 2))
                    self.assertGreater(sequence, len(cards))
                    self.assertEqual(json.loads(error)['message'], 'the tool was replaced; ask again')
                    self.assertEqual(json.loads(execution)['error'], json.loads(error))
                for identity, state in (('pending-kept', 'pending'), ('approved-kept', 'approved')):
                    self.assertEqual(connection.execute('SELECT state,status_revision,error_json FROM signoffs WHERE id=?',
                                                        (identity,)).fetchone(), (state, 1, None))
                snapshot = connection.execute('SELECT * FROM signoffs ORDER BY id').fetchall()
                upgrade.apply(connection)
                self.assertEqual(connection.execute('SELECT * FROM signoffs ORDER BY id').fetchall(), snapshot)

    def test_offline_upgrade_and_revert_preserve_the_existing_store(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'operations.sqlite3'
            before = upgrade.chain(tables=())[upgrade.STATES.index('schedules')][0]
            database = Database(path, assembly=before).initialize_target()
            database.close()
            with sqlite3.connect(path, isolation_level=None) as connection:
                install_sql_functions(connection)
                connection.execute('PRAGMA foreign_keys=ON')
                connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                                   "VALUES('manager','agent','Manager','now','now')")
                connection.execute("INSERT INTO principals(id,kind,display_name,created_at,updated_at) "
                                   "VALUES('session','agent','Session','now','now')")
                connection.execute("INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,created_at,updated_at) "
                                   "VALUES('session','session','Session','/session','{}','now','now')")
                result = upgrade.apply(connection)
                added = ['sessions', 'session_schedules', 'delegation_columns', 'delegation_tables', 'viewbox_tables',
                         'terminal_control_removal', 'worker_current_work_removal', 'broadcasts_schedules', 'reminders_schedules', 'routines_schedules', 'native_chat_held_inputs', 'inbox_deliveries',
                         'outcome_reopening', 'public_acts', 'signoff_about_tasks']
                self.assertEqual((result['from'], result['added']), ('schedules', added))
                connection.execute("INSERT INTO sessions(id,type,title,manager_id,state,task_ids_json,arguments_json,"
                                   "toolkits_json,client,model,folder,created_at) "
                                   "VALUES('session','general','Task','manager','queued','[]','{}','[]',"
                                   "'claude','sonnet','agents/general/sessions/one','now')")
                connection.execute("INSERT INTO session_updates(id,session_id,kind,text,created_at) "
                                   "VALUES('update','session','done','complete','now')")
                with self.assertRaises(DomainError):
                    upgrade.revert(connection, to='schedules')
                self.assertEqual(connection.execute('SELECT count(*) FROM session_updates').fetchone()[0], 1)
                reverted = upgrade.revert(connection, to='schedules', discard_rows=True)
                self.assertEqual(reverted['dropped_rows'], {'sessions': 2, 'session_schedules': 0,
                                                            'delegation_columns': 0, 'delegation_tables': 0,
                                                            'viewbox_tables': 0, 'terminal_control_removal': 0,
                                                            'worker_current_work_removal': 0, 'broadcasts_schedules': 0, 'reminders_schedules': 0, 'routines_schedules': 0, 'native_chat_held_inputs': 0, 'inbox_deliveries': 0, 'outcome_reopening': 0, 'public_acts': 0, 'signoff_about_tasks': 0})
                self.assertEqual(connection.execute("SELECT display_name FROM principals WHERE id='manager'").fetchone(), ('Manager',))
                self.assertEqual(upgrade.apply(connection)['added'], added)


class SessionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        for name in (*SESSION_MANAGER_OPERATIONS, 'session_report'):
            self.registry.register(OperationDescriptor(
                name, schema({}), effect_kind='records', supports_signoff=name in SESSION_SIGNOFF_OPERATIONS,
                scope_kinds=frozenset({'global'}), prepare=lambda *a: None, apply=lambda *a: None))

    def decision(self, name, role, overrides=None):
        return resolve_operation_policy(name, {}, overrides or {}, self.registry, role_id=role, scope='global').mode

    def test_role_is_supported_and_repeatable(self):
        self.assertIn('session', SUPPORTED_GLOBAL_ROLES)
        self.assertIn('session', REPEATABLE_GLOBAL_ROLES)
        self.assertNotIn('global-worker', REPEATABLE_GLOBAL_ROLES)

    def test_manager_tools_and_report_are_role_restricted(self):
        for name in SESSION_MANAGER_OPERATIONS:
            expected = 'signoff' if name in SESSION_SIGNOFF_OPERATIONS else 'allow'
            self.assertEqual(self.decision(name, 'ordubashy'), expected, name)
            self.assertEqual(self.decision(name, 'global-worker'), 'deny', name)
            self.assertEqual(self.decision(name, 'session'), 'deny', name)
        with self.assertRaises(DomainError):
            self.decision('sessions_start', 'ordubashy', {'sessions_start': 'signoff'})
        self.assertEqual(self.decision('sessions_start', 'ordubashy', {'sessions_start': 'allow'}), 'allow')
        for name in SESSION_SIGNOFF_OPERATIONS:
            self.assertEqual(self.decision(name, 'ordubashy', {name: 'allow'}), 'signoff')
        self.assertEqual(self.decision('session_report', 'session'), 'allow')
        self.assertEqual(self.decision('session_report', 'ordubashy'), 'deny')

    def test_a_session_never_raises_a_card_and_never_uses_the_forbidden_tools(self):
        # Whatever would be held for the owner is denied; an override cannot make it a card either.
        self.assertEqual(self.decision('sessions_start', 'session'), 'deny')
        for name in ('signoffs_input_create', 'telegram_send', 'agents_message_send', 'owner_conversation_send', 'tasks_complete',
                     'todo_add', 'reminders_create'):
            if self.registry.known(name):
                self.assertEqual(self.decision(name, 'session', {name: 'allow'}), 'deny', name)

    def test_a_session_cannot_message_or_schedule_anyone_through_the_inbox(self):
        from qorqut_operations.inbox.policy import INBOX_OPERATIONS
        self.assertTrue({'inbox_subscribe', 'inbox_unsubscribe'} <= set(INBOX_OPERATIONS))
        sends = ['inbox_subscribe', 'inbox_unsubscribe', 'schedules_message_set', 'schedules_run_now']
        for name in sends:
            if not self.registry.known(name):
                self.registry.register(OperationDescriptor(name, schema({}), effect_kind='records', scope_kinds=frozenset({'global'}),
                                                           prepare=lambda *a: None, apply=lambda *a: None))
            self.assertEqual(self.decision(name, 'session', {name: 'allow'}), 'deny', name)
            self.assertNotEqual(self.decision(name, 'ordubashy'), 'deny', name)

    def test_the_inbox_recipient_check_refuses_a_session_sending_to_anyone_but_its_manager(self):
        from qorqut.inbox.messages import session_guard
        rows = {'s1': {'manager_id': 'boss'}}
        connection = NS(execute=lambda sql, params: NS(fetchone=lambda: rows.get(params[0])))
        uow = NS(connection=connection)
        session_guard(NS(principal_id='s1'), 'boss', uow)
        session_guard(NS(principal_id='boss'), 's1', uow)
        session_guard(NS(principal_id='other'), 'anyone', uow)
        with self.assertRaises(DomainError):
            session_guard(NS(principal_id='s1'), 'other', uow)
        with self.assertRaises(DomainError):
            session_guard(NS(principal_id='other'), 's1', uow)


if __name__ == '__main__':
    unittest.main()


# ----- the service, over the real Signoff test runtime -------------------------------------------------------------------

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal, new_id, plain

from qorqut.instance_paths import InstancePaths
from qorqut.managed_runtime import session_models
from qorqut.sessions import folder as session_folder, grants, store as session_store, types as session_types
from qorqut.sessions.public_acts import NONE
from qorqut.sessions.service import BROWSER_NOTE, CRASH_LINE, NO_TEXT, NOTHING_NEW, Sessions
from qorqut.sessions.view import sessions_view

from test_experience import SUNDAY, ExperienceCase


class FakeChat:
    """The Chat parts a session touches: opener, managed host, arbiter, locks and the last reply."""

    def __init__(self):
        self.opened, self.sent, self.views, self.hosts, self.closed, self.forgotten = [], [], {}, set(), [], []
        self.managed = NS(snapshot=lambda agent: dict(self.views.get(agent, {'open': False, 'phase': 'closed'})),
                          handle=lambda agent: object() if agent in self.hosts else None,
                          close=lambda agent, mode='graceful': self.closed.append(agent) or True,
                          forget=lambda agent: self.forgotten.append(('managed', agent)))
        self.opener = NS(open=self.open, turn_on=lambda agent: True, turn_off=lambda agent: True, managed=self.managed,
                         forget=lambda agent: self.forgotten.append(('opener', agent)), busy=lambda agent: agent in self.restarting)
        self.arbiter = NS(submit=self.submit)
        self.locks = NS(forget=lambda agent: self.forgotten.append(('locks', agent)))
        self.reply, self.said_at, self.restarting = 'It is finished.', '2026-11-22T03:04:59Z', set()

    def open(self, profile, text, key, new_conversation=False, **_):
        self.opened.append({'agent': profile['agent_id'], 'text': text, 'new': new_conversation})
        self.hosts.add(profile['agent_id'])
        self.views[profile['agent_id']] = {'open': True, 'phase': 'working', 'turn_finished_at': None}
        return 'binding'

    def submit(self, request):
        self.sent.append((request.agent_id, request.text))
        return NS(state='submitted')

    def state(self, owner, agent, limit=10):
        return {'entries': [{'speaker': 'agent', 'text': self.reply, 'timestamp': self.said_at}]}

    def end_turn(self, agent, at='2026-11-22T03:05:00Z', **values):
        self.views[agent] = {'open': True, 'phase': 'idle', 'turn_finished_at': at, **values}

    def close(self, agent, **values):
        self.hosts.discard(agent)
        self.views[agent] = {'open': False, 'phase': 'closed', **values}


class SessionCase(ExperienceCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.runtime.paths = InstancePaths(self.root / 'instance', {})
        self.runtime.paths.operations.mkdir(parents=True, exist_ok=True)
        (self.runtime.paths.operations / 'agents').mkdir(exist_ok=True)
        self.chat = self.runtime.native_chat = FakeChat()
        self.clock = lambda: self.now
        self.sessions = Sessions(self.runtime, clock=lambda: self.now, monotonic=lambda: self.tick,
                                 spawn=lambda target, *args: target(*args), step_seconds=0).register()
        self.manager = self.runtime.coordinator
        known = {ctx.principal_id: ctx for ctx in (self.runtime.owner, self.runtime.coordinator, self.runtime.worker, self.applier)}
        previous = self.runtime.application.policy.context_for

        def context_for(agent, uow=None, **kwargs):
            if agent in known:
                return known[agent]
            revision = 1
            if uow is not None:      # the host gives the profile's revision as it is now
                revision = uow.connection.execute('SELECT revision FROM agent_profiles WHERE agent_id=?', (agent,)).fetchone()[0]
            made = InvocationContext(Principal(agent, 'agent'), source='mcp', profile_revision=revision,
                                     global_capabilities={'read_global_context'})
            if uow is None:
                known[agent] = made
            return made
        self.runtime.application.policy.context_for = context_for
        patcher = patch('qorqut.native_chat.store.active_profile', lambda conn, agent, *a, **k: {'agent_id': agent})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.options = patch('qorqut.managed_runtime.options.write', lambda *a, **k: None)
        self.options.start()
        self.addCleanup(self.options.stop)

    def start(self, **values):
        args = {'title': 'Draft the note', 'brief': 'Write the note.', **values}
        return self.ok('sessions_start', args, ctx=self.manager)['session']

    def schedule(self, **values):
        """A session one run of a schedule queued: the saved start is the default one with ``values``."""
        schedule_id, stamp = new_id(), '2026-11-22T00:00:00.000000Z'
        ref = {'title': 'Nightly', 'type': 'general', 'brief': 'Do it.', 'toolkits': [], **values}
        with self.runtime.database.transaction() as uow:
            uow.repository('schedules', project_id=None).insert({
                'id': schedule_id, 'scope': 'global', 'project_id': None, 'name': 'nightly', 'created_by': self.owner,
                'created_at': stamp, 'updated_by': self.owner, 'updated_at': stamp, 'when_json': {'kind': 'daily'},
                'occurrence_count': 0, 'next_at': None, 'last_slot': None, 'action_kind': 'session',
                'action_ref_json': ref, 'status': 'active', 'paused_reason': None, 'paused_by': None,
                'approval_json': None, 'legacy_ref': None})
            return self.sessions.start_scheduled(uow, {'id': schedule_id, 'action_ref_json': ref})

    def row(self, identity):
        with self.runtime.database.read() as uow:
            return session_store.get(uow.connection, identity)

    def ctx_of(self, identity):
        return self.runtime.application.policy.context_for(identity)

    def tickle(self, count=1):
        for _ in range(count):
            self.tick += 10
            self.sessions.step()


class SessionServiceTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.sessions.booted = True          # the first pass of a process is tested on its own, below
    def test_start_writes_a_queued_row_the_agent_the_folder_and_the_link(self):
        view = self.start(task_ids=[])
        row = self.row(view['id'])
        self.assertEqual((row['state'], row['type'], row['model'], row['client']), ('queued', 'general', 'sonnet', 'claude'))
        real = self.runtime.paths.operations / 'agents' / view['id']
        self.assertEqual((real / 'BRIEF.md').read_text(), 'Write the note.')
        self.assertEqual(json.loads((real / 'session.json').read_text())['state'], 'queued')
        link = self.runtime.paths.operations / row['folder']
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), real.resolve())
        self.assertTrue(row['folder'].startswith('agents/general/sessions/'))
        with self.runtime.database.read() as uow:
            profile = uow.repository('agent_profiles').get(view['id'])
        self.assertEqual(profile['status'], 'active')
        self.assertEqual(self.chat.opened, [])            # nothing opens before the pass

    def test_start_applies_directly_without_signoff_and_clamps_toolkits(self):
        from dataclasses import replace
        with self.runtime.database.transaction() as uow:
            row = uow.repository('agent_profiles').get(self.manager.principal_id)
            profile_json = json.loads(row['profile_json']) if isinstance(row['profile_json'], str) else dict(row['profile_json'])
            profile_json['plugins'] = [{'id': 'held-kit', 'version': '1.0.0'}]
            uow.repository('agent_profiles').update(
                self.manager.principal_id, {'profile_json': profile_json}, expected_revision=row['revision'])
            self.manager = replace(self.manager, profile_revision=row['revision'] + 1)
            for task_id, title in (('q7m4xk', 'Find book fairs with stands'), ('ab12cd', 'Draft follow-up note')):
                uow.connection.execute(
                    'INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) '
                    'VALUES(NULL,?,?,\'open\',?,\'2026-11-22T00:00:00Z\',\'2026-11-22T00:00:00Z\')',
                    (task_id, title, self.runtime.owner.principal_id))
        long_brief = 'Find book fairs with stands that I can sign up for now. ' * 8
        args = {'title': 'Find book fair dates', 'brief': long_brief, 'task_ids': ['q7m4xk', 'ab12cd'],
                'toolkits': ['held-kit'], 'effort': 'high'}
        self.refused('sessions_start', {**args, 'toolkits': ['held-kit', 'unheld-kit']}, ctx=self.manager,
                     says='unheld-kit (you do not hold it)')
        result = self.call('sessions_start', args, ctx=self.manager)
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        self.assertIsNone(result.signoff)
        session = plain(result.data)['session']
        self.assertEqual(session['state'], 'queued')
        row = self.row(session['id'])
        self.assertEqual(json.loads(row['task_ids_json']), ['q7m4xk', 'ab12cd'])
        self.assertEqual(json.loads(row['toolkits_json']), ['held-kit'])
        self.assertEqual(row['effort'], 'high')
        self.assertEqual((self.runtime.paths.operations / 'agents' / session['id'] / 'BRIEF.md').read_text(), long_brief)
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM signoffs").fetchone()[0], 0)
            stored = uow.repository('agent_profiles').get(session['id'])['profile_json']
        stored_profile = json.loads(stored) if isinstance(stored, str) else stored
        self.assertEqual(stored_profile['plugins'], [{'id': 'held-kit', 'version': '1.0.0'}])

    def test_a_model_client_mismatch_and_an_unknown_type_are_refused(self):
        self.refused('sessions_start', {'title': 'T', 'brief': 'B', 'model': 'sonnet', 'client': 'codex'}, ctx=self.manager,
                     says='not codex')
        self.refused('sessions_start', {'title': 'T', 'brief': 'B', 'type': 'nope-type'}, ctx=self.manager, says='nope-type')

    def test_only_the_manager_starts_and_a_session_may_not(self):
        self.refused('sessions_start', {'title': 'T', 'brief': 'B'}, ctx=self.worker_ctx(), code='forbidden')
        view = self.start()
        self.refused('sessions_start', {'title': 'T', 'brief': 'B'}, ctx=self.ctx_of(view['id']), code='forbidden')

    def worker_ctx(self):
        return self.runtime.worker

    def test_the_pass_opens_a_queued_session_and_sends_the_brief_first(self):
        view = self.start()
        self.tickle()
        self.assertEqual([(item['agent'], item['text'], item['new']) for item in self.chat.opened],
                         [(view['id'], 'Write the note.\n\n' + NONE, True)])
        row = self.row(view['id'])
        self.assertEqual(row['state'], 'running')
        self.assertIsNotNone(row['started_at'])

    def test_the_ninth_session_queues_until_one_ends(self):
        ids = [self.start(title=f'Work {number}')['id'] for number in range(9)]
        self.tickle(2)                   # the pass begins at most OPEN_BATCH sessions at a time
        states = {identity: self.row(identity)['state'] for identity in ids}
        self.assertEqual(list(states.values()).count('running'), 8)
        waiting = [identity for identity, state in states.items() if state == 'queued']
        self.assertEqual(len(waiting), 1)
        self.ok('sessions_stop', {'session_id': next(i for i in ids if i not in waiting)}, ctx=self.manager)
        self.tickle()
        self.assertEqual(self.row(waiting[0])['state'], 'running')

    def test_a_report_reaches_the_manager_as_a_message_and_wait_returns_and_settles_it(self):
        identity = self.start()['id']
        self.tickle()
        self.ok('session_report', {'kind': 'question', 'text': 'Which tone?'}, ctx=self.ctx_of(identity))
        self.assertEqual(self.row(identity)['state'], 'waiting')
        with self.runtime.database.read() as uow:
            message = uow.connection.execute('SELECT * FROM agent_messages WHERE sender_id=?', (identity,)).fetchone()
            event = uow.connection.execute("SELECT * FROM inbox_events WHERE id=?", (message['event_id'],)).fetchone()
        self.assertIn('Which tone?', message['body'])
        self.assertEqual((message['recipient_id'], event['source_type'], event['event_type']), (self.manager.principal_id, 'agent_messages', 'direct_message'))
        waited = self.ok('sessions_wait', {}, ctx=self.manager)
        self.assertEqual([(update['title'], update['kind'], update['text']) for update in waited['updates']],
                         [('Draft the note', 'question', 'Which tone?')])
        with self.runtime.database.read() as uow:
            delivery = uow.connection.execute('SELECT acknowledged_at FROM inbox_deliveries WHERE event_id=?', (message['event_id'],)).fetchone()
        self.assertIsNotNone(delivery['acknowledged_at'])
        self.assertEqual(self.ok('sessions_wait', {}, ctx=self.manager), {'note': NOTHING_NEW})

    def test_wait_brings_all_unread_updates_at_once_and_loses_none_that_does_not_fit(self):
        identities = [self.start(title=name)['id'] for name in ('One', 'Two', 'Three')]
        self.tickle()
        for identity in identities:
            self.ok('session_report', {'kind': 'question', 'text': identity}, ctx=self.ctx_of(identity))
        with patch('qorqut.sessions.service.WAIT_CHARS', 1):     # even a budget nothing fits gives one
            first = self.ok('sessions_wait', {}, ctx=self.manager)
        self.assertEqual((len(first['updates']), first['not_shown']), (1, 2))
        rest = self.ok('sessions_wait', {}, ctx=self.manager)
        self.assertEqual((len(rest['updates']), rest.get('not_shown')), (2, None))
        self.assertEqual(sorted(update['text'] for answer in (first, rest) for update in answer['updates']), sorted(identities))
        with self.runtime.database.read() as uow:
            left = uow.connection.execute('SELECT count(*) FROM inbox_deliveries WHERE agent_id=? AND acknowledged_at IS NULL',
                                          (self.manager.principal_id,)).fetchone()[0]
        self.assertEqual(left, 0)

    def test_acknowledging_the_inbox_event_marks_the_update_read(self):
        identity = self.start()['id']
        self.tickle()
        self.ok('session_report', {'kind': 'blocked', 'text': 'No access.'}, ctx=self.ctx_of(identity))
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('UPDATE inbox_deliveries SET acknowledged_at=? WHERE agent_id=?', ('2026-11-22T03:01:00Z', self.manager.principal_id))
        self.assertEqual(self.ok('sessions_wait', {}, ctx=self.manager), {'note': NOTHING_NEW})
        self.tickle()
        with self.runtime.database.read() as uow:
            unread = uow.connection.execute('SELECT count(*) FROM session_updates WHERE read_at IS NULL').fetchone()[0]
        self.assertEqual(unread, 0)

    def test_a_turn_that_ends_without_a_report_gives_a_reply_update_once(self):
        identity = self.start()['id']
        self.tickle()
        self.chat.end_turn(identity)
        self.tickle(2)
        with self.runtime.database.read() as uow:
            updates = session_store.updates_of(uow.connection, identity)
        self.assertEqual([(item['kind'], item['text']) for item in updates], [('reply', 'It is finished.')])
        self.assertEqual(self.row(identity)['state'], 'waiting')

    def test_a_reported_turn_gives_no_second_update(self):
        identity = self.start()['id']
        self.tickle()
        self.ok('session_report', {'kind': 'question', 'text': 'Which?'}, ctx=self.ctx_of(identity))
        self.chat.end_turn(identity)
        self.tickle()
        with self.runtime.database.read() as uow:
            kinds = [item['kind'] for item in session_store.updates_of(uow.connection, identity)]
        self.assertEqual(kinds, ['question'])

    def test_done_ends_the_session_at_turn_end_with_the_browser_note_and_forgets_its_locks(self):
        identity = self.start()['id']
        self.tickle()
        with self.runtime.database.transaction() as uow:
            uow.connection.execute('PRAGMA foreign_keys=OFF')
            uow.connection.execute("INSERT INTO browser_turns(id,browser_key,parent_principal_id,requester_kind,requester_id,state,created_at,updated_at) "
                                   "VALUES('t1','k',?, 'agent',?,'released','2026-11-22T03:00:00Z','2026-11-22T03:00:00Z')", (identity, identity))
        self.ok('session_report', {'kind': 'done', 'text': 'Written.', 'output': {'file': 'note.md'}}, ctx=self.ctx_of(identity))
        self.assertEqual(self.row(identity)['state'], 'running')              # not ended before its turn is
        self.chat.end_turn(identity)
        self.tickle()
        row = self.row(identity)
        self.assertEqual((row['state'], row['end_reason'], row['uses_browser']), ('ended', 'done', 1))
        with self.runtime.database.read() as uow:
            update = session_store.last_update(uow.connection, identity)
        self.assertTrue(update['text'].endswith(BROWSER_NOTE))
        self.assertIn(identity, self.chat.closed)
        self.assertIn(('locks', identity), self.chat.forgotten)
        self.assertIn(('opener', identity), self.chat.forgotten)

    def test_a_killed_process_gives_crashed_with_the_line_and_no_restart(self):
        identity = self.start()['id']
        self.tickle()
        self.chat.hosts.discard(identity)
        self.chat.views[identity] = {'open': False, 'phase': 'closed', 'closed_reason': 'host_gone'}
        self.tickle()
        self.assertEqual(self.row(identity)['state'], 'running')              # one absence is not a crash
        self.tickle()
        row = self.row(identity)
        self.assertEqual((row['state'], row['end_reason']), ('crashed', 'crashed'))
        with self.runtime.database.read() as uow:
            update = session_store.last_update(uow.connection, identity)
        self.assertEqual(update['kind'], 'crashed')
        self.assertTrue(update['text'].endswith(CRASH_LINE))
        self.tickle(3)
        self.assertEqual(len(self.chat.opened), 1)                             # never restarted
        self.assertIn(('locks', identity), self.chat.forgotten)

    def test_a_waiting_session_whose_host_closed_idle_stays_waiting(self):
        identity = self.start()['id']
        self.tickle()
        self.chat.end_turn(identity)
        self.tickle()
        self.chat.hosts.discard(identity)
        self.chat.views[identity] = {'open': False, 'phase': 'closed'}
        self.tickle(3)
        self.assertEqual(self.row(identity)['state'], 'waiting')

    def test_send_steers_a_live_session_and_reopens_an_ended_one_with_its_agent_active_again(self):
        identity = self.start()['id']
        self.tickle()
        self.ok('sessions_send', {'session_id': identity, 'text': 'Use a formal tone.'}, ctx=self.manager)
        self.assertEqual(self.chat.sent[-1][0], identity)
        self.assertIn('Use a formal tone.', self.chat.sent[-1][1])
        self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager)
        self.assertEqual(self.row(identity)['state'], 'ended')
        self.chat.hosts.discard(identity)
        self.tickle()
        self.chat.hosts.discard(identity)
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.repository('agent_profiles').get(identity)['status'], 'inactive')
        self.sessions.paused.clear()
        with patch('qorqut.sessions.service.CAPTURE_GRACE_SECONDS', 0):
            pass
        self.ok('sessions_send', {'session_id': identity, 'text': 'One more thing.'}, ctx=self.manager)
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.repository('agent_profiles').get(identity)['status'], 'active')
        self.assertEqual(self.row(identity)['state'], 'queued')
        self.tickle()
        self.assertEqual((self.chat.opened[-1]['new'], 'One more thing.' in self.chat.opened[-1]['text']), (False, True))
        self.assertEqual(self.row(identity)['state'], 'running')

    def task_decision(self, task_id, text, at):
        from qorqut_operations.timeline import filing
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT OR IGNORE INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) '
                "VALUES(NULL,?,'Weekly note','open',?,'2026-11-01T00:00:00Z','2026-11-01T00:00:00Z')",
                (task_id, self.runtime.owner.principal_id))
            filing.write(uow.connection, {'type': 'task', 'id': task_id, 'project_id': None},
                         [{'action': 'add', 'kind': 'decision', 'text': text}], [], created_by=self.lead, at=at)

    def test_a_session_is_told_what_holds_on_its_tasks_at_the_opening_and_what_changed_at_a_reopening(self):
        self.task_decision('q7m4xk', 'Keep it to one page.', '2026-11-20T09:00:00.000000Z')
        identity = self.start(task_ids=['q7m4xk'])['id']
        self.tickle()
        opened = self.chat.opened[-1]['text']
        self.assertTrue(opened.startswith('Write the note.\n\nWhat holds on your Tasks:\n'), opened)
        self.assertIn('- Keep it to one page. (20 Nov)', opened)
        self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager)
        self.chat.hosts.discard(identity)
        self.tickle()
        self.task_decision('q7m4xk', 'Leave the prices out.', '2026-12-01T09:00:00.000000Z')
        self.ok('sessions_send', {'session_id': identity, 'text': 'One more thing.'}, ctx=self.manager)
        self.tickle()
        opened = self.chat.opened[-1]['text']
        self.assertRegex(opened, r'^Message from your manager:\n\nOne more thing\.\n\nNothing public in the owner.*\n\nChanges on your Tasks since ')
        self.assertIn('- New decision: Leave the prices out. (1 Dec)', opened)
        self.assertNotIn('Keep it to one page.', opened)

    def test_a_scheduled_run_with_a_task_opens_with_it_and_marks_what_is_newer_than_the_saved_brief(self):
        self.task_decision('q7m4xk', 'Keep it to one page.', '2026-11-20T09:00:00.000000Z')
        self.task_decision('q7m4xk', 'Skip holidays.', '2026-11-22T01:00:00.000000Z')     # after the schedule was saved
        self.schedule(task_ids=['q7m4xk'])
        self.tickle()
        opened = self.chat.opened[-1]['text']
        self.assertIn('- Keep it to one page. (20 Nov)', opened)
        self.assertIn('- Skip holidays. (22 Nov, newer than your brief)', opened)

    def host(self, *, confirms=True, closes=True):
        """A running host that notes what it is asked: ``confirms`` a live change, ``closes`` after the turn."""
        calls = []

        def command(name, model=None, effort=None, timeout=None):
            calls.append((name, model, effort))
            return {'status': 'ok', 'accepted': confirms}

        def close(mode='graceful', timeout=None):
            calls.append(('close', mode))
            if not closes:
                raise RuntimeError('no host')
            return {'status': 'ok', 'state': 'ready'}
        self.chat.managed.handle = lambda agent: NS(client=NS(command=command, close=close)) if agent in self.chat.hosts else None
        return calls

    def models(self, *entries):
        file = session_models.path(self.runtime.paths)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({'default': 'sonnet', 'models': [
            {'name': 'sonnet', 'client': 'claude', 'model': 'claude-sonnet-5-5'},
            {'name': 'haiku', 'client': 'claude', 'model': 'claude-haiku-5-5'}, *entries]}))

    def test_model_set_within_a_provider_is_live_only_when_the_client_confirms(self):
        identity = self.start()['id']
        self.tickle()
        calls = self.host()
        out = self.ok('sessions_model_set', {'session_id': identity, 'model': 'haiku', 'effort': 'low'}, ctx=self.manager)
        self.assertEqual(calls, [('model', 'claude-haiku-5-5', 'low')])
        self.assertTrue(out['applied_live'])
        self.assertEqual((self.row(identity)['model'], self.row(identity)['effort']), ('haiku', 'low'))
        calls = self.host(confirms=False)
        out = self.ok('sessions_model_set', {'session_id': identity, 'model': 'sonnet'}, ctx=self.manager)
        self.assertEqual(calls, [('model', 'claude-sonnet-5-5', None), ('close', 'after_turn')])
        self.assertEqual((out['applied_live'], out['takes_effect'].startswith('After the current turn')), (False, True))

    def test_a_model_of_another_provider_closes_the_process_and_continues_the_conversation(self):
        self.models({'name': 'bridge', 'client': 'claude', 'command': sys.executable})
        identity = self.start()['id']
        self.tickle()
        calls = self.host()
        out = self.ok('sessions_model_set', {'session_id': identity, 'model': 'bridge'}, ctx=self.manager)
        self.assertEqual(calls, [('close', 'after_turn')])
        self.assertEqual((out['applied_live'], self.row(identity)['model']), (False, 'bridge'))
        self.chat.hosts.discard(identity)                                       # the turn ended and the host closed
        self.chat.views[identity] = {'open': False, 'phase': 'closed'}
        self.tickle(3)
        self.assertEqual(self.row(identity)['state'], 'waiting')
        self.ok('sessions_send', {'session_id': identity, 'text': 'Go on.'}, ctx=self.manager)
        self.tickle()
        self.assertFalse(self.chat.opened[-1]['new'])
        self.assertEqual(self.row(identity)['state'], 'running')
        self.host(closes=False)
        self.refused('sessions_model_set', {'session_id': identity, 'model': 'sonnet'}, ctx=self.manager, code='operation_unavailable')
        self.assertEqual(self.row(identity)['model'], 'bridge')                 # not reached: nothing was changed

    def test_a_model_that_cannot_continue_the_conversation_is_refused(self):
        self.models({'name': 'elsewhere', 'client': 'claude', 'model': 'x', 'home': '/other/home'},
                    {'name': 'text', 'client': 'claude', 'model': 'y', 'pictures': False})
        identity = self.start()['id']
        self.tickle()
        self.host()
        self.refused('sessions_model_set', {'session_id': identity, 'model': 'elsewhere'}, ctx=self.manager, says='another folder')
        transcript = self.root / 'talk.jsonl'
        picture = {'type': 'tool_result', 'content': [{'type': 'image', 'source': {'type': 'base64', 'data': 'aGk='}}]}
        transcript.write_text(json.dumps({'type': 'user', 'message': {'content': [picture]}}, separators=(',', ':')) + '\n')
        with patch('qorqut.native_chat.store.agent_captures', lambda conn, agent: [{'transcript_path': str(transcript)}]):
            self.refused('sessions_model_set', {'session_id': identity, 'model': 'text'}, ctx=self.manager, says='holds some')
            transcript.write_text('{"type":"user","message":{"content":"a text about \\"type\\":\\"image\\""}}\n')
            self.assertFalse(self.ok('sessions_model_set', {'session_id': identity, 'model': 'text'}, ctx=self.manager)['applied_live'])

    def test_the_types_list_names_the_models_and_what_each_cannot_do(self):
        self.models({'name': 'text', 'client': 'claude', 'model': 'y', 'pictures': False, 'web_search': False,
                     'context_tokens': 200000, 'note': 'For long plain work.'})
        models = {item['name']: item for item in self.ok('sessions_types_list', {}, ctx=self.manager)['models']}
        self.assertEqual(models['sonnet'], {'name': 'sonnet', 'client': 'claude', 'default': True})
        self.assertEqual(models['text']['limits'], ['takes no pictures and no PDF pages', 'has no web search',
                                                    'holds 200,000 tokens', 'For long plain work.'])

    def test_tools_a_workflow_names_and_the_session_lacks_are_found(self):
        def plugin_of(name):
            if name not in ('film_make', 'film_check', 'tasks_get'):
                raise DomainError('not_found', name)
            return None
        extensions = NS(extension_of=lambda name: 'film' if name.startswith('film_') else None)
        text = 'Call mcp__qorqut__film_make, then film_check on some_file_name and tasks_get.'
        self.assertEqual(grants.missing_tools(NS(required_plugin_for=plugin_of), extensions, text, {'other'}),
                         {'film': ['film_check', 'film_make']})
        self.assertEqual(grants.missing_tools(NS(required_plugin_for=plugin_of), extensions, text, {'film'}), {})

    def test_model_set_on_a_session_without_a_host_only_stores_and_refuses_unknown_or_other_client(self):
        identity = self.start()['id']                                # queued: no host yet
        out = self.ok('sessions_model_set', {'session_id': identity, 'model': 'haiku'}, ctx=self.manager)
        self.assertEqual((out['applied_live'], out['takes_effect']), (False, 'When the session starts.'))
        self.assertEqual(self.row(identity)['model'], 'haiku')
        self.refused('sessions_model_set', {'session_id': identity, 'model': 'no-such-model'}, ctx=self.manager)
        self.refused('sessions_model_set', {'session_id': identity}, ctx=self.manager)
        self.refused('sessions_model_set', {'session_id': identity, 'model': 'haiku'}, ctx=self.ctx_of(identity), code='forbidden')

    def test_a_model_set_on_a_scheduled_session_that_is_not_settled_is_refused_and_the_session_opens_as_its_schedule_says(self):
        identity = self.schedule(effort='high')
        self.refused('sessions_model_set', {'session_id': identity, 'model': 'haiku'}, ctx=self.manager, code='busy')
        self.refused('sessions_model_set', {'session_id': identity, 'effort': 'low'}, ctx=self.manager, code='busy')
        self.tickle()
        row = self.row(identity)
        self.assertEqual((row['state'], row['model'], row['effort']), ('running', 'sonnet', 'high'))
        self.assertEqual([item['text'] for item in self.chat.opened], ['Do it.\n\n' + NONE])

    def test_an_ended_session_is_deactivated_after_its_capture(self):
        identity = self.start()['id']
        self.tickle()
        self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager)
        self.chat.hosts.discard(identity)
        self.now += timedelta(seconds=600)
        self.tickle()
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.repository('agent_profiles').get(identity)['status'], 'inactive')

    def test_a_session_cannot_message_start_or_close_a_task_and_policy_denies_cards(self):
        identity = self.start()['id']
        ctx = self.ctx_of(identity)
        for operation, args in (('sessions_wait', {}), ('sessions_list', {}), ('sessions_send', {'session_id': identity, 'text': 'x'})):
            self.refused(operation, args, ctx=ctx, code='forbidden')

    def test_list_and_get_and_types(self):
        identity = self.start()['id']
        listed = self.ok('sessions_list', {}, ctx=self.manager)['sessions']
        self.assertEqual([item['id'] for item in listed], [identity])
        got = self.ok('sessions_get', {'session_id': identity}, ctx=self.manager)['session']
        self.assertEqual(got['brief'], 'Write the note.')
        saved = self.ok('sessions_type_save', {'type': {'id': 'writer', 'title': 'Writer', 'description': 'Writes.',
                                                        'instructions': 'Write well.', 'toolkits': []}}, ctx=self.manager)
        self.assertEqual(saved['type']['id'], 'writer')
        ids = [item['id'] for item in self.ok('sessions_types_list', {}, ctx=self.manager)['types']]
        self.assertEqual(ids, ['general', 'writer'])
        view = self.start(type='writer')
        self.assertTrue(self.row(view['id'])['folder'].startswith('agents/writer/sessions/'))
        self.assertTrue((self.runtime.paths.operations / 'agents' / view['id'] / 'BRIEF.md').read_text().startswith('Write well.'))

    def test_list_filters_task_and_title_or_brief(self):
        with self.runtime.database.transaction() as uow:
            for task_id in ('task-one', 'task-two'):
                uow.connection.execute(
                    "INSERT INTO tasks(project_id,id,title,status,created_by,created_at,updated_at) "
                    "VALUES(NULL,?,'Task','open',?,'2026-11-22T00:00:00Z','2026-11-22T00:00:00Z')",
                    (task_id, self.runtime.owner.principal_id))
        ended = self.start(title='First film', brief='Make a trailer', task_ids=['task-one'])['id']
        active = self.start(title='Second film', brief='Make a portrait', task_ids=['task-one', 'task-two'])['id']
        other = self.start(title='Third', brief='Write a TRAILER', task_ids=['task-two'])['id']
        self.ok('sessions_stop', {'session_id': ended}, ctx=self.manager)
        def ids(**args):
            return {row['id'] for row in self.ok('sessions_list', args, ctx=self.manager)['sessions']}
        self.assertEqual(ids(), {active, other})
        self.assertEqual(ids(task_id='task-one'), {ended, active})
        self.assertEqual(ids(task_id='task-one', state='active'), {active})
        self.assertEqual(ids(task_id='task-one', query='FILM'), {ended, active})
        self.assertEqual(ids(state='all', query='trailer'), {ended, other})
        self.assertEqual(ids(task_id='task-two', query='trailer'), {other})

    def test_type_save_preview_covers_new_creation_and_existing_edit(self):
        self.held.add('sessions_type_save')
        long_instructions = 'Produce a short garden tour film with calm voiceover breaks. ' * 8
        created_args = {'type': {
            'id': 'garden-tour-film',
            'title': 'Garden tour film',
            'description': 'Cuts garden tour videos for spring visitors.',
            'toolkits': ['video', 'slides'],
            'client': 'claude',
            'model': 'sonnet',
            'instructions': long_instructions,
        }}
        created = self.call('sessions_type_save', created_args, ctx=self.manager)
        self.assertEqual(created.status, 'signoff_required', created.error and plain(created.error))
        again = self.call('sessions_type_save', created_args, ctx=self.manager)
        self.assertEqual(again.status, 'signoff_required', again.error and plain(again.error))
        with self.runtime.database.read() as uow:
            card = uow.repository('signoffs', project_id=None).get(created.signoff['id'])
            repeat_card = uow.repository('signoffs', project_id=None).get(again.signoff['id'])
        self.assertEqual(card['preview_json'], repeat_card['preview_json'])
        change, = card['preview_json']['changes']
        self.assertEqual(change['resource'], {'resource_type': 'agent_type', 'resource_id': 'new', 'label': 'Agent type'})
        self.assertTrue(all(field['before'] is None for field in change['fields']))
        fields = {field['path']: field['after'] for field in change['fields']}
        self.assertEqual(set(fields), {'id', 'title', 'description', 'toolkits', 'client', 'model', 'instructions'})
        self.assertEqual(fields['instructions'], long_instructions)
        self.assertGreater(len(fields['instructions']), 300)
        self.assertEqual(card['preview_json']['effects'], [
            'Writes operations/agents/garden-tour-film/type.yaml. Toolkits: video, slides.',
        ])

        # Save the type on disk, then verify a subsequent sessions_type_save previews the edit diffs.
        session_types.save(self.runtime.paths, created_args['type'])
        edited = self.call('sessions_type_save', {'type': {
            'id': 'garden-tour-film',
            'title': 'Garden tour film v2',
            'description': 'Cuts and captions garden visit videos.',
            'toolkits': ['video'],
            'model': 'sonnet',
            'effort': 'high',
            'workflow': 'flows/tour-cut',
            'instructions': 'Updated instructions.',
        }}, ctx=self.manager)
        self.assertEqual(edited.status, 'signoff_required', edited.error and plain(edited.error))
        with self.runtime.database.read() as uow:
            edit_card = uow.repository('signoffs', project_id=None).get(edited.signoff['id'])
        edit_change, = edit_card['preview_json']['changes']
        self.assertEqual(edit_change['resource'], {
            'resource_type': 'agent_type', 'resource_id': 'garden-tour-film', 'label': 'Agent type: garden-tour-film',
        })
        diffs = {field['path']: (field['before'], field['after']) for field in edit_change['fields']}
        self.assertEqual(diffs, {
            'client': ('claude', None),
            'description': ('Cuts garden tour videos for spring visitors.', 'Cuts and captions garden visit videos.'),
            'effort': (None, 'high'),
            'instructions': (long_instructions, 'Updated instructions.'),
            'title': ('Garden tour film', 'Garden tour film v2'),
            'toolkits': (['video', 'slides'], ['video']),
            'workflow': (None, 'flows/tour-cut'),
        })
        self.assertEqual(edit_card['preview_json']['effects'], [
            'Writes operations/agents/garden-tour-film/type.yaml. Toolkits: video.',
        ])

    def test_the_owner_listing_has_the_contract_shape_and_order(self):
        first = self.start(title='First')['id']
        second = self.start(title='Second')['id']
        self.tickle()
        self.ok('sessions_stop', {'session_id': first}, ctx=self.manager)
        data = sessions_view(self.runtime, 'all')['sessions']
        self.assertEqual([item['id'] for item in data], [second, first])
        self.assertEqual(sorted(data[0]), sorted(['id', 'title', 'type', 'state', 'manager_id', 'task_ids', 'client', 'model',
                                                 'created_at', 'started_at', 'ended_at', 'end_reason', 'last_update',
                                                 'reason', 'last_activity_at']))
        self.assertEqual([item['id'] for item in sessions_view(self.runtime, 'active')['sessions']], [second])
        from qorqut.sessions.view import require_not_session
        with self.assertRaises(DomainError) as caught:
            require_not_session(self.runtime.database, first)
        self.assertEqual(caught.exception.code, 'session_read_only')
        require_not_session(self.runtime.database, self.worker)

    def test_the_session_transcript_folder_is_the_agent_folder_and_the_scanner_skips_the_type_folder(self):
        view = self.start()
        paths = self.runtime.paths
        from qorqut.composition.locations import agent_workspace
        self.assertEqual(agent_workspace(paths, view['id']), paths.operations / 'agents' / view['id'])
        self.assertEqual(paths.agent_transcripts(view['id']), paths.operations / 'agents' / view['id'] / 'transcripts')

    def test_the_session_transcript_is_found_by_the_trace_past_the_type_folder_and_link(self):
        from qorqut.trace.store import archive_folder
        view = self.start()
        root = self.runtime.paths.operations.parent
        archive = self.runtime.paths.operations / 'agents' / view['id'] / 'transcripts' / 'claude' / 'conv1'
        archive.mkdir(parents=True)
        (archive / 'payload.raw').write_bytes(b'{}')
        self.assertEqual(archive_folder(root, 'claude', 'conv1'), archive)
        self.assertEqual(archive_folder(root, 'claude', 'conv1', agent_id=view['id']), archive)
        link = self.runtime.paths.operations / self.row(view['id'])['folder']
        self.assertTrue((link / 'transcripts' / 'claude' / 'conv1' / 'payload.raw').is_file())     # the owner's view reaches it

    def test_session_gets_table_tools_and_clamps_managers_signoff_or_deny(self):
        from dataclasses import replace
        import yaml
        import qorqut_agentic
        from qorqut_operations.tables import TableOperations
        from qorqut.agents.models import AgentProfile
        from qorqut.agents.resolver import effective_tool_policy
        from qorqut.browser.operations import register_browser_operation
        from qorqut.catalog.packages import load_package

        defaults = Path(qorqut_agentic.__file__).resolve().parent / 'resources/defaults'
        registry = self.runtime.application.registry
        TableOperations(self.runtime.database, self.root, lambda project: self.root, clock=lambda: self.now).register(registry)
        register_browser_operation(NS(registry=registry))
        session_role = load_package(defaults, 'roles/imported-roles/native/roles/session/role.yaml', 'role', registry)
        ordubashy_manifest = yaml.safe_load((defaults / 'roles/imported-roles/native/roles/ordubashy/role.yaml').read_text(encoding='utf-8'))
        known = {entry.name for entry in registry.entries()}
        ordubashy_manifest['default_tool_policy'] = {
            tool: mode for tool, mode in ordubashy_manifest['default_tool_policy'].items() if tool in known
        }
        roles = {
            'session': session_role,
            'ordubashy': NS(manifest=ordubashy_manifest, ref={'id': 'ordubashy', 'version': ordubashy_manifest['version'], 'digest': 'sha256:' + '0' * 64}),
        }
        self.runtime.resolver = NS(
            registry=registry,
            catalog=NS(get=lambda kind, ref, connection=None: roles[ref['id'] if isinstance(ref, dict) else ref]),
        )
        pin = {'id': 'session', 'version': session_role.version, 'digest': session_role.digest}
        granted_tools = ('tables_list', 'tables_get', 'tables_rows_list', 'tables_rows_write', 'browser_turn')

        def set_manager_profile(overrides=None):
            with self.runtime.database.transaction() as uow:
                row = uow.repository('agent_profiles').get(self.manager.principal_id)
                revision = row['revision'] + 1
                uow.repository('agent_profiles').update(
                    self.manager.principal_id,
                    {'profile_json': {
                        'schema_version': 2, 'agent_id': self.manager.principal_id, 'profile_revision': revision,
                        'name': 'ordubashy', 'display_name': 'Ordubashy', 'status': 'active', 'runtime': 'claude-code',
                        'role': roles['ordubashy'].ref,
                        'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']},
                        'assignment_brief': 'Coordinate work.', 'plugins': [],
                        'tool_policy': {'overrides': overrides or {}}, 'presentation': {},
                        'created_at': '2026-11-22T03:00:00Z',
                    }},
                    expected_revision=row['revision'],
                )
            self.manager = replace(self.manager, profile_revision=revision)

        def tools_for(identity):
            with self.runtime.database.read() as uow:
                raw = uow.repository('agent_profiles').get(identity)['profile_json']
            stored = json.loads(raw) if isinstance(raw, str) else raw
            profile = AgentProfile.from_dict(stored, registry, stored=True)
            rows = effective_tool_policy(profile, roles['session'], registry)
            return stored, {row['canonical_operation']: row for row in rows if row['canonical_operation'] in granted_tools}

        set_manager_profile()
        with patch('qorqut.sessions.service.published_role_pin', lambda connection, role: dict(pin)):
            open_session = self.start(title='Table and browser work')['id']
            open_stored, open_tools = tools_for(open_session)
            for name in granted_tools:
                self.assertNotIn(name, open_stored['tool_policy']['overrides'])
                self.assertEqual((open_tools[name]['effective_mode'], open_tools[name]['available']), ('allow', True), name)

            set_manager_profile({'tables_rows_write': 'signoff', 'tables_get': 'deny', 'browser_turn': 'deny'})
            clamped_session = self.start(title='Clamped table and browser work')['id']
            clamped_stored, clamped_tools = tools_for(clamped_session)
            self.assertEqual(clamped_stored['tool_policy']['overrides'],
                             {'tables_get': 'deny', 'tables_rows_write': 'signoff', 'browser_turn': 'deny'})
            for name in ('tables_list', 'tables_rows_list'):
                self.assertEqual((clamped_tools[name]['effective_mode'], clamped_tools[name]['available']), ('allow', True), name)
            for name in ('tables_get', 'tables_rows_write', 'browser_turn'):
                self.assertEqual((clamped_tools[name]['effective_mode'], clamped_tools[name]['available']), ('deny', False), name)


class SessionRepairTests(SessionCase):
    """Further cases: restarts, compare-and-set writes, busy opens, links, the wait."""

    def setUp(self):
        super().setUp()
        self.sessions.booted = True

    def updates(self, identity):
        with self.runtime.database.read() as uow:
            return session_store.updates_of(uow.connection, identity)

    def test_a_starting_row_nobody_opens_is_queued_again_and_does_not_use_the_cap(self):
        ids = [self.start(title=f'W{number}')['id'] for number in range(2)]
        with self.runtime.database.transaction() as uow:
            for identity in ids:
                session_store.change(uow.connection, identity, state='starting')
        self.tickle(2)
        self.assertEqual({self.row(identity)['state'] for identity in ids}, {'running'})

    def test_a_stop_during_the_open_stays_stopped(self):
        identity = self.start()['id']
        original = self.chat.open

        def open_then_stop(*args, **kwargs):
            result = original(*args, **kwargs)
            self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager)
            return result
        self.chat.opener.open = open_then_stop
        self.tickle()
        self.assertEqual(self.row(identity)['state'], 'ended')
        self.assertIn(identity, self.chat.closed)

    def test_a_report_during_the_open_is_not_overwritten_and_the_turn_is_not_lost(self):
        identity = self.start()['id']
        original = self.chat.open

        def open_then_report(*args, **kwargs):
            result = original(*args, **kwargs)
            self.ok('session_report', {'kind': 'question', 'text': 'Which tone?'}, ctx=self.ctx_of(identity))
            return result
        self.chat.opener.open = open_then_report
        self.tickle()
        self.assertEqual(self.row(identity)['state'], 'waiting')
        self.chat.end_turn(identity)
        self.tickle(2)
        self.assertEqual([item['kind'] for item in self.updates(identity)], ['question'])

    def test_a_send_to_an_idle_closed_session_reopens_it_and_it_is_never_crashed(self):
        identity = self.start()['id']
        self.tickle()
        self.chat.end_turn(identity)
        self.tickle()
        self.chat.hosts.discard(identity)
        self.chat.views[identity] = {'open': False, 'phase': 'closed'}
        self.ok('sessions_send', {'session_id': identity, 'text': 'Again.'}, ctx=self.manager)
        self.assertEqual(self.row(identity)['state'], 'queued')
        self.assertEqual(self.chat.sent, [])
        self.tickle()
        self.assertEqual(self.row(identity)['state'], 'running')
        self.assertNotIn('crashed', [item['kind'] for item in self.updates(identity)])

    def test_open_busy_is_retried_and_never_counts_toward_the_crash(self):
        from qorqut_operations.contracts import DomainError as Refusal
        identity = self.start()['id']
        original, calls = self.chat.open, []

        def busy_then_open(*args, **kwargs):
            calls.append(1)
            if len(calls) <= 6:
                raise Refusal('open_busy', 'Several sessions are starting right now', retryable=True)
            return original(*args, **kwargs)
        self.chat.opener.open = busy_then_open
        for _ in range(8):
            self.sessions.paused.clear()
            self.tickle()
        self.assertEqual(self.row(identity)['state'], 'running')
        self.assertEqual(self.updates(identity), [])

    def test_the_pass_opens_at_most_one_batch_and_writes_nothing_when_nothing_changed(self):
        ids = [self.start(title=f'B{number}')['id'] for number in range(8)]
        self.tickle()
        from qorqut.sessions.service import OPEN_BATCH
        self.assertEqual([self.row(identity)['state'] for identity in ids].count('running'), OPEN_BATCH)
        self.tickle()
        self.assertEqual([self.row(identity)['state'] for identity in ids].count('running'), 8)
        labels = []
        original = self.runtime.database.transaction

        def watching(*args, **kwargs):
            labels.append(kwargs.get('operation'))
            return original(*args, **kwargs)
        self.runtime.database.transaction = watching
        try:
            self.tickle(2)
        finally:
            self.runtime.database.transaction = original
        self.assertNotIn('sessions.settle', labels)

    def test_the_owners_links_are_made_again_after_a_restore(self):
        identity = self.start()['id']
        row = self.row(identity)
        link = self.runtime.paths.operations / row['folder']
        link.unlink()
        self.sessions.booted = False
        self.sessions.step()
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (self.runtime.paths.operations / 'agents' / identity).resolve())

    def test_a_backup_walk_skips_the_session_links_and_still_refuses_other_links(self):
        from qorqut.storage import recovery
        identity = self.start()['id']
        agents = self.runtime.paths.operations / 'agents'
        found = {path.name for path in recovery._walk(agents)}
        self.assertIn('BRIEF.md', found)
        self.assertEqual(sum(1 for path in recovery._walk(agents) if path.name == 'BRIEF.md'), 1)    # the folder, not its link
        (agents / 'general' / 'sessions' / 'stray').symlink_to(self.root)
        with self.assertRaises(DomainError):
            list(recovery._walk(agents))


class SessionStateTests(SessionCase):
    """What the manager is shown and told about a session is true, and the same in both places."""

    ERROR = 'API Error: 400 Only text content is supported by this deployment'

    def setUp(self):
        super().setUp()
        self.sessions.booted = True

    def opened(self, **values):
        identity = self.start(**values)['id']
        self.tickle()
        return identity

    def told(self, identity):
        with self.runtime.database.read() as uow:
            return [(item['kind'], item['text']) for item in reversed(session_store.updates_of(uow.connection, identity))]

    def kinds(self, identity):
        return [kind for kind, _ in self.told(identity)]

    def seen(self, identity):
        return self.ok('sessions_get', {'session_id': identity}, ctx=self.manager)['session']

    def log(self, identity, *events):
        """The event log the session's process leaves behind: ``(minutes after three, type, fields)``."""
        from qorqut.managed_runtime import state as host_state
        folder = host_state.agent_state(self.runtime.paths, identity)
        folder.mkdir(parents=True, exist_ok=True)
        for part in (folder.parent, folder):
            part.chmod(0o700)
        path = folder / host_state.EVENTS_FILE
        path.write_text(''.join(json.dumps({'seq': number, 'ts': f'2026-11-22T03:{minute:02d}:00.500Z', 'type': kind, **fields}) + '\n'
                                for number, (minute, kind, fields) in enumerate(events, 1)))
        path.chmod(0o600)

    def restart(self, *identities):
        """The service stops, every process with it, and a new one starts."""
        for identity in identities:
            self.chat.close(identity)
        self.sessions.booted = False
        self.sessions.paused.clear()
        self.now += timedelta(seconds=30)
        self.sessions.step()

    CLOSED = ('host_state', {'state': 'closing', 'reason': 'requested'})
    STOPPED = ('turn_finished', {'status': 'interrupted'})

    def test_a_turn_cut_by_a_restart_is_told_once_also_when_a_second_restart_follows(self):
        identity, starting = self.opened(title='One'), self.opened(title='Two')
        self.log(identity, (1, 'turn_started', {}), (2, *self.CLOSED), (2, *self.STOPPED))
        with self.runtime.database.transaction() as uow:
            session_store.change(uow.connection, starting, state='starting')
        self.now += timedelta(minutes=2)
        self.restart(identity, starting)
        self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['cut'], 'cut'))
        self.assertEqual((self.told(starting), self.row(starting)['state']), ([], 'queued'))       # opened again, brief intact
        self.restart(identity)
        self.tickle(3)
        self.assertEqual(self.kinds(identity), ['cut'])
        self.assertEqual([item['agent'] for item in self.chat.opened].count(identity), 1)           # its work is not started again
        with self.runtime.database.read() as uow:
            body = uow.connection.execute('SELECT body FROM agent_messages WHERE sender_id=?', (identity,)).fetchone()['body']
        self.assertTrue(body.startswith(f'Session "One" ({identity}): cut'))
        self.ok('sessions_send', {'session_id': identity, 'text': 'Carry on.'}, ctx=self.manager)
        self.tickle()
        self.assertEqual((self.chat.opened[-1]['new'], 'Carry on.' in self.chat.opened[-1]['text']), (False, True))
        self.restart(identity)                                               # the new turn is cut too: that is news
        self.assertEqual(self.kinds(identity), ['cut', 'cut'])

    def test_a_restart_says_nothing_of_a_session_that_ended_its_turn_asked_or_is_done(self):
        idle, asked, done = (self.opened(title=title) for title in ('Idle', 'Asked', 'Done'))
        self.chat.end_turn(idle)
        self.tickle()
        self.ok('session_report', {'kind': 'question', 'text': 'Which?'}, ctx=self.ctx_of(asked))
        self.ok('session_report', {'kind': 'done', 'text': 'Written.'}, ctx=self.ctx_of(done))
        self.log(idle, (1, 'turn_started', {}), (5, 'turn_finished', {'status': 'completed'}), (6, *self.CLOSED))
        for identity in (asked, done):
            self.log(identity, (1, 'turn_started', {}), (2, *self.CLOSED), (2, *self.STOPPED))
        self.now += timedelta(minutes=5)
        self.restart(idle, asked, done)
        self.tickle(3)
        self.assertEqual([self.kinds(identity) for identity in (idle, asked, done)], [['reply'], ['question'], ['done']])
        self.assertEqual([self.seen(identity)['state'] for identity in (idle, asked, done)], ['turn_ended', 'question', 'done'])

    def test_a_turn_the_program_started_is_shown_as_work_and_its_cut_is_told(self):
        identity = self.opened()
        self.chat.end_turn(identity)
        self.tickle()
        self.assertEqual(self.seen(identity)['state'], 'turn_ended')
        self.chat.views[identity].update(activity='Reading a file', last_activity_at='2026-11-22T03:06:30.000Z')
        seen = self.seen(identity)
        self.assertEqual((seen['state'], seen['last_activity_at']), ('running', '2026-11-22T03:06:30.000Z'))
        self.assertEqual(sessions_view(self.runtime, 'active')['sessions'][0]['state'], 'running')
        self.log(identity, (1, 'turn_started', {}), (5, 'turn_finished', {'status': 'completed'}), (6, 'activity', {}), (7, *self.CLOSED))
        self.now += timedelta(minutes=8)
        self.restart(identity)
        self.assertEqual(self.kinds(identity), ['reply', 'cut'])

    def test_background_work_after_a_turn_is_running_and_a_question_stays_a_question(self):
        identity, asked = self.opened(title='Builds'), self.opened(title='Asks')
        self.ok('session_report', {'kind': 'question', 'text': 'Which?'}, ctx=self.ctx_of(asked))
        for each in (identity, asked):
            self.chat.end_turn(each, background=1)
        self.tickle()
        self.assertEqual([self.seen(each)['state'] for each in (identity, asked)], ['running', 'question'])
        self.assertEqual(self.kinds(identity), ['reply'])                    # the turn itself has ended
        self.chat.views[identity]['background'] = 0
        self.assertEqual(self.seen(identity)['state'], 'turn_ended')
        self.log(identity, (1, 'turn_started', {}), (2, 'background_tasks', {'count': 1}), (5, 'turn_finished', {'status': 'completed'}),
                 (7, *self.CLOSED))
        self.now += timedelta(minutes=8)
        self.restart(identity)
        self.restart(identity)
        self.assertEqual(self.kinds(identity), ['reply', 'cut'])

    def test_a_model_change_that_closes_the_process_after_the_turn_cuts_nothing(self):
        for told_first in (True, False):
            identity = self.opened(title=f'Told {told_first}')
            at = (self.now + timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
            self.chat.said_at, self.now = at, self.now + timedelta(minutes=2)
            if told_first:
                self.chat.end_turn(identity, at)
                self.tickle()
            minute = int(at[14:16])
            self.log(identity, (minute, 'background_tasks', {'count': 1}), (minute, 'turn_finished', {'status': 'completed'}),
                     (minute, 'host_state', {'state': 'closing', 'reason': 'after_turn'}))
            self.chat.close(identity)
            self.tickle(3)
            self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['reply'], 'turn_ended'))
            self.assertTrue(self.ok('sessions_send', {'session_id': identity, 'text': 'Go on.'}, ctx=self.manager)['reopened'])
            self.tickle()
            self.assertEqual((self.chat.opened[-1]['agent'], self.chat.opened[-1]['new']), (identity, False))

    def test_a_restart_the_program_makes_by_itself_is_no_cut(self):
        identity = self.opened()
        self.chat.close(identity)
        self.chat.restarting.add(identity)
        self.tickle(4)
        self.assertEqual((self.told(identity), self.seen(identity)['state']), ([], 'running'))
        self.chat.restarting.clear()                                         # it never opened again
        self.tickle(2)
        self.assertEqual(self.kinds(identity), ['cut'])

    def test_the_updater_closing_the_processes_first_still_gives_the_true_end(self):
        cut, over = self.opened(title='Cut'), self.opened(title='Over')
        self.chat.said_at = '2026-11-22T02:10:00Z'                           # said before the turn that is reported
        self.log(cut, (1, 'turn_started', {}), (2, *self.CLOSED))
        self.log(over, (1, 'turn_started', {}), (2, 'turn_finished', {'status': 'error', 'error': 'The server is busy'}), (3, *self.CLOSED))
        for identity in (cut, over):
            self.chat.close(identity)
        self.tickle(3)
        self.assertEqual(self.kinds(cut), ['cut'])
        self.assertEqual([(kind, 'The server is busy' in text) for kind, text in self.told(over)], [('failed', True)])

    def test_an_update_carries_only_text_of_its_own_turn(self):
        identity = self.opened()
        self.chat.said_at = '2026-11-22T02:10:00Z'
        self.chat.end_turn(identity)
        self.now += timedelta(minutes=4, seconds=35)
        self.tickle()
        self.assertEqual(self.told(identity), [])                            # its text may still be on the way
        self.assertEqual(self.seen(identity)['state'], 'turn_ended')
        self.now += timedelta(seconds=30)
        self.tickle()
        self.assertEqual(self.told(identity), [('reply', NO_TEXT)])

    def test_a_turn_that_fails_after_an_earlier_report_is_told_as_a_failure(self):
        def end(**values):
            self.now += timedelta(minutes=1)
            self.chat.end_turn(identity, self.sessions.now(), **values)
            self.now += timedelta(minutes=1)
        for still_open in (True, False):
            identity = self.opened(title=f'Open {still_open}')
            self.ok('session_report', {'kind': 'blocked', 'text': 'No access.'}, ctx=self.ctx_of(identity))
            end()
            self.tickle()
            if not still_open:
                self.chat.close(identity)
            self.ok('sessions_send', {'session_id': identity, 'text': 'Try now.'}, ctx=self.manager)
            self.tickle()
            self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['blocked'], 'running'))
            end(last_turn_status='error', turn_error='The server is busy')
            self.assertEqual(self.seen(identity)['state'], 'failed')
            self.tickle(2)
            self.assertEqual(self.kinds(identity), ['blocked', 'failed'])
            seen = self.seen(identity)
            self.assertEqual((seen['state'], 'The server is busy' in seen['reason'], seen['updates'][0]['output']), ('failed', True, None))
            waited = self.ok('sessions_wait', {'session_id': identity}, ctx=self.manager)['updates']
            self.assertEqual([update['kind'] for update in waited], ['blocked', 'failed'])

    def test_a_question_stays_open_while_the_program_wakes_the_session(self):
        identity = self.opened()
        self.ok('session_report', {'kind': 'question', 'text': 'Which?'}, ctx=self.ctx_of(identity))
        for at in ('2026-11-22T03:05:00Z', '2026-11-22T03:09:00Z'):
            self.chat.end_turn(identity, at)
            self.tickle()
        self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['question'], 'question'))

    def test_a_refused_picture_closes_the_session_to_messages_until_it_has_another_model(self):
        identity = self.opened()
        self.chat.end_turn(identity, last_turn_status='error', turn_error=self.ERROR)
        self.tickle()
        self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['cannot_continue'], 'cannot_continue'))
        self.chat.end_turn(identity, '2026-11-22T03:09:00Z', last_turn_status='error', turn_error=self.ERROR)      # woken by the program
        self.tickle()
        self.assertEqual(self.kinds(identity), ['cannot_continue'])
        self.refused('sessions_send', {'session_id': identity, 'text': 'Go on.'}, ctx=self.manager,
                     code='invalid_transition', says='refuses a picture')
        self.assertEqual((self.chat.sent, len(self.chat.opened)), ([], 1))
        self.chat.close(identity)
        self.ok('sessions_model_set', {'session_id': identity, 'model': 'haiku'}, ctx=self.manager)
        self.assertTrue(self.ok('sessions_send', {'session_id': identity, 'text': 'Go on.'}, ctx=self.manager)['reopened'])

    def test_a_full_conversation_is_work_while_it_is_replaced_and_the_end_when_it_cannot_be(self):
        flows, blocked = set(), set()
        self.runtime.compaction = NS(enabled=True, under_way=lambda agent: agent in flows, blocked=lambda agent: agent in blocked)
        self.addCleanup(delattr, self.runtime, 'compaction')
        identity = self.opened()
        full = {'last_turn_status': 'error', 'turn_error': 'Prompt is too long', 'turn_error_kind': 'context_full'}
        self.chat.end_turn(identity, **full)
        self.tickle()
        flows.add(identity)
        self.now += timedelta(minutes=10)
        self.tickle(3)
        self.assertEqual((self.told(identity), self.seen(identity)['state']), ([], 'running'))
        flows.clear()
        blocked.add(identity)                                                # the fresh conversation was full at once too
        self.tickle()
        self.assertEqual((self.kinds(identity), self.seen(identity)['state']), (['cannot_continue'], 'cannot_continue'))
        self.refused('sessions_send', {'session_id': identity, 'text': 'Go on.'}, ctx=self.manager,
                     code='invalid_transition', says='too long')

    def test_stopping_a_session_that_has_ended_answers_its_state(self):
        identity = self.opened()
        self.ok('session_report', {'kind': 'done', 'text': 'Written.'}, ctx=self.ctx_of(identity))
        self.refused('sessions_send', {'session_id': identity, 'text': 'One more.'}, ctx=self.manager,
                     code='invalid_transition', says='reported done')
        self.chat.end_turn(identity)
        self.tickle()
        self.assertEqual(self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager),
                         {'session_id': identity, 'state': 'done', 'already_ended': True})
        self.assertEqual(self.row(identity)['end_reason'], 'done')


class SessionModelListTests(unittest.TestCase):
    def test_one_bad_entry_disables_only_that_entry_when_reading(self):
        from qorqut.managed_runtime import session_models
        document = {'default': 'sonnet', 'models': [{'name': 'sonnet', 'client': 'claude', 'model': 'claude-sonnet-5-5'},
                                                    {'name': 'gone', 'client': 'claude', 'command': '/nonexistent/wrapper'}]}
        with self.assertRaises(DomainError):
            session_models.validate(document)
        read = session_models.validate(document, strict=False)
        self.assertEqual([item['name'] for item in read['models']], ['sonnet'])
