"""A real Tasks -> authenticated Signoff -> local SQLite effect, never a provider call."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
from uuid import uuid4

from qorqut.inbox.private_conversations import PrivateConversations
from qorqut.signoffs.ports import HostExecution, HostInputSources, HostPeers, HostReferences, HostTasks
from qorqut_operations.authority import AuthorityGate, AuthorityLedger, TaskTitleAdapter
from qorqut_operations.contracts import ChangeSet, DomainError, PolicyDecision
from qorqut_operations.signoffs import ABSENT, SignoffPorts
from qorqut_operations.signoffs.service import SignoffService
from qorqut_operations.storage.database import Database
from qorqut_operations.storage.locks import LockPaths
from test_single_source import Fixture


class Policy:
    """Allows every operation unless a test names another mode for it."""
    def __init__(self, context_for):
        self.modes, self.context_for = {}, context_for

    def resolve(self, ctx, descriptor, targets, uow):
        return PolicyDecision(self.modes.get(descriptor.name, 'allow'), 'test',
                              {'global_capability': descriptor.global_capability} if descriptor.global_capability else {})


class TitleAdapterFixture(Fixture):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.policy = self.app.policy = Policy(self.app.policy.context_for)
        ports = SignoffPorts(execution=HostExecution(), peers=HostPeers(), tasks=HostTasks(), references=HostReferences(),
                             platform=ABSENT, email=ABSENT, management=ABSENT, focus=ABSENT, sources=HostInputSources())
        self.signoffs = self.app.signoffs = SignoffService(self.db, ports, locks=LockPaths.under(base / 'locks'))
        self.signoffs.bind(self.app)
        contribution = self.signoffs.contribution()
        for entry in contribution.entries:
            self.registry.declare(entry)
        for descriptor in contribution.descriptors:
            self.registry.register(descriptor)

    def deciding_owner(self):
        return replace(self.ctx(self.owner), source='dashboard')


class TaskTitleAdapterTests(TitleAdapterFixture):
    def setUp(self):
        super().setUp()
        self.task_row = self.task(self.owner, 'Before')
        self.other_task = self.task(self.owner, 'Other task')
        self.app.authority = AuthorityGate(self.db, adapters=(TaskTitleAdapter(),))
        # Match production Signoff worker reconstitution: the authorized
        # proposer profile, not a reused terminal session credential.
        resolve_context = self.policy.context_for
        self.policy.context_for = lambda *a, **kw: replace(resolve_context(*a, **kw),
            session_registration_id=None, inbox_session_id=None)
        PrivateConversations(NS(app=self.app, domains=NS()), references=self.signoffs.notes).register()
        self.enable()

    def enable(self, mode='enforce'):
        with self.db.transaction() as uow:
            AuthorityLedger.enable(self.deciding_owner(), uow, mode=mode)

    def propose(self, title='Exact owner-reviewed title', task=None):
        result = self.update(self.lead, task or self.task_row, {'title': title})
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        return self.signoffs.get(self.deciding_owner(), result.signoff['id']).data['signoff']

    def decide_card(self, row, feedback=None, key=None, *, ctx=None, decision='approve', **overrides):
        binding = {'proposal_revision': row['proposal_revision'], 'payload_hash': row['payload_hash'],
                   'expected_status_revision': row['status_revision'], **overrides}
        return self.signoffs.review(ctx or self.deciding_owner(), row['id'], decision=decision, **binding,
                                    idempotency_key=key or str(uuid4()), feedback=feedback)

    def title(self, task=None):
        return self.rows('SELECT title FROM tasks WHERE id=?', (task or self.task_row)['id'])[0][0]

    def stop(self, row, text='Please pause that private title change.', key=None):
        result = self.app.invoke(self.deciding_owner(), 'owner_conversation_send',
            {'scope': 'global', 'source': {'type': 'signoff', 'id': row['id']}, 'text': text},
            {'idempotency_key': key or str(uuid4())})
        self.assertEqual(result.status, 'ok', result.to_dict())
        return result.data['message']

    def count(self, table):
        return self.rows('SELECT count(*) FROM ' + table)[0][0]

    def test_exact_approval_runs_real_task_update_once_with_linked_receipts(self):
        row = self.propose()
        self.assertEqual(self.title(), 'Before')
        approved = self.decide_card(row, key='approve-once')
        self.assertEqual(approved.status, 'accepted', approved.to_dict())
        decision = approved.data['signoff']['decision']
        self.assertEqual(approved.data['signoff']['state'], 'approved')
        self.assertEqual(self.count('owner_authority_grants'), 1)
        self.assertEqual(self.count('owner_authority_effects'), 0)
        grant = self.rows('SELECT source_ref,effect_id,instruction_json FROM owner_authority_grants')[0]
        self.assertEqual(grant[:2], ('signoff_submission:' + decision['submission_id'], 'signoff:' + row['id']))
        self.assertEqual(json.loads(grant[2])['payload_hash'], row['payload_hash'])
        self.assertEqual(self.signoffs.run_one(row['id'])['state'], 'applied')
        self.assertEqual(self.title(), 'Exact owner-reviewed title')
        self.assertIsNone(self.signoffs.run_one(row['id']))
        state, receipt = self.rows('SELECT state,receipt_json FROM owner_authority_effects')[0]
        self.assertEqual(state, 'succeeded')
        self.assertEqual(json.loads(receipt)['apply_receipt_id'], row['id'])
        for key in ('approve-once', 'transport-retried-with-fresh-key'):
            replay = self.decide_card(row, key=key)
            self.assertTrue(replay.data['replayed'], replay.to_dict())
        self.assertEqual(self.count('signoff_submissions'), 1)
        self.assertEqual(self.count('owner_authority_effects'), 1)

    def test_approval_plus_restriction_persists_exact_input_and_hold_without_receipt(self):
        row = self.propose()
        text = '  Do not use that title yet; ask me tomorrow.  '
        result = self.decide_card(row, feedback=text)
        self.assertEqual(result.status, 'ok', result.to_dict())
        self.assertEqual(result.data['signoff']['state'], 'conflicted')
        payload = json.loads(self.rows('SELECT payload_json FROM signoff_submissions')[0][0])
        self.assertEqual(payload, {'decision': 'approve', 'feedback': text})
        self.assertEqual(self.rows('SELECT held FROM owner_authority_scopes'), [(1,)])
        self.assertEqual(self.count('owner_authority_grants'), 0)
        self.assertEqual(self.count('apply_receipts'), 0)
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.title(), 'Before')

    def test_non_title_changes_are_not_silently_enabled(self):
        for changes in ({'title': 'Title', 'status': 'done'}, {'next_step': 'Start contacting clients'}):
            result = self.update(self.lead, self.task_row, changes)
            self.assertEqual((result.status, result.error['code']), ('error', 'authority_held'), result.to_dict())
        note = self.invoke(self.lead, 'tasks_update', {'task_id': self.task_row['id'],
                           'changes': {'title': 'Title'}, 'note': 'This would be a second effect.'})
        self.assertEqual((note.status, note.error['code']), ('error', 'authority_held'), note.to_dict())
        self.assertEqual(self.count('signoffs'), 0)

    def test_stale_binding_or_changed_task_cannot_mint_grant(self):
        row = self.propose()
        for overrides in ({'payload_hash': '0' * 64}, {'expected_status_revision': row['status_revision'] + 1}):
            stale = self.decide_card(row, **overrides)
            self.assertEqual((stale.status, stale.error['code']), ('error', 'stale_signoff'), stale.to_dict())
        self.ok(self.update(self.owner, self.task_row, {'title': 'Newer owner edit'}))
        stale = self.decide_card(row)
        self.assertEqual((stale.status, stale.error['code']), ('error', 'stale_signoff'), stale.to_dict())
        self.assertEqual(self.count('owner_authority_grants'), 0)
        self.assertEqual(self.title(), 'Newer owner edit')

    def test_owner_decision_requires_dashboard_and_a_real_owner(self):
        row = self.propose()
        for ctx in (self.ctx(self.owner), replace(self.ctx(self.lead), source='dashboard'),
                    replace(self.ctx(self.worker), source='dashboard')):
            refusal = self.decide_card(row, ctx=ctx)
            self.assertEqual((refusal.status, refusal.error['code']), ('error', 'forbidden'), refusal.to_dict())
        self.assertEqual(self.count('signoff_submissions'), 0)
        self.assertEqual(self.count('owner_authority_grants'), 0)

    def test_owner_rejection_cannot_dispatch(self):
        row = self.propose()
        rejected = self.decide_card(row, decision='reject', feedback='Do not change the title.')
        self.assertEqual(rejected.data['signoff']['state'], 'rejected')
        self.assertEqual(self.rows('SELECT held FROM owner_authority_scopes'), [(1,)])
        self.assertEqual(self.count('owner_authority_grants'), 0)
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.title(), 'Before')

    def test_later_private_owner_comment_fences_approved_work_and_stays_private(self):
        row, other = self.propose(), self.propose('Allowed other title', self.other_task)
        for proposal in (row, other):
            self.assertEqual(self.decide_card(proposal).status, 'accepted')
        text = 'Pause this; my private reason must not appear in a shared record.'
        message = self.stop(row, text, key='private-stop')
        replay = self.stop(row, text, key='private-stop')
        self.assertEqual(message['id'], replay['id'])
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.signoffs.run_one(other['id'])['state'], 'applied')
        self.assertEqual(self.title(), 'Before')
        self.assertEqual(self.title(self.other_task), 'Allowed other title')
        held = self.rows('SELECT revision,source_ref FROM owner_authority_scopes WHERE held=1')
        self.assertEqual(held, [(2, 'private_owner_message:' + message['id'])])
        self.assertEqual(self.rows('SELECT state FROM signoffs WHERE id=?', row['id']), [('conflicted',)])
        self.assertEqual(self.count('signoff_notes'), 0)
        self.assertEqual(self.count('signoff_submissions'), 2)
        self.assertNotIn(text, str(self.rows('SELECT error_json,decision_json FROM signoffs WHERE id=?', row['id'])))
        self.assertEqual(self.count('owner_authority_effects'), 1)

    def test_stop_before_owner_click_requires_a_fresh_proposal(self):
        old = self.propose()
        self.stop(old)
        stale = self.decide_card(old)
        self.assertEqual(stale.data['signoff']['state'], 'conflicted')
        self.assertEqual(self.count('owner_authority_grants'), 0)
        self.assertEqual(self.rows('SELECT revision,held FROM owner_authority_scopes'), [(1, 1)])
        fresh = self.propose('Freshly authorized title')
        self.assertEqual(self.decide_card(fresh).status, 'accepted')
        self.assertEqual(self.signoffs.run_one(fresh['id'])['state'], 'applied')
        self.assertEqual(self.title(), 'Freshly authorized title')

    def test_a_bare_grant_cannot_skip_exact_signoff(self):
        row = self.propose()
        self.assertEqual(self.decide_card(row).status, 'accepted')
        sealed, = self.rows('SELECT change_set FROM signoffs WHERE id=?', row['id'])[0]
        plan = ChangeSet.from_bytes(sealed, expected_hash=row['payload_hash'])
        with self.db.transaction() as uow, self.assertRaises(DomainError) as blocked:
            executor = self.signoffs._proposer_context(plan, uow)
            self.app.apply_prepared(executor, plan, uow)
        self.assertEqual(blocked.exception.code, 'approval_required')
        self.assertEqual(self.count('owner_authority_effects'), 0)
        self.assertEqual(self.title(), 'Before')

    def test_second_old_proposal_cannot_reuse_or_replace_a_current_grant(self):
        first, second = self.propose(), self.propose()
        self.assertEqual(self.decide_card(first).status, 'accepted')
        self.assertEqual(self.decide_card(second).data['signoff']['state'], 'conflicted')
        self.assertEqual(self.count('owner_authority_grants'), 1)
        self.assertIsNone(self.signoffs.run_one(second['id']))
        self.assertEqual(self.signoffs.run_one(first['id'])['state'], 'applied')

    def test_hold_mode_blocks_prepared_effect_and_keeps_receipt_evidence(self):
        row = self.propose()
        self.assertEqual(self.decide_card(row).status, 'accepted')
        self.enable('hold')
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.count('owner_authority_grants'), 1)
        self.assertEqual(self.count('owner_authority_effects'), 0)
        self.assertEqual(self.title(), 'Before')

    def test_private_stop_survives_restart_without_adapter_and_later_reattachment(self):
        row = self.propose()
        self.assertEqual(self.decide_card(row).status, 'accepted')
        old = self.db
        old.close()
        self.db = Database(old.path, assembly=old.assembly).open_existing()
        self.addCleanup(self.db.close)
        self.app.database = self.signoffs.database = self.db
        self.app.authority = AuthorityGate(self.db)
        self.enable('hold')
        message = self.stop(row)
        self.assertEqual(self.rows('SELECT revision,held,source_ref FROM owner_authority_scopes'),
                         [(2, 1, 'private_owner_message:' + message['id'])])
        self.app.authority = AuthorityGate(self.db, adapters=(TaskTitleAdapter(),))
        self.enable()
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.rows('SELECT state FROM signoffs WHERE id=?', row['id']), [('conflicted',)])
        self.assertEqual(self.count('owner_authority_grants'), 1)
        self.assertEqual(self.count('owner_authority_effects'), 0)
        self.assertEqual(self.title(), 'Before')

    def test_stale_target_preserves_full_owner_input_without_grant_or_effect(self):
        row = self.propose()
        self.ok(self.update(self.owner, self.task_row, {'title': 'Newer owner edit'}))
        feedback = '  Also prepare a separate update, but do not apply this one.  '
        result = self.decide_card(row, feedback=feedback, key='stale-with-request')
        self.assertEqual((result.status, result.error['code']), ('error', 'stale_signoff'), result.to_dict())
        self.assertEqual(result.error['details']['signoff']['state'], 'conflicted')
        identity = result.error['details']['signoff']['decision']['submission_id']
        envelope, = self.rows('SELECT payload_json FROM signoff_submissions WHERE id=?', identity)[0]
        self.assertEqual(json.loads(envelope), {'decision': 'approve', 'feedback': feedback})
        replay = self.decide_card(row, feedback=feedback, key='stale-with-request')
        self.assertEqual(replay.error['details']['signoff']['decision']['submission_id'], identity)
        duplicate = self.decide_card(row, feedback=feedback)
        self.assertTrue(duplicate.data['replayed'])
        self.assertEqual(self.count('signoff_submissions'), 1)
        self.assertEqual(self.count('owner_authority_grants'), 0)
        self.assertEqual(self.count('apply_receipts'), 0)
        self.assertEqual(self.count('signoff_notes'), 0)
        self.assertEqual(self.title(), 'Newer owner edit')

    def test_prior_superseded_title_card_can_stop_its_task_scope(self):
        old = self.propose()
        result = self.app.invoke(self.ctx(self.lead), 'tasks_update',
            {'scope': 'global', 'task_id': self.task_row['id'], 'changes': {'title': 'Updated proposal'}},
            {'idempotency_key': 'replacement', 'supersedes_signoff_id': old['id'],
             'expected_superseded_status_revision': old['status_revision']})
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        self.assertEqual(self.decide_card(result.signoff).status, 'accepted')
        message = self.stop(old)
        self.assertEqual(self.rows('SELECT revision,held,source_ref FROM owner_authority_scopes'),
                         [(2, 1, 'private_owner_message:' + message['id'])])
        self.assertIsNone(self.signoffs.run_one(result.signoff['id']))
        self.assertEqual(self.count('owner_authority_effects'), 0)
        self.assertEqual(self.title(), 'Before')

    def test_enabled_store_without_explicit_adapter_cannot_stage_or_apply(self):
        row = self.propose()
        self.assertEqual(self.decide_card(row).status, 'accepted')
        self.app.authority = AuthorityGate(self.db)  # Shipped host inventory.
        blocked = self.update(self.lead, self.other_task, {'title': 'No adapter'})
        self.assertEqual((blocked.status, blocked.error['code']), ('error', 'authority_held'))
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.count('owner_authority_effects'), 0)
        self.assertEqual(self.title(), 'Before')


class DefaultOffTitleTests(TitleAdapterFixture):
    def test_legacy_stale_target_keeps_followup_and_refuses_application(self):
        self.policy.modes['tasks_update'] = 'signoff'
        task = self.task(self.owner, 'Before')
        row = self.update(self.lead, task, {'title': 'First proposal'}).signoff
        self.policy.modes.pop('tasks_update')
        self.ok(self.update(self.owner, task, {'title': 'Changed independently'}))
        self.policy.modes['tasks_update'] = 'signoff'
        feedback = '  Do not apply; also record this new request.  '
        args = dict(decision='approve', proposal_revision=row['proposal_revision'],
            payload_hash=row['payload_hash'], expected_status_revision=row['status_revision'], feedback=feedback)
        for key in ('stale-stock', 'stale-stock'):
            result = self.signoffs.review(self.deciding_owner(), row['id'], idempotency_key=key, **args)
            self.assertEqual((result.status, result.error['code']), ('error', 'stale_signoff'), result.to_dict())
        replay = self.signoffs.review(self.deciding_owner(), row['id'], idempotency_key='fresh-key', **args)
        self.assertTrue(replay.data['replayed'], replay.to_dict())
        self.assertEqual(replay.data['signoff']['state'], 'conflicted')
        self.assertEqual(len(self.rows('SELECT id FROM signoff_submissions')), 1)
        self.assertEqual(json.loads(self.rows('SELECT payload_json FROM signoff_submissions')[0][0]),
                         {'decision': 'approve', 'feedback': feedback})
        self.assertEqual(self.rows('SELECT status FROM signoff_submission_state'), [('pending',)])
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_grants'), [(0,)])
        self.assertEqual(self.rows('SELECT count(*) FROM apply_receipts'), [(0,)])
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.rows('SELECT title FROM tasks WHERE id=?', task['id']), [('Changed independently',)])

    def test_even_an_installed_adapter_does_not_change_legacy_approval_without_rollout(self):
        self.app.authority = AuthorityGate(self.db, adapters=(TaskTitleAdapter(),))
        task = self.task(self.owner, 'Before')
        updated = self.update(self.lead, task, {'title': 'Legacy direct update'})
        self.assertEqual(updated.status, 'ok', updated.to_dict())
        self.policy.modes['tasks_update'] = 'signoff'
        proposed = self.update(self.lead, task, {'title': 'Legacy approved update'})
        self.assertEqual(proposed.status, 'signoff_required', proposed.to_dict())
        signoff = proposed.signoff
        decision = self.signoffs.review(self.deciding_owner(), signoff['id'], decision='approve',
            proposal_revision=signoff['proposal_revision'], payload_hash=signoff['payload_hash'],
            expected_status_revision=signoff['status_revision'], idempotency_key='legacy', feedback='Ordinary legacy feedback')
        self.assertEqual(decision.status, 'accepted', decision.to_dict())
        self.assertEqual(self.signoffs.run_one(signoff['id'])['state'], 'applied')
        self.assertEqual(self.rows('SELECT title FROM tasks WHERE id=?', task['id']), [('Legacy approved update',)])
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_grants'), [(0,)])

    def test_a_pre_rollout_approval_is_not_promoted_into_authority(self):
        self.app.authority = AuthorityGate(self.db, adapters=(TaskTitleAdapter(),))
        task = self.task(self.owner, 'Before')
        self.policy.modes['tasks_update'] = 'signoff'
        result = self.update(self.lead, task, {'title': 'Legacy proposed title'})
        self.assertEqual(result.status, 'signoff_required', result.to_dict())
        row = result.signoff
        decision = self.signoffs.review(self.deciding_owner(), row['id'], decision='approve',
            proposal_revision=row['proposal_revision'], payload_hash=row['payload_hash'],
            expected_status_revision=row['status_revision'], idempotency_key='legacy')
        self.assertEqual(decision.status, 'accepted', decision.to_dict())
        with self.db.transaction() as uow:
            AuthorityLedger.enable(self.deciding_owner(), uow, mode='enforce')
        self.assertIsNone(self.signoffs.run_one(row['id']))
        self.assertEqual(self.rows('SELECT state FROM signoffs WHERE id=?', row['id']), [('conflicted',)])
        self.assertEqual(self.rows('SELECT title FROM tasks WHERE id=?', task['id']), [('Before',)])
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_grants'), [(0,)])
