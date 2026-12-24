"""Owner to-read cards for Ordubashy schedule state changes (Paused, Resumed, Removed)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from qorqut_operations.contracts import DomainError, InvocationOptions

from qorqut.management.identity import is_active_installation_owner

CARD_KINDS = frozenset({"session", "script"})
STATE_LABELS = {
    "paused": "Paused",
    "resumed": "Resumed",
    "removed": "Removed",
}
REQUEST_KEY_PREFIX = "schedule-state:"


@dataclass(frozen=True)
class ScheduleStateDescription:
    """Plain description of a schedule state change for the owner's to-read card."""

    id: str
    name: str
    kind: str
    state: str
    reason: str = ""
    next_run: str = ""


def _read_field(schedule, field: str, default=None):
    if isinstance(schedule, Mapping):
        return schedule.get(field, default)
    return getattr(schedule, field, default)


def _normalize(schedule) -> ScheduleStateDescription:
    schedule_id = str(_read_field(schedule, "id") or "").strip()
    name = str(_read_field(schedule, "name") or "").strip()
    kind = str(_read_field(schedule, "kind") or "").strip().lower()
    raw_state = str(_read_field(schedule, "state") or "").strip().lower()
    reason = str(_read_field(schedule, "reason") or "").strip()
    next_run_raw = _read_field(schedule, "next_run")
    if next_run_raw is None:
        next_run_raw = _read_field(schedule, "next_run_text")
    next_run = str(next_run_raw or "").strip()

    if kind == "message":
        raise DomainError("validation_error", "Message schedules never create cards")
    if kind not in CARD_KINDS:
        raise DomainError("validation_error", f"Unsupported schedule kind for card: {kind or 'missing'}")
    state = STATE_LABELS.get(raw_state)
    if state is None:
        raise DomainError("validation_error", f"Unsupported schedule state change: {raw_state or 'missing'}")
    if not schedule_id or not name:
        raise DomainError("validation_error", "Schedule id and name are required")
    return ScheduleStateDescription(
        id=schedule_id,
        name=name,
        kind=kind,
        state=state,
        reason=reason,
        next_run=next_run,
    )


def create_state_card(app, ctx, uow, schedule) -> str | None:
    """Create an owner-only to-read card for a session or script schedule state change.

    Runs inside the caller's open write unit ``uow``. Refuses ``message`` schedules
    and does nothing when the actor is the installation owner. When Ordubashy acts,
    posts an ``acknowledge`` card with ``request_key = schedule-state:<id>`` so a newer
    state change replaces an unread card.
    """
    uow.require_write()
    item = _normalize(schedule)
    if is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
        return None

    global_ctx = replace(ctx, project_id=None, review_project_id=None)
    title = f"{item.state}: {item.name}"[:200]
    parts = []
    if item.reason:
        parts.append(f"Reason: {item.reason}")
    if item.next_run:
        parts.append(f"Next run: {item.next_run}")
    else:
        parts.append("Next run: none (removed)." if item.state == "Removed" else "Next run: not scheduled.")
    form = {
        "title": title,
        "explanation": "\n\n".join(parts)[:8000],
        "kind": "acknowledge",
        "selection_mode": "none",
        "response_policy": "owner_only",
    }

    descriptor = app.registry.get("signoffs_input_create")
    arguments = app.registry.bind_arguments(
        "signoffs_input_create",
        {
            "scope": "global",
            "request_key": f"{REQUEST_KEY_PREFIX}{item.id}",
            "form": form,
            "attention": {"notify": True},
        },
    )
    app.authorize(global_ctx, descriptor, (), uow, namespace="global")
    plan = descriptor.prepare(global_ctx, arguments, InvocationOptions(), uow)
    decisions = app._decisions(
        global_ctx, descriptor, plan.expected_targets, plan.changes, uow,
        namespace=plan.target_namespace,
    )
    if any(decision.mode == "signoff" for decision in decisions.values()):
        raise DomainError("operation_unavailable", "The caller cannot create the schedule state card")
    plan = replace(
        plan,
        policy_binding=app._binding(global_ctx, decisions),
        review_project_id=None,
        review_scope=app._review_scope(global_ctx, plan),
        encoding_version=2,
        proposer_agent_id=global_ctx.agent_id,
        initiated_by_principal_id=global_ctx.initiated_by_principal_id,
    )
    return app.apply_prepared(global_ctx, plan, uow).data["signoff"]["id"]
