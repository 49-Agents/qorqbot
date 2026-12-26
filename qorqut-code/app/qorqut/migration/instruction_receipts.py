from qorqut_operations.contracts import DomainError
from qorqut.experience.schema import INSTRUCTION_SQL, OWNER
from qorqut.migration._steps import adding, keys

NAME = 'instruction_receipts'
_ORDER = keys(INSTRUCTION_SQL)
OBJECTS = frozenset(_ORDER)
strip, forward, _drop, held_rows = adding(OWNER, _ORDER, whole=False)


def backward(connection):
    if held_rows(connection):
        raise DomainError('invalid_transition', 'Cannot discard owner instruction references or decision history')
    _drop(connection)
