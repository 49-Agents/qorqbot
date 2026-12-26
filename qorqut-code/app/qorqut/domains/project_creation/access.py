from __future__ import annotations

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import ORDUBASHY_ROLE
from qorqut.management.identity import configured_ordubashy
from qorqut_operations.projects.creation.operations import COORDINATION_CAPABILITY


def creator_actor(uow, identity) -> str | None:
    """The role under which ``identity`` may create a project: only the configured, active Ordubashy holding the capability."""
    profile = active_global(uow.connection, identity)
    if profile and profile["role"]["id"] == ORDUBASHY_ROLE and identity == configured_ordubashy(uow) \
            and COORDINATION_CAPABILITY in profile["scope"].get("global_capabilities", ()):
        return ORDUBASHY_ROLE
    return None
