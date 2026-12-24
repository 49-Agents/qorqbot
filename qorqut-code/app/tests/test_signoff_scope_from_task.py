"""Owner input follows the scope of a named Task; a report names its Task and stays in the scope it was posted in."""
from dataclasses import replace
import unittest

from qorqut_operations.contracts import new_id, plain

import test_signoff_acknowledge as acknowledge
from test_signoff_acknowledge import REPORT


class SignoffScopeFromTaskTests(unittest.TestCase):
    setUp = acknowledge.AcknowledgeTests.setUp
    agent = acknowledge.AcknowledgeTests.agent
    coordinator = acknowledge.AcknowledgeTests.coordinator

    def create(self, ctx, **args):
        return self.app.invoke(ctx, 'signoffs_input_create', args, {'idempotency_key': new_id()})

    def test_question_from_project_task_without_selected_project(self):
        result = self.create(self.coordinator(), request_key='question', form=self.form,
                             source={'type': 'task', 'id': 'project-work'})
        self.assertEqual(result.status, 'ok', result.error)
        self.assertEqual(plain(result.data)['signoff']['review_project_id'], self.project)

    def test_report_from_project_task_without_selected_project(self):
        result = self.create(self.coordinator(), request_key='report', form=REPORT,
                             report_task={'id': 'project-work'})
        self.assertEqual(result.status, 'ok', result.error)
        signoff = plain(result.data)['signoff']
        # A report names the Task whatever its own scope is: it stays Global, where it was posted, and names the Task.
        self.assertEqual((signoff['review_project_id'], signoff['report_task']['project_id']), (None, self.project))

    def test_report_from_project_task_with_global_scope(self):
        result = self.create(self.coordinator(), scope='global', request_key='report', form=REPORT,
                             report_task={'id': 'project-work'})
        self.assertEqual(result.status, 'ok', result.error)
        signoff = plain(result.data)['signoff']
        self.assertEqual((signoff['review_project_id'], signoff['report_task']['project_id']), (None, self.project))

    def test_a_different_selected_project_is_refused_with_the_tasks_scope(self):
        other = new_id()
        with self.db.transaction() as uow:
            uow.repository('projects').insert({'id': other, 'name': 'Other project', 'slug': 'other', 'workspace': 'other'})
        ctx = replace(self.coordinator(), allowed_project_ids=frozenset({self.project, other}),
                      project_id=other, review_project_id=other)
        result = self.create(ctx, request_key='question', form=self.form,
                             source={'type': 'task', 'id': 'project-work'})
        self.assertEqual(result.status, 'error')
        self.assertEqual(result.error['code'], 'validation_error')
        self.assertEqual(result.error['message'],
                         f'Task project-work is in project {self.project} (Example project); select that project or none')


if __name__ == '__main__':
    unittest.main()
