from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec, capture_triggers

SCHEMA = (
    """CREATE TABLE context_entities (
    project_id TEXT NOT NULL REFERENCES projects(id),
    id TEXT NOT NULL,
    label TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id,id)
)""",
    "CREATE UNIQUE INDEX context_entities_id_unique ON context_entities(id)",
)

# For the host to run after the schema that has ``inbox_changes``; no part of the contribution.
CHANGE_CAPTURE = capture_triggers("context_entities", "project_id id label url archived revision")
TABLES = {"context_entities": TableSpec(("project_id", "id"), "project_id")}


def storage_contribution() -> StorageContribution:
    return StorageContribution("records", TABLES, schema=SCHEMA)
