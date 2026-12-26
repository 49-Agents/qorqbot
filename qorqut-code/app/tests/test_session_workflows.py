"""A workflow run is a session: the start, the run's engine pass, the kickoff, the finish, an ended session and a refusal."""
from datetime import timedelta
import json
import unittest

from qorqut_operations.contracts import ChangeSet, DomainError, new_id, plain

from private_thread_runtime import report_task
from test_workflow_runs import PLAIN_REF, TOPIC_REF, RunCase


class SessionWorkflowTests(RunCase):
    def test_start_applies_directly_without_signoff_and_records_tasks_and_workflow(self):
        task_id = report_task(self.runtime, new_id())['id']
        args = {'title': 'Research the topic', 'brief': 'x' * 310, 'task_ids': [task_id, task_id],
                'workflow': TOPIC_REF, 'arguments': {'topic': 'bees'}}

        result = self.call('sessions_start', args, ctx=self.manager)
        self.assertEqual(result.status, 'ok', result.error and plain(result.error))
        self.assertIsNone(result.signoff)
        session = plain(result.data)['session']
        self.assertEqual(session['state'], 'queued')
        row = self.session_row(session['id'])
        run = self.run_of(session['id'])
        self.assertEqual(json.loads(row['task_ids_json']), [task_id])
        self.assertEqual((run['workflow_ref'], run['arguments_json']), (TOPIC_REF, {'topic': 'bees'}))
        with self.runtime.database.read() as uow:
            self.assertEqual(uow.connection.execute("SELECT COUNT(*) FROM signoffs WHERE operation_name='sessions_start'").fetchone()[0], 0)

    def start_run(self, **values):
        args = {'title': 'Plain run', 'workflow': PLAIN_REF, **values}
        return self.ok('sessions_start', args, ctx=self.manager)['session']

    def run_of(self, session_id):
        return self.record(session_id)

    def test_a_workflow_start_makes_the_session_and_its_run_together(self):
        view = self.start_run()
        row, run = self.session_row(view['id']), self.run_of(view['id'])
        self.assertEqual((row['state'], row['type']), ('queued', 'general'))
        self.assertEqual((run['agent_id'], run['workflow_ref'], run['state'], run['requested_kind'], run['engine_run_id']),
                         (view['id'], PLAIN_REF, 'queued', 'coordinator', None))

    def test_the_session_opens_only_once_the_engine_run_is_started_and_its_kickoff_is_the_brief(self):
        view = self.start_run()
        self.sessions.step()
        self.assertEqual(self.chat.opened, [])                     # the run has no engine run yet
        self.workflows.step()
        self.assertIsNotNone(self.run_of(view['id'])['engine_run_id'])
        self.tickle()
        opened, = self.chat.opened
        self.assertEqual(opened['agent'], view['id'])
        for name in ('workflow_run_get', 'workflow_step_done', 'workflow_run_finish'):
            self.assertIn(name, opened['text'])
        self.assertEqual((self.session_row(view['id'])['state'], self.run_of(view['id'])['state']), ('running', 'running'))

    def test_the_kickoff_of_a_run_holds_its_tasks_inside_the_workflow_tag(self):
        task_id = report_task(self.runtime, new_id())['id']
        self.start_run(task_ids=[task_id])
        self.sessions.step()
        self.workflows.step()
        self.tickle()
        opened, = self.chat.opened
        self.assertIn(f'Task {task_id} "', opened['text'].split('</qorqut-workflow>')[0])
        self.assertTrue(opened['text'].rstrip().endswith('</qorqut-workflow>'))

    def test_arguments_without_a_workflow_and_neither_brief_nor_workflow_are_refused(self):
        self.refused('sessions_start', {'title': 'T', 'brief': 'B', 'arguments': {'a': 1}}, ctx=self.manager, says='workflow')
        self.refused('sessions_start', {'title': 'T'}, ctx=self.manager, says='brief')
        self.refused('sessions_start', {'title': 'T', 'workflow': 'run-flows/missing'}, ctx=self.manager, code='not_found')

    def test_finishing_the_run_reports_done_and_ends_the_session(self):
        view = self.start_run()
        self.tickle(2)
        run_id = view['id']
        self.done_all(run_id)
        self.ok('workflow_run_finish', {'run_id': run_id, 'summary': 'All done.'}, ctx=self.ctx_of(run_id))
        self.assertEqual(self.run_of(run_id)['state'], 'done')
        row = self.session_row(run_id)
        self.assertEqual(row['end_reason'], 'done')
        with self.runtime.database.read() as uow:
            updates = uow.connection.execute('SELECT kind,text FROM session_updates WHERE session_id=?', (run_id,)).fetchall()
        self.assertEqual([(u['kind'], u['text']) for u in updates], [('done', 'All done.')])

    def test_finishing_a_session_run_gives_ordubashy_one_notice_with_the_result(self):
        run_id = self.start_run()['id']
        self.tickle(2)
        self.done_all(run_id)
        self.ok('workflow_run_finish', {'run_id': run_id, 'summary': 'All done.'}, ctx=self.ctx_of(run_id))
        self.assertEqual(self.events('workflow_run_finished'), [])
        with self.runtime.database.read() as uow:
            notices = uow.connection.execute("SELECT body FROM agent_messages WHERE sender_id=?", (run_id,)).fetchall()
        self.assertEqual(len(notices), 1)
        self.assertIn('All done.', notices[0]['body'])

    def test_cancelling_a_sessions_run_writes_its_record_and_forgets_it(self):
        import json
        run_id = self.start_run()['id']
        self.tickle(2)
        self.ok('workflow_run_cancel', {'run_id': run_id, 'reason': 'No longer needed'}, ctx=self.owner_ctx)
        self.assertEqual(self.session_row(run_id)['end_reason'], 'cancelled')
        forgotten = []
        self.sessions.forget = forgotten.append
        self.sessions.gone = lambda agent: True      # the fake host's close is not tracked
        self.tickle(3)
        from qorqut.sessions import folder
        record = json.loads((folder.real(self.runtime.paths, self.session_row(run_id)) / folder.RECORD_FILE).read_text())
        self.assertEqual((record['state'], record['end_reason']), ('ended', 'cancelled'))
        self.assertIn(run_id, forgotten)

    def working_on(self, run_id, title):
        """A "working" Task with this session as its only worker."""
        task_id = report_task(self.runtime, new_id())['id']
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE tasks SET title=?,status='working',worker_ids_json=? WHERE id=?",
                                   (title, json.dumps([run_id]), task_id))

    def test_a_cancelled_run_names_the_tasks_its_session_leaves_to_the_manager(self):
        first, second = self.start_run()['id'], self.start_run(title='Second run')['id']
        self.tickle(2)
        self.working_on(first, 'Left by the first')
        self.working_on(second, 'Left by the second')
        # Cancelled by the manager: the answer says it. By someone else: an event does.
        answer = self.ok('workflow_run_cancel', {'run_id': first}, ctx=self.manager)
        self.assertEqual([item['title'] for item in answer['unattended_tasks']], ['Left by the first'])
        self.assertEqual(self.events('workflow_run_cancelled'), [])
        answer = self.ok('workflow_run_cancel', {'run_id': second}, ctx=self.owner_ctx)
        self.assertNotIn('unattended_tasks', answer)
        (_, _, to), = self.events('workflow_run_cancelled')
        self.assertEqual(to, [(self.manager.principal_id, 1)])
        with self.runtime.database.read() as uow:
            kept = uow.connection.execute("SELECT visibility_json FROM inbox_events WHERE event_type='workflow_run_cancelled'").fetchone()
        self.assertEqual([item['title'] for item in json.loads(kept[0])['unattended_tasks']], ['Left by the second'])

    def done_all(self, run_id):
        for step in ('first', 'second'):
            self.ok('workflow_step_done', {'run_id': run_id, 'step_id': step}, ctx=self.ctx_of(run_id))

    def test_a_stopped_session_abandons_its_run(self):
        view = self.start_run()
        self.tickle(2)
        self.ok('sessions_stop', {'session_id': view['id']}, ctx=self.manager)
        self.assertEqual(self.run_of(view['id'])['state'], 'abandoned')

    def test_a_stop_during_open_keeps_the_session_ended_and_the_run_abandoned(self):
        identity = self.start_run()['id']
        self.workflows.step()
        original = self.runtime.native_chat.opener.open

        def open_then_stop(*args, **kwargs):
            result = original(*args, **kwargs)
            self.ok('sessions_stop', {'session_id': identity}, ctx=self.manager)
            return result

        self.runtime.native_chat.opener.open = open_then_stop
        self.tickle(2)
        self.assertEqual((self.session_row(identity)['state'], self.run_of(identity)['state']), ('ended', 'abandoned'))

    def test_a_report_during_open_keeps_the_session_waiting_and_starts_its_run(self):
        identity = self.start_run()['id']
        self.workflows.step()
        original = self.runtime.native_chat.opener.open

        def open_then_report(*args, **kwargs):
            result = original(*args, **kwargs)
            self.ok('session_report', {'kind': 'question', 'text': 'Need an answer.'}, ctx=self.ctx_of(identity))
            return result

        self.runtime.native_chat.opener.open = open_then_report
        self.tickle(2)
        self.assertEqual((self.session_row(identity)['state'], self.run_of(identity)['state']), ('waiting', 'running'))

    def test_what_the_engine_refuses_ends_the_session_as_refused(self):
        view = self.start_run()
        self.workflows._refuse(self.run_of(view['id']), DomainError('not_found', 'The workflow is gone.'))
        row = self.session_row(view['id'])
        self.assertEqual((row['state'], row['end_reason']), ('crashed', 'refused'))


if __name__ == '__main__':
    unittest.main()
