"""Add the registry of public names (``public_ids``), its guards and the case-insensitive Task id indexes.

The table starts empty: it is filled as records are created, and an existing store's records are named by the backfill.
Dropping it forgets which record each public id named, so every note, handoff and timeline that quoted one would stop
resolving; the ids may then be handed to other records.

The fill asks, for every id it draws, whether a Task or a recorded move already has it, comparing without regard to case
as Task ids always have. The unique index on ``tasks.id`` compares bytes, so a case-insensitive comparison against it
scanned every Task and every move: this step adds ``tasks_id_nocase`` and ``task_moves_task_id_nocase`` beside it, and
the fill is a few searches instead of minutes of scanning.

This module is a transform of ``python -m qorqut.migration.upgrade``, which applies it after the earlier ones and can
revert it. It has no command of its own. A release that declares this table refuses a store without it, and normal service
startup never upgrades an existing store.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.tasks import schema as tasks

from qorqut.composition.public_ids import IMMUTABLE_TRIGGER, OWNER, RETAINED_TRIGGER, TABLE, TARGET_INDEX

NAME = 'public_ids'
# The Task id indexes this step adds to the tables the tasks contribution already holds, taken from that contribution so
# ``strip`` cannot drift from what it declares.
TASK_INDEXES = tuple(sql for sql in tasks.SCHEMA
                     if f'INDEX {tasks.TASK_ID_NOCASE_INDEX} ' in sql or f'INDEX {tasks.TASK_MOVE_ID_NOCASE_INDEX} ' in sql)
OBJECTS = frozenset({('table', TABLE), ('index', TARGET_INDEX),
                     ('trigger', IMMUTABLE_TRIGGER), ('trigger', RETAINED_TRIGGER),
                     ('index', tasks.TASK_ID_NOCASE_INDEX), ('index', tasks.TASK_MOVE_ID_NOCASE_INDEX)})
# Creation order: the index and the guards after the table they sit on; the Task id indexes after them, in a fixed order.
_ORDER = (('table', TABLE), ('index', TARGET_INDEX), ('trigger', IMMUTABLE_TRIGGER), ('trigger', RETAINED_TRIGGER),
          ('index', tasks.TASK_ID_NOCASE_INDEX), ('index', tasks.TASK_MOVE_ID_NOCASE_INDEX))


def strip(contribution):
    """``contribution`` as it stood before this transform; None when the transform introduced it."""
    if type(contribution) is not StorageContribution:
        return contribution
    if contribution.owner == OWNER:
        return None
    if contribution.owner == 'tasks':
        return replace(contribution, schema=tuple(sql for sql in contribution.schema if sql not in TASK_INDEXES))
    return contribution


def forward(connection, objects):
    """This transform's DDL, taken from a compiled composition that includes it. The caller owns the transaction."""
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    """The exact inverse of ``forward``: the Task id indexes this step added, and the table with its rows and guards. The
    caller owns the transaction and decides whether those rows may go."""
    for index in (tasks.TASK_ID_NOCASE_INDEX, tasks.TASK_MOVE_ID_NOCASE_INDEX):
        connection.execute(f'DROP INDEX "{index}"')
    connection.execute(f'DROP TABLE "{TABLE}"')


def held_rows(connection):
    """How many rows ``backward`` would drop."""
    return connection.execute(f'SELECT count(*) FROM "{TABLE}"').fetchone()[0]
