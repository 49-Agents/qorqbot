from .ports import TaskPorts
from .schema import CLOSED_STATES, storage_contribution


def __getattr__(name):
    # Loaded on first use: the operations import modules that need this package themselves.
    if name not in ("TASK_ENTRIES", "TaskOperations"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import operations
    return getattr(operations, name)
