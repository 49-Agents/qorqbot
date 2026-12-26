from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from qorqut.migration import removal
from qorqut.migration._steps import keys

NAME = 'worker_current_work_removal'
_DEFINITIONS = (
    """CREATE TABLE agent_current_work (
    agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
    item_json TEXT CHECK(item_json IS NULL OR (json_valid(item_json) AND json_type(item_json)='object')),
    work_updated_at TEXT NOT NULL,
    work_reviewed_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1)
)""",
)
OBJECTS = frozenset()
REMOVES = frozenset(keys(_DEFINITIONS))


def strip(contribution):
    return contribution


def restore(contributions):
    work = StorageContribution('agent-work', {'agent_current_work': TableSpec(('agent_id',))}, schema=_DEFINITIONS)
    return removal.restored(contributions, work, before='timeline-deliveries')


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, _DEFINITIONS)


def held_rows(connection):
    return 0
