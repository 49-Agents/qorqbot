"""Host-only record of outbound provider calls whose result must not be lost.

A row is written before the call and settled after it. One that is still ``in_flight`` or ``unknown`` is an effect that may
or may not exist at the provider: its owner verifies it by ``request_key`` before sending the same content again. Only a
hash of the content is stored."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'outbound-attempts'
TABLE = 'outbound_attempts'
SCHEMA = ('''CREATE TABLE outbound_attempts (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    target TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('in_flight','unknown','succeeded','failed')),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    task_id TEXT,
    provider_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel, request_key)
)''',)


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {TABLE: TableSpec(('id',), mutable=True, revision_column=None)}, schema=SCHEMA)
