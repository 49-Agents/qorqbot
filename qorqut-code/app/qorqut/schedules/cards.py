from collections.abc import Mapping
from dataclasses import dataclass, replace

from qorqut_operations.contracts import DomainError, InvocationOptions

from qorqut.management.identity import is_active_installation_owner

CARD_KINDS = frozenset({'session', 'script'})
STATE_LABELS = {'paused': 'Paused', 'resumed': 'Resumed', 'removed': 'Removed'}
REQUEST_KEY_PREFIX = 'schedule-state:'


@dataclass(frozen=True)
class ScheduleStateDescription:
    id: str
    name: str
    kind: str
    state: str
    reason: str = ''
    next_run: str = ''


def _describe(schedule):
    if isinstance(schedule, Mapping):
        read = schedule.get
    else:
        def read(field):
            return getattr(schedule, field, None)

    def text(value):
        return str(value or '').strip()

    identity, name, reason = text(read('id')), text(read('name')), text(read('reason'))
    kind, change = text(read('kind')).lower(), text(read('state')).lower()
    next_run = read('next_run')
    next_run = text(read('next_run_text') if next_run is None else next_run)
    if kind == 'message':
        raise DomainError('validation_error', 'Message schedules never create cards')
    if kind not in CARD_KINDS:
        raise DomainError('validation_error', f"Unsupported schedule kind for card: {kind or 'missing'}")
    if change not in STATE_LABELS:
        raise DomainError('validation_error', f"Unsupported schedule state change: {change or 'missing'}")
    if not identity or not name:
        raise DomainError('validation_error', 'Schedule id and name are required')
    return ScheduleStateDescription(identity, name, kind, STATE_LABELS[change], reason, next_run)


def create_state_card(app, ctx, uow, schedule) -> str | None:
    """One request key per schedule, so a newer change replaces an unread card."""
    uow.require_write()
    item = _describe(schedule)
    if is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
        return None
    ctx = replace(ctx, project_id=None, review_project_id=None)
    parts = [f'Reason: {item.reason}'] if item.reason else []
    if item.next_run:
        parts.append(f'Next run: {item.next_run}')
    else:
        parts.append('Next run: none (removed).' if item.state == 'Removed' else 'Next run: not scheduled.')
    form = {'title': f'{item.state}: {item.name}'[:200], 'explanation': '\n\n'.join(parts)[:8000],
            'kind': 'acknowledge', 'selection_mode': 'none', 'response_policy': 'owner_only'}
    descriptor = app.registry.get('signoffs_input_create')
    arguments = app.registry.bind_arguments('signoffs_input_create', {
        'scope': 'global', 'request_key': REQUEST_KEY_PREFIX + item.id, 'form': form, 'attention': {'notify': True}})
    app.authorize(ctx, descriptor, (), uow, namespace='global')
    plan = descriptor.prepare(ctx, arguments, InvocationOptions(), uow)
    decisions = app._decisions(ctx, descriptor, plan.expected_targets, plan.changes, uow, namespace=plan.target_namespace)
    if any(decision.mode == 'signoff' for decision in decisions.values()):
        raise DomainError('operation_unavailable', 'The caller cannot create the schedule state card')
    plan = replace(plan, policy_binding=app._binding(ctx, decisions), review_project_id=None,
                   review_scope=app._review_scope(ctx, plan), encoding_version=2, proposer_agent_id=ctx.agent_id,
                   initiated_by_principal_id=ctx.initiated_by_principal_id)
    return app.apply_prepared(ctx, plan, uow).data['signoff']['id']
