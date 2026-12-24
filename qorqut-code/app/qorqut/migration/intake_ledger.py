"""Add the intake ledger, after the other owner-input storage.

It starts empty: earlier notes, chats and submissions are never synthesized into rows. Rows are retained: rollback must
not erase a completeness declaration or a refusal count. One ``intake_start`` row is written with the time this step
runs; that is the go-live time from which owner messages count.
"""
from dataclasses import replace
import re

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.inbox.intake_ledger import SCHEMA, TABLES
from qorqut_operations.storage.assembly import StorageContribution

NAME = 'intake_ledger'
_ORDER = tuple((match.group(1).lower(), match.group(2)) for statement in SCHEMA
               if (match := re.match(r'CREATE (TABLE|INDEX|TRIGGER) (\w+)', statement.strip())))
OBJECTS = frozenset(_ORDER)


def strip(contribution):
    if type(contribution) is StorageContribution and contribution.owner == 'signoffs':
        return replace(contribution, tables={key: value for key, value in contribution.tables.items() if key not in TABLES},
                       schema=tuple(statement for statement in contribution.schema if statement not in SCHEMA))
    return contribution


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])
    connection.execute("INSERT INTO intake_start(id,started_at) VALUES('service',?)", (utc_now(),))


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained intake ledger rows')
    for kind, name in reversed(_ORDER):
        connection.execute(f'DROP {kind.upper()} "{name}"')


def held_rows(connection):
    return connection.execute('SELECT count(*) FROM intake_ledger').fetchone()[0]
