"""``tasks_update`` with ``evidence``: worker-reported progress on a Task's outcomes, answered with the shared receipt.

Each accepted entry is one ``tasks_outcome_report`` composed inside the writing transaction under that operation's own
policy, so the outcome guard stays as it is. Nothing here verifies, confirms, waives, reopens or executes, and a
blocker is neither set nor cleared. An entry that is not accepted goes to ``missing`` or ``conflicts`` and leaves the
others alone.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.application.plans import IDENTITY, UUID, schema, timestamp
from qorqut_operations.contracts import DomainError, InvocationOptions, plain
from qorqut_operations.inbox.intake_ledger import IntakeLedger
from qorqut_operations.records import public_ids
from qorqut_operations.tasks.models import normalize_snooze
from qorqut_operations.tasks.outcomes import SETTLED, WHEN, read_items

REPORT = 'tasks_outcome_report'
LABEL = 'worker_reported'
KINDS = ('receipt', 'reply', 'outcome', 'action')
NOT_FOUND = 'not_found: no such outcome on this Task'
EVIDENCE = {
    'type': 'array', 'minItems': 1, 'maxItems': 100,
    'description': 'Progress on required outcomes: what proves each one, recorded as worker-reported. It verifies and '
                   'closes nothing. next_actor_id and next_check_at keep their stored values when left out.',
    'items': schema({'outcome_id': UUID, 'evidence': schema({'kind': {'enum': list(KINDS)}, 'id': IDENTITY}, ('kind', 'id')),
                     'next_actor_id': UUID, 'next_check_at': WHEN}, ('outcome_id', 'evidence'))}


def require_proof_check(tasks):
    if tasks.ports.proof is None:
        raise DomainError('operation_unavailable', 'This installation has no proof check, so evidence cannot be recorded')


def record(tasks, ctx, task_id, entries, uow):
    """Write the accepted entries and answer the receipt for all of them."""
    receipt = {'saved': [], 'missing': [], 'conflicts': []}
    for entry in entries:
        outcome_id = entry['outcome_id']
        outcome = uow.repository('task_outcomes').get(outcome_id)
        shown = _shown(uow, outcome_id, outcome)
        part, detail = _entry(tasks, ctx, task_id, outcome, entry, uow)
        named = {'outcome': shown, 'kind': 'result'}
        receipt[part].append({**named, {'saved': 'id', 'missing': 'fields', 'conflicts': 'reason'}[part]: detail})
    return {'schema_version': 2, 'remaining': [], **receipt, 'event_state': _event_state(read_items(uow, task_id))}


def _shown(uow, outcome_id, outcome):
    """The public ID a receipt entry names its outcome by. An ID that names nothing is repeated as the caller gave it,
    which only a public ID can be: the receipt carries no other form."""
    if outcome is None and public_ids.is_public(outcome_id):
        return outcome_id
    name = (public_ids.registered(uow.connection, outcome_id) if outcome is None
            else public_ids.public_for(uow.connection, outcome_id))
    if name is None:
        raise DomainError('not_found', NOT_FOUND)
    return name


def _public(uow, identity):
    return public_ids.public_for(uow.connection, identity) or identity


def _entry(tasks, ctx, task_id, outcome, entry, uow):
    """One entry's result, writing it when accepted: ``('saved', evidence ID)``, ``('missing', field names)`` or
    ``('conflicts', reason)``."""
    if outcome is None or outcome['task_id'] != task_id:
        return 'conflicts', NOT_FOUND
    kind, identity = entry['evidence']['kind'], entry['evidence']['id']
    # A receipt keeps its public ID, which the proof check resolves itself.
    if kind != 'receipt':
        found = public_ids.resolve(uow.connection, identity)
        identity = found[1] if found else identity
    reference = f'{kind}:{identity}'
    earlier = uow.connection.execute(
        'SELECT id FROM task_outcome_evidence WHERE outcome_id=? AND reference=? AND label=? ORDER BY rowid DESC LIMIT 1',
        (outcome['id'], reference, LABEL)).fetchone()
    # A repeat that asks for nothing new writes nothing, also when the outcome was settled since.
    if earlier is not None and _unchanged(tasks, outcome, entry):
        return 'saved', _public(uow, earlier[0])
    if outcome['state'] in SETTLED:
        return 'conflicts', 'The outcome is already settled'
    followup, fields = _followup(tasks, ctx, outcome, entry, uow)
    # An outcome cannot prove itself; the proof check does not ask that.
    if kind == 'outcome' and identity == outcome['id']:
        lacking = ('evidence',)
    else:
        lacking = tasks.ports.proof.lacking(ctx, kind, identity, uow, task_id=task_id,
                                            not_before=_owner_input_time(outcome['source_ref'], uow) or outcome['created_at'])
    if lacking or fields:
        return 'missing', [*lacking, *fields]
    written = _report(tasks, ctx, {
        'scope': 'project' if ctx.project_id else 'global', 'task_id': task_id, 'outcome_id': outcome['id'],
        'expected_outcome_revision': outcome['revision'], 'evidence_key': outcome['evidence_key'],
        'reference': reference, 'label': LABEL, **followup,
        **({'blocker': outcome['blocker']} if outcome['state'] == 'blocked' else {})}, uow)
    return 'saved', _public(uow, written)


def _unchanged(tasks, outcome, entry):
    """Whether the entry's next actor and next check are absent or the stored ones."""
    if entry.get('next_actor_id') not in (None, outcome['next_actor_id']):
        return False
    check, stored = entry.get('next_check_at'), outcome['next_check_at']
    if check is None:
        return True
    try:
        return normalize_snooze(check, timestamp(tasks.clock), stored) == stored
    except DomainError:
        return False


def _followup(tasks, ctx, outcome, entry, uow):
    """Who acts next and when it is checked again: the given values, else the stored ones; and the fields not usable."""
    actor = entry.get('next_actor_id') or outcome['next_actor_id']
    check = entry.get('next_check_at') or outcome['next_check_at']
    fields = []
    try:
        tasks.assignee(ctx, actor, uow)
    except DomainError:
        fields.append('next_actor_id')
    try:
        # No ``current``: the next check must still lie ahead, the stored one too.
        if normalize_snooze(check, timestamp(tasks.clock)) is None:
            fields.append('next_check_at')
    except DomainError:
        fields.append('next_check_at')
    return {'next_actor_id': actor, 'next_check_at': check}, fields


def _owner_input_time(source_ref, uow):
    """When the owner input that ``source_ref`` names arrived, or ``None`` when it names none that is found."""
    head, _, rest = source_ref.partition(':')
    source_id, clause, _ = rest.rpartition('#clause:')
    if not clause:
        return None
    if head == 'signoff-submission':
        row = uow.connection.execute('SELECT created_at FROM signoff_submissions WHERE id=?', (source_id,)).fetchone()
        return None if row is None else row[0]
    if head in ('owner-note', 'owner-thread', 'owner-chat'):
        row = IntakeLedger(uow).get((head.replace('-', '_'), source_id))
        return None if row is None else row['input_at']
    return None


def _report(tasks, ctx, args, uow):
    """``tasks_outcome_report`` as itself, inside this transaction: its own schema, authority and policy. The ID of the
    evidence record it wrote."""
    app = tasks.application
    descriptor = app.registry.get(REPORT)
    args = app.registry.bind_arguments(REPORT, args)
    namespace = app.namespace(ctx, descriptor, args)
    app.authorize(ctx, descriptor, (), uow, namespace=namespace, arguments=args)
    plan = descriptor.prepare(ctx, args, InvocationOptions(), uow)
    decisions = app.current_decisions(ctx, plan, uow)
    if descriptor.signoff_category == 'platform_action' or any(d.mode != 'allow' for d in decisions.values()):
        raise DomainError('approval_required', 'Recording evidence requires approval under the current Task policy')
    plan = replace(plan, policy_binding=app._binding(ctx, decisions), review_project_id=ctx.project_id,
                   review_scope=app._review_scope(ctx, plan), encoding_version=2, proposer_agent_id=ctx.agent_id,
                   initiated_by_principal_id=ctx.initiated_by_principal_id)
    task = plain(app.apply_prepared(ctx, plan, uow).data)['task']
    return next(o['evidence_id'] for o in task['outcomes'] if o['id'] == args['outcome_id'])


def _event_state(outcomes):
    if outcomes and all(row['state'] in SETTLED for row in outcomes):
        return 'handled'
    if any(row['state'] == 'blocked' for row in outcomes):
        return 'blocked'
    if any(row['state'] in SETTLED or row['evidence_id'] for row in outcomes):
        return 'partial'
    return 'open'
