"""Source-bound Task follow-ups for authenticated, resolved owner intake.

This is local bookkeeping, not an approval adapter. A persisted clause is a
machine interpretation of owner input; neither it nor the Task grants authority
for a material decision or provider call. Task, acceptance item and disposition
commit together under the submission's current fenced claim.
"""
from dataclasses import replace
import json

from qorqut_operations.application.plans import DATE, IDENTITY, PlanBuilder, UUID, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_hash, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.storage.specs import TableSpec
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id

NAME = 'signoffs_submission_track'
TABLES = {'signoff_submission_tasks': TableSpec(('followup_key',), mutable=False, revision_column=None)}
SCHEMA = (
    '''CREATE TABLE signoff_submission_tasks (
 followup_key TEXT PRIMARY KEY,
 submission_id TEXT NOT NULL REFERENCES signoff_submissions(id),
 clause_id TEXT NOT NULL,
 operation_kind TEXT NOT NULL CHECK(operation_kind='task'),
 definition_hash TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 outcome_id TEXT NOT NULL REFERENCES task_outcomes(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 UNIQUE(submission_id,clause_id,operation_kind))''',
    '''CREATE TRIGGER signoff_submission_tasks_no_update BEFORE UPDATE ON signoff_submission_tasks
 BEGIN SELECT RAISE(ABORT,'Submission Task bindings are immutable'); END''',
    '''CREATE TRIGGER signoff_submission_tasks_no_delete BEFORE DELETE ON signoff_submission_tasks
 BEGIN SELECT RAISE(ABORT,'Submission Task bindings are immutable'); END''',
)


class SubmissionTaskFollowups:
    def __init__(self, service):
        self.service = service

    def descriptor(self):
        fields = {'scope': {'enum': ['project', 'global']}, 'signoff_id': SIGNOFF_ID,
                  'submission_id': UUID, 'generation': {'type': 'integer', 'minimum': 1},
                  'clause_id': IDENTITY, 'title': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                  'task_id': IDENTITY, 'due': DATE,
                  'evidence_key': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
                  'evidence_requirement': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
                  'next_check_at': {'type': 'string', 'minLength': 1, 'maxLength': 64}}
        return OperationDescriptor(NAME, schema(fields, ('signoff_id', 'submission_id', 'generation', 'clause_id',
                    'title', 'evidence_key', 'evidence_requirement', 'next_check_at')),
            supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
            global_capability='read_global_context', locate_scope=self.service.lookup,
            resolve_namespace=lambda c, a: 'global' if a.get('scope') == 'global' else 'project:' + (c.project_id or ''),
            complete_references=complete_signoff_id(NAME),
            description='Atomically track one persisted owner-input clause on a real Task with an open acceptance item. '
                        'Retry reuses its stable binding, including settled work. Only the current addressed Ordubashy '
                        'may call this. This never approves an action, dispatches a worker or calls a provider. '
                        'Omit task_id to create a Task; otherwise name an existing open Task in this same scope. ' + LOCATED,
            prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay)

    def context(self, ctx, args, uow):
        ctx, submission = self.service.submissions.context(ctx, args, uow)
        if ctx.delegation_assignment_id or not is_coordinator(uow.connection, ctx.principal_id):
            raise DomainError('forbidden', 'Only the current addressed Ordubashy may track owner intake')
        if submission['principal_kind'] != 'human' or submission['principal_role'] not in ('owner', 'project_owner'):
            raise DomainError('forbidden', 'A follow-up requires authenticated owner source provenance')
        return ctx, submission

    @staticmethod
    def binding(uow, submission_id, clause_id):
        row = uow.connection.execute('SELECT * FROM signoff_submission_tasks WHERE submission_id=? AND clause_id=? '
                                     "AND operation_kind='task'", (submission_id, clause_id)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def definition(args):
        # A claim generation changes on takeover; the logical request does not.
        return canonical_hash({key: args.get(key) for key in
            ('title', 'task_id', 'due', 'evidence_key', 'evidence_requirement', 'next_check_at')})

    def check(self, ctx, args, uow):
        ctx, submission = self.context(ctx, args, uow)
        state = submission['processing']
        existing = self.binding(uow, submission['id'], args['clause_id'])
        # Completed replay is read-only and cannot reopen, replace or add work.
        completed_replay = (state['status'] == 'handled' and existing and
                            state['generation'] == args['generation'] and state['claimed_by'] == ctx.principal_id)
        if not completed_replay:
            if (state['status'] != 'processing' or state['claimed_by'] != ctx.principal_id or
                    state['generation'] != args['generation'] or not state['lease_until'] or
                    state['lease_until'] <= self.service.clock()):
                raise DomainError('stale_submission_claim', 'Claim expired or was superseded; stale handlers cannot create work')
        if state['clauses'] is None:
            raise DomainError('submission_unresolved', 'Persist the complete clause set before creating follow-ups')
        clause = next((clause for clause in state['clauses'] if clause['id'] == args['clause_id']), None)
        if not clause or clause['kind'] not in ('request', 'question'):
            raise DomainError('validation_error', 'Track one actionable clause of this exact submission')
        if existing and existing['definition_hash'] != self.definition(args):
            raise DomainError('idempotency_conflict', 'The stable clause already has a different Task follow-up definition')
        if state['status'] == 'handled' and not completed_replay:
            raise DomainError('invalid_transition', 'Handled input cannot create new work')
        return ctx, submission, clause, existing

    def prepare(self, ctx, args, options, uow):
        ctx, _, _, _ = self.check(ctx, args, uow)
        return PlanBuilder(ctx, NAME, args, 'Track owner follow-up',
                           namespace='project:' + ctx.project_id if ctx.project_id else 'global').build()

    def validate_replay(self, ctx, args, result, uow):
        # A receipt is not a new mutation, but must not leak work after access loss.
        self.context(ctx, args, uow)
        link = self.binding(uow, args['submission_id'], args['clause_id'])
        if link:
            self.read_task(ctx, link['task_id'], uow)

    def read_task(self, ctx, identity, uow):
        app = self.service.app
        descriptor = app.registry.get('tasks_get')
        args = {'task_id': identity, 'scope': 'project' if ctx.project_id else 'global'}
        decision = app.authorize(ctx, descriptor, (), uow, namespace=app.namespace(ctx, descriptor, args))
        if decision.mode != 'allow':
            raise DomainError('policy_denied', 'Task read is not authorized')
        return descriptor.read(ctx, args, InvocationOptions(), uow)['task']

    def local_effect(self, ctx, name, args, uow):
        """Compose only installed Task record operations under their actual policy.

        Use the ordinary prepared-application boundary inside this transaction,
        never invoke a second transaction or impersonate the source's owner.
        """
        if name not in ('tasks_create', 'tasks_outcome_add'):
            raise DomainError('forbidden', 'Intake may only create local Task records')
        app = self.service.app
        descriptor = app.registry.get(name)
        if descriptor.external is not None or descriptor.effect_kind == 'read' or descriptor.transport_only:
            raise DomainError('operation_unavailable', 'A local Task record adapter is required')
        args = app.registry.bind_arguments(name, args)
        namespace = app.namespace(ctx, descriptor, args)
        app.authorize(ctx, descriptor, (), uow, namespace=namespace, arguments=args)
        plan = descriptor.prepare(ctx, args, InvocationOptions(), uow)
        if any(change.kind != 'record' for change in plan.changes):
            raise DomainError('forbidden', 'Intake cannot execute non-record effects')
        decisions = app.current_decisions(ctx, plan, uow)
        if descriptor.signoff_category == 'platform_action' or any(d.mode != 'allow' for d in decisions.values()):
            raise DomainError('approval_required', 'Task policy requires approval; owner intake is not execution authority')
        plan = replace(plan, policy_binding=app._binding(ctx, decisions), review_project_id=ctx.project_id,
                       review_scope=app._review_scope(ctx, plan), encoding_version=2, proposer_agent_id=ctx.agent_id,
                       initiated_by_principal_id=ctx.initiated_by_principal_id)
        return plain(app.apply_prepared(ctx, plan, uow).data)

    def apply(self, ctx, plan, uow):
        uow.require_write()
        args = plain(plan.arguments)
        ctx, submission, clause, existing = self.check(ctx, args, uow)
        if existing:
            return {'followup': existing, 'task': self.read_task(ctx, existing['task_id'], uow),
                    'submission': self.service.submissions.view({'id': submission['signoff_id']}, uow, submission['id'])}
        scope = {'scope': 'project' if ctx.project_id else 'global'}
        source = f"signoff-submission:{submission['id']}#clause:{clause['id']}"
        if args.get('task_id'):
            task = self.read_task(ctx, args['task_id'], uow)
            if task['status'] in ('done', 'cancelled') or task.get('archived'):
                raise DomainError('invalid_transition', 'New intake cannot silently reopen settled work')
        else:
            task = self.local_effect(ctx, 'tasks_create', {**scope, 'title': args['title'],
                'overview': f"Owner input: {source}\n\nRecorded interpretation: {clause['text']}\n\n"
                            'This source records the request, not execution approval. Check the full submission before acting.',
                **({'due': args['due']} if args.get('due') else {})}, uow)['task']
        self.local_effect(ctx, 'tasks_outcome_add', {**scope, 'task_id': task['id'],
            'outcome_key': clause['id'], 'description': args['title'], 'source_ref': source,
            'evidence_key': args['evidence_key'], 'evidence_requirement': args['evidence_requirement'],
            'next_actor_id': ctx.principal_id, 'next_check_at': args['next_check_at'],
            **({'due': args['due']} if args.get('due') else {})}, uow)
        outcome = uow.connection.execute('SELECT id FROM task_outcomes WHERE task_id=? AND outcome_key=?',
                                         (task['id'], clause['id'])).fetchone()
        if outcome is None:
            raise DomainError('invalid_result', 'Task adapter did not persist the required outcome')
        key = clause['followup_key'] + ':task'
        uow.connection.execute('INSERT INTO signoff_submission_tasks VALUES(?,?,?,?,?,?,?,?,?)',
            (key, submission['id'], clause['id'], 'task', self.definition(args), task['id'], outcome['id'],
             ctx.principal_id, self.service.clock()))
        dispositions = list(submission['processing']['dispositions'] or [])
        disposition = {'clause_id': clause['id'], 'kind': 'tracked', 'ref': {'type': 'task', 'id': task['id']}}
        prior = next((d for d in dispositions if d['clause_id'] == clause['id']), None)
        if prior and prior != disposition:
            raise DomainError('idempotency_conflict', 'The clause already has a different disposition')
        if not prior:
            dispositions.append(disposition)
        uow.connection.execute('UPDATE signoff_submission_state SET dispositions_json=? WHERE submission_id=?',
                               (json.dumps(dispositions), submission['id']))
        return {'followup': self.binding(uow, submission['id'], clause['id']),
                'task': self.read_task(ctx, task['id'], uow),
                'submission': self.service.submissions.view({'id': submission['signoff_id']}, uow, submission['id'])}

    @staticmethod
    def validate_dispositions(submission, dispositions, uow):
        """A bare arbitrary Task reference cannot account for an actionable request."""
        by_id = {d['clause_id']: d for d in dispositions}
        for clause in submission['processing']['clauses'] or []:
            disposition = by_id.get(clause['id'])
            link = SubmissionTaskFollowups.binding(uow, submission['id'], clause['id'])
            if link:
                expected = {'clause_id': clause['id'], 'kind': 'tracked', 'ref': {'type': 'task', 'id': link['task_id']}}
                if disposition != expected:
                    raise DomainError('submission_unresolved', 'Preserve the source-bound Task disposition')
            elif disposition and disposition['kind'] == 'tracked':
                raise DomainError('submission_unresolved', 'Track actionable work atomically before handling its source')
