"""Expert identity, peer messaging, owner Signoffs, direct session delivery and retry."""
import isolated_cli_environment  # noqa: F401 - keeps real client homes out of test environments

from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest import mock

import yaml

import no_real_clients  # noqa: F401 - before every product import
from private_thread_runtime import build_runtime
from qorqut.agents.resolver import AgentConfigResolver
from qorqut.composition.policy import HOST_POLICY_RULES, resolve_operation_policy
from qorqut.expert_agents import classes, credentials, found as found_module, hook, identity
from qorqut.expert_agents import runtime as runtime_module
from qorqut.expert_agents.messages import ExpertMessages, send_expert_message
from qorqut.expert_agents.store import SessionStore
from qorqut.inbox.messages import Messages
from qorqut.transport.auth import human_global_capabilities
from qorqut.transport.expert_mcp import ExpertSessionCaller
from qorqut_operations.application.plans import PlanBuilder, utc_clock
from qorqut_operations.contracts import (DomainError, FieldChange, InvocationOptions,
                                         PreviewResource, StructuredPreview, new_id)
from qorqut_operations.policy import AgentPolicyBasis, PolicyResolver
from qorqut_operations.storage.repositories import decode_row
from test_expert_agents_runtime import FakeLauncher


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
        isolated_cli_environment.isolate(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.rt = build_runtime(self.root)
        self.addCleanup(self.rt.database.close)
        self.rt.registry = self.rt.application.registry
        self.rt.paths.operations = self.root / 'operations'
        self.rt.paths.expert_agents = self.rt.paths.operations / 'expert-agents'
        self.rt.paths.expert_agents_runtime = self.rt.paths.operations / '.runtime' / 'expert-agents'
        self._install_class('legal', 'Legal', 'Legal advice.')
        self._install_class('design', 'Design', 'Design advice.')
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
        # Register before expert_agents is attached to verify lazy resolution.
        self.messages = ExpertMessages(self.rt).register()
        self.store = SessionStore(self.rt.paths.expert_agents)
        self.launcher = FakeLauncher()
        self.transcripts = {}
        self.held_by_id = {}
        for name, replacement in (
                ('find_executable', lambda program, env: '/opt/' + program),
                ('transcript_path', lambda provider, conversation_id, folder, env:
                    self.transcripts.get(str(conversation_id)))):
            patcher = mock.patch.object(runtime_module, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        discovery = NS(
            scan=lambda: [],
            conversation=lambda client, cid, path, home, default_home: self.found_conversations.get(str(cid)),
            elsewhere=lambda row, fresh=False: self.held_by_id.get(row.get('id')),
        )
        self.found_conversations = {}
        self.expert_runtime = runtime_module.ExpertRuntime(
            operations_root=self.rt.paths.operations,
            runtime_root=self.rt.paths.expert_agents_runtime,
            store=self.store,
            classes_root=self.rt.paths.expert_agents,
            endpoint='http://127.0.0.1:1096',
            issue_credential=lambda sid, cid: credentials.issue(self.rt.database, sid, cid),
            defaults=lambda provider: ('opus', 'medium'),
            launcher=self.launcher,
            discovery=discovery,
        )
        self.rt.expert_agents = NS(store=self.store, runtime=self.expert_runtime)
        self.class_def = classes.get(self.rt.paths.expert_agents, 'legal')
        self.actor = NS(principal=self.rt.owner.principal, credential_id=new_id(), expert_session_id='abc234',
                        expert_class_id='legal')
        self.caller = ExpertSessionCaller(self.rt, None, session_lookup=lambda _: {'id': 'abc234', 'class': 'legal'},
                                          class_lookup=lambda _: self.class_def)

    def _install_class(self, class_id, title, description):
        folder = self.rt.paths.expert_agents / 'loaded-classes' / class_id
        folder.mkdir(parents=True)
        (folder / 'class.yaml').write_text(yaml.safe_dump({
            'id': class_id, 'title': title, 'description': description,
            'tools': {'operational': 'read', 'context': 'none', 'web': 'none', 'groups': [], 'add': [], 'remove': []},
        }))
        (folder / 'instructions.md').write_text(f'{title} instructions.')
        (folder / 'message-hook.md').write_text('Keep notes.')

    def _adopt_found(self, *, conversation_id, title='', first_message='Private transcript text', group=None):
        folder = self.rt.paths.expert_agents
        folder.mkdir(parents=True, exist_ok=True)
        transcript = folder / f'{conversation_id}.jsonl'
        transcript.write_text('{"type":"user"}\n', encoding='utf-8')
        self.transcripts[conversation_id] = transcript
        conv = found_module.Conversation(
            client='claude', conversation_id=conversation_id, home=str(self.root / 'claude-home'),
            default_home=True, path=str(transcript), cwd=str(folder), title=title,
            first_message=first_message, last_active_at='2026-12-15T10:00:00.000Z', model='opus',
        )
        self.found_conversations[conversation_id] = conv
        self.store.adopt([conv])
        row = next(item for item in self.store.list() if item.get('conversation_id') == conversation_id)
        return self.store.set_group(row['id'], group) if group is not None else row

    def call(self, ctx, operation, args):
        return self.rt.application.invoke(ctx, operation, args, InvocationOptions(idempotency_key=new_id()))

    def expert_context(self):
        return self.caller.invocation_context(self.actor, canonical_name='agents_message_send', options=InvocationOptions())

    def _signoff_row(self, sid):
        with self.rt.database.read() as uow:
            return decode_row(uow.connection.execute('SELECT * FROM signoffs WHERE id=?', (sid,)).fetchone())

    def _approve(self, sid):
        row = self._signoff_row(sid)
        reviewed = self.rt.signoffs.review(
            self.rt.owner, sid, decision='approve', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'],
            idempotency_key=new_id(),
        )
        self.assertEqual(reviewed.status, 'accepted', reviewed.to_dict())
        return reviewed

    def _read_uow(self):
        # The caller closes this unit through the cleanup stack.
        cm = self.rt.database.read()
        unit = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        return unit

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

    def test_plain_send_to_expert_is_refused_with_known_classes_and_session_guidance(self):
        ctx = self.expert_context()
        result = self.call(self.rt.coordinator, 'agents_message_send', {'to_agent_id': ctx.principal_id, 'message': 'Hello'})
        self.assertEqual(result.status, 'error')
        self.assertIn('expert_message_send', result.error['message'])
        self.assertIn('session_id', result.error['message'])
        self.assertIn('legal', result.error['message'])

    def test_class_only_lookup_lists_active_sessions_without_content_and_creates_no_approval(self):
        only_session = self.store.create('legal', 'claude')
        single = self.call(self.rt.coordinator, 'expert_message_send', {'class_id': 'legal', 'message': 'Hello'})
        self.assertEqual(single.status, 'error')
        self.assertIn(only_session['id'], single.error['message'])

        named = self.store.create('legal', 'claude', name='NDA Review')
        archived = self.store.create('legal', 'claude', name='Old NDA')
        self.store.archive(archived['id'])
        other = self.store.create('design', 'claude', name='Logo')
        grouped = self._adopt_found(
            conversation_id=new_id(), title='Board Minutes',
            first_message='CONFIDENTIAL CONVERSATION CONTENT', group='legal',
        )
        (self.store.work_folder(named['id']) / 'SESSION.md').write_text(
            '---\nname: "NDA Review"\nsummary: "PRIVATE SUMMARY"\n---\n'
        )
        self.store.sync_session_file(named['id'])

        lookup = self.call(self.rt.coordinator, 'expert_message_send', {'class_id': 'legal', 'message': 'Hello'})
        self.assertEqual(lookup.status, 'error')
        msg = lookup.error['message']
        self.assertIn(only_session['id'], msg)
        self.assertIn('NDA Review', msg)
        self.assertIn('Board Minutes', msg)
        self.assertIn(grouped['id'], msg)
        self.assertNotIn(archived['id'], msg)
        self.assertNotIn(other['id'], msg)
        self.assertNotIn('CONFIDENTIAL CONVERSATION CONTENT', msg)
        self.assertNotIn('PRIVATE SUMMARY', msg)
        with self.rt.database.read() as uow:
            self.assertEqual(uow.connection.execute('SELECT count(*) FROM signoffs').fetchone()[0], 0)

        unknown = self.call(self.rt.coordinator, 'expert_message_send', {'class_id': 'unknown', 'message': 'hi'})
        self.assertEqual(unknown.status, 'error')
        self.assertIn('legal', unknown.error['message'])
        neither = self.call(self.rt.coordinator, 'expert_message_send', {'message': 'hi'})
        self.assertEqual(neither.status, 'error')
        self.assertIn('session_id', neither.error['message'])

    def test_wrong_archived_or_mismatched_target_and_other_callers_refused(self):
        legal_session = self.store.create('legal', 'claude', name='Legal One')
        design_session = self.store.create('design', 'claude', name='Design One')
        archived = self.store.create('legal', 'claude', name='Archived One')
        self.store.archive(archived['id'])

        for bad in (
            {'session_id': 'zzz999', 'message': 'hi'},
            {'session_id': archived['id'], 'message': 'hi'},
            {'session_id': design_session['id'], 'class_id': 'legal', 'message': 'hi'},
            {'session_id': legal_session['id'], 'class_id': 'unknown', 'message': 'hi'},
        ):
            self.assertEqual(self.call(self.rt.coordinator, 'expert_message_send', bad).status, 'error', bad)

        for ctx in (self.rt.worker, self.rt.owner):
            self.assertEqual(self.call(ctx, 'expert_message_send', {'session_id': legal_session['id'], 'message': 'hi'}).status, 'error')
        for role, expected in (('ordubashy', 'signoff'), ('global-worker', 'deny'), ('expert', 'deny')):
            self.assertEqual(resolve_operation_policy('expert_message_send', {}, {}, self.rt.registry, role_id=role).mode, expected)

    def test_approval_delivers_to_exact_and_ungrouped_sessions_with_no_spool(self):
        # Closed unnamed own session opens and receives only its message; sibling in same class gets nothing.
        target = self.store.create('legal', 'claude')
        sibling = self.store.create('legal', 'claude', name='Sibling')
        result = self.call(self.rt.coordinator, 'expert_message_send', {
            'session_id': target['id'], 'message': 'Approved note.', 'summary': 'Review',
        })
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        sid = result.signoff['id']
        self.assertFalse((self.rt.paths.expert_agents / 'messages').exists())

        row = self._signoff_row(sid)
        fields = {f['path']: f['after'] for c in row['preview_json']['changes'] for f in c['fields']}
        self.assertEqual(
            (fields['class_id'], fields['class_title'], fields['session_id'], fields['session_name'], fields['message']),
            ('legal', 'Legal', target['id'], target['id'], 'Approved note.'),
        )
        msg_id = row['preview_json']['resources'][0]['resource_id']

        self._approve(sid)
        self.rt.signoffs.run_one(sid)
        applied = self._signoff_row(sid)
        self.assertEqual(applied['state'], 'applied', applied['error_json'])
        self.assertEqual(applied['apply_result_json']['data'], {
            'class_id': 'legal', 'class_title': 'Legal',
            'session_id': target['id'], 'session_name': target['id'],
            'message_id': msg_id, 'status': 'sent',
        })
        detail = self.rt.signoffs.get(self.rt.coordinator, sid)
        self.assertEqual(detail.data['signoff']['apply_result']['data']['status'], 'sent')
        self.assertEqual(
            self.launcher.hosts[target['uuid']].client().sent,
            [('From Ordubashy:\n\nApproved note.', msg_id, True)],
        )
        self.assertNotIn(sibling['uuid'], self.launcher.hosts)
        self.assertFalse((self.rt.paths.expert_agents / 'messages').exists())
        self.assertNotIn('Approved note.', hook.text({'hook_event_name': 'UserPromptSubmit'}, target['id'], self.root))

        # Already-open ungrouped found conversation freezes class_id='ungrouped' / class_title='Ungrouped' and reuses host.
        ungrouped = self._adopt_found(conversation_id=new_id(), title='Loose Thread', group=None)
        self.expert_runtime.open(ungrouped['id'])
        specs_before = len(self.launcher.specs)
        res2 = self.call(self.rt.coordinator, 'expert_message_send', {'session_id': ungrouped['id'], 'message': 'Ping'})
        sid2 = res2.signoff['id']
        fields2 = {f['path']: f['after'] for c in self._signoff_row(sid2)['preview_json']['changes'] for f in c['fields']}
        self.assertEqual((fields2['class_id'], fields2['class_title'], fields2['session_name']),
                         ('ungrouped', 'Ungrouped', 'Loose Thread'))
        self._approve(sid2)
        self.rt.signoffs.run_one(sid2)
        self.assertEqual(self._signoff_row(sid2)['state'], 'applied')
        self.assertEqual(len(self.launcher.specs), specs_before)
        self.assertEqual(len(self.launcher.hosts[ungrouped['uuid']].client().sent), 1)

    def test_rejection_and_target_archived_after_approval_do_not_deliver(self):
        session = self.store.create('legal', 'claude', name='Target')
        rejected_call = self.call(self.rt.coordinator, 'expert_message_send', {'session_id': session['id'], 'message': 'No'})
        rsid = rejected_call.signoff['id']
        rrow = self._signoff_row(rsid)
        self.assertEqual(self.rt.signoffs.review(
            self.rt.owner, rsid, decision='reject', proposal_revision=rrow['proposal_revision'],
            payload_hash=rrow['payload_hash'], expected_status_revision=rrow['status_revision'],
            idempotency_key=new_id(), feedback='Not now',
        ).status, 'ok')
        self.rt.signoffs.run_one(rsid)
        self.assertNotIn(session['uuid'], self.launcher.hosts)

        # Archive after approval and before run_one -> apply/deliver rechecks target and refuses.
        approved_call = self.call(self.rt.coordinator, 'expert_message_send', {'session_id': session['id'], 'message': 'Late'})
        asid = approved_call.signoff['id']
        self._approve(asid)
        self.store.archive(session['id'])
        self.rt.signoffs.run_one(asid)
        failed = self._signoff_row(asid)
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['error_json']['code'], 'not_found')
        self.assertFalse(failed['error_json']['retryable'])
        self.assertNotIn(session['uuid'], self.launcher.hosts)

        # Legacy class-only ChangeSet missing session_id fails clearly.
        with self.rt.database.read() as uow:
            builder = PlanBuilder(
                self.rt.coordinator, 'expert_message_send', {'class_id': 'legal', 'message': 'Legacy'},
                'Message to Legal', namespace='global', affected_scope={'kind': 'global'},
            )
            res = PreviewResource('expert_message', new_id(), 'Legal')
            builder.resources.append(res)
            builder.previews.append(StructuredPreview(res, (
                FieldChange('class_id', None, 'legal'), FieldChange('class_title', None, 'Legal'),
                FieldChange('message', None, 'Legacy'),
            )))
            with self.assertRaises(DomainError) as exc:
                self.messages.validate_targets(self.rt.coordinator, builder.build(), uow)
        self.assertEqual(exc.exception.code, 'invalid_plan')
        self.assertIn('session_id', exc.exception.message)

    def test_retryable_failure_reuses_same_uuid_and_shared_helper_prefixes_sender(self):
        grouped = self._adopt_found(conversation_id=new_id(), title='Terminal Thread', group='legal')
        self.held_by_id[grouped['id']] = {'app': 'terminal', 'busy': True}
        proposed = self.call(self.rt.coordinator, 'expert_message_send', {'session_id': grouped['id'], 'message': 'Clause 4'})
        sid = proposed.signoff['id']
        frozen_uuid = self._signoff_row(sid)['preview_json']['resources'][0]['resource_id']

        self._approve(sid)
        self.rt.signoffs.run_one(sid)
        failed = self._signoff_row(sid)
        self.assertEqual(failed['state'], 'failed')
        self.assertEqual(failed['error_json']['code'], 'busy_elsewhere')
        detail = self.rt.signoffs.get(self.rt.coordinator, sid)
        self.assertEqual(detail.data['signoff']['error']['code'], 'busy_elsewhere')
        self.assertTrue(failed['error_json']['retryable'])
        self.assertIn('retry', failed['error_json']['message'].lower())
        self.assertNotIn('approval', failed['error_json']['message'].lower())

        self.held_by_id.pop(grouped['id'], None)
        retried = self.rt.signoffs.retry(
            self.rt.owner, sid, proposal_revision=failed['proposal_revision'],
            payload_hash=failed['payload_hash'], expected_status_revision=failed['status_revision'],
            idempotency_key=new_id(),
        )
        self.assertEqual(retried.status, 'accepted', retried.to_dict())
        self.rt.signoffs.run_one(sid)
        applied = self._signoff_row(sid)
        self.assertEqual(applied['state'], 'applied', applied['error_json'])
        self.assertEqual(
            self.launcher.hosts[grouped['uuid']].client().sent,
            [('From Ordubashy:\n\nClause 4', frozen_uuid, True)],
        )

        # Shared helper supports Owner prefix too.
        owner_uuid = new_id()
        send_expert_message(self.expert_runtime, grouped['id'], 'Owner', 'Direct owner reply', owner_uuid)
        self.assertEqual(
            self.launcher.hosts[grouped['uuid']].client().sent[-1],
            ('From Owner:\n\nDirect owner reply', owner_uuid, True),
        )


if __name__ == '__main__':
    unittest.main()
