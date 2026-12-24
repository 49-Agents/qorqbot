"""Reversible schema removal of the retired permanent-worker current-work table.

The retirement pre-step exports workers' current work before this transform.
Reverting recreates the original schema; the export and backup retain its rows.
"""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from qorqut.migration import removal

NAME = 'worker_current_work_removal'
OWNER = 'agent-work'
DEFINITIONS = (
    """CREATE TABLE agent_current_work (
    agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
    item_json TEXT CHECK(item_json IS NULL OR (json_valid(item_json) AND json_type(item_json)='object')),
    work_updated_at TEXT NOT NULL,
    work_reviewed_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1)
)""",
)
OBJECTS = frozenset()
REMOVES = frozenset({('table', 'agent_current_work')})


def strip(contribution):
    return contribution


def restore(contributions):
    previous = StorageContribution(OWNER, {'agent_current_work': TableSpec(('agent_id',))}, schema=DEFINITIONS)
    return removal.restored(contributions, previous, before='timeline-deliveries')


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, DEFINITIONS)


def held_rows(connection):
    return 0
