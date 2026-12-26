from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from qorqut_operations.contracts import DomainError


def _stamp(value):
    """``value``, an aware datetime or its ISO text, in UTC and whole seconds."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if moment.tzinfo is None:
        raise DomainError("validation_error", "Time must include a timezone")
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Broadcasts:
    """Who may send a scheduled message, and to whom, asked again at each delivery. The schedule itself is the host's.

    The host supplies ``active_global(connection, agent_id)`` (the profile data, or None for any other principal),
    ``global_profile_data``, ``reaches_project(connection, agent_id, project_id)`` and ``owner_directed_target(ctx, agent_id, uow)``."""

    def __init__(self, inbox, *, active_global, global_profile_data, reaches_project, owner_directed_target,
                 clock=lambda: datetime.now(timezone.utc)):
        self.inbox, self.app, self.clock = inbox, inbox.app, clock
        self.active_global, self.global_profile_data = active_global, global_profile_data
        self.reaches_project, self.owner_directed_target = reaches_project, owner_directed_target

    def register(self):
        return self

    def _role(self, identity, uow):
        data = self.active_global(uow.connection, identity)
        return data and data["role"]["id"]

    def _current_sender(self, ctx, uow):
        if ctx.principal_kind == "agent" and self.active_global(uow.connection, ctx.principal_id) is None:
            raise DomainError("forbidden", "Broadcasts require an active global agent")

    def _authorized_recipient(self, ctx, recipient, project_id, uow):
        """``project_id`` is the scope of the schedule (None for Global), in which the recipient is addressed."""
        if self.active_global(uow.connection, recipient) is None:
            raise DomainError("not_found", "Recipient is unavailable")
        if project_id is None:
            if "read_global_context" not in ctx.global_capabilities:
                raise DomainError("forbidden", "Global recipient is outside your scope")
        elif project_id not in ctx.allowed_project_ids:
            raise DomainError("forbidden", "Recipient project is outside your scope")
        elif not self.reaches_project(uow.connection, recipient, project_id):
            raise DomainError("not_found", "Recipient project is unavailable")
        if recipient != ctx.principal_id:
            selected = replace(ctx, project_id=project_id)
            self.inbox.messages.peer(selected, recipient, uow)
            if self.owner_directed_target(selected, recipient, uow):
                raise DomainError("not_found", "Recipient is owner-directed")
            if ctx.principal_kind == "agent" and project_id != ctx.project_id and self._role(ctx.principal_id, uow) != "ordubashy":
                raise DomainError("forbidden", "Cross-project broadcasts require global peer authority")
        return {"agent_id": recipient, "project_id": project_id}
