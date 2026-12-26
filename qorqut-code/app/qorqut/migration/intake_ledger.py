from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.inbox.intake_ledger import SCHEMA
from qorqut.migration._steps import adding, keys

NAME = 'intake_ledger'
_ORDER = keys(SCHEMA)
OBJECTS = frozenset(_ORDER)
strip, _create, _drop, held_rows = adding('signoffs', _ORDER, whole=False, held='intake_ledger', drops=_ORDER[::-1])


def forward(connection, objects):
    _create(connection, objects)
    connection.execute("INSERT INTO intake_start(id,started_at) VALUES('service',?)", (utc_now(),))


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained intake ledger rows')
    _drop(connection)
