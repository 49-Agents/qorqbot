"""Add Task acceptance items without upgrading historical approvals or outcomes.

This is an offline transform. Normal startup still requires an exact fingerprint.
A populated acceptance ledger cannot be rolled back even with discard-rows: doing
so would silently remove the closure guard for required work.
"""
from dataclasses import replace
import re

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.tasks.outcome_schema import SCHEMA, TABLES

NAME = 'task_outcomes'
_ORDER = tuple((match.group(1).lower(), match.group(2)) for statement in SCHEMA
               if (match := re.match(r'CREATE (TABLE|INDEX|TRIGGER) (\w+)', statement.strip())))
OBJECTS = frozenset(_ORDER)


def strip(contribution):
    if type(contribution) is StorageContribution and contribution.owner == 'tasks':
        return replace(contribution, tables={k: v for k, v in contribution.tables.items() if k not in TABLES},
                       schema=tuple(statement for statement in contribution.schema if statement not in SCHEMA))
    return contribution


def forward(connection, objects):
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    if held_rows(connection):
        raise DomainError('migration_conflict', 'Cannot remove retained outcome evidence or required-work closure guards')
    for kind, name in reversed(_ORDER):
        connection.execute(f'DROP {kind.upper()} "{name}"')


def held_rows(connection):
    return sum(connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in TABLES)
