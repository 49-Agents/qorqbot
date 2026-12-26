"""One project Settings value per hash-checked, replayable file mutation."""

from qorqut_agentic.behavior.tool_help import text as instruction_text
import hashlib
import json

from qorqut.agents.global_scope import active_project_participant
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, ExpectedTarget, PreparedChange, ResourceRef
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.storage import safe_io
from qorqut_operations.storage.files import RegisteredFileTarget, file_values, file_hash
from .local import IDENTITY_KEYS, LocalFiles

RESOURCE = "project_environment_files"


def file_target(runtime, resource):
    if not resource.project_id or resource.resource_id not in {"shared", "private"}:
        raise DomainError("invalid_plan", "Settings require a registered project target")
    path = LocalFiles(runtime).env_path(resource.project_id)
    return RegisteredFileTarget(path.parent, ".env.private.json" if resource.resource_id == "private" else ".env")


def shared_setting(before, key, value):
    try:
        lines = (before or b"").decode().splitlines(keepends=True)
    except UnicodeError:
        raise DomainError("configuration_unavailable", "Settings could not be read") from None
    # Preserve comments and every unrelated entry; collapse duplicate keys.
    kept = [line for line in lines if line.strip().removeprefix("export ").split("=", 1)[0].strip() != key]
    text = "".join(kept)
    if text and not text.endswith("\n"):
        text += "\n"
    return (text + key + '=\"' + value + '\"\n').encode()


def register_environment_write(runtime):
    local = LocalFiles(runtime)

    def require_scope(ctx, uow):
        runtime.require_authority()
        if not ctx.project_id:
            raise DomainError("forbidden", "Select a project to write Settings")
        if ctx.principal_kind == "human":
            local.require_environment_owner(ctx, uow)
        elif ctx.principal_kind == "agent":
            # An active supported global reaches every active project; no membership row is consulted.
            if not active_project_participant(uow.connection, ctx.project_id, ctx.principal_id):
                raise DomainError("forbidden", "Settings writes require active project access")
        else:
            raise DomainError("forbidden", "Settings writes require a permitted agent or owner")

    def snapshot(ctx, resource, uow):
        digest = file_hash(file_target(runtime, resource).resolve())
        return {"content_hash": digest} if digest is not None else None

    def prepare(ctx, args, options, uow):
        require_scope(ctx, uow)
        key, value = args["key"], args["value"]
        if key in IDENTITY_KEYS or any(c in value for c in "\n\r\0"):
            raise DomainError("validation_error", "Invalid Settings key or value")
        # Validate private overlays before choosing the existing key's storage.
        local.private_environment(ctx.project_id, owner=True)
        private_ref = ResourceRef(RESOURCE, "private", ctx.project_id, "project:" + ctx.project_id)
        private_path = file_target(runtime, private_ref).resolve()
        private_bytes = safe_io.read_bytes(private_path, limit=1024 * 1024) if private_path.exists() else None
        entries = json.loads(private_bytes) if private_bytes is not None else {}
        if key in entries:
            role = local.settings_role(ctx, uow)
            if ctx.principal_kind == "agent" and role not in entries[key]["allowed_roles"]:
                raise DomainError("forbidden", "This private Settings binding is outside your role")
            resource, before = private_ref, private_bytes
            entries[key]["value"] = value
            after = (json.dumps(entries, ensure_ascii=False, indent=2) + "\n").encode()
        else:
            resource = ResourceRef(RESOURCE, "shared", ctx.project_id, "project:" + ctx.project_id)
            path = file_target(runtime, resource).resolve()
            before = safe_io.read_bytes(path, limit=1024 * 1024) if path.exists() else None
            after = shared_setting(before, key, value)
            if len(local.environment_pairs(ctx.project_id)) >= 500 and key not in {p["key"] for p in local.environment_pairs(ctx.project_id)}:
                raise DomainError("validation_error", "Settings contain too many entries")
        if len(after) > 1024 * 1024:
            raise DomainError("payload_too_large", "Project Settings exceed their size limit")
        builder = PlanBuilder(ctx, "environment_set", args, "Set project Settings value " + key)
        digest = hashlib.sha256(before).hexdigest() if before is not None else None
        builder.targets[resource] = ExpectedTarget(resource, exists=before is not None, content_hash=digest)
        # A newly added private binding must not race a write to shared Settings.
        if resource != private_ref:
            private_digest = hashlib.sha256(private_bytes).hexdigest() if private_bytes is not None else None
            builder.targets[private_ref] = ExpectedTarget(private_ref, exists=private_bytes is not None, content_hash=private_digest)
        builder.changes.append(PreparedChange("file", resource, "write", file_values(after, before_hash=digest)))
        return builder.build()

    def validate(ctx, plan, uow):
        require_scope(ctx, uow)
        if ctx.principal_kind == "agent" and any(c.resource.resource_id == "private" for c in plan.changes):
            visible = local.private_environment(ctx.project_id, role=local.settings_role(ctx, uow))
            if plan.arguments["key"] not in visible:
                raise DomainError("forbidden", "This private Settings binding is outside your role")

    def apply(ctx, plan, uow):
        require_scope(ctx, uow)
        receipt = {"keys": [plan.arguments["key"]]}
        for change in plan.changes:
            if change.kind == "file":
                receipt[change.resource.resource_id + "_hash"] = change.values["after_hash"]
        return {"key": plan.arguments["key"], "configured": bool(plan.arguments["value"]), "origin": "project",
                "receipt": receipt}

    runtime.application.register_target_resolver(RESOURCE, snapshot)
    runtime.registry.register(OperationDescriptor("environment_set", schema({
        "key": {"type": "string", "maxLength": 200, "pattern": r"^[A-Za-z_][A-Za-z0-9_]*$"},
        "value": {"type": "string", "maxLength": 20000},
        "rationale": {"type": "string", "maxLength": 2000}}, ("key", "value")),
        effect_kind="compound", scope_kinds={"project"}, exposure={"mcp", "dashboard"},
        prepare=prepare, apply=apply, validate_targets=validate,
        description=instruction_text('environment-write-set-one-settings-key-value-in-the')))
