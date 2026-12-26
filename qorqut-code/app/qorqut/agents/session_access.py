from .global_scope import active_global
from .roles import SESSION_ROLE


def is_session(connection, agent_id) -> bool:
    """Unlike ``roles.is_session``, only for an agent that is active now."""
    profile = active_global(connection, agent_id)
    return profile is not None and profile["role"]["id"] == SESSION_ROLE
