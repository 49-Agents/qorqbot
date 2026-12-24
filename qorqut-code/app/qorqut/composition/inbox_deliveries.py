"""Private record of inbox entries shown to an agent conversation."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'inbox-deliveries'
TABLE = 'inbox_conversation_deliveries'
SCHEMA = ('''CREATE TABLE inbox_conversation_deliveries (
    agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
    conversation_id TEXT NOT NULL CHECK(length(conversation_id) BETWEEN 1 AND 200),
    event_id TEXT NOT NULL,
    source_version INTEGER,
    state TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, conversation_id, event_id)
)''',)


def storage_contribution():
    return StorageContribution(OWNER, {TABLE: TableSpec(('agent_id', 'conversation_id', 'event_id'), mutable=True,
                                                         revision_column=None)}, schema=SCHEMA)
