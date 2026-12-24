"""Add source-bound local Task tracking, after owner input and outcome storage.

Never synthesize links from historical notes. Populated bindings are retained:
rollback must not orphan acceptance items or allow a replay to recreate work.
"""
from dataclasses import replace
import re

from qorqut_operations.contracts import DomainError
from qorqut_operations.signoffs.task_followups import SCHEMA, TABLES
from qorqut_operations.storage.assembly import StorageContribution

NAME = 'signoff_submission_tasks'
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


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained owner-input Task bindings')
    for kind, name in reversed(_ORDER):
        connection.execute(f'DROP {kind.upper()} "{name}"')


def held_rows(connection):
    return connection.execute('SELECT count(*) FROM signoff_submission_tasks').fetchone()[0]
