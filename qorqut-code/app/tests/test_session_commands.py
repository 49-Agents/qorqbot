"""The owner's managed ``/compact`` and ``/clear`` facades over compaction rows and session replacement."""

from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import threading
import unittest
from uuid import uuid4

from qorqut_operations.contracts import DomainError

from qorqut.native_chat.arbiter import AgentLocks
from qorqut.native_chat.session_commands import CLEAR_NOTICE, SessionCommands

from test_compaction_handoff import HandoffCase

OLD, NEW = 'aaaaaaaa-0000-4000-8000-000000000001', 'bbbbbbbb-0000-4000-8000-000000000002'


class Opener:
    def __init__(self):
        self.running, self.fresh, self.error = None, NEW, None
        self.turned_on, self.wakes, self.replacements = [], [], []
        self.on_replace = None

    def turn_on(self, agent_id):
        self.turned_on.append(agent_id)

    def _conversation(self, agent_id):
        return self.running

    def wake(self, profile, source):
        self.wakes.append((profile['agent_id'], source))
        if self.error:
            raise self.error
        return 'waking'

    def replace(self, profile, closing, compose, key):
        if self.on_replace:
            self.on_replace()
        text = compose()
        self.replacements.append((profile['agent_id'], closing, text, key))
        if self.error:
            raise self.error
        self.running = self.fresh
        return self.fresh


class Backend:
    def __init__(self):
        self.wakes = 0

    def wake(self):
        self.wakes += 1


class Chat:
    def __init__(self, case):
        self.case = case
        self.database = case.db
        self.profile = {'agent_id': case.lead, 'workspace': str(case.workspace)}
        self.runtime = NS(application=case.app, compaction_handoff=case.tool, compaction=NS(enabled=True, _flows={}))
        self.arbiter = NS(locks=AgentLocks())
        self.opener, self.backend = Opener(), Backend()
        self.terminal = False
        self.managed_agent = case.lead
        self.binding = 'binding-0001'
        self.session_commands = SessionCommands(self)

    def _managed_session(self, principal_id, agent_id, expected_binding, *, pinned):
        if principal_id != self.case.owner or agent_id != self.managed_agent:
            raise DomainError('forbidden', 'Agent chat is for the installation owner')
        if self.terminal:
            raise DomainError('not_managed', 'This agent runs in its terminal')
        if expected_binding is not None:
            if not isinstance(expected_binding, str) or not 8 <= len(expected_binding) <= 120:
                raise DomainError('validation_error', 'The binding_id of the session being controlled is invalid')
            if expected_binding != self.binding:
                raise DomainError('terminal_changed', 'The agent conversation changed; try again')
        return self.profile, None

    def _compaction_view_for_row(self, row):
        return {'id': row['id'], 'reason': row['reason'], 'stage': 'replacing' if row['filed_at'] else 'asking',
                'requested_at': row['requested_at']}


class SessionCommandTests(HandoffCase):
    def setUp(self):
        super().setUp()
        self.workspace = Path(tempfile.mkdtemp(prefix='session-command-')).resolve()
        self.addCleanup(__import__('shutil').rmtree, self.workspace, True)
        self.chat = Chat(self)
        with self.db.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO native_session_owners(agent_id,consumer_id,binding_json,generation,desired_state) VALUES(?,?,?,?,?)',
                (self.lead, OLD, '{"runtime":"claude-code"}', 1, 'stopped'))

    def compact(self, **kwargs):
        return self.chat.session_commands.compact(self.owner, self.lead, **kwargs)

    def clear(self, key='clear-key-0001', **kwargs):
        return self.chat.session_commands.clear(self.owner, self.lead, key, **kwargs)

    def waiting(self):
        with self.db.read() as uow:
            return self.tool.rows(uow, self.lead)[0]

    def test_compact_creates_an_owner_row_and_wakes_an_asleep_off_agent(self):
        result = self.compact(expected_binding='binding-0001', note='  Keep the launch decision.  ')
        row = self.waiting()
        self.assertEqual(result['started'], True)
        self.assertTrue(result['waits_for_session'])
        self.assertEqual(result['compaction']['reason'], 'owner')
        self.assertEqual((row['reason'], row['request_json']),
                         ('owner', {'session_id': OLD, 'asks': 1, 'note': 'Keep the launch decision.',
                                    'first_asked_at': row['requested_at']}))
        self.assertEqual((self.chat.opener.turned_on, self.chat.opener.wakes, self.chat.backend.wakes),
                         ([self.lead], [(self.lead, 'compact')], 1))

    def watcher(self):
        """A registered Watcher with a selected conversation, as the agent the owner is controlling."""
        identity = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': 'Watcher'})
            uow.repository('agent_profiles', project_id=None).insert({
                'agent_id': identity, 'principal_id': identity, 'name': 'watcher', 'workspace': '/watcher', 'status': 'active',
                'profile_json': {'name': 'watcher', 'status': 'active', 'role': {'id': 'watcher'}, 'runtime': 'claude-code',
                                 'scope': {'kind': 'ecosystem', 'global_capabilities': ['read_global_context']}}})
            uow.connection.execute(
                'INSERT INTO native_session_owners(agent_id,consumer_id,binding_json,generation,desired_state) VALUES(?,?,?,?,?)',
                (identity, NEW, '{"runtime":"claude-code"}', 1, 'running'))
        return identity

    def test_compact_of_the_watcher_is_refused_for_a_finished_and_a_running_watch_and_writes_no_row(self):
        watcher = self.watcher()
        self.chat.managed_agent, self.chat.profile = watcher, {'agent_id': watcher, 'workspace': str(self.workspace)}
        for watch, running in (('finished', None), ('running', NEW)):
            with self.subTest(watch=watch):
                self.chat.opener.running = running
                with self.assertRaises(DomainError) as refused:
                    self.chat.session_commands.compact(self.owner, watcher)
                self.assertEqual((refused.exception.code, refused.exception.message), (
                    'compaction_not_kept',
                    'The Watcher keeps no handoff; each run starts fresh. Use New conversation to start over.'))
        self.assertEqual(self.rows(), [])
        self.assertEqual((self.chat.opener.turned_on, self.chat.opener.wakes, self.chat.backend.wakes), ([], [], 0))

    def test_compact_of_another_agent_still_works_while_a_watcher_is_registered(self):
        self.watcher()
        self.assertTrue(self.compact()['started'])
        self.assertEqual(self.waiting()['reason'], 'owner')

    def test_compact_note_validation_and_off_setting_refusals(self):
        for note in (12, 'x' * 2001):
            with self.subTest(note=str(note)[:20]), self.assertRaises(DomainError) as refused:
                self.compact(note=note)
            self.assertEqual(refused.exception.code, 'validation_error')
        self.assertEqual(self.compact(note='   ')['started'], True)
        self.assertIsNone(self.waiting()['request_json']['note'])

        with self.db.transaction() as uow:
            self.tool.opened(uow, self.waiting()['id'], ())
        self.chat.runtime.compaction.enabled = False
        with self.assertRaises(DomainError) as refused:
            self.compact()
        self.assertEqual(refused.exception.code, 'compaction_off')

    def test_compact_while_a_context_row_waits_is_a_no_op(self):
        with self.db.transaction() as uow:
            identity, _ = self.tool.ask(self.ctx(self.lead), uow, reason='context',
                                        context={'session_id': OLD, 'asks': 1})
        result = self.compact(note='This must not replace the context ask.')
        self.assertEqual((result['started'], result['compaction']['id'], result['compaction']['reason']),
                         (False, identity, 'context'))
        self.assertEqual((self.waiting()['reason'], len(self.rows())), ('context', 1))
        self.assertEqual(self.chat.opener.turned_on, [])

    def test_compact_refuses_terminals_and_missing_selection(self):
        self.chat.terminal = True
        with self.assertRaises(DomainError) as refused:
            self.compact()
        self.assertEqual(refused.exception.code, 'not_managed')
        self.chat.terminal = False
        with self.db.transaction() as uow:
            uow.connection.execute('DELETE FROM native_session_owners WHERE agent_id=?', (self.lead,))
        with self.assertRaises(DomainError) as refused:
            self.compact()
        self.assertEqual(refused.exception.code, 'not_found')

    def test_clear_replaces_the_running_conversation_with_the_exact_notice(self):
        self.chat.opener.running = OLD
        result = self.clear(expected_binding='binding-0001')
        row = next(row for row in self.rows() if row['reason'] == 'clear')
        self.assertEqual(result['cleared'], {'id': row['id'], 'closed': OLD, 'session': NEW})
        self.assertEqual(self.chat.opener.replacements, [(self.lead, OLD, CLEAR_NOTICE, 'clear:clear-key-0001')])
        self.assertEqual(row['opened_json'], {'closed': OLD, 'session': NEW, 'unanswered': []})
        self.assertEqual((self.chat.opener.turned_on, self.chat.backend.wakes), ([self.lead], 1))

    def test_clear_releases_the_arbiter_lock_while_replace_waits_for_the_new_session(self):
        acquired = threading.Event()

        def acquire_arbiter_lock():
            with self.chat.arbiter.locks(self.lead):
                acquired.set()

        def check_arbiter_lock_is_free():
            observer = threading.Thread(target=acquire_arbiter_lock, daemon=True)
            observer.start()
            self.assertTrue(acquired.wait(1), 'opener.replace ran while the arbiter lock was held')
            observer.join(1)
            self.assertFalse(observer.is_alive(), 'observer remained blocked on the arbiter lock')

        self.chat.opener.on_replace = check_arbiter_lock_is_free
        self.clear()

    def test_clear_without_a_running_session_passes_none_and_records_the_selected_conversation(self):
        result = self.clear()
        row = next(row for row in self.rows() if row['reason'] == 'clear')
        self.assertEqual(self.chat.opener.replacements, [(self.lead, None, CLEAR_NOTICE, 'clear:clear-key-0001')])
        self.assertEqual((result['cleared']['closed'], row['opened_json']['closed']), (OLD, OLD))

    def test_clear_idempotency_returns_the_first_result_even_after_its_binding_is_stale(self):
        first = self.clear()
        repeated = self.clear(expected_binding='stale-binding')
        self.assertEqual(repeated, first)
        self.assertEqual(len(self.chat.opener.replacements), 1)
        self.assertEqual(len([row for row in self.rows() if row['reason'] == 'clear']), 1)

    def test_clear_refusals_cover_key_validation_terminals_and_waiting_compaction(self):
        for key in ('short', None):
            with self.subTest(key=key), self.assertRaises(DomainError) as refused:
                self.clear(key=key)
            self.assertEqual(refused.exception.code, 'validation_error')
        self.chat.terminal = True
        with self.assertRaises(DomainError) as refused:
            self.clear()
        self.assertEqual(refused.exception.code, 'not_managed')
        self.chat.terminal = False
        with self.db.transaction() as uow:
            self.tool.ask(self.ctx(self.lead), uow, reason='owner', context={'session_id': OLD, 'asks': 1})
        with self.assertRaises(DomainError) as refused:
            self.clear()
        self.assertEqual(refused.exception.code, 'compaction_running')
        self.assertEqual(self.chat.opener.replacements, [])


if __name__ == '__main__':
    unittest.main()
