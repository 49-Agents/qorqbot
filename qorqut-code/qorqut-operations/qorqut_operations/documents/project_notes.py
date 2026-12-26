from qorqut_operations.errors import require

KIND = "project_owned_note"
TARGET = "target_project_id"


def require_target(ctx, args, project_id):
    """A write to a note of ``project_id`` names that project, so that a stale selection cannot redirect it."""
    target = args.get(TARGET)
    require(target is not None, "Project notes require target_project_id")
    require(target == ctx.project_id == project_id, "target_project_id differs from the selected or owning project", "forbidden")
    return target


def require_project_access(ctx, before, kind=None, project_id=None):
    """Guards every write that makes or changes a project note."""
    before = before or {}
    owner = before.get("project_id") or project_id
    require(KIND not in (before.get("kind"), kind) or owner is not None and owner == ctx.project_id and owner in ctx.allowed_project_ids,
            "Project notes change only inside their selected project", "forbidden")
