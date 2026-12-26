"""Who may read, record and change an Action. It is stored in one scope, a project or Global (None), which owns it. Its project
links (``action_projects``) only add readers."""

from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.project_lifecycle import active_project_ids
from qorqut_operations.records.locate import marks
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.team_channel import is_installation_owner as is_owner
from .models import invalid

AGENT_CATEGORIES = ("global-operational", "project-operational")


def find(uow, action_id):
    return decode_row(uow.connection.execute("SELECT * FROM action_logs WHERE id=?", (action_id,)).fetchone())


def links(uow, action_id) -> list[str]:
    return [project for project, in uow.connection.execute(
        "SELECT project_id FROM action_projects WHERE action_id=? ORDER BY project_id", (action_id,))]


def reader_scope(ctx, uow) -> dict:
    if ctx.project_id is not None:
        return {"kind": "project", "projects": frozenset({ctx.project_id}), "global_storage": False}
    owner = is_owner(ctx, uow)
    if ctx.principal_kind == "human" and not owner:
        raise DomainError("forbidden", "Global actions require the installation owner or an authorized global agent")
    if not owner and (ctx.principal_kind != "agent" or "read_global_context" not in ctx.global_capabilities):
        raise DomainError("forbidden", "Actions require the owner, a selected project or an authorized global agent")
    return {"kind": "owner" if owner else "ecosystem", "projects": frozenset(ctx.allowed_project_ids), "global_storage": True}


def visible(scope, row, row_links) -> bool:
    linked = not scope["projects"].isdisjoint(row_links)
    return (scope["kind"] == "owner" or linked and (scope["kind"] == "project" or row["category"] == "project-operational")
            or scope["kind"] == "ecosystem" and row["category"] == "global-operational")


def visible_sql(scope):
    """``visible`` as a condition on ``action_logs a``, and its parameters."""
    if scope["kind"] == "owner":
        return "1", []
    allowed = sorted(scope["projects"])
    linked = f"EXISTS (SELECT 1 FROM action_projects m WHERE m.action_id=a.id AND m.project_id IN {marks(allowed)})"
    if scope["kind"] == "ecosystem":
        linked = f"(a.category='global-operational' OR a.category='project-operational' AND {linked})"
    return linked, allowed


def shown_projects(scope, projects) -> list[str]:
    return [project for project in projects if scope["kind"] == "owner" or project in scope["projects"]]


def evidence_visible(scope, row, row_links) -> bool:
    """Whether a reader of the Action may also see its tags, references and storage scope. Those of an Action in Global are only
    for readers of every linked project, so that sharing its text tells nothing about another project."""
    if scope["kind"] == "owner":
        return True
    if row["project_id"] is None:
        return scope["global_storage"] and scope["projects"].issuperset(row_links)
    return row["project_id"] in scope["projects"]


def readable(ctx, uow, action_id):
    """The caller's reader scope and the Action; without a right to it, it does not exist."""
    scope, row = reader_scope(ctx, uow), find(uow, action_id)
    if row is None or not visible(scope, row, links(uow, action_id)):
        raise DomainError("not_found", "Action does not exist")
    return scope, row


def may_change(ctx, uow, row) -> bool:
    return row["project_id"] == ctx.project_id and (
        row["recorded_by"] == ctx.principal_id or is_owner(ctx, uow) or is_coordinator(uow.connection, ctx.principal_id))


def recording_project(ctx):
    """Where the caller's new Actions are stored. The owner and global agents record in Global, whatever project they select."""
    return None if "read_global_context" in ctx.global_capabilities else ctx.project_id


def classification_from_task(category, project_ids, task_project_id):
    """Fills in what a Global recorder left out from the Task that the Action links."""
    if category is None:
        category = "global-operational" if task_project_id is None else "project-operational"
    if category == "project-operational" and not project_ids and task_project_id is not None:
        project_ids = [task_project_id]
    return category, project_ids


def classify(ctx, uow, category, project_ids):
    """The category and projects of an Action that the caller records or corrects."""
    requested, home = [*dict.fromkeys(project_ids or ())], recording_project(ctx)
    if home:
        if category not in (None, "project-operational"):
            raise DomainError("forbidden", "Project actions are project-operational for the selected project")
        if requested not in ([], [home]):
            raise DomainError("forbidden", "Project-stored actions cannot select other or additional projects")
        return "project-operational", [home]
    if ctx.principal_kind == "agent":
        if category is None:
            raise invalid("Global agents must choose global-operational or project-operational", category="required")
        if category not in AGENT_CATEGORIES:
            raise DomainError("forbidden", "Global agents may record only global-operational or project-operational actions")
    elif ctx.principal_kind != "human":
        raise DomainError("forbidden", "Actions are recorded by the owner or registered agents")
    if category != "project-operational":
        if requested:
            raise invalid("Only project-operational actions name projects", project_ids="not allowed for this category")
    elif not requested:
        raise invalid("Project-operational actions need at least one project", project_ids="required")
    elif not ctx.allowed_project_ids & active_project_ids(uow.connection) >= {*requested}:
        raise DomainError("forbidden", "Every selected project must be currently authorized and active")
    return category, requested
