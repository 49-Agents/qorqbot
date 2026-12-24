"""Named parents and source records select the scope before operation authorization."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

from qorqut_operations.contracts import Principal, new_id
from qorqut_operations.inbox.messages import Messages
from qorqut_operations.roles import GLOBAL_WORKER_ROLE

import test_signoff_sources as sources
import test_signoff_acknowledge as acknowledgements
import test_task_project_lookup as tasks


class NamedTaskScope(unittest.TestCase):
    setUp = tasks.Harness.setUp
    create = tasks.Harness.create
    call = tasks.Harness.call

    def test_subtask_uses_parent_project_and_conflict_says_where(self):
        parent = self.create(self.alpha)
        result = self.call('tasks_create', {'title': 'Child', 'parent_id': parent['id']})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['task']['project_id'], self.alpha)
        refused = self.call('tasks_create', {'title': 'Child', 'parent_id': parent['id']}, project_id=self.beta)
        self.assertEqual(refused.error['code'], 'validation_error', refused.to_dict())
        self.assertIn(self.alpha, refused.error['message'])
        self.assertIn('Alpha', refused.error['message'])

    def test_closed_parent_is_still_refused(self):
        parent = self.create(self.alpha, status='done')
        result = self.call('tasks_create', {'title': 'Child', 'parent_id': parent['id']})
        self.assertEqual(result.status, 'error', result.to_dict())


class NamedSourceScope(unittest.TestCase):
    setUp = sources.SignoffSourceTests.setUp

    def test_question_uses_source_task_project(self):
        result = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'project-question',
            'form': self.form, 'source': {'type': 'task', 'id': 'project-work'}}, {'idempotency_key': new_id()})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['review_project_id'], self.project)
        self.assertEqual(result.data['link']['source']['project_id'], self.project)

    def test_standalone_request_without_project_uses_global_capability(self):
        result = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'global-question',
            'form': self.form}, {'idempotency_key': new_id()})
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertIsNone(result.data['signoff']['review_project_id'])
        no_global = replace(self.ctx, global_capabilities=frozenset())
        refused = self.app.invoke(no_global, 'signoffs_input_create', {'request_key': 'no-global',
            'form': self.form}, {'idempotency_key': new_id()})
        # A caller that may not file in Global is told so, not that the operation needs a selected project.
        self.assertEqual((refused.error['code'], refused.error['message']), ('forbidden', 'Global capability is not granted'),
                         refused.to_dict())

    def test_request_without_project_uses_its_source_scope_or_global(self):
        # A source in Global names no project: the request is filed in Global instead of being refused.
        general = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'global-source',
            'form': self.form, 'source': {'type': 'task', 'id': 'work'}}, {'idempotency_key': new_id()})
        self.assertEqual(general.status, 'ok', general.to_dict())
        self.assertIsNone(general.data['signoff']['review_project_id'])
        self.assertIsNone(general.data['link']['source']['project_id'])
        # A source the caller cannot see files nothing anywhere: the source check refuses as it always does.
        missing = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'missing-source',
            'form': self.form, 'source': {'type': 'task', 'id': 'no-such-task'}}, {'idempotency_key': new_id()})
        self.assertEqual(missing.error['code'], 'not_found', missing.to_dict())
        # A source in a project named explicitly still selects that project, whatever scope the call states.
        for scope in ({}, {'scope': 'global'}):
            located = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': new_id(), 'form': self.form,
                'source': {'type': 'task', 'id': 'project-work'}, **scope}, {'idempotency_key': new_id()})
            self.assertEqual(located.status, 'ok', located.to_dict())
            self.assertEqual(located.data['signoff']['review_project_id'], self.project)

    def test_source_write_denial_is_checked_in_the_source_project(self):
        self.policy.modes['tasks_comment'] = 'deny'
        result = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'denied-source',
            'form': self.form, 'source': {'type': 'task', 'id': 'project-work'}}, {'idempotency_key': new_id()})
        self.assertEqual(result.error['code'], 'policy_denied', result.to_dict())

    def test_wrong_explicit_reference_project_is_rejected(self):
        result = self.app.invoke(self.ctx, 'signoffs_input_create', {'request_key': 'wrong-source',
            'form': self.form, 'source': {'type': 'task', 'id': 'project-work', 'project_id': None}},
            {'idempotency_key': new_id()})
        self.assertEqual(result.error['code'], 'validation_error', result.to_dict())
        self.assertIn(self.project, result.error['message'])


class NamedReportScope(unittest.TestCase):
    setUp = acknowledgements.AcknowledgeTests.setUp
    agent = acknowledgements.AcknowledgeTests.agent
    coordinator = acknowledgements.AcknowledgeTests.coordinator

    def test_global_report_names_a_project_task_and_stays_global(self):
        # A report stays in the scope it was posted in and names the Task in the Task's own project.
        ctx = self.coordinator()
        for scope in ({}, {'scope': 'global'}):
            result = self.app.invoke(ctx, 'signoffs_input_create', {'request_key': new_id(), 'form': acknowledgements.REPORT,
                'report_task': {'id': 'project-work'}, **scope}, {'idempotency_key': new_id()})
            self.assertEqual(result.status, 'ok', result.to_dict())
            self.assertIsNone(result.data['signoff']['review_project_id'])
            self.assertEqual(result.data['signoff']['report_task']['project_id'], self.project)


class MessageHost:
    def owner_directed_target(self, *args): return False
    def binding(self, *args): return None
    def validate_recipient(self, *args): pass
    def attribution(self, *args): return (None, None, None, None)
    def history_scope(self, *args): return ([], [])
    def forward_owner_message(self, *args, **kwargs): pass


class NamedMessageScope(unittest.TestCase):
    setUp_task = tasks.Harness.setUp
    call = tasks.Harness.call

    def setUp(self):
        self.setUp_task()
        self.peer = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=self.peer, kind='agent', display_name='Peer', active=1))
            uow.repository('agent_profiles', project_id=None).insert(dict(agent_id=self.peer, principal_id=self.peer,
                name='peer', workspace='/tmp/peer', status='active', profile_json={'status': 'active',
                    'role': {'id': GLOBAL_WORKER_ROLE}, 'scope': {'kind': 'ecosystem',
                    'global_capabilities': ['read_global_context']}}))
        self.peer_ctx = replace(self.agent_ctx, principal=Principal(self.peer, 'agent'))
        self.policy.context_for = lambda identity, project_id=None, review_project_id=None, **_: replace(
            self.agent_ctx if identity == self.agent else self.peer_ctx,
            project_id=project_id, review_project_id=review_project_id)
        messages = Messages(NS(app=self.app, clock=self.tasks.clock), host=MessageHost())
        messages.register(dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
            global_capability='read_global_context',
            resolve_namespace=lambda ctx, args: 'global' if ctx.project_id is None else 'project:' + ctx.project_id))

    def test_reply_uses_parent_project_and_another_scope_sends_a_new_message(self):
        parent = self.call('agents_message_send', {'to_agent_id': self.peer, 'message': 'Hello'}, project_id=self.alpha)
        self.assertEqual(parent.status, 'ok', parent.to_dict())
        args = {'reply_to': parent.data['message']['id'], 'message': 'Reply'}
        result = self.call('agents_message_send', args, ctx=self.peer_ctx)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['message']['project_id'], self.alpha)
        self.assertNotIn('reply_to_ignored', result.data)
        wrong_peer = self.call('agents_message_send', {**args, 'to_agent_id': self.peer}, ctx=self.peer_ctx)
        self.assertEqual(wrong_peer.error['code'], 'validation_error', wrong_peer.to_dict())
        # A reply to a message in another project is sent as a new message in the selected project, saying why.
        ignored = self.call('agents_message_send', args, ctx=self.peer_ctx, project_id=self.beta)
        self.assertEqual(ignored.status, 'ok', ignored.to_dict())
        self.assertEqual(ignored.data['reply_to_ignored'], 'the message you replied to is in project Alpha')
        self.assertEqual(ignored.data['message']['project_id'], self.beta)
        self.assertEqual(ignored.data['message']['recipient_id'], self.agent)
        self.assertIsNone(ignored.data['message']['reply_to'])
        self.assertEqual(ignored.data['message']['thread_id'], ignored.data['message']['id'])
