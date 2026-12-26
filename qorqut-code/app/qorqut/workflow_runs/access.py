from qorqut_operations.contracts import DomainError

from qorqut.agents.global_scope import active_global, active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE
from qorqut.experience.access import at_global
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

OWNER, COORDINATOR = 'owner', 'coordinator'


def requester(app, ctx, uow):
    """``(context, OWNER or COORDINATOR)``, as a run records who asked."""
    ctx = at_global(app, ctx, uow)
    if is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
        return ctx, OWNER
    if ctx.principal_kind == 'agent' and ctx.principal_id == configured_ordubashy(uow):
        return ctx, COORDINATOR
    raise DomainError('forbidden', 'Workflow runs and their schedules are asked for by the owner and by Ordubashy')


def worker(app, ctx, uow):
    """Whether the run is the caller's own is checked where the run is read."""
    ctx = at_global(app, ctx, uow)
    if ctx.principal_kind != 'agent' or refusal(uow.connection, ctx.principal_id):
        raise DomainError('forbidden', 'This tool belongs to the agent that was given the workflow run')
    return ctx


def learning_applier(connection):
    """None also when the roster is wrong (two holders)."""
    try:
        return active_role_holder(connection, LEARNING_APPLIER_ROLE)
    except DomainError:
        return None


def refusal(connection, agent_id) -> str | None:
    data = active_global(connection, agent_id)
    role = data['role']['id'] if data else None
    if role == ORDUBASHY_ROLE:
        return 'Ordubashy cannot be given a workflow run; a run is a session he starts, or the Learning Applier\'s'
    if role == SESSION_ROLE or (role == LEARNING_APPLIER_ROLE and agent_id == learning_applier(connection)):
        return None
    return 'Only a session or the Learning Applier can be given a workflow run'


def applier_refusal(connection, agent_id) -> str | None:
    if agent_id == learning_applier(connection) and refusal(connection, agent_id) is None:
        return None
    return 'A workflow run is a session: start one with sessions_start (workflow, arguments). workflow_run_request is for the Learning Applier'
