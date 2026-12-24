"""Real Application/SQLite boundaries. Fake operations/providers have no live effects."""
from dataclasses import replace
import json
from types import SimpleNamespace as NS
from uuid import uuid4

from qorqut_operations.authority import (AuthorityLedger, TransactionalAdapter, manifest_for_plan, worker_claim)
from qorqut_operations.application.plans import PlanBuilder, apply_records, schema
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, InvocationContext, InvocationOptions, Principal
from test_single_source import Fixture, STAMP, profile


class AuthorityTests(Fixture):
    def setUp(self):
        super().setUp()
        self.task_row = self.task(self.owner, 'Original')
        self.prepares = self.applies = self.providers = 0
        self.artifact = 'exact approved bytes'
        self.descriptor = self.register('authority_test_record')
        self.app.authority.adapters[self.descriptor.name] = TransactionalAdapter(self.descriptor.name)
        self.scope = 'task:' + self.task_row['id'] + ':step:s1'
        self.claim = worker_claim(self.ctx(self.lead))
        with self.db.transaction() as uow:
            AuthorityLedger.revise_scope(self.ctx(self.owner), uow, scope_id=self.scope, expected_revision=0,
                                         source_ref='owner-message:1', held=False)

    def register(self, name, *, external=False, kind='records'):
        self.registry.declare(CatalogEntry(name, False, kind))
        def prepare(ctx, args, options, uow):
            self.prepares += 1
            before = uow.repository('tasks', project_id=None).get(self.task_row['id'], required=True)
            b = PlanBuilder(ctx, name, args, 'Exact test record')
            b.record('tasks', before['id'], before, {'title': self.artifact})
            return b.build()
        def apply(ctx, plan, uow):
            self.applies += 1
            return {'rows': apply_records(ctx, plan, uow)}
        def provider(ctx, plan):
            self.providers += 1
        descriptor = OperationDescriptor(name, schema(), supports_signoff=False, effect_kind=kind,
            scope_kinds=frozenset({'global'}), global_capability='read_global_context', prepare=prepare, apply=apply,
            external=provider if external else None)
        self.registry.register(descriptor)
        return descriptor

    def enable(self, mode='enforce'):
        with self.db.transaction() as uow:
            AuthorityLedger.enable(self.ctx(self.owner), uow, mode=mode)

    def plan(self):
        with self.db.read() as uow:
            return self.descriptor.prepare(self.ctx(self.lead), {}, InvocationOptions(idempotency_key='effect'), uow)

    def grant(self, *, who=None, instruction=None, grant_id='grant-1', effect_id='effect-1'):
        manifest = manifest_for_plan(self.plan())
        with self.db.transaction() as uow:
            return AuthorityLedger.grant(self.ctx(who or self.owner), uow, grant_id=grant_id, scope_id=self.scope,
                expected_revision=1, effect_id=effect_id, executor_id=self.lead, operation_name=self.descriptor.name,
                target_namespace='global', manifest=manifest, claim=self.claim, source_ref='owner-message:1',
                instruction=instruction or {'kind': 'explicit_owner_instruction', 'text': 'Apply this exact record change'})

    def call(self, key='same', *, ctx=None, descriptor=None):
        return self.app.invoke(ctx or self.ctx(self.lead), (descriptor or self.descriptor).name, {}, {'idempotency_key': key})

    def refused(self, result, code):
        self.assertEqual(result.status, 'error', result.to_dict())
        self.assertEqual(result.error['code'], code, result.to_dict())

    def stop(self):
        with self.db.transaction() as uow:
            AuthorityLedger.revise_scope(self.ctx(self.owner), uow, scope_id=self.scope, expected_revision=1,
                                         source_ref='owner-message:stop', held=True)

    def test_default_off_preserves_existing_operation_and_does_not_mint_grants(self):
        self.assertEqual(self.call().status, 'ok')
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_effects'), [(0,)])

    def test_manager_or_worker_cannot_grant_even_with_owner_wording(self):
        for who in (self.lead, self.worker):
            with self.assertRaises(DomainError) as caught:
                self.grant(who=who)
            self.assertEqual(caught.exception.code, 'owner_authority_required')

    def test_answer_or_machine_interpretation_is_not_a_grant(self):
        with self.assertRaises(DomainError):
            self.grant(instruction={'kind': 'machine_interpretation', 'text': 'They answered go live'})
        self.enable()
        self.refused(self.call(), 'owner_authority_required')
        self.assertEqual(self.applies, 0)

    def test_exact_owner_grant_applies_and_receipt_replay_does_not_repeat(self):
        self.grant(); self.enable()
        self.assertEqual(self.call().status, 'ok')
        self.assertEqual(self.call().status, 'ok')
        self.assertEqual(self.applies, 1)
        self.assertEqual(self.rows('SELECT state FROM owner_authority_effects'), [('succeeded',)])
        self.refused(self.call('new-key'), 'owner_authority_required')
        self.assertEqual(self.applies, 1)

    def test_changed_artifact_bytes_behind_same_arguments_are_held(self):
        self.grant(); self.enable()
        self.artifact = 'changed bytes behind unchanged reference'
        self.refused(self.call(), 'owner_authority_required')
        self.assertEqual(self.applies, 0)

    def test_executor_session_swap_does_not_inherit_authority(self):
        self.grant(); self.enable()
        self.refused(self.call(ctx=replace(self.ctx(self.lead), session_registration_id='different')), 'owner_authority_required')
        self.assertEqual(self.applies, 0)

    def test_stop_before_admission_blocks_and_does_not_revoke_other_scope(self):
        self.grant(); self.enable(); self.stop()
        self.refused(self.call(), 'owner_authority_required')
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_effects'), [(0,)])
        with self.db.transaction() as uow:
            self.assertEqual(AuthorityLedger.revise_scope(self.ctx(self.owner), uow, scope_id='unrelated',
                expected_revision=0, source_ref='owner-message:2', held=False), 1)

    def test_stop_after_admission_preserves_inflight_and_fences_finalization(self):
        grant = self.grant()
        with self.db.transaction() as uow:
            AuthorityLedger.admit(uow, grant['id'], manifest=json.loads(grant['manifest_json']), claim=self.claim)
        self.stop()
        with self.db.transaction() as uow, self.assertRaises(DomainError):
            AuthorityLedger.finish(uow, grant['effect_id'], claim=self.claim, state='succeeded', receipt={'provider': 'accepted'})
        self.assertEqual(self.rows('SELECT state FROM owner_authority_effects'), [('in_flight',)])

    def test_unknown_effect_never_retries_as_a_new_attempt(self):
        grant = self.grant()
        with self.db.transaction() as uow:
            AuthorityLedger.admit(uow, grant['id'], manifest=json.loads(grant['manifest_json']), claim=self.claim)
            AuthorityLedger.finish(uow, grant['effect_id'], claim=self.claim, state='unknown', receipt=None)
        with self.db.transaction() as uow, self.assertRaises(DomainError) as caught:
            AuthorityLedger.admit(uow, grant['id'], manifest=json.loads(grant['manifest_json']), claim=self.claim)
        self.assertEqual(caught.exception.code, 'effect_already_admitted')
        self.assertEqual(self.rows('SELECT state FROM owner_authority_effects'), [('unknown',)])

    def test_unknown_and_external_routes_are_held_before_prepare_or_provider(self):
        self.enable()
        for descriptor in (self.register('new_unclassified_mutation'), self.register('external_send', external=True),
                           self.register('file_like_mutation', kind='files'), self.register('job_mutation', kind='job')):
            # Even an accidental record adapter cannot enable these effect families.
            if descriptor.external or descriptor.effect_kind != 'records':
                self.app.authority.adapters[descriptor.name] = TransactionalAdapter(descriptor.name)
            self.refused(self.call(descriptor=descriptor), 'authority_held')
        self.assertEqual((self.prepares, self.applies, self.providers), (0, 0, 0))

    def test_validate_prepared_signoff_path_cannot_bypass_the_gate(self):
        plan = self.plan()
        self.enable('hold')
        with self.db.transaction() as uow, self.assertRaises(DomainError) as caught:
            self.app.validate_prepared(self.ctx(self.lead), plan, uow, require_approval=False)
        self.assertEqual(caught.exception.code, 'authority_held')

    def test_hold_is_durable_after_gate_recreation_and_not_a_permissive_toggle(self):
        self.enable('hold')
        from qorqut_operations.authority import AuthorityGate
        self.app.authority = AuthorityGate(self.db)
        self.refused(self.call(), 'authority_held')
        with self.db.transaction() as uow, self.assertRaises(DomainError):
            AuthorityLedger.enable(self.ctx(self.owner), uow, mode='off')

    def test_authenticated_owner_and_read_paths_are_not_globally_removed(self):
        self.enable('hold')
        self.assertEqual(self.call(ctx=self.ctx(self.owner)).status, 'ok')
        result = self.invoke(self.lead, 'tasks_get', {'task_id': self.task_row['id']})
        self.assertEqual(result.status, 'ok', result.to_dict())

    def test_two_workers_cannot_admit_one_effect_twice(self):
        import threading
        grant = self.grant()
        start = threading.Barrier(2)
        outcomes = []
        def attempt():
            start.wait()
            try:
                with self.db.transaction() as uow:
                    AuthorityLedger.admit(uow, grant['id'], manifest=json.loads(grant['manifest_json']), claim=self.claim)
                outcomes.append('admitted')
            except DomainError as error:
                outcomes.append(error.code)
        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(10)
        self.assertEqual(sorted(outcomes), ['admitted', 'effect_already_admitted'])
        self.assertEqual(self.rows('SELECT count(*) FROM owner_authority_effects'), [(1,)])

    def background(self, *, require_worker=lambda *args: None):
        from qorqut_operations.background.programs import Program, ProgramRegistry, ProgramResult
        from qorqut_operations.background.service import BackgroundService
        from qorqut_operations.storage.locks import LockPaths
        def provider(*_):
            self.providers += 1
            return ProgramResult()
        program = Program('test.external', 1, schema(), provider, external=True, recover=provider,
                          outputs=(self.descriptor.name,))
        programs = ProgramRegistry(); programs.register(program)
        authority = NS(installation=lambda uow: self.owner, require_worker=require_worker)
        service = BackgroundService(self.app, programs, authority, locks=LockPaths.under(self.db.path.parent / 'locks'))
        return service, program

    def add_actor(self, kind, role=None):
        identity = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('principals').insert(dict(id=identity, kind=kind, display_name=role or kind, active=1,
                created_at=STAMP, updated_at=STAMP))
            if role:
                uow.connection.execute('INSERT INTO agent_profiles(agent_id,principal_id,name,workspace,profile_json,'
                    'created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                    (identity, identity, role, '/' + identity, profile(role), STAMP, STAMP))
        return identity

    def job(self, program, *, state='queued', initiator=None, result=None, worker=None, kind=None, definition=None):
        identity = str(uuid4())
        with self.db.transaction() as uow:
            uow.repository('jobs', project_id=None).insert(dict(id=identity, project_id=None, target_namespace='global',
                kind=kind or program.id, principal_id=worker or self.lead, initiated_by_principal_id=initiator or self.lead,
                arguments_json={}, definition_ref_json=definition or program.definition, dedupe_key=identity, state=state,
                attempts=0 if state == 'queued' else 1, result_json=result, created_at=STAMP, updated_at=STAMP))
        return identity

    def assert_job_held(self, service, identity, *, state, result):
        before = self.rows('SELECT state,result_json,attempts,definition_ref_json,dedupe_key FROM jobs WHERE id=?',
                           identity)
        receipt = service.run_one(identity)
        self.assertEqual((receipt['state'], receipt['error']['code']), ('held', 'authority_held'), receipt)
        self.assertEqual(self.rows('SELECT state,result_json,attempts,definition_ref_json,dedupe_key FROM jobs WHERE id=?',
                                  identity), before)
        held = self.rows('SELECT state,result_json,error_json,next_retry_at FROM jobs WHERE id=?', identity)[0]
        self.assertEqual(held[0], state)
        self.assertEqual(json.loads(held[1]) if held[1] else None, result)
        self.assertEqual(json.loads(held[2])['code'], 'authority_held')
        self.assertIsNotNone(held[3])

    def test_default_off_background_dispatch_preserves_legacy_behavior(self):
        service, program = self.background()
        identity = self.job(program, initiator=self.owner)
        self.assertEqual(service.run_one(identity)['state'], 'succeeded')
        self.assertEqual(self.providers, 1)

    def test_provider_and_recovery_are_held_for_every_initiator(self):
        service, program = self.background()
        initiators = (self.lead, self.owner, self.add_actor('agent', 'watcher'),
                      self.worker)  # The fixture already has the Learning Applier.
        self.enable()
        for initiator in initiators:
            for state, result in [('queued', None), ('running', {'dispatch_intent': {'provider_key': 'stable'}})]:
                with self.subTest(initiator=initiator, state=state):
                    identity = self.job(program, state=state, initiator=initiator, result=result)
                    self.assert_job_held(service, identity, state=state, result=result)
        self.assertEqual(self.providers, 0)

    def test_quarantine_precedes_cancel_worker_and_program_validation(self):
        checked_workers = []
        def require_worker(principal, *_):
            checked_workers.append(principal)
            if principal == self.worker:
                raise DomainError('forbidden', 'Worker no longer current')
        service, program = self.background(require_worker=require_worker)
        dispatch = {'dispatch_intent': {'provider_key': 'stable'}, 'external_receipt': {'accepted': True}}
        self.enable('hold')
        for state, arguments in [
            ('cancel_requested', {}),
            ('running', {'worker': self.worker}),
            ('running', {'definition': {**program.definition, 'digest': 'outdated definition'}}),
            ('running', {'kind': 'uninstalled.provider'}),
        ]:
            with self.subTest(state=state, arguments=arguments):
                identity = self.job(program, state=state, result=dispatch, **arguments)
                self.assert_job_held(service, identity, state=state, result=dispatch)
        self.assertEqual(checked_workers, [])
        self.assertEqual(self.providers, 0)

    def test_system_output_is_held_even_with_owner_initiation(self):
        service, program = self.background()
        system = self.add_actor('system')
        frozen = {'outputs': [{'operation': self.descriptor.name, 'arguments': {}}], 'applied': {},
                  'external_receipt': {'accepted': True}}
        identity = self.job(program, state='applying', initiator=self.owner, worker=system, result=frozen)
        context = InvocationContext(Principal(system, 'system'), global_capabilities={'read_global_context'},
                                    source='worker', initiated_by_principal_id=self.owner, job_id=identity)
        self.enable()
        self.app.authority.adapters.clear()  # Same adapter inventory as production.
        self.assert_job_held(service, identity, state='applying', result=frozen)
        self.refused(self.call(ctx=context), 'authority_held')
        self.assertEqual(self.rows('SELECT title FROM tasks WHERE id=?', self.task_row['id']), [('Original',)])
        self.assertEqual((self.providers, self.prepares, self.applies), (0, 0, 0))

    def test_schema_rollback_cannot_discard_enabled_authority(self):
        from qorqut.migration.ordubashy_authority import backward
        self.enable()
        with self.db.transaction() as uow, self.assertRaises(DomainError):
            backward(uow.connection)


if __name__ == '__main__':
    import unittest
    unittest.main()
