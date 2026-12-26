"""A session's end names the "working" Tasks nobody is on since, and shows it as ended among their workers."""
from dataclasses import replace
import json
from types import SimpleNamespace as NS
import unittest

from qorqut_operations.inbox.service import InboxService
from qorqut_operations.tasks.workers import project_workers

from qorqut.transport.mcp_presentation import INBOX_EVENT_FIELDS, select

from test_sessions_core import SessionCase


class LeftTaskTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.sessions.booted = True
        self.tasks = {}

    def working(self, title, *workers, project=None, next_step=''):
        """One "working" Task with these workers; this fixture has no Task engine, so the row is written as stored."""
        identity = 'tk%04d' % len(self.tasks)
        self.tasks[title] = identity
        fields = {'$task': {'next_step': next_step}} if next_step else {}
        with self.runtime.database.transaction() as uow:
            uow.connection.execute(
                'INSERT INTO tasks(project_id,id,title,status,worker_ids_json,fields_json,created_by,created_at,updated_at) '
                "VALUES(?,?,?,'working',?,?,?,'2026-11-22T00:00:00Z','2026-11-22T00:00:00Z')",
                (project, identity, title, json.dumps(list(workers)), json.dumps(fields), self.owner))
        return identity

    def workers(self, identity):
        with self.runtime.database.read() as uow:
            row = dict(uow.connection.execute('SELECT * FROM tasks WHERE id=?', (identity,)).fetchone())
            row['worker_ids_json'] = json.loads(row['worker_ids_json'])
            return project_workers(uow, row)['workers']

    def running(self, **values):
        identity = self.start(**values)['id']
        self.tickle()
        return identity

    def report(self, identity, kind='done'):
        self.ok('session_report', {'kind': kind, 'text': 'It is written.'}, ctx=self.ctx_of(identity))
        with self.runtime.database.read() as uow:
            return uow.connection.execute(
                'SELECT u.text,u.event_id,e.* FROM session_updates u JOIN inbox_events e ON e.id=u.event_id '
                'WHERE u.session_id=? ORDER BY u.rowid DESC LIMIT 1', (identity,)).fetchone()

    def noticed(self, row):
        """The event as an inbox row and a notice give it."""
        noop = lambda *a: None
        inbox = NS(sources={}, host=NS(decorate_before_extensions=noop, decorate_after_extensions=noop),
                   messages=NS(view=lambda message, *a: {'body': message['body']}))
        with self.runtime.database.read() as uow:
            full = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (row['event_id'],)).fetchone()
            item = InboxService.event_item(inbox, self.manager, full, uow)
        return select(item, INBOX_EVENT_FIELDS)

    def test_the_done_report_names_only_the_tasks_nobody_else_is_on(self):
        first, second = self.running(), self.running()
        alone = self.working('Alone', first, next_step='Send it to the printer')
        self.working('With another session', first, second)
        self.working('With the owner', first, self.owner)
        row = self.report(first)
        self.assertEqual(row['text'], 'It is written.\n\nStill "working", and nobody else is on them:\n'
                                      f'- {alone} Alone | next: Send it to the printer')
        self.assertIn(row['text'], self.noticed(row)['message']['body'])
        self.assertEqual(self.noticed(row)['unattended_tasks'],
                         [{'id': alone, 'title': 'Alone', 'next_step': 'Send it to the printer'}])
        # The other one is now the last: a session that has reported its end holds nothing.
        self.assertEqual([item['title'] for item in self.noticed(self.report(second))['unattended_tasks']],
                         ['With another session'])
        # Nothing was released, moved or changed.
        self.assertEqual([worker['id'] for worker in self.workers(alone)], [first])

    def test_a_question_is_no_end_and_an_end_without_such_tasks_adds_nothing(self):
        first = self.running()
        self.working('Alone', first)
        row = self.report(first, 'question')
        self.assertEqual(row['text'], 'It is written.')
        self.assertNotIn('unattended_tasks', self.noticed(row))
        self.assertEqual(self.report(self.running())['text'], 'It is written.')

    def test_stop_and_crash_name_them_and_the_worker_reads_as_ended_until_reopened(self):
        first = self.running()
        task = self.working('Alone', first)
        answer = self.ok('sessions_stop', {'session_id': first}, ctx=self.manager)
        self.assertEqual(answer['unattended_tasks'], [{'id': task, 'title': 'Alone'}])
        self.assertTrue(self.workers(task)[0]['ended'])
        self.ok('sessions_send', {'session_id': first, 'text': 'Go on.'}, ctx=self.manager)
        self.assertNotIn('ended', self.workers(task)[0])
        second = self.running()
        self.working('Crashed one', second)
        self.sessions.crash(second, 'the process died')
        with self.runtime.database.read() as uow:
            update = uow.connection.execute('SELECT text FROM session_updates WHERE session_id=?', (second,)).fetchone()
        self.assertIn('Crashed one', update['text'])

    def test_a_long_list_is_cut_and_counted(self):
        first = self.running()
        for number in range(12):
            self.working('Task %d' % number, first)
        answer = self.ok('sessions_stop', {'session_id': first}, ctx=self.manager)
        self.assertEqual((len(answer['unattended_tasks']), answer['unattended_tasks_more']), (10, 2))

    def test_a_task_of_a_project_the_manager_cannot_read_is_not_named(self):
        first = self.running()
        with self.runtime.database.transaction() as uow:
            uow.repository('projects').insert({'id': 'closed-project', 'slug': 'closed', 'name': 'Closed', 'workspace': 'closed'})
        self.working('Private', first, project='closed-project')
        previous = self.runtime.application.policy.context_for

        def context_for(agent, **kwargs):
            found = previous(agent, **kwargs)
            return replace(found, allowed_project_ids=frozenset()) if agent == self.manager.principal_id else found
        self.runtime.application.policy.context_for = context_for
        row = self.report(first)
        self.assertEqual(row['text'], 'It is written.')
        self.assertNotIn('unattended_tasks', self.noticed(row))


if __name__ == '__main__':
    unittest.main()
