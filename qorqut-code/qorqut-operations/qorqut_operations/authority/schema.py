"""Additive owner-authority storage. Empty means legacy/off; migration mints no grants."""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'ordubashy-authority'
TABLES = ('owner_authority_rollout', 'owner_authority_scopes', 'owner_authority_grants', 'owner_authority_effects')
SCHEMA = (
    """CREATE TABLE owner_authority_rollout (
 id TEXT PRIMARY KEY CHECK(id='service'),
 mode TEXT NOT NULL CHECK(mode IN ('enforce','hold')),
 epoch INTEGER NOT NULL CHECK(epoch >= 1),
 owner_principal_id TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
)""",
    """CREATE TABLE owner_authority_scopes (
 id TEXT PRIMARY KEY,
 revision INTEGER NOT NULL CHECK(revision >= 1),
 held INTEGER NOT NULL CHECK(held IN (0,1)),
 owner_principal_id TEXT NOT NULL REFERENCES principals(id),
 source_ref TEXT NOT NULL,
 updated_at TEXT NOT NULL
)""",
    """CREATE TABLE owner_authority_grants (
 id TEXT PRIMARY KEY,
 scope_id TEXT NOT NULL REFERENCES owner_authority_scopes(id),
 authority_revision INTEGER NOT NULL,
 effect_id TEXT NOT NULL UNIQUE,
 executor_id TEXT NOT NULL REFERENCES principals(id),
 operation_name TEXT NOT NULL,
 target_namespace TEXT NOT NULL,
 manifest_digest TEXT NOT NULL,
 manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json)),
 worker_claim_json TEXT NOT NULL CHECK(json_valid(worker_claim_json)),
 epoch INTEGER NOT NULL CHECK(epoch >= 1),
 owner_principal_id TEXT NOT NULL REFERENCES principals(id),
 source_ref TEXT NOT NULL,
 instruction_json TEXT NOT NULL CHECK(json_valid(instruction_json)),
 created_at TEXT NOT NULL
)""",
    """CREATE TABLE owner_authority_effects (
 id TEXT PRIMARY KEY,
 grant_id TEXT NOT NULL UNIQUE REFERENCES owner_authority_grants(id),
 authority_revision INTEGER NOT NULL,
 manifest_digest TEXT NOT NULL,
 worker_claim_json TEXT NOT NULL CHECK(json_valid(worker_claim_json)),
 state TEXT NOT NULL CHECK(state IN ('in_flight','succeeded','failed','unknown')),
 receipt_json TEXT CHECK(receipt_json IS NULL OR json_valid(receipt_json)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)""",
)


def storage_contribution():
    return StorageContribution(OWNER, {
        TABLES[0]: TableSpec(('id',), revision_column=None),
        TABLES[1]: TableSpec(('id',)),
        TABLES[2]: TableSpec(('id',), mutable=False, revision_column=None),
        TABLES[3]: TableSpec(('id',), revision_column=None),
    }, schema=SCHEMA)
