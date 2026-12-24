"""On-call's ``status``, ``history_search`` and ``history_read``, over a started service runtime, with a
stand-in for the live host and a synthetic Trace file."""
from datetime import datetime, timezone
import re
from types import SimpleNamespace
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.oncall import history, status

from private_thread_runtime import fill_row
from test_extension_runtime import EXAMPLE, RuntimeCase
import test_trace_read as fixtures
from test_trace_read import T

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def stamp(day, hour=12):
    return f'2026-12-{day:02d}T{hour:02d}:00:00.000000Z'


class Managed:
    def __init__(self):
        self.status = {'phase': 'working', 'turn_started_at': '2026-12-03T11:58:00.000Z', 'activity': 'Reading mail',
                       'last_activity_at': '2026-12-03T11:59:30.000Z', 'usage': {'tokens': 90_000, 'window': 200_000},
                       'last_error': 'A usage limit', 'pending': []}
        self.broken = False

    def handle(self, agent_id):
        if self.broken:
            raise RuntimeError('no socket')
        return SimpleNamespace(client=SimpleNamespace(status=lambda: self.status))


class OnCallReadTests(RuntimeCase):
    FOLDER = EXAMPLE

    def setUp(self):
        super().setUp()
        self.runtime = self.start()         # writes need the started backend
        self.runtime.managed_runtime = self.managed = Managed()
        with self.runtime.database.read() as uow:
            installation = uow.repository('installation').get('service')
        self.owner = installation['owner_principal_id']
        self.ordubashy = installation['management_coordinator_id']
        # The instance is shared by the class's tests: each one starts from no work of its own.
        with self.runtime.database.transaction() as uow:
            for table in ('attention_memberships', 'inbox_deliveries', 'tasks'):
                uow.connection.execute(f'DELETE FROM {table}')

    def sql(self, statement, *params):
        with self.runtime.database.transaction() as uow:
            return uow.connection.execute(statement, params).lastrowid

    def task(self, identity, title, state='open', *, updated=1, snoozed=None, line=None):
        fields = '{"$task":{"status_line":"%s"}}' % line if line else '{}'
        self.sql('INSERT INTO tasks(project_id,id,title,status,fields_json,created_by,created_at,updated_at,snoozed_until) '
                 'VALUES(NULL,?,?,?,?,?,?,?,?)', identity, title, state, fields, self.owner, stamp(1), stamp(updated), snoozed)

    def on_board(self, task, added):
        self.sql('INSERT INTO attention_memberships(id,agent_id,task_project_id,task_id,task_created_at,created_at) '
                 'VALUES(?,?,NULL,?,?,?)', new_id(), self.ordubashy, task, stamp(1), stamp(added))

    def event(self, source_id, visibility='{}', acknowledged=None):
        identity = self.sql('INSERT INTO inbox_events(project_id,source_type,source_id,event_type,summary,visibility_json,'
                            'created_at) VALUES(NULL,\'tasks\',?,\'updated\',\'x\',?,?)', source_id, visibility, stamp(2))
        self.sql('INSERT INTO inbox_deliveries(agent_id,event_id,acknowledged_at) VALUES(?,?,?)',
                 self.ordubashy, identity, acknowledged)

    def occurrence(self, identity, closed):
        with self.runtime.database.transaction() as uow:
            fill_row(uow.connection, 'reminder_occurrences', {
                'id': identity, 'closed_at': stamp(2) if closed else None, 'close_reason': 'dismissed' if closed else None})

    def owner_context(self):
        with self.runtime.database.read() as uow:
            return self.runtime.application.policy.context_for(self.owner, project_id=None, review_project_id=None,
                                                               uow=uow, source='dashboard')

    def question(self, title):
        result = self.runtime.application.invoke(
            self.owner_context(), 'signoffs_input_create', {'scope': 'global', 'request_key': new_id(), 'form': {
                'title': title, 'explanation': 'Say', 'kind': 'question', 'selection_mode': 'none'}},
            InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        return plain(result.data)['signoff']

    def text(self):
        return status.render(self.runtime, now=NOW)

    def pending(self):
        """The inbox count. The service keeps delivering another test's unhandled answer, so tests compare two counts."""
        return int(re.search(r'pending inbox items: (\d+)', self.text())[1])

    def test_the_live_turn_signoffs_board_tasks_and_inbox(self):
        signoff = self.question('Pay the invoice?')
        self.task('old', 'Oldest on the board', 'blocked', updated=1, line='waits for the bank')
        self.task('new', 'Newer on the board', 'working', updated=2)
        self.task('sleeping', 'Snoozed work', 'waiting', updated=1, snoozed=stamp(26))
        self.task('closed', 'Finished work', 'done')
        self.on_board('new', 2)
        self.on_board('old', 1)
        self.on_board('sleeping', 1)
        before = self.pending()     # the question's own events, and whatever another test left
        self.occurrence('gone', closed=True)
        self.occurrence('live', closed=False)
        self.event('old')
        self.event('old', '{"occurrence_id":"live"}')
        self.event('old', '{"occurrence_id":"gone"}')
        self.event('old', acknowledged=stamp(2))

        text = self.text()

        for expected in ('Turn: working, this turn started 2 min ago', 'Activity: Reading mail', 'Last activity: 30 s ago',
                         'Context: 45% full', 'Last error: A usage limit', 'signoffs waiting on the owner: ',
                         'Pay the invoice?', signoff['id'], 'Attention board: 2 items not snoozed',
                         '1 snoozed, left out above', '[snoozed until 2026-12-26]',
                         'Active Tasks: 2 not snoozed (blocked 1, working 1)', 'waits for the bank',
                         '1 snoozed Tasks left out.', '; 1 of closed reminders left out'):
            self.assertIn(expected, text)
        self.assertEqual(self.pending() - before, 2)
        board = text.split('## Attention board')[1].split('## Active Tasks')[0]
        self.assertLess(board.index('Oldest on the board'), board.index('Newer on the board'))
        self.assertNotIn('Finished work', text)

    def test_an_answer_not_yet_handled_is_listed(self):
        signoff = self.question('Which bank?')
        self.runtime.signoffs.respond(
            self.owner_context(), signoff['id'], notes='The second one', proposal_revision=signoff['proposal_revision'],
            payload_hash=signoff['payload_hash'], expected_status_revision=signoff['status_revision'],
            idempotency_key=new_id())

        answers = self.text().split("## Owner's answers not yet handled by Ordubashy: ")[1]

        self.assertIn('Which bank?', answers)
        self.assertIn(signoff['id'], answers)

    def test_a_long_state_stays_under_the_limit_and_says_what_it_left_out(self):
        for number in range(150):
            self.task(f'task-{number:03}', 'A long title ' * 20, 'blocked', line='reason ' * 40)
            self.on_board(f'task-{number:03}', 1)

        text = self.text()

        self.assertLess(len(text), status.LIMIT)
        self.assertIn('Attention board: 150 items', text)
        self.assertIn('more not shown)', text)
        self.assertIn('pending inbox items', text)

    def test_a_host_that_cannot_be_read_is_said_and_the_rest_still_answers(self):
        self.managed.broken = True

        text = self.text()

        self.assertIn('cannot be read right now', text)
        self.assertIn('## Active Tasks', text)

    def test_history_reads_only_what_ordubashy_was_part_of(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        trace = fixtures.Fixture(directory.name)
        self.addCleanup(trace.connection.close)
        mine = trace.add(T(9), 'assistant_text', 'The invoice is paid', agent=self.ordubashy, text='The invoice is paid')
        other = trace.add(T(10), 'assistant_text', 'The invoice draft', agent='someone-else', text='The invoice draft')
        trace.bodies.clear()
        parts = SimpleNamespace(application=self.runtime.application, paths=SimpleNamespace(instance_root=trace.root))
        tools = {tool.name: tool for tool in history.tools(parts, None)}

        found = tools['history_search'].handler(None, {'text': 'invoice'})
        period = tools['history_read'].handler(None, {'from': '2026-12-03', 'to': '2026-12-04'})
        opened = tools['history_read'].handler(None, {'event_id': mine})

        self.assertEqual((found['matches'], found['search']), (1, 'events text (FTS5)'))
        self.assertIn(mine, found['report'])
        self.assertNotIn(other, period['report'])
        self.assertEqual(opened['event']['id'], mine)
        for arguments, code in (({'event_id': other}, 'not_found'), ({}, 'validation_error')):
            with self.assertRaises(DomainError) as refused:
                tools['history_read'].handler(None, arguments)
            self.assertEqual(refused.exception.code, code)


if __name__ == '__main__':
    unittest.main()
