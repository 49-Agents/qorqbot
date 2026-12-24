"""Expert identity, peer messaging, owner Signoffs and file-only delivery."""
import json
import os
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

import yaml

import no_real_clients  # noqa: F401 - before every product import
from private_thread_runtime import build_runtime
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.composition.policy import HOST_POLICY_RULES, resolve_operation_policy
from qorqut.expert_agents import classes, hook, identity
from qorqut.expert_agents.messages import ExpertMessages
from qorqut.inbox.messages import Messages
from qorqut.transport.auth import human_global_capabilities
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.policy import AgentPolicyBasis, PolicyResolver
from qorqut_operations.storage.repositories import decode_row


class AgentAuthority:
    """Use the actual Expert resolver branches and the fixture's registered agents."""
    def __init__(self, rt):
        self.paths, self.registry = rt.paths, rt.registry
        self.rt = rt

    def refresh_invocation_context(self, ctx, uow):
        if identity.class_for(self.paths.expert_agents, ctx.principal_id):
            return AgentConfigResolver.refresh_invocation_context(self, ctx, uow)
        return replace(ctx, global_capabilities=frozenset({'read_global_context'}), profile_revision=1, policy_revision=1)

    def validate_profileless_agent(self, ctx, uow):
        return AgentConfigResolver.validate_profileless_agent(self, ctx, uow)

    def policy_basis(self, ctx, uow):
        if identity.class_for(self.paths.expert_agents, ctx.principal_id):
            return AgentConfigResolver.policy_basis(self, ctx, uow)
        role = 'ordubashy' if ctx.principal_id == self.rt.coordinator.principal_id else 'global-worker'
        return AgentPolicyBasis(defaults={}, overrides={}, role={'id': role}, revision=1)

    def operation_available(self, ctx, basis, descriptor, uow):
        return True

    def plugin_declares(self, *args):
        return False

    def resolve_agent_config(self, principal, **kwargs):
        return NS(data={'tools': [{'canonical_operation': 'tasks_get', 'available': True, 'effective_mode': 'allow'}]})


class ExpertMessaging(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.rt = build_runtime(self.root)
        self.addCleanup(self.rt.database.close)
        self.rt.registry = self.rt.application.registry
        self.rt.paths.expert_agents = self.root / 'operations' / 'expert-agents'
        folder = self.rt.paths.expert_agents / 'loaded-classes' / 'legal'
        folder.mkdir(parents=True)
        (folder / 'class.yaml').write_text(yaml.safe_dump({'id': 'legal', 'title': 'Legal', 'description': 'Legal advice.',
            'tools': {'operational': 'read', 'context': 'none', 'web': 'none', 'groups': [], 'add': [], 'remove': []}}))
        (folder / 'instructions.md').write_text('Legal instructions.')
        (folder / 'message-hook.md').write_text('Keep notes.')
        self.agent_resolver = AgentAuthority(self.rt)
        self.policy = PolicyResolver(self.rt.registry, agent_resolver=self.agent_resolver, rules=HOST_POLICY_RULES,
                                     human_global_capabilities=human_global_capabilities)
        self.rt.policy, self.rt.resolver = self.policy, self.agent_resolver
        self.rt.application.policy = self.policy
        self.rt.application.context_resolver = self.policy.refresh_context
        inbox = NS(app=self.rt.application, resolver=self.agent_resolver, clock=utc_clock)
        Messages(inbox).register(dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
            global_capability='read_global_context',
            resolve_namespace=lambda ctx, args: 'global' if ctx.project_id is None else 'project:' + ctx.project_id))
        ExpertMessages(self.rt).register()
        self.class_def = classes.get(self.rt.paths.expert_agents, 'legal')
        self.actor = NS(principal=self.rt.owner.principal, credential_id=new_id(), expert_session_id='abc234',
                        expert_class_id='legal')
        self.caller = ExpertSessionCaller(self.rt, None, session_lookup=lambda _: {'id': 'abc234', 'class': 'legal'},
                                          class_lookup=lambda _: self.class_def)

    def call(self, ctx, operation, args):
        return self.rt.application.invoke(ctx, operation, args, InvocationOptions(idempotency_key=new_id()))

    def expert_context(self):
        return self.caller.invocation_context(self.actor, canonical_name='agents_message_send', options=InvocationOptions())

    def test_identity_is_stable_private_and_excluded_from_worker_lists(self):
        ctx = self.expert_context()
        again = self.expert_context()
        self.assertEqual(ctx.principal_id, again.principal_id)
        self.assertEqual(ctx.principal_id, identity.principal_id('legal'))
        self.assertEqual(ctx.principal.display_name, 'Legal (expert)')
        with self.rt.database.read() as uow:
            self.assertIsNone(uow.repository('agent_profiles').get(ctx.principal_id))
        recipients = self.call(self.rt.coordinator, 'agents_message_recipients', {})
        self.assertEqual(recipients.status, 'ok', recipients.to_dict())
        self.assertNotIn(ctx.principal_id, [item['agent_id'] for item in recipients.data['items']])
        from qorqut.trace.instructions import Refusal, find_agent
        with self.rt.database.read() as uow:
            with self.assertRaises(Refusal):
                find_agent(uow.connection, ctx.principal_id, expert_root=self.rt.paths.expert_agents)
            self.assertEqual(find_agent(uow.connection, self.rt.coordinator.principal_id,
                                        expert_root=self.rt.paths.expert_agents)['id'], self.rt.coordinator.principal_id)
        renamed = NS(id='legal', title='Legal updated')
        with self.rt.database.transaction() as uow:
            self.assertEqual(identity.ensure(renamed, uow).display_name, 'Legal updated (expert)')
        self.assertEqual(ctx.allowed_project_ids, frozenset())
        self.assertEqual(ctx.global_capabilities, frozenset({'read_global_context'}))

    def test_expert_send_has_its_own_identity_and_only_ordubashy_as_recipient(self):
        self.assertIn('agents_message_send', self.caller.catalog(self.actor).names)
        read_ctx = self.caller.invocation_context(self.actor, canonical_name='operations_describe', options=InvocationOptions())
        self.assertEqual(read_ctx.principal_id, self.rt.owner.principal_id)
        args = {'message': 'Please review this.'}
        self.caller.validate_arguments(self.actor, 'agents_message_send', args)
        ctx = self.expert_context()
        result = self.call(ctx, 'agents_message_send', args)
        self.assertEqual(result.status, 'ok', result.to_dict())
        with self.rt.database.read() as uow:
            row = uow.connection.execute('SELECT * FROM agent_messages WHERE id=?', (result.data['message']['id'],)).fetchone()
            self.assertEqual((row['sender_id'], row['recipient_id']), (ctx.principal_id, self.rt.coordinator.principal_id))
            self.assertEqual(row['body'], 'Expert class: legal\n\nPlease review this.')
        for bad in ({'to_agent_id': self.rt.worker.principal_id, 'message': 'x'},
                    {'message': 'x', 'scope': 'project'}, {'message': 'x', 'relay': {}}):
            with self.assertRaises(DomainError):
                self.caller.validate_arguments(self.actor, 'agents_message_send', bad)
        direct = self.call(ctx, 'agents_message_send', {'to_agent_id': self.rt.worker.principal_id, 'message': 'x'})
        self.assertEqual(direct.status, 'error')
        denied = self.policy.resolve(ctx, self.rt.registry.get('agents_messages_list'), (), self._read_uow())
        self.assertEqual(denied.mode, 'deny')

    def _read_uow(self):
        # The caller closes this unit through the cleanup stack.
        cm = self.rt.database.read()
        unit = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        return unit

    def test_plain_send_to_expert_is_refused_with_known_classes(self):
        ctx = self.expert_context()
        result = self.call(self.rt.coordinator, 'agents_message_send', {'to_agent_id': ctx.principal_id, 'message': 'Hello'})
        self.assertEqual(result.status, 'error')
        self.assertIn('expert_message_send', result.error['message'])
        self.assertIn('legal', result.error['message'])

    def test_only_approved_signoff_writes_a_message_delivered_once(self):
        args = {'class_id': 'legal', 'message': 'The owner approved this.', 'summary': 'Review'}
        result = self.call(self.rt.coordinator, 'expert_message_send', args)
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        sid = result.signoff['id']
        self.assertFalse((self.rt.paths.expert_agents / 'messages').exists())
        with self.rt.database.read() as uow:
            row = decode_row(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (sid,)).fetchone())
        fields = {f['path']: f['after'] for c in row['preview_json']['changes'] for f in c['fields']}
        self.assertEqual((fields['class_title'], fields['class_id'], fields['message']),
                         ('Legal', 'legal', args['message']))
        reviewed = self.rt.signoffs.review(self.rt.owner, sid, decision='approve', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'], idempotency_key=new_id())
        self.assertEqual(reviewed.status, 'accepted', reviewed.to_dict())
        self.rt.signoffs.run_one(sid)
        with self.rt.database.read() as uow:
            row = decode_row(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (sid,)).fetchone())
        self.assertEqual(row['state'], 'applied', row['error_json'])
        pending = self.rt.paths.expert_agents / 'messages' / 'legal'
        files = list(pending.glob('*.json'))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(files[0].read_text())['message'], args['message'])
        index = self.rt.paths.expert_agents / 'index.json'
        index.write_text(json.dumps({'sessions': [{'id': 'abc234', 'class': 'legal', 'name': 'Mine'}]}))
        os.chmod(index, 0o600)
        event = {'hook_event_name': 'UserPromptSubmit'}
        self.assertIn(args['message'], hook.text(event, 'abc234', self.root))
        self.assertNotIn(args['message'], hook.text(event, 'abc234', self.root))
        self.assertEqual(len(list((pending / 'delivered').glob('*.json'))), 1)

    def test_invalid_class_and_other_callers_are_refused(self):
        result = self.call(self.rt.coordinator, 'expert_message_send', {'class_id': 'unknown', 'message': 'hi'})
        self.assertEqual(result.status, 'error')
        self.assertIn('legal', result.error['message'])
        for ctx in (self.rt.worker, self.rt.owner):
            refused = self.call(ctx, 'expert_message_send', {'class_id': 'legal', 'message': 'hi'})
            self.assertEqual(refused.status, 'error')
        for role, expected in (('ordubashy', 'signoff'), ('global-worker', 'deny'), ('expert', 'deny')):
            self.assertEqual(resolve_operation_policy('expert_message_send', {}, {}, self.rt.registry, role_id=role).mode, expected)

    def test_rejection_does_not_create_a_message(self):
        result = self.call(self.rt.coordinator, 'expert_message_send', {'class_id': 'legal', 'message': 'Not approved'})
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        sid = result.signoff['id']
        with self.rt.database.read() as uow:
            row = decode_row(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (sid,)).fetchone())
        rejected = self.rt.signoffs.review(self.rt.owner, sid, decision='reject', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'], idempotency_key=new_id(),
            feedback='Not now')
        self.assertEqual(rejected.status, 'ok', rejected.to_dict())
        self.rt.signoffs.run_one(sid)
        self.assertFalse((self.rt.paths.expert_agents / 'messages').exists())


if __name__ == '__main__':
    unittest.main()
