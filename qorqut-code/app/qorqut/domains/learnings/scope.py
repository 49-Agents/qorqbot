from qorqut_operations.application.plans import PlanBuilder
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup

GLOBAL_ONLY = "Learning extraction runs only in Global; project learning records are kept unchanged as history"


def require_global(project_id):
    if project_id is not None:
        raise DomainError("forbidden", GLOBAL_ONLY)


def namespace(ctx, args=None):
    return f"project:{ctx.project_id}" if ctx.project_id else "global"


SCOPE = dict(scope_kinds={"project", "global"}, global_capability="read_global_context", resolve_namespace=namespace)


def plan_builder(ctx, operation, args, title):
    return PlanBuilder(ctx, operation, args, title, namespace=namespace(ctx), affected_scope={
        "kind": "project", "project_id": ctx.project_id} if ctx.project_id else {"kind": "global"})


def learning_lookup():
    # No scope argument: selecting no project already means Global here.
    return RecordLookup(Family("learning_candidates", "learning_id", "learnings_get", "Learning", scope_argument=None))


def located(lookup, description=""):
    """The descriptor fields of an operation that names one learning by its id."""
    return {"locate_scope": lookup, "description": description + LOCATED if description else LOCATED.lstrip()}
