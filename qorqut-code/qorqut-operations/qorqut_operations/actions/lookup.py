from qorqut_operations.records.locate import namespace
from .scope import readable


class ActionLookup:
    """The ``locate_scope`` of the operations that name an Action by ``action_id``: with no project selected, they run in the scope
    that stores it."""

    def __call__(self, ctx, arguments, uow):
        action_id = arguments.get("action_id")
        if ctx.project_id is not None or not isinstance(action_id, str):
            return arguments, None
        return arguments, namespace(readable(ctx, uow, action_id)[1]["project_id"])
