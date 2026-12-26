from __future__ import annotations

from qorqut_agentic.behavior.seeds import runtime_text as runtime_seed

from qorqut_operations.contracts import DomainError

from qorqut.agents.roles import WATCHER_ROLE, profile_role

NAME = WATCHER_ROLE
DISPLAY_NAME = "Watcher"
CAPABILITIES = ("read_global_context",)
ASSIGNMENT = runtime_seed("initial-watcher-assignment")


def holder(connection) -> str | None:
    for row in connection.execute("SELECT agent_id, profile_json FROM agent_profiles WHERE status='active' ORDER BY agent_id"):
        if profile_role(row) == WATCHER_ROLE:
            return row["agent_id"]
    return None


def ensure_watcher(runtime, owner_context, *, role_ref) -> str:
    if owner_context.principal_kind != "human":
        raise DomainError("forbidden", "Watcher creation requires the owner")
    if role_ref.get("id") != WATCHER_ROLE:
        raise DomainError("validation_error", "Select the published watcher role")
    from qorqut.agents.internal_create import ensure_agent
    # Create-if-missing: it also completes an interrupted create, and a retired Watcher stays retired.
    return ensure_agent(runtime, name=NAME, display_name=DISPLAY_NAME, role=role_ref,
                        scope={"kind": "ecosystem", "global_capabilities": list(CAPABILITIES)},
                        assignment_brief=ASSIGNMENT, plugins=[])
