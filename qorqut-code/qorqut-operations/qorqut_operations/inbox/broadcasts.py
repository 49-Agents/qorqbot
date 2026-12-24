"""Recipient and sender authority checks shared by message schedules and their delivery.

A message schedule keeps its owning project (or Global) scope; its recipients are global identities. Each selected agent
is addressed in the schedule's own scope, so one identity means one delivery per occurrence. A recipient must be an
active supported global that reaches that project now, through derived project access;
reach is not a permission, and the direct-message contact rules still decide who may be addressed. An agent sender acts
and delivers only while it is itself an active supported global.

The host decides who is an active global, where one reaches and who is directed to the owner; it passes those four facts in
as functions, called again whenever they are needed and never cached. The schedule tools (``schedules_message_set``) and
``BroadcastDispatch`` (``dispatch``) use ``_current_sender``, ``_role`` and ``_authorized_recipient``; timing, status and
approval live in the engine's ``schedules`` row, not here.
"""

from dataclasses import replace
from datetime import datetime, timezone

from qorqut_operations.contracts import DomainError


def _stamp(value):
    if isinstance(value, str): value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None: raise DomainError("validation_error", "Time must include a timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Broadcasts:
    def __init__(self, inbox, *, active_global, global_profile_data, reaches_project, owner_directed_target,
                 clock=lambda: datetime.now(timezone.utc)):
        self.inbox, self.app, self.clock = inbox, inbox.app, clock
        self.active_global, self.global_profile_data = active_global, global_profile_data
        self.reaches_project, self.owner_directed_target = reaches_project, owner_directed_target

    def _role(self, identity, uow):
        data = self.active_global(uow.connection, identity)
        return data["role"]["id"] if data else None

    def _current_sender(self, ctx, uow):
        if ctx.principal_kind == "agent" and self.active_global(uow.connection, ctx.principal_id) is None:
            raise DomainError("forbidden", "Broadcasts require an active global agent")

    def _authorized_recipient(self, ctx, recipient, project_id, uow, *, allow_self=True):
        """``recipient`` addressed in the broadcast's own scope ``project_id`` (None for Global), never its residence."""
        if self.active_global(uow.connection, recipient) is None: raise DomainError("not_found", "Recipient is unavailable")
        if project_id is None and "read_global_context" not in ctx.global_capabilities:
            raise DomainError("forbidden", "Global recipient is outside your scope")
        if project_id is not None and project_id not in ctx.allowed_project_ids:
            raise DomainError("forbidden", "Recipient project is outside your scope")
        if project_id is not None and not self.reaches_project(uow.connection, recipient, project_id):
            raise DomainError("not_found", "Recipient project is unavailable")
        if recipient == ctx.principal_id and allow_self: return {"agent_id": recipient, "project_id": project_id}
        selected = replace(ctx, project_id=project_id)
        # Keep direct-message scope/contact policy as the authoritative peer test.
        self.inbox.messages.peer(selected, recipient, uow)
        if self.owner_directed_target(selected, recipient, uow): raise DomainError("not_found", "Recipient is owner-directed")
        # Cross-project coordination is reserved for Ordubashy and humans.
        if ctx.principal_kind == "agent" and project_id != ctx.project_id and self._role(ctx.principal_id, uow) != "ordubashy":
            raise DomainError("forbidden", "Cross-project broadcasts require global peer authority")
        return {"agent_id": recipient, "project_id": project_id}

    def register(self):
        # The delivery dispatcher still uses the recipient and sender checks above.
        return self
