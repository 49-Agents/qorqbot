import json

from qorqut_agentic.behavior.seeds import runtime_text
from qorqut_operations.contracts import DomainError, Principal, plain

from .preparation import prepare_agent

ROLE = "learning-applier"
CAPABILITIES = ("read_global_context", "read_agent_experience", "manage_shared_instructions", "publish_roles",
                "publish_plugins", "manage_agentic_layer")
ASSIGNMENT = runtime_text("learning-applier-assignment")


def prepare_learning_applier(runtime, owner_context, *, role_ref, endpoint, claude_version=None, versions=None):
    """Create the one Learning Applier if none is active, then prepare it; never launches a session."""
    if owner_context.principal_kind != "human":
        raise DomainError("forbidden", "Learning-applier preparation requires the owner")
    if role_ref.get("id") != ROLE:
        raise DomainError("validation_error", "Select the published learning-applier role")
    scope = {"kind": "ecosystem", "global_capabilities": sorted(CAPABILITIES)}
    # Authorized even on a retry. An existing profile is never changed and an inactive identity never revived.
    with runtime.database.read() as uow:
        ctx = runtime.application.current_context(owner_context, uow)
        if not set(CAPABILITIES) <= ctx.global_capabilities:
            raise DomainError("forbidden", "Learning-applier scope exceeds current owner grants")
        rows = uow.connection.execute("SELECT * FROM agent_profiles WHERE status='active' ORDER BY agent_id")
        existing = [row for row in rows if json.loads(row["profile_json"]).get("role", {}).get("id") == ROLE]
    if existing:
        profile = json.loads(existing[0]["profile_json"])
        if (len(existing) > 1 or profile["role"] != plain(role_ref)
                or sorted(profile["scope"]["global_capabilities"]) != scope["global_capabilities"]
                or profile["plugins"] or profile["assignment_brief"] != ASSIGNMENT
                or profile["tool_policy"]["overrides"]):
            raise DomainError("bootstrap_conflict",
                              "Existing learning-applier profile differs; review its configuration explicitly")
        identity = existing[0]["agent_id"]
    else:
        from qorqut.agents.internal_create import ensure_agent
        identity = ensure_agent(runtime, name=ROLE, display_name="Learning Applier", role=role_ref, scope=scope,
                                assignment_brief=ASSIGNMENT, plugins=[])
    if versions is None and claude_version:
        versions = {"claude-code": claude_version}
    return prepare_agent(runtime.resolver, Principal(identity, "agent"), endpoint=endpoint, versions=versions)
