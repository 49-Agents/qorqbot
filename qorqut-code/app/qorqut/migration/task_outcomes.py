from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks.outcome_schema import SCHEMA
from qorqut.migration._steps import adding, keys

NAME = 'task_outcomes'
_ORDER = keys(SCHEMA)
OBJECTS = frozenset(_ORDER)
strip, forward, _drop, held_rows = adding('tasks', _ORDER, whole=False, drops=_ORDER[::-1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained outcome evidence or required-work closure guards')
    _drop(connection)
