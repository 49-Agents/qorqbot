from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut.agents.global_scope import active_project_participant
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PAGE, page, schema
from qorqut_operations.contracts import DomainError, canonical_bytes
from .local import IDENTITY_KEYS, LocalFiles

KEY_SCHEMA = {"type": "string", "maxLength": 200, "pattern": r"^[A-Za-z_][A-Za-z0-9_]*$"}


def register_environment(runtime):
    local = LocalFiles(runtime)

    def require_access(ctx, uow, what):
        if ctx.project_id is not None and not active_project_participant(uow.connection, ctx.project_id, ctx.principal_id):
            raise DomainError("forbidden", f"Settings {what} active project access")

    def origin(ctx):
        return "project" if ctx.project_id else "global"

    def bounded(result, limit, message):
        if len(canonical_bytes(result)) > limit:
            raise DomainError("result_too_large", message)
        return result

    def register(name, read, text, *properties):
        runtime.registry.register(OperationDescriptor(
            name, schema(*properties), effect_kind="read", supports_signoff=False, exposure={"mcp", "dashboard"},
            scope_kinds={"project", "global"}, global_capability="read_global_context", read=read,
            resolve_namespace=lambda ctx, args: "project:" + ctx.project_id if ctx.project_id else "global",
            description=instruction_text(text)))

    def get(ctx, args, options, uow):
        runtime.require_authority()
        if ctx.principal_kind == "human":
            local.require_environment_owner(ctx, uow)
        elif ctx.principal_kind != "agent":
            raise DomainError("forbidden", "Settings values require an authorized agent or owner")
        require_access(ctx, uow, "values require")
        key = args["key"]
        if key in IDENTITY_KEYS:
            raise DomainError("forbidden", "Runtime identity bindings are not readable Settings")
        try:
            # Never a fallback to the Global value.
            values = {pair["key"]: pair["value"] for pair in local.environment_pairs(ctx.project_id)}
            values |= local.private_environment(ctx.project_id, role=local.settings_role(ctx, uow),
                                                owner=ctx.principal_kind == "human")
        except (OSError, UnicodeError):
            raise DomainError("configuration_unavailable", "Settings could not be read") from None
        return bounded({"key": key, "found": key in values, "value": values.get(key), "scope": origin(ctx)},
                       16000, "Settings value exceeds the retrieval limit")

    register("environment_get", get, "environment-retrieve-one-settings-value-by-key-including-private",
             {"key": KEY_SCHEMA}, ("key",))

    def read(ctx, args, options, uow):
        runtime.require_authority()
        require_access(ctx, uow, "metadata requires")
        owner_session = ctx.owner_session_project_id is not None
        scopes = [] if ctx.project_id is None else [(ctx.project_id, "project")]
        if not (owner_session and scopes):
            scopes.insert(0, (None, "global"))
        effective = {}

        def add(name, value, source):
            effective[name] = {"name": name, "configured": bool(value), "origin": source}
        try:
            for project_id, source in scopes:
                for pair in local.environment_pairs(project_id):
                    if pair["key"] not in IDENTITY_KEYS:
                        add(pair["key"], pair["value"], source)
            private = local.private_environment(ctx.project_id, role=local.settings_role(ctx, uow), owner=owner_session)
            for name, value in private.items():
                add(name, value, origin(ctx))
        except (OSError, UnicodeError):
            raise DomainError("configuration_unavailable", "Settings metadata could not be read") from None
        items = [effective.get(name, {"name": name, "configured": False, "origin": None})
                 for name in args.get("names", sorted(effective))]
        items, cursor = page(items, args, ctx.project_id, "environment_list", key=lambda item: (item["name"],), reverse=False)
        return bounded({"items": items, "next_cursor": cursor}, 24000, "Narrow the variable names or reduce the page limit")

    register("environment_list", read, "environment-list-effective-settings-variable-names-configured-nonempty-status",
             {**PAGE, "names": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True, "items": KEY_SCHEMA}})


def bootstrap_environment(runtime, ctx):
    result = runtime.application.invoke(ctx, "environment_list", {"limit": 30})
    if result.status != "ok":
        return {"status": "unavailable", "items": [], "has_more": False}
    data = result.to_dict()["data"]
    return {"status": "ok", "items": data["items"], "has_more": data.get("next_cursor") is not None}
