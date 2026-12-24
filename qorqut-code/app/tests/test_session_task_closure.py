"""A session never closes a Task: the Task engine refuses it on any write path, so only the coordinator, the learning
applier and a person close Tasks (and the manager records the result himself)."""
from dataclasses import replace
from uuid import uuid4

from qorqut_operations.contracts import InvocationContext, Principal
from qorqut_operations.roles import SESSION_ROLE

from task_harness import Harness, STAMP


class SessionClosureTests(Harness):
    def setUp(self):
        super().setUp()
        self.session = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.session, kind='agent', display_name='Session',
                active=1, created_at=STAMP, updated_at=STAMP))
            uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=self.session,
                principal_id=self.session, name='session', workspace='/tmp/session', status='active',
                profile_json={'status': 'active', 'role': {'id': SESSION_ROLE}, 'scope': {
                    'kind': 'ecosystem', 'project_id': None, 'global_capabilities': ['read_global_context']}},
                created_at=STAMP, updated_at=STAMP))
        self.contexts[self.session] = replace(self.contexts[self.worker], principal=Principal(self.session, 'agent'))
        self.assertIsInstance(self.contexts[self.session], InvocationContext)

    def refused(self, result):
        self.assertEqual(result.status, 'error', result.to_dict())
        self.assertIn('Only the manager closes a Task', result.to_dict()['error']['message'])

    def test_a_session_cannot_update_a_task_to_done_or_cancelled(self):
        task = self.task(self.alpha)
        for status in ('done', 'cancelled'):
            self.refused(self.update(self.session, task, {'status': status}))
        self.refused(self.close(self.session, task, result='Done.'))

    def test_a_session_cannot_create_a_closed_task(self):
        self.refused(self.invoke(self.session, 'tasks_create', {'title': 'Already done', 'status': 'done'}, self.alpha))

    def test_the_coordinator_the_applier_and_a_person_close_it(self):
        for who in (self.lead, self.applier, self.owner):
            task = self.task(self.alpha)
            self.ok(self.update(who, task, {'status': 'done'}))
