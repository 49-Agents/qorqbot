from pathlib import Path
import time

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.transport.auth import AuthenticatedPrincipal, current_agent_credential

from .common import MANAGE, one, refuse


def _registered(runtime, context, uow, admitted, unregistered, refused, mismatch):
    ctx = runtime.application.current_context(context, uow)
    refuse(ctx.principal_kind != 'agent' or ctx.source != 'mcp' or not ctx.session_registration_id,
           'forbidden', unregistered)
    profile, row = runtime.resolver.profile(ctx.principal, connection=uow.connection)
    refuse(not admitted(profile), 'forbidden', refused)
    registration = one(uow, 'SELECT * FROM machine_registrations WHERE id=?', ctx.session_registration_id)
    refuse(registration is None or registration['principal_id'] != profile.agent_id
           or Path(registration['workspace']) != Path(row['workspace']), 'registration_conflict', mismatch)
    current_agent_credential(uow.connection, AuthenticatedPrincipal(
        ctx.principal, registration['credential_id'], registration['id']), now=time.time())
    return ctx, profile


def current_manager(runtime, context, uow):
    from qorqut.management.identity import configured_ordubashy

    def admitted(profile):
        return (profile.agent_id in (configured_ordubashy(uow), active_role_holder(uow.connection, LEARNING_APPLIER_ROLE))
                and MANAGE in profile.scope.global_capabilities)
    return _registered(runtime, context, uow, admitted, 'A current full manager registration is required',
                       'Current agentic management authority is required',
                       'Registration does not match the current manager')


def current_overseer(runtime, context, uow, *, capability=None):
    ctx, profile = _registered(
        runtime, context, uow,
        lambda profile: profile.agent_id == active_role_holder(uow.connection, LEARNING_APPLIER_ROLE),
        'A current full Overseer native registration is required', 'The active Overseer role holder is required',
        'Native registration does not match the current Overseer profile')
    if ctx.inbox_session_id is not None or ctx.inbox_generation is not None:
        from .continuation import selected_session
        selected_session(runtime, ctx, uow)
    refuse(capability is not None and capability not in profile.scope.global_capabilities,
           'forbidden', 'The current Overseer capability is required')
    return ctx, profile
