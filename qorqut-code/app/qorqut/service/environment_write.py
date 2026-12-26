import hashlib
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut.agents.global_scope import active_project_participant
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, ExpectedTarget, PreparedChange, ResourceRef
from qorqut_operations.storage import safe_io
from qorqut_operations.storage.files import RegisteredFileTarget, file_hash, file_values
from .environment import KEY_SCHEMA
from .local import IDENTITY_KEYS, MAX_BYTES, LocalFiles

RESOURCE = "project_environment_files"


def file_target(runtime, resource):
    if not resource.project_id or resource.resource_id not in {"shared", "private"}:
        raise DomainError("invalid_plan", "Settings require a registered project target")
    path = LocalFiles(runtime).env_path(resource.project_id)
    return RegisteredFileTarget(path.parent, ".env.private.json" if resource.resource_id == "private" else ".env")


def _content(path):
    return safe_io.read_bytes(path, limit=MAX_BYTES) if path.exists() else None


def _digest(content):
    return None if content is None else hashlib.sha256(content).hexdigest()


def _entries(content):
    return {} if content is None else json.loads(content)


def _encoded(entries):
    return (json.dumps(entries, ensure_ascii=False, indent=2) + "\n").encode()


def _require_value(key, value):
    if key in IDENTITY_KEYS or not isinstance(value, str) or set(value) & {"\n", "\r", "\0"}:
        raise DomainError("validation_error", "Invalid Settings key or value")


def _require_size(content):
    if len(content) > MAX_BYTES:
        raise DomainError("payload_too_large", "Project Settings exceed their size limit")


def _shared_setting(before, key, value):
    try:
        lines = (before or b"").decode().splitlines(keepends=True)
    except UnicodeError:
        raise DomainError("configuration_unavailable", "Settings could not be read") from None
    text = "".join(line for line in lines if line.strip().removeprefix("export ").split("=", 1)[0].strip() != key)
    if text and not text.endswith("\n"):
        text += "\n"
    return f'{text}{key}="{value}"\n'.encode()


def register_environment_write(runtime):
    local = LocalFiles(runtime)

    def require_scope(ctx, uow):
        runtime.require_authority()
        if not ctx.project_id:
            raise DomainError("forbidden", "Select a project to write Settings")
        if ctx.principal_kind == "human":
            local.require_environment_owner(ctx, uow)
        elif ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Settings writes require a permitted agent or owner")
        elif not active_project_participant(uow.connection, ctx.project_id, ctx.principal_id):
            raise DomainError("forbidden", "Settings writes require active project access")

    def require_role(ctx, allowed):
        if ctx.principal_kind == "agent" and not allowed:
            raise DomainError("forbidden", "This private Settings binding is outside your role")

    def snapshot(ctx, resource, uow):
        digest = file_hash(file_target(runtime, resource).resolve())
        return None if digest is None else {"content_hash": digest}

    def prepare(ctx, args, options, uow):
        require_scope(ctx, uow)
        key, value = args["key"], args["value"]
        _require_value(key, value)
        local.private_environment(ctx.project_id, owner=True)  # validates the file

        def current(name):
            ref = ResourceRef(RESOURCE, name, ctx.project_id, "project:" + ctx.project_id)
            return ref, _content(file_target(runtime, ref).resolve())
        resource, before = private = current("private")
        entries = _entries(before)
        if key in entries:
            require_role(ctx, local.settings_role(ctx, uow) in entries[key]["allowed_roles"])
            entries[key]["value"] = value
            after = _encoded(entries)
        else:
            resource, before = current("shared")
            after = _shared_setting(before, key, value)
            keys = {pair["key"] for pair in local.environment_pairs(ctx.project_id)}
            if len(keys) >= 500 and key not in keys:
                raise DomainError("validation_error", "Settings contain too many entries")
        _require_size(after)
        builder = PlanBuilder(ctx, "environment_set", args, "Set project Settings value " + key)
        # Always both files: a private binding added meanwhile must stop a write to the shared one.
        for ref, content in {resource: before, private[0]: private[1]}.items():
            builder.targets[ref] = ExpectedTarget(ref, exists=content is not None, content_hash=_digest(content))
        builder.changes.append(PreparedChange("file", resource, "write", file_values(after, before_hash=_digest(before))))
        return builder.build()

    def validate(ctx, plan, uow):
        require_scope(ctx, uow)
        if ctx.principal_kind == "agent" and any(change.resource.resource_id == "private" for change in plan.changes):
            visible = local.private_environment(ctx.project_id, role=local.settings_role(ctx, uow))
            require_role(ctx, plan.arguments["key"] in visible)

    def apply(ctx, plan, uow):
        require_scope(ctx, uow)
        key = plan.arguments["key"]
        hashes = {change.resource.resource_id + "_hash": change.values["after_hash"]
                  for change in plan.changes if change.kind == "file"}
        return {"key": key, "configured": bool(plan.arguments["value"]), "origin": "project", "receipt": {"keys": [key], **hashes}}

    runtime.application.register_target_resolver(RESOURCE, snapshot)
    runtime.registry.register(OperationDescriptor(
        "environment_set", schema({"key": KEY_SCHEMA, "value": {"type": "string", "maxLength": 20000},
                                   "rationale": {"type": "string", "maxLength": 2000}}, ("key", "value")),
        effect_kind="compound", scope_kinds={"project"}, exposure={"mcp", "dashboard"},
        prepare=prepare, apply=apply, validate_targets=validate,
        description=instruction_text("environment-write-set-one-settings-key-value-in-the")))
