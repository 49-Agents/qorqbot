"""Who may use the Slack tools: the one Ordubashy the connection was set up for, and nobody else.

The stored record names that agent (``agent_id``). The owner, every other agent or role, any project scope and any
delegated identity are refused; a role grant or a policy override cannot widen this. Refusals carry no caller data."""

from __future__ import annotations

from qorqut_operations.contracts import DomainError

from . import store

NOT_SET_UP = ("Slack is not set up. When the owner asks for it, set it up with extensions_setup.")
REFUSED = "Slack tools are limited to the configured Global Ordubashy"
_ACTIVE_ORDUBASHY = (
    "SELECT 1 FROM agent_profiles ap JOIN principals pr ON pr.id=ap.agent_id "
    "WHERE ap.agent_id=? AND ap.status='active' AND pr.active=1 AND pr.kind='agent' "
    "AND json_extract(ap.profile_json,'$.role.id')='ordubashy' AND json_extract(ap.profile_json,'$.scope.kind')='ecosystem'")


def _record(paths):
    try:
        return store.load(paths.instance_root)
    except (DomainError, OSError, ValueError):
        return None


def bound_agent(paths, uow) -> str | None:
    """The stored record's agent while it is an active Global Ordubashy; None for a missing or unreadable record."""
    record = _record(paths)
    if record is None:
        return None
    return record["agent_id"] if uow.connection.execute(_ACTIVE_ORDUBASHY, (record["agent_id"],)).fetchone() else None


def require(app, paths, ctx, uow) -> dict:
    """The stored record, for exactly the bound, active, Global, non-delegated Ordubashy. Anyone else is ``forbidden``;
    with no record the fixed ``NOT_SET_UP`` refusal (``operation_unavailable``)."""
    ctx = app.current_context(ctx, uow)
    if ctx.principal_kind != "agent" or ctx.delegation_assignment_id is not None or ctx.project_id is not None:
        raise DomainError("forbidden", REFUSED)
    record = _record(paths)
    if record is None:
        raise DomainError("operation_unavailable", NOT_SET_UP)
    if ctx.principal_id != record["agent_id"] or bound_agent(paths, uow) != ctx.principal_id:
        raise DomainError("forbidden", REFUSED)
    return record
