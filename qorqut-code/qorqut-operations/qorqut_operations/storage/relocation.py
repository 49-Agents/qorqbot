from __future__ import annotations

from dataclasses import dataclass

from qorqut_operations.contracts import DomainError

MAXIMUM_TASKS = 1000


@dataclass(frozen=True)
class RelocationGuard:
    source: str | None
    destination: str
    task_ids: frozenset

    def __post_init__(self):
        source, destination, tasks = self.source, self.destination, self.task_ids
        if not (isinstance(destination, str) and destination and source != destination and isinstance(source, (str, type(None)))
                and isinstance(tasks, frozenset) and 0 < len(tasks) <= MAXIMUM_TASKS
                and all(isinstance(task_id, str) and task_id for task_id in tasks)):
            raise DomainError("validation_error", "A relocation names one source scope, one destination project and its Task ids")


def permitted(unit, old, new, task_id) -> int:
    """The SQL function without which the triggers on Task storage refuse a change of scope; ``unit`` is None once it is gone."""
    guard = unit.relocation if unit is not None and unit.writable else None
    return int(guard is not None and (old, new) == (guard.source, guard.destination) and task_id in guard.task_ids)
