from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.task_followups import SCHEMA
from qorqut.migration._steps import adding, keys

NAME = 'signoff_submission_tasks'
_ORDER = keys(SCHEMA)
OBJECTS = frozenset(_ORDER)
strip, forward, _drop, held_rows = adding('signoffs', _ORDER, whole=False, held='signoff_submission_tasks', drops=_ORDER[::-1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained owner-input Task bindings')
    _drop(connection)
