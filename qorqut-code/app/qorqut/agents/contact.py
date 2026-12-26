from .roles import LEARNING_APPLIER_ROLE, stored_role


def owner_directed_target(ctx, identity, uow):
    """True when an agent addresses a role that only the owner may direct."""
    return ctx.principal_kind == "agent" and stored_role(uow.connection, identity) == LEARNING_APPLIER_ROLE
