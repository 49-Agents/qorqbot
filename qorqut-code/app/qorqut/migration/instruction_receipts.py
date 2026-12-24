"""Private owner directive references and append-only implementation receipts."""
from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut.experience.schema import DIRECTIVES, INSTRUCTION_SQL, OWNER, RECEIPTS

NAME = 'instruction_receipts'
_TABLES = (DIRECTIVES, RECEIPTS)
_ORDER = (*(('table', name) for name in _TABLES),
          *(('trigger', f'{name}_no_{op}') for name in _TABLES for op in ('update', 'delete')))
OBJECTS = frozenset(_ORDER)


def strip(contribution):
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution, tables={k: v for k, v in contribution.tables.items() if k not in _TABLES},
                   schema=tuple(sql for sql in contribution.schema if sql not in INSTRUCTION_SQL))


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('invalid_transition', 'Cannot discard owner instruction references or decision history')
    for name in reversed(_TABLES):
        connection.execute(f'DROP TABLE "{name}"')


def held_rows(connection):
    return sum(connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in _TABLES)
