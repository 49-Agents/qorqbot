"""Durable fenced admission, with no model/parser or ambient owner-parity grant.

Only authenticated installation-owner code may record a grant. These are trusted
host APIs, not registered tools. An answer/interpretation is not a grant. The
default rollout is off. The optional TaskTitleAdapter is for explicit trusted
injection in an isolated control plane, not shipped host wiring. External,
file, queued and unclassified effects remain held in an enabled lane.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json

from qorqut_operations.contracts import ChangeSet, DomainError, canonical_bytes, canonical_hash, plain, utc_now
from qorqut_operations.global_agents import global_profile
from .schema import TABLES

EPOCH = 1
TASK_TITLE_BINDING = "owner_authority_task_title"


def _json(value):
    return canonical_bytes(value).decode('utf-8')


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise DomainError('validation_error', f'{label} must be nonblank')
    return value


def worker_claim(context):
    """Server-authenticated executor identity; swapping executor/session is not reapproval."""
    return dict(principal_id=context.principal_id, profile_revision=context.profile_revision,
                session_registration_id=context.session_registration_id,
                delegation_binding_id=context.delegation_binding_id,
                delegation_assignment_id=context.delegation_assignment_id,
                delegation_generation=context.delegation_generation)


def manifest_for_plan(plan):
    """Exact local effects, not just artifact reference strings or operation arguments."""
    return dict(operation=plan.operation_name, version=plan.operation_version,
                namespace=plan.target_namespace, arguments=plain(plan.arguments),
                expected_targets=plain(plan.expected_targets), changes=plain(plan.changes))


class AuthorityLedger:
    @staticmethod
    def owner(context, uow):
        uow.require_write()
        row = uow.connection.execute('SELECT owner_principal_id FROM installation WHERE id=?', ('service',)).fetchone()
        principal = uow.connection.execute('SELECT kind,active FROM principals WHERE id=?', (context.principal_id,)).fetchone()
        if (context.principal_kind != 'human' or row is None or row['owner_principal_id'] != context.principal_id
                or principal is None or principal['kind'] != 'human' or not principal['active']):
            raise DomainError('owner_authority_required', 'Only the authenticated installation owner may grant or revise authority')

    @classmethod
    def enable(cls, context, uow, *, mode='hold'):
        """Explicit rollout only; once enabled it cannot be turned off into permissive fallback."""
        cls.owner(context, uow)
        if mode not in ('enforce', 'hold'):
            raise DomainError('validation_error', 'An enabled lane is enforce or hold, never permissive off')
        uow.connection.execute('INSERT INTO owner_authority_rollout VALUES(?,?,?,?,?) '
                               'ON CONFLICT(id) DO UPDATE SET mode=excluded.mode',
                               ('service', mode, EPOCH, context.principal_id, utc_now()))

    @classmethod
    def revise_scope(cls, context, uow, *, scope_id, expected_revision, source_ref, held=True):
        """Commit a stop/hold at intake before acknowledging it; unrelated scopes do not change."""
        cls.owner(context, uow)
        _text(scope_id, 'scope_id'); _text(source_ref, 'source_ref')
        if type(expected_revision) is not int or expected_revision < 0 or type(held) is not bool:
            raise DomainError('validation_error', 'Scope revisions and hold state must be explicit')
        row = uow.connection.execute('SELECT revision FROM owner_authority_scopes WHERE id=?', (scope_id,)).fetchone()
        if (row['revision'] if row else 0) != expected_revision:
            raise DomainError('authority_conflict', 'The owner authority revision changed')
        revision = expected_revision + 1
        uow.connection.execute('INSERT INTO owner_authority_scopes VALUES(?,?,?,?,?,?) '
            'ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,held=excluded.held,'
            'owner_principal_id=excluded.owner_principal_id,source_ref=excluded.source_ref,updated_at=excluded.updated_at',
            (scope_id, revision, int(held), context.principal_id, source_ref, utc_now()))
        return revision

    @classmethod
    def grant(cls, context, uow, *, grant_id, scope_id, expected_revision, effect_id, executor_id,
              operation_name, target_namespace, manifest, claim, source_ref, instruction):
        """Record one exact, explicit owner instruction, never a machine interpretation.

        A trusted submit adapter must first resolve the FULL submission and pass
        only an unambiguous owner-authorized effect. This API is not a tool.
        """
        cls.owner(context, uow)
        for name, value in dict(grant_id=grant_id, scope_id=scope_id, effect_id=effect_id,
                                executor_id=executor_id, source_ref=source_ref).items():
            _text(value, name)
        if not isinstance(instruction, dict) or instruction.get('kind') != 'explicit_owner_instruction' or not isinstance(instruction.get('text'), str) or not instruction['text'].strip():
            raise DomainError('owner_authority_required', 'A resolved explicit owner instruction is required')
        if (not isinstance(manifest, dict) or manifest.get('operation') != operation_name
                or manifest.get('namespace') != target_namespace or not isinstance(claim, dict)
                or claim.get('principal_id') != executor_id):
            raise DomainError('validation_error', 'Grant must bind its exact manifest and authenticated executor claim')
        scope = uow.connection.execute('SELECT * FROM owner_authority_scopes WHERE id=?', (scope_id,)).fetchone()
        if scope is None or scope['revision'] != expected_revision or scope['held']:
            raise DomainError('authority_held', 'Current owner scope is held or superseded')
        values = dict(id=grant_id, scope_id=scope_id, authority_revision=expected_revision, effect_id=effect_id,
                      executor_id=executor_id, operation_name=operation_name, target_namespace=target_namespace,
                      manifest_digest=canonical_hash(manifest), manifest_json=_json(manifest), worker_claim_json=_json(claim),
                      epoch=EPOCH, owner_principal_id=context.principal_id, source_ref=source_ref,
                      instruction_json=_json(instruction))
        old = uow.connection.execute('SELECT * FROM owner_authority_grants WHERE id=?', (grant_id,)).fetchone()
        if old:
            if any(old[key] != value for key, value in values.items()):
                raise DomainError('idempotency_conflict', 'A grant ID cannot authorize different work')
            return dict(old)
        if uow.connection.execute('SELECT 1 FROM owner_authority_grants WHERE effect_id=?', (effect_id,)).fetchone():
            raise DomainError('idempotency_conflict', 'An effect already has its one authorization')
        values['created_at'] = utc_now()
        uow.connection.execute(f"INSERT INTO owner_authority_grants ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                               tuple(values.values()))
        return values

    @staticmethod
    def valid(uow, grant, *, manifest, claim, epoch=EPOCH):
        owner = uow.connection.execute(
            "SELECT i.owner_principal_id FROM installation i JOIN principals p ON p.id=i.owner_principal_id "
            "WHERE i.id='service' AND p.active=1 AND p.kind='human'").fetchone()
        executor = global_profile(uow.connection, grant['executor_id'])
        if (owner is None or owner['owner_principal_id'] != grant['owner_principal_id'] or executor is None
                or executor['revision'] != claim.get('profile_revision')):
            raise DomainError('authority_conflict', 'Owner or executor authority is no longer current')
        scope = uow.connection.execute('SELECT * FROM owner_authority_scopes WHERE id=?', (grant['scope_id'],)).fetchone()
        if scope is None or scope['held'] or scope['revision'] != grant['authority_revision']:
            raise DomainError('authority_held', 'Owner scope was held or superseded')
        if (grant['epoch'] != epoch or canonical_hash(manifest) != grant['manifest_digest']
                or _json(claim) != grant['worker_claim_json']):
            raise DomainError('authority_conflict', 'Effect manifest or authenticated worker claim changed')

    @classmethod
    def admit(cls, uow, grant_id, *, manifest, claim, epoch=EPOCH):
        """One write-lock boundary shared with stop. A prior attempt is never a fresh effect."""
        uow.require_write()
        grant = uow.connection.execute('SELECT * FROM owner_authority_grants WHERE id=?', (grant_id,)).fetchone()
        if grant is None:
            raise DomainError('owner_authority_required', 'No exact owner grant exists')
        cls.valid(uow, grant, manifest=manifest, claim=claim, epoch=epoch)
        old = uow.connection.execute('SELECT state FROM owner_authority_effects WHERE id=?', (grant['effect_id'],)).fetchone()
        if old:
            raise DomainError('effect_already_admitted', 'Effect already admitted; reconcile its existing receipt',
                              details={'effect_state': old['state'], 'effect_id': grant['effect_id']})
        stamp = utc_now()
        uow.connection.execute('INSERT INTO owner_authority_effects VALUES(?,?,?,?,?,?,?,?,?)',
            (grant['effect_id'], grant_id, grant['authority_revision'], grant['manifest_digest'], grant['worker_claim_json'],
             'in_flight', None, stamp, stamp))
        return grant['effect_id']

    @classmethod
    def finish(cls, uow, effect_id, *, claim, state, receipt):
        """Fence finalization as well as dispatch. Unknown remains held; no automatic retry."""
        uow.require_write()
        if state not in ('succeeded', 'failed', 'unknown'):
            raise DomainError('validation_error', 'Effect result must be succeeded, failed or unknown')
        row = uow.connection.execute('SELECT * FROM owner_authority_effects WHERE id=?', (effect_id,)).fetchone()
        if row is None or row['state'] not in ('in_flight', 'unknown'):
            raise DomainError('authority_conflict', 'Effect is missing or already settled')
        grant = uow.connection.execute('SELECT * FROM owner_authority_grants WHERE id=?', (row['grant_id'],)).fetchone()
        cls.valid(uow, grant, manifest=json.loads(grant['manifest_json']), claim=claim)
        if state == 'succeeded' and not receipt:
            raise DomainError('validation_error', 'Successful effects require evidence')
        uow.connection.execute('UPDATE owner_authority_effects SET state=?,receipt_json=?,updated_at=? WHERE id=?',
                               (state, _json(receipt) if receipt is not None else None, utc_now(), effect_id))


@dataclass(frozen=True)
class TransactionalAdapter:
    """Trusted allowlist entry, not an operation argument. Never use for I/O or job enqueue."""
    operation_name: str
    epoch: int = EPOCH


class TaskTitleAdapter(TransactionalAdapter):
    """Canary: one existing global Task's title, applied by the Signoff service."""

    def __init__(self):
        super().__init__('tasks_update')

    @staticmethod
    def supports_context(context):
        # The trusted Signoff worker acts as the same currently authorized
        # global agent, not as a reattached terminal or delegated session.
        return (context.principal_kind == 'agent' and context.project_id is None
                and context.delegation_assignment_id is None and context.job_id is None
                and context.initiated_by_principal_id is None)

    @staticmethod
    def supports_arguments(arguments):
        args = plain(arguments)
        changes = args.get('changes')
        return (not set(args) - {'scope', 'task_id', 'changes'} and args.get('scope', 'global') == 'global'
                and isinstance(changes, dict) and set(changes) == {'title'})

    @classmethod
    def supports(cls, plan):
        args = plain(plan.arguments)
        if (plan.operation_name != 'tasks_update' or plan.target_namespace != 'global'
                or not cls.supports_arguments(args) or len(plan.changes) != 1):
            return False
        effect = plan.changes[0]
        values, resource = plain(effect.values), effect.resource
        return (effect.kind == 'record' and effect.action == 'update' and effect.operation_name is None
                and resource.resource_type == 'tasks' and resource.resource_id == args.get('task_id')
                and resource.project_id is None and set(values) == {'title', 'updated_at'}
                and values['title'] == args['changes']['title']
                and any(target.resource == resource and target.exists and target.revision is not None
                        for target in plan.expected_targets))

    @staticmethod
    def scope(plan):
        return 'task:global:' + plan.arguments['task_id'] + ':title'


class AuthorityGate:
    def __init__(self, database, adapters=()):
        self.database = database
        adapters = tuple(adapters)
        if any(type(adapter) not in (TransactionalAdapter, TaskTitleAdapter) for adapter in adapters):
            raise TypeError('Authority adapters are trusted typed host contributions')
        self.adapters = {adapter.operation_name: adapter for adapter in adapters}
        if len(self.adapters) != len(adapters):
            raise ValueError('Duplicate authority adapter')

    def rollout(self, uow):
        if TABLES[0] not in self.database.assembly.tables:
            return None  # An unchanged legacy/test assembly, never an enabled store.
        return uow.connection.execute('SELECT * FROM owner_authority_rollout WHERE id=?', ('service',)).fetchone()

    def governed(self, context, uow):
        if context.principal_kind == 'human' or self.rollout(uow) is None:
            return False
        governed = context.principal_kind == 'system' or context.delegation_assignment_id is not None
        if context.principal_kind == 'agent':
            profile = global_profile(uow.connection, context.principal_id)
            role = ((profile or {}).get('profile', {}).get('role') or {}).get('id')
            governed = governed or role in ('ordubashy', 'global-worker')
        return bool(governed)

    def guard_job(self, uow):
        """Quarantine every background lane until its effects AND outputs have adapters.

        A queued job's initiator is attribution, not a grant to run computation,
        recover a provider effect, or apply mutations as a system principal.
        """
        if TABLES[0] not in self.database.assembly.tables:
            return
        if uow.connection.execute('SELECT 1 FROM owner_authority_rollout WHERE id=?', ('service',)).fetchone():
            raise DomainError('authority_held', 'Queued effect has no compatible owner-authority adapter; preserve and reconcile its current intent')

    def guard(self, context, descriptor, uow, *, plan=None, arguments=None):
        if descriptor.effect_kind == 'read' or not self.governed(context, uow):
            return False
        rollout = self.rollout(uow)
        adapter = self.adapters.get(descriptor.name)
        if (rollout['mode'] != 'enforce' or rollout['epoch'] != EPOCH or adapter is None or adapter.epoch != EPOCH
                or descriptor.effect_kind != 'records' or descriptor.external is not None
                or descriptor.transport_only or descriptor.signoff_category == 'platform_action'):
            raise DomainError('authority_held', 'This governed mutation has no enabled, compatible enforcement adapter')
        if type(adapter) is TaskTitleAdapter and (not adapter.supports_context(context)
                or arguments is not None and not adapter.supports_arguments(arguments)
                or plan is not None and not adapter.supports(plan)):
            raise DomainError('authority_held', 'This adapter permits only an exact global Task title change by a non-delegated agent')
        if plan is not None and any(change.kind != 'record' for change in plan.changes):
            raise DomainError('authority_held', 'This adapter cannot authorize file, job or provider effects')
        return True

    def needs_owner_signoff(self, context, descriptor, uow):
        return type(self.adapters.get(descriptor.name)) is TaskTitleAdapter and self.governed(context, uow)

    @staticmethod
    def scope_revision(scope, uow):
        row = uow.connection.execute('SELECT revision FROM owner_authority_scopes WHERE id=?', (scope,)).fetchone()
        return row['revision'] if row else 0

    def stamp_proposal(self, context, descriptor, plan, uow):
        if not self.needs_owner_signoff(context, descriptor, uow):
            return plan
        self.guard(context, descriptor, uow, plan=plan)
        scope = TaskTitleAdapter.scope(plan)
        return replace(plan, policy_binding={**plain(plan.policy_binding), TASK_TITLE_BINDING: {
            'epoch': EPOCH, 'scope': scope, 'scope_revision': self.scope_revision(scope, uow),
            'executor_id': context.principal_id, 'profile_revision': context.profile_revision}})

    def check_proposal(self, context, descriptor, plan, uow):
        recorded = plain(plan.policy_binding.get(TASK_TITLE_BINDING))
        required = self.needs_owner_signoff(context, descriptor, uow)
        if recorded is not None and not required:
            # A change of role or adapter configuration does not convert a
            # governed proposal into a legacy or ordinary-policy effect.
            raise DomainError('authority_held', 'The proposal is outside its original owner-authority lane')
        if required:
            if (not isinstance(recorded, dict) or recorded.get('epoch') != EPOCH
                    or recorded.get('scope') != TaskTitleAdapter.scope(plan)
                    or type(recorded.get('scope_revision')) is not int or recorded['scope_revision'] < 0
                    or recorded.get('executor_id') != context.principal_id
                    or recorded.get('profile_revision') != context.profile_revision):
                raise DomainError('authority_held', 'The proposal needs a fresh Task-title authority binding')
        return {key: value for key, value in plan.policy_binding.items() if key != TASK_TITLE_BINDING}

    def proposal_binding(self, row, uow, *, for_hold=False):
        # This is evidence verification, not dispatch authorization. A hold
        # must still be writable when a trusted host removes the adapter.
        live = row['state'] in ('pending', 'approved') and not row['superseded_by_id']
        if (self.rollout(uow) is None or row['category'] != 'internal_change' or row['operation_name'] != 'tasks_update'
                or not (live or for_hold and row['superseded_by_id']) or not row['change_set']
                or TASK_TITLE_BINDING not in (row['policy_binding_json'] or {})):
            return None
        plan = ChangeSet.from_bytes(row['change_set'], expected_hash=row['payload_hash'])
        binding = plain(plan.policy_binding.get(TASK_TITLE_BINDING))
        if (not TaskTitleAdapter.supports(plan) or not isinstance(binding, dict) or binding.get('epoch') != EPOCH
                or binding.get('scope') != TaskTitleAdapter.scope(plan)
                or type(binding.get('scope_revision')) is not int or binding['scope_revision'] < 0
                or binding.get('executor_id') != plan.principal_id or plan.principal_id != row['proposer_principal_id']):
            return None
        return plan, binding

    def hold_private_comment(self, owner, source, message_id, uow):
        """Fence an ambiguous owner message without exposing its contents or audience."""
        if self.rollout(uow) is None:
            return
        # Do not look up or parse private message text here.
        row = uow.repository('signoffs', project_id=source['project_id']).get(source['id'], required=True)
        bound = self.proposal_binding(row, uow, for_hold=True)
        if bound is not None:
            # Never follow the replacement pointer for scope: even a
            # replacement for another Task must not redirect this stop.
            scope = TaskTitleAdapter.scope(bound[0])
            AuthorityLedger.revise_scope(owner, uow, scope_id=scope, expected_revision=self.scope_revision(scope, uow),
                                         source_ref='private_owner_message:' + message_id, held=True)

    def resolve_submission(self, owner, row, decision, uow, *, executor=None, plan_conflicted=False):
        """Resolve only the exact, complete immutable payload. Never infer from text."""
        bound = self.proposal_binding(row, uow)
        if bound is None:
            return decision
        plan, binding = bound
        AuthorityLedger.owner(owner, uow)
        submission = uow.connection.execute('SELECT * FROM signoff_submissions WHERE id=?',
                                            (decision.get('submission_id'),)).fetchone()
        if (submission is None or submission['principal_id'] != owner.principal_id
                or submission['principal_kind'] != 'human' or submission['principal_role'] != 'owner'
                or submission['channel'] != owner.source or submission['request_id'] != owner.request_id
                or submission['signoff_id'] != row['id'] or submission['proposal_revision'] != row['proposal_revision']
                or submission['status_revision'] != row['status_revision'] or submission['payload_hash'] != plan.payload_hash
                or submission['draft_revision'] is not None):
            raise DomainError('owner_authority_required', 'Canonical owner submission does not match this exact proposal')
        payload = json.loads(submission['payload_json'])
        scope = TaskTitleAdapter.scope(plan)
        revision = self.scope_revision(scope, uow)
        source = 'signoff_submission:' + submission['id']
        bare_approval = (submission['input_kind'] == 'decision' and set(payload) == {'decision', 'feedback'}
                         and payload['decision'] == 'approve' and (payload['feedback'] is None
                             or isinstance(payload['feedback'], str) and not payload['feedback'].strip()))
        rollout = self.rollout(uow)
        permitted = (not plan_conflicted and type(self.adapters.get(plan.operation_name)) is TaskTitleAdapter
                     and rollout['mode'] == 'enforce' and rollout['epoch'] == EPOCH
                     and executor is not None and owner.source in ('dashboard', 'worker') and bare_approval)
        if plan_conflicted and bare_approval:
            # Preserve the validly addressed input, but do not advance over a
            # newer decision solely because someone clicked an outdated card.
            resolution = {'state': 'held', 'reason': 'The prepared Task or its authority changed; prepare a fresh review'}
        elif not permitted:
            revision = AuthorityLedger.revise_scope(owner, uow, scope_id=scope, expected_revision=revision,
                                                     source_ref=source, held=True)
            resolution = {'state': 'held', 'reason': 'This owner input needs exact clarification before the Task can be renamed'}
        elif revision != binding['scope_revision']:
            # An old click is not a new instruction after a stop or a later decision.
            resolution = {'state': 'held', 'reason': 'Owner scope changed after this proposal; prepare a fresh review'}
        else:
            if (not TaskTitleAdapter.supports_context(executor) or binding['executor_id'] != executor.principal_id
                    or binding['profile_revision'] != executor.profile_revision):
                raise DomainError('authority_held', 'The proposal executor changed; prepare a fresh Task-title review')
            revision = AuthorityLedger.revise_scope(owner, uow, scope_id=scope, expected_revision=revision,
                                                     source_ref=source, held=False)
            grant = AuthorityLedger.grant(owner, uow, grant_id='submission:' + submission['id'],
                scope_id=scope, expected_revision=revision, effect_id='signoff:' + row['id'],
                executor_id=executor.principal_id, operation_name=plan.operation_name, target_namespace=plan.target_namespace,
                manifest=manifest_for_plan(plan), claim=worker_claim(executor), source_ref=source,
                instruction={'kind': 'explicit_owner_instruction', 'text': 'Approve this exact Task title change',
                             'submission_id': submission['id'], 'proposal_revision': row['proposal_revision'],
                             'payload_hash': plan.payload_hash})
            resolution = {'state': 'granted', 'grant_id': grant['id']}
        return {**decision, 'authority_resolution': {**resolution, 'authority_revision': revision, 'scope_id': scope}}

    def admit_plan(self, context, descriptor, plan, uow, *, signoff_id=None):
        if not self.guard(context, descriptor, uow, plan=plan):
            return None
        manifest, claim = manifest_for_plan(plan), worker_claim(context)
        if self.needs_owner_signoff(context, descriptor, uow):
            # The Application has checked the exact approved Signoff binding;
            # never reuse a grant from an equivalent-looking proposal.
            row = uow.repository('signoffs', project_id=plan.review_project_id).get(signoff_id) if signoff_id else None
            decision = (row and row['decision_json']) or {}
            resolution = decision.get('authority_resolution') or {}
            submission_id = decision.get('submission_id')
            grant = uow.connection.execute(
                'SELECT g.* FROM owner_authority_grants g JOIN signoff_submissions s '
                "ON g.source_ref='signoff_submission:' || s.id AND s.principal_id=g.owner_principal_id "
                "WHERE g.id=? AND g.effect_id=? AND s.id=? AND s.signoff_id=? AND s.proposal_revision=? "
                "AND s.payload_hash=? AND s.principal_kind='human' AND s.principal_role='owner' AND s.input_kind='decision'",
                (resolution.get('grant_id'), 'signoff:' + signoff_id, submission_id, signoff_id,
                 row['proposal_revision'], plan.payload_hash)).fetchone() if row else None
            if (not row or row['state'] != 'approved' or resolution.get('state') != 'granted'
                    or grant is None or grant['scope_id'] != TaskTitleAdapter.scope(plan)):
                raise DomainError('owner_authority_required', 'This exact Signoff has no canonical owner-authority grant')
            return AuthorityLedger.admit(uow, grant['id'], manifest=manifest, claim=claim)
        rows = uow.connection.execute('SELECT * FROM owner_authority_grants WHERE executor_id=? AND operation_name=? '
            'AND target_namespace=? AND manifest_digest=? ORDER BY created_at DESC,id',
            (context.principal_id, descriptor.name, plan.target_namespace, canonical_hash(manifest))).fetchall()
        valid = []
        for row in rows:
            try:
                AuthorityLedger.valid(uow, row, manifest=manifest, claim=claim)
                valid.append(row)
            except DomainError:
                continue
        if len(valid) != 1:
            raise DomainError('owner_authority_required', 'One current exact owner grant is required; answers and manager assent are not authority')
        return AuthorityLedger.admit(uow, valid[0]['id'], manifest=manifest, claim=claim)
