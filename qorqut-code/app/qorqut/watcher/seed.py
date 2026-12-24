"""Create the Watcher, the read-only watch agent, once (``docs/WATCHER.md``).

The fresh installation seeds it (``bootstrap/initialize.py``) and an existing installation receives it from the offline
release adoption step (``qorqut.migration.package_adoption``). Both call :func:`ensure_watcher` with the published
``watcher`` role package, so both create one identical profile. Nothing here prepares or starts a session.
"""

from __future__ import annotations

from qorqut_agentic.behavior.seeds import runtime_text as runtime_seed

from qorqut_operations.contracts import DomainError, InvocationOptions, new_id

from qorqut.agents.roles import WATCHER_ROLE, profile_role

NAME = WATCHER_ROLE
DISPLAY_NAME = "Watcher"
# The Watcher is a read-only copy of Ordubashy in the operations and context layers: the ordinary global read is all it
# holds (the coordinator's own capabilities include managing agents, which the Watcher never does).
CAPABILITIES = ("read_global_context",)
ASSIGNMENT = runtime_seed("initial-watcher-assignment")


def holder(connection) -> str | None:
    """The agent id of the active Watcher, or None when the role has no active holder."""
    for row in connection.execute("SELECT agent_id, profile_json FROM agent_profiles WHERE status='active' ORDER BY agent_id"):
        if profile_role(row) == WATCHER_ROLE:
            return row["agent_id"]
    return None


def ensure_watcher(runtime, owner_context, *, role_ref) -> str:
    """The Watcher's agent id: the one active holder there is, or the one just created. Changes nothing when it exists."""
    if owner_context.principal_kind != "human":
        raise DomainError("forbidden", "Watcher creation requires the owner")
    if role_ref.get("id") != WATCHER_ROLE:
        raise DomainError("validation_error", "Select the published watcher role")
    with runtime.database.read() as uow:
        existing = holder(uow.connection)
    if existing is not None:
        return existing
    arguments = {"name": NAME, "display_name": DISPLAY_NAME, "role": role_ref,
                 "scope": {"kind": "ecosystem", "global_capabilities": list(CAPABILITIES)},
                 "assignment_brief": ASSIGNMENT, "plugins": []}
    # The operation is the one every built-in global takes; it refuses a second active holder of the role itself. Its
    # receipt is this request's own: a Watcher that was retired stays retired, and the role is registered anew.
    result = runtime.application.invoke(owner_context, "agents_create", arguments,
                                        InvocationOptions(idempotency_key=new_id()))
    if result.status != "ok":
        raise DomainError("bootstrap_failed", f"Creating the Watcher was refused: {result.error}")
    return result.data["agent_id"]
