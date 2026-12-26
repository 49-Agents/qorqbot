"""Add the record of the Tasks a card is about (``qorqut_operations.signoffs.about``), with its change capture.

It starts empty: no existing card is linked afterwards.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.signoffs.about import TABLE, storage_contribution
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.composition.capture import CAPTURED, OWNER as CAPTURE_OWNER

NAME = 'signoff_about_tasks'
_OWNER = storage_contribution().owner
_CAPTURE = tuple(f'inbox_capture_{TABLE}_{event}' for event in CAPTURED[TABLE][1])
OBJECTS = frozenset({('table', TABLE), ('index', f'{TABLE}_task'),
                     *(('trigger', f'{TABLE}_{event}') for event in ('insert', 'delete', 'update')),
                     *(('trigger', name) for name in _CAPTURE)})


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution:
        return contribution
    if contribution.owner == _OWNER:
        return None
    if contribution.owner != CAPTURE_OWNER:
        return contribution
    return replace(contribution, required_tables=contribution.required_tables - {TABLE},
                   schema=tuple(sql for sql in contribution.schema
                                if not any(sql.startswith(f'CREATE TRIGGER {name} ') for name in _CAPTURE)))


def forward(connection, objects):
    """The table first, then what sits on it. The caller owns the transaction."""
    for key in sorted(OBJECTS, key=lambda key: (key[0] != 'table', key)):
        connection.execute(objects[key][1])


def backward(connection):
    # The capture triggers, the change triggers and the index go with their table.
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
