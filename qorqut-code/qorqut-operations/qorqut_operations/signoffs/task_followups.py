"""Source-bound Task follow-ups for authenticated, resolved owner intake.

This is local bookkeeping, not an approval adapter. A persisted clause is a
machine interpretation of owner input; neither it nor the Task grants authority
for a material decision or provider call. Task, acceptance item and disposition
commit together under the submission's current fenced claim.
"""
from dataclasses import replace

from qorqut_operations.application.plans import DATE, IDENTITY, PlanBuilder, UUID, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_hash, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.storage.specs import TableSpec
from .lookup import LOCATED
from .prefix import SIGNOFF_ID, complete_signoff_id
from .task_links import linked_task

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
                        'For an owner submission in your inbox, use inbox_resolve instead; this is for cases it does not cover. '
                        'Retry reuses its stable binding, including settled work. Only the current addressed Ordubashy '
                        'may call this. This never approves an action, dispatches a worker or calls a provider. '
                        'Omit task_id to create a Task in this scope; otherwise name an existing open Task in this scope. '
                        'A Global input may also name a project Task where Ordubashy is authorized, and a project input '
                        'a Global Task. ' + LOCATED,
            prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay)

    def context(self, ctx, args, uow):
        ctx, submission = self.service.submissions.context(ctx, args, uow)
        if not is_coordinator(uow.connection, ctx.principal_id):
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
            linked_task(self.service.app, ctx, link['task_id'], uow, submission_id=args['submission_id']).read(uow)

    def local_effect(self, ctx, name, args, uow):
        """Compose only installed Task record operations under their actual policy.

        Use the ordinary prepared-application boundary inside this transaction,
        never invoke a second transaction or impersonate the source's owner.
        """
        if name not in ('tasks_create', 'tasks_outcome_add', 'tasks_outcome_report'):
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

    @staticmethod
    def source(submission, clause):
        """The owner input and clause an outcome came from (its ``source_ref``)."""
        return f"signoff-submission:{submission['id']}#clause:{clause['id']}"

    def task(self, ctx, source, clause, uow, *, task_id=None, fields=None):
        """``(link, Task view)`` of the open Task ``task_id``, or of a new one with these ``fields``. ``source`` names the
        owner input and its clause; the owner's own text is never copied."""
        if task_id:
            answer = source.partition('#')[0].partition(':')[2]  # of ``source()``; other inputs have no card links
            target = linked_task(self.service.app, ctx, task_id, uow, submission_id=answer)
            task = target.read(uow)
            # A pending Signoff masks the stored state in the projected view; use
            # the underlying work status when the view exposes it.
            work_status = task.get('work_status', task['status'])
            if work_status in ('done', 'cancelled') or task.get('archived'):
                raise DomainError('invalid_transition', 'New intake cannot silently reopen settled work')
            return target, task
        overview = (f"Owner input: {source}\n\nRecorded interpretation: {clause['text']}\n\n"
                    'This source records the request, not execution approval. Check the full input before acting.')
        if fields.get('overview'):
            overview = f"{fields['overview']}\n\n{overview}"
        task = self.local_effect(ctx, 'tasks_create', {'scope': 'project' if ctx.project_id else 'global',
                                                       **fields, 'overview': overview}, uow)['task']
        return linked_task(self.service.app, ctx, task['id'], uow), task

    def outcome(self, target, source, fields, uow, *, blocker=None):
        """The stored outcome of this source on the linked Task, blocked when ``blocker`` says why."""
        named = {'scope': target.scope, 'task_id': target.task_id}
        def stored():
            return uow.connection.execute('SELECT id,revision FROM task_outcomes WHERE task_id=? AND outcome_key=?',
                                          (target.task_id, fields['outcome_key'])).fetchone()
        try:
            self.local_effect(target.ctx, 'tasks_outcome_add', {**named, **fields, 'source_ref': source}, uow)
            outcome = stored()
            if outcome is None:
                raise DomainError('invalid_result', 'Task adapter did not persist the required outcome')
            if blocker:
                self.local_effect(target.ctx, 'tasks_outcome_report', {**named, 'outcome_id': outcome['id'],
                    'expected_outcome_revision': outcome['revision'], 'evidence_key': fields['evidence_key'],
                    'reference': source, 'label': 'unverified', 'blocker': blocker,
                    'next_actor_id': fields['next_actor_id'], 'next_check_at': fields['next_check_at']}, uow)
        except DomainError as error:
            raise target.refusal(error) from error
        return dict(outcome)

    def bind(self, ctx, submission, clause, task_id, outcome_id, definition, uow):
        """Tie a tracked clause to its Task and outcome, with its disposition."""
        uow.connection.execute('INSERT INTO signoff_submission_tasks VALUES(?,?,?,?,?,?,?,?,?)',
            (clause['followup_key'] + ':task', submission['id'], clause['id'], 'task', definition, task_id, outcome_id,
             ctx.principal_id, self.service.clock()))
        self.service.submissions.record_disposition(submission['id'], {'clause_id': clause['id'], 'kind': 'tracked',
            'ref': {'type': 'task', 'id': task_id}}, uow)

    def apply(self, ctx, plan, uow):
        uow.require_write()
        args = plain(plan.arguments)
        ctx, submission, clause, existing = self.check(ctx, args, uow)
        if existing:
            return {'followup': existing, 'task': linked_task(self.service.app, ctx, existing['task_id'], uow,
                                                              submission_id=submission['id']).read(uow),
                    'submission': self.service.submissions.view({'id': submission['signoff_id']}, uow, submission['id'])}
        source = self.source(submission, clause)
        target, task = self.task(ctx, source, clause, uow, task_id=args.get('task_id'), fields={'title': args['title'],
            **({'due': args['due']} if args.get('due') else {})})
        outcome = self.outcome(target, source, {
            'outcome_key': clause['id'], 'description': args['title'],
            'evidence_key': args['evidence_key'], 'evidence_requirement': args['evidence_requirement'],
            'next_actor_id': ctx.principal_id, 'next_check_at': args['next_check_at'],
            **({'due': args['due']} if args.get('due') else {})}, uow)
        self.bind(ctx, submission, clause, task['id'], outcome['id'], self.definition(args), uow)
        return {'followup': self.binding(uow, submission['id'], clause['id']),
                'task': target.read(uow),
                'submission': self.service.submissions.view({'id': submission['signoff_id']}, uow, submission['id'])}

    @staticmethod
    def validate_disposition(submission_id, clause, disposition, uow):
        """A bare arbitrary Task reference cannot account for an actionable request."""
        link = SubmissionTaskFollowups.binding(uow, submission_id, clause['id'])
        if link:
            expected = {'clause_id': clause['id'], 'kind': 'tracked', 'ref': {'type': 'task', 'id': link['task_id']}}
            # Where the clause's lasting rule went says nothing about the work.
            if {key: value for key, value in disposition.items() if key != 'rule'} != expected:
                raise DomainError('submission_unresolved', 'kind/ref: use tracked and the Task from signoffs_submission_track '
                                  '(ref.type=task, ref.id=followup.task_id); omit reply_id and reason')
        elif disposition['kind'] == 'tracked':
            if clause['kind'] == 'informational':
                raise DomainError('submission_unresolved', 'kind: an informational clause cannot be tracked; '
                                  'use no_action with a reason if no work is needed')
            raise DomainError('submission_unresolved', 'kind=tracked needs a bound Task ref: run '
                              'signoffs_submission_track first, then use ref.type=task and ref.id=followup.task_id')
