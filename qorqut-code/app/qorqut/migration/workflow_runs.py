"""Addition of the stores of workflow runs (``workflow_runs`` and ``workflow_schedules``).

Both tables start empty. From this step on, an agent can be given a run of a saved workflow, by the owner, by Ordubashy or by
a schedule, and a run is a record of the host. Dropping the tables forgets every run and schedule: a schedule would have to be
set again, and a run that was queued or running would be lost (its steps stay in the workflow engine's own store).

This module is a transform of ``python -m qorqut.migration.upgrade``, which applies it after the earlier ones and can
revert it. It has no command of its own. A release that declares these tables refuses a store without them, and normal
service startup never upgrades an existing store.
"""
from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution

from qorqut.workflow_runs.schema import INDEXES as RUN_INDEXES, OWNER, RUNS

SCHEDULES = 'workflow_schedules'
LEGACY_INDEX = 'workflow_schedules_agent'
INDEXES = (*RUN_INDEXES, LEGACY_INDEX)

NAME = 'workflow_runs'
OBJECTS = frozenset({('table', RUNS), ('table', SCHEDULES), *(('index', name) for name in INDEXES)})
# Creation order: each index after the table it is on.
_ORDER = (('table', RUNS), ('index', 'workflow_runs_state'), ('index', 'workflow_runs_agent'),
          ('table', SCHEDULES), ('index', 'workflow_schedules_agent'))


def strip(contribution):
    """``contribution`` as it stood before this transform; None when the transform introduced it."""
    if type(contribution) is StorageContribution and contribution.owner == OWNER:
        return None
    return contribution


def forward(connection, objects):
    """This transform's DDL, taken from a compiled composition that includes it. The caller owns the transaction."""
    for key in _ORDER:
        connection.execute(objects[key][1])


def backward(connection):
    """The exact inverse of ``forward``, dropping whatever rows the tables hold. The caller owns the transaction and decides
    whether those rows may go."""
    connection.execute(f'DROP TABLE "{SCHEDULES}"')
    connection.execute(f'DROP TABLE "{RUNS}"')


def held_rows(connection):
    """How many rows ``backward`` would drop."""
    exists = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return sum(connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
               for table in (RUNS, SCHEDULES) if table in exists)
