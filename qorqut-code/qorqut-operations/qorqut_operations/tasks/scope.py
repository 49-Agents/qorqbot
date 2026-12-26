from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import is_global_agent
from qorqut_operations.project_lifecycle import is_installation_owner


def task_namespace(ctx, args):
    scope = args.get("scope")
    return "global" if scope == "global" or not ctx.project_id and scope != "project" else "project:" + (ctx.project_id or "")


SCOPE = {"scope": {"enum": ["project", "global"]}}
# What the operations on Tasks share.
COMMON = {"scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context", "resolve_namespace": task_namespace}


def global_tasks_allowed(ctx, uow) -> bool:
    known = {"human": is_installation_owner, "agent": is_global_agent}.get(ctx.principal_kind)
    return "read_global_context" in ctx.global_capabilities and known is not None and bool(known(uow.connection, ctx.principal_id))


def task_context(ctx, args, uow):
    """The context a Task operation runs in; Global is only for the owner and authorized global agents."""
    if task_namespace(ctx, args) != "global":
        return ctx
    if not global_tasks_allowed(ctx, uow):
        raise DomainError("forbidden", "Global tasks require the owner or an authorized global agent")
    return replace(ctx, project_id=None, review_project_id=None)
