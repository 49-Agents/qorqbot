from pathlib import Path
import time
from uuid import UUID

from qorqut.agents.global_scope import active_role_holder, reaches_project
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.management.identity import configured_ordubashy
from qorqut.transport.auth import AuthenticatedPrincipal, current_agent_credential
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_agentic.cli import OPERATIONS
from qorqut_operations.application.plans import UUID as ID_SCHEMA
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.public_ids import is_public

ORDINARY_OPERATIONS = frozenset({
    *("catalog." + name for name in ("list", "read_entry", "read_resource")),
    *("tools." + name for name in ("invoke", "test", "receipt", "reconcile")),
    *("workflows." + name for name in ("start", "get", "list", "supply_arguments", "start_step", "complete_step",
                                       "pause", "resume", "cancel"))})
MANAGEMENT_OPERATIONS = frozenset(OPERATIONS) - ORDINARY_OPERATIONS
CAPABILITY = "manage_agentic_layer"


def _require(condition, message, code="forbidden"):
    if not condition:
        raise DomainError(code, message)


def _canonical_uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def validate_context(context, *, short_ids=False):
    """Checks routing only; it gives no authority. With ``short_ids`` (the helper, before the service has turned it into
    the full one) the Project may be named by the short id agents are shown."""
    _require(isinstance(context, dict) and not set(context) - {"project_id", "work_type"},
             "Context accepts only project_id and work_type", "invalid_request")
    _require("project_id" not in context or short_ids and is_public(context["project_id"])
             or _canonical_uuid(context["project_id"]), "project_id must be a canonical UUID", "invalid_request")
    work_type = context.get("work_type", "default")
    _require(isinstance(work_type, str) and work_type.strip() and len(work_type) <= 200 and min(map(ord, work_type)) >= 32,
             "work_type must be a nonempty bounded string", "invalid_request")
    return context


class AgenticAccess:
    def __init__(self, resolver, view):
        self.resolver, self.view = resolver, view

    def register(self, registry):
        registry.register(OperationDescriptor(
            "agentic_access",
            {"type": "object", "additionalProperties": False, "required": ["operation"], "properties": {
                "operation": {"type": "string", "enum": sorted(OPERATIONS)},
                "project_id": ID_SCHEMA,
                "work_type": {"type": "string", "minLength": 1, "maxLength": 200}}},
            description=instruction_text("access-read-current-native-toolkit-access-and-routing-performs"),
            effect_kind="read", supports_signoff=False, exposure=frozenset({"mcp"}),
            scope_kinds=frozenset({"global", "project", "agent_workspace"}),
            global_capability="read_global_context", read=self.read))

    def read(self, ctx, arguments, options, uow):
        _require(isinstance(arguments, dict) and not set(arguments) - {"operation", "project_id", "work_type"},
                 "Access accepts only operation and routing context", "invalid_request")
        context = dict(arguments)
        operation = context.pop("operation", None)
        _require(isinstance(operation, str) and operation in OPERATIONS, "Unknown or installer-only toolkit operation", "invalid_request")
        validate_context(context)
        _require(ctx.principal_kind == "agent" and ctx.source == "mcp" and ctx.session_registration_id,
                 "A current full native agent registration is required")
        connection = uow.connection
        profile, row = self.resolver.profile(ctx.principal, connection=connection)
        agent_id = profile.agent_id
        registration = connection.execute("SELECT * FROM machine_registrations WHERE id=?", (ctx.session_registration_id,)).fetchone()
        _require(registration is not None and registration["principal_id"] == agent_id
                 and Path(registration["workspace"]) == Path(row["workspace"]),
                 "Native registration does not match the current profile", "registration_conflict")
        current_agent_credential(connection, AuthenticatedPrincipal(
            ctx.principal, registration["credential_id"], registration["id"]), now=time.time())
        project_id = context.get("project_id")
        _require(project_id is None or reaches_project(connection, agent_id, project_id), "Project is outside current native access")
        # The role lookup refuses a second holder, so only what depends on it may ask.
        can_manage = CAPABILITY in profile.scope.global_capabilities and agent_id in {
            configured_ordubashy(uow), active_role_holder(connection, LEARNING_APPLIER_ROLE)}
        _require(can_manage or operation not in MANAGEMENT_OPERATIONS,
                 "Toolkit management requires the current manager identity and capability")
        _require(not operation.startswith("authoring.") and operation != "history.restore",
                 "Active agentic changes require the owner's approval and the approved application workflow; raise a flare with "
                 "flare_raise for the Learning Applier's review", "owner_input_required")
        _require(not operation.startswith("overseer.") or agent_id == active_role_holder(connection, LEARNING_APPLIER_ROLE),
                 "Overseer operations belong to the Learning Applier; raise a flare with flare_raise for its review")
        layer = self.view.layer
        return {"operation": operation, "actor": {"actor_id": agent_id, "actor_kind": "agent"},
                "selection": self.view.selection(profile, **context), "root": str(layer.root), "state": str(layer.state),
                "instance_id": layer.instance_id, "can_manage": can_manage, "profile_revision": profile.revision,
                "registration_id": registration["id"], "operation_id_required": agent_id == configured_ordubashy(uow)}
