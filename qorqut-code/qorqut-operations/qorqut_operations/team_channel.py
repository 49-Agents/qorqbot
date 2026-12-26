from qorqut_operations.contracts import DomainError


def installation_owner_id(uow):
    installation = uow.repository("installation").get("service")
    return installation and installation["owner_principal_id"]


def is_installation_owner(ctx, uow):
    return ctx.principal_kind == "human" and installation_owner_id(uow) == ctx.principal_id


def channel_required(operation=None):
    details = {"channel": "owner_ordubashy", "operation": "owner_conversation_send"}
    if operation:
        details["refused_operation"] = operation
    return DomainError("channel_required", "Owner comments belong to the private conversation with Ordubashy; "
                       "use owner_conversation_send", details=details)


def reject_owner_team_write(ctx, uow, operation):
    # The owner may still join the discussion of a project's Tasks.
    if not (ctx.project_id and operation in ("tasks_comment", "focus_reply")) and is_installation_owner(ctx, uow):
        raise channel_required(operation)
