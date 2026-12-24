"""Who may ask for a workflow run, who may be given one, and who works it."""
from qorqut_operations.contracts import DomainError

from qorqut.agents.global_scope import active_global, active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, ORDUBASHY_ROLE, SESSION_ROLE
from qorqut.experience.access import at_global
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

OWNER, COORDINATOR = 'owner', 'coordinator'


def requester(app, ctx, uow):
    """The installation owner, or Ordubashy in person, at Global. Returns the context and which of the
    two it is (``owner`` or ``coordinator``, as a run records it)."""
    ctx = at_global(app, ctx, uow)
    if is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
        return ctx, OWNER
    if ctx.principal_kind == 'agent' and ctx.principal_id == configured_ordubashy(uow):
        return ctx, COORDINATOR
    raise DomainError('forbidden', 'Workflow runs and their schedules are asked for by the owner and by Ordubashy')


def worker(app, ctx, uow):
    """A session or the Learning Applier in person (no delegated identity), at Global, that may be given a run. Whether a run is its own is checked where
    the run is read. Returns the context."""
    ctx = at_global(app, ctx, uow)
    if ctx.principal_kind != 'agent' or refusal(uow.connection, ctx.principal_id):
        raise DomainError('forbidden', 'This tool belongs to the agent that was given the workflow run')
    return ctx


def learning_applier(connection):
    """The Learning Applier's holder, or None when there is none or the roster is wrong (two holders)."""
    try:
        return active_role_holder(connection, LEARNING_APPLIER_ROLE)
    except DomainError:
        return None


def refusal(connection, agent_id) -> str | None:
    """Why this agent cannot work a workflow run, in a plain sentence; None when it can. A session can (a run is a session; it is
    made with it), and so can the Learning Applier's holder. Ordubashy never can: he starts runs and reads what they found."""
    data = active_global(connection, agent_id)
    role = data['role']['id'] if data else None
    if role == ORDUBASHY_ROLE:
        return 'Ordubashy cannot be given a workflow run; a run is a session he starts, or the Learning Applier\'s'
    if role == SESSION_ROLE or (role == LEARNING_APPLIER_ROLE and agent_id == learning_applier(connection)):
        return None
    return 'Only a session or the Learning Applier can be given a workflow run'


def applier_refusal(connection, agent_id) -> str | None:
    """Why a run cannot be requested for this agent: a run is requested only for the Learning Applier's holder. Every other run
    is a session, made with ``sessions_start`` or by a session schedule."""
    if agent_id == learning_applier(connection) and refusal(connection, agent_id) is None:
        return None
    return 'A workflow run is a session: start one with sessions_start (workflow, arguments). workflow_run_request is for the Learning Applier'
