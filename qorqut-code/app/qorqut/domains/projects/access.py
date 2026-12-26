from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.projects import hierarchy

from qorqut.agents.global_scope import active_project_participant
from qorqut.management.identity import private_participants

PROJECT_TYPE = "project"
# The only item types that get ``can_thread``; never inferred from a label or an extension's own type.
THREAD_KINDS = frozenset({"task", "signoff", "project", "table"})
UNAVAILABLE = frozenset({"forbidden", "not_found", "policy_denied", "operation_unavailable",
                         "project_archived", "context_refresh_required"})


def reference(project_id: str) -> dict:
    return dict(type=PROJECT_TYPE, id=project_id, project_id=project_id)


def project_participant(ctx, project_id, uow) -> bool:
    reached = active_project_participant(uow.connection, project_id, ctx.principal_id)
    return reached and project_id in ctx.allowed_project_ids


def project_row(ctx, project_id, uow, *, include_archived=False):
    found = uow.repository("projects").get(project_id)
    if found is None or not project_participant(ctx, project_id, uow):
        raise DomainError("not_found", "Project does not exist or is outside your current access")
    if not include_archived and found["archived_at"] is not None:
        raise DomainError("project_archived", "This project is archived and is not part of current work")
    return found


def project_id_from(args) -> str:
    named = args.get("project_id")
    if named and isinstance(named, str):
        return named
    raise DomainError("validation_error", "A project_id is required")


def selected_scope(ctx, args, project_id, uow):
    routed = ctx.project_id is not None
    if args.get("scope", "project" if routed else "global") not in ("project", "global"):
        raise DomainError("validation_error", "Scope is project or global")
    if routed and ctx.project_id != project_id:
        raise DomainError("validation_error", "The selected project must match project_id")
    return replace(ctx, project_id=project_id, review_project_id=project_id)


def role(ctx, uow) -> str:
    owner, coordinator = private_participants(uow)
    for kind, principal, name in (("human", owner, "owner"), ("agent", coordinator, "ordubashy")):
        if principal and (ctx.principal_kind, ctx.principal_id) == (kind, principal):
            return name
    raise DomainError("forbidden", "Project records belong to the installation owner and the configured Ordubashy")


def guard(ctx, application, uow, *, project_id, operation="project_record_get", include_archived=False):
    """Every surface that names a Project passes here before any label, count or summary: identity, reach, archive state, policy."""
    current = application.current_context(ctx, uow)
    role(current, uow)
    row = project_row(current, project_id, uow, include_archived=include_archived)
    selected = replace(current, project_id=project_id, review_project_id=project_id)
    application.authorize(selected, application.registry.get(operation), (), uow, namespace=f"project:{project_id}")
    return selected, row


def allow(ctx, args, application, uow, *, project_id, operation, include_archived=False):
    selected = selected_scope(application.current_context(ctx, uow), args, project_id, uow)
    return guard(selected, application, uow, project_id=project_id, operation=operation, include_archived=include_archived)


def canonical_reference(item, *, require_scope=False):
    """The full reference of a project item; without ``require_scope`` the internal ``{type, id}`` form is accepted too."""
    if not isinstance(item, dict) or item.get("type") != PROJECT_TYPE:
        return item
    identity, scope = item.get("id"), item.get("project_id")
    if not (identity and isinstance(identity, str)):
        raise DomainError("validation_error", "A project reference needs its actual project id")
    if scope != identity and (require_scope or scope is not None):
        raise DomainError("validation_error", "A project reference must name the project as its own scope")
    return {**item, "project_id": identity}


def validate_public_reference(item):
    return canonical_reference(item, require_scope=True)


def project_view(row, uow=None) -> dict:
    """The public fields of a Project; with ``uow`` also its ``path`` from the root and its active direct ``subprojects``."""
    config = row.get("config_json") or {}
    line = config.get("one_liner") if isinstance(config, dict) else None
    view = {**{name: row[name] for name in ("id", "name", "slug")},
            "summary": " ".join(line.split()) if isinstance(line, str) else "", "revision": row["revision"],
            "archived": row["archived_at"] is not None, "parent_id": row.get("parent_id"), "source": reference(row["id"])}
    if uow is not None:
        view["path"] = hierarchy.path_view(uow.connection, row["id"])
        view["subprojects"] = [
            {**{name: child[name] for name in ("id", "name", "slug")}, "source": reference(child["id"])}
            for child in hierarchy.children(uow.connection, row["id"], include_archived=False)]
    return view


def scope_name(uow, project_id) -> tuple[str | None, str]:
    """``(slug, name)`` of an item's own scope."""
    if project_id is None:
        return None, "Global"
    row = uow.repository("projects").get(project_id)
    return (None, project_id) if row is None else (row["slug"], row["name"])
