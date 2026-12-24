"""Addition of the Watcher's stores (``watcher_runs`` and ``watcher_items``).

Both tables start empty. From this step on, the hourly watch can queue a run and the Watcher can file its report to
Ordubashy. Dropping the tables forgets every run and every item of every report; the messages the Watcher already sent to
Ordubashy stay in the inbox.

This module is a transform of ``python -m qorqut.migration.upgrade``, which applies it after the earlier ones and can
revert it. It has no command of its own. A release that declares these tables refuses a store without them, and normal
service startup never upgrades an existing store.
"""
from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution

from qorqut.watcher.schema import INDEXES, ITEMS, OWNER, RUNS

NAME = 'watcher_runs'
OBJECTS = frozenset({('table', RUNS), ('table', ITEMS), *(('index', name) for name in INDEXES)})
# Creation order: each index after the table it is on.
_ORDER = (('table', RUNS), ('index', 'watcher_runs_state'), ('table', ITEMS), ('index', 'watcher_items_run'))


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
    connection.execute(f'DROP TABLE "{ITEMS}"')
    connection.execute(f'DROP TABLE "{RUNS}"')


def held_rows(connection):
    """How many rows ``backward`` would drop."""
    return connection.execute(f'SELECT count(*) FROM "{RUNS}"').fetchone()[0]