from __future__ import annotations

from qorqut_operations.document_history.lifecycle import RESOURCE_TYPE
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec, capture_triggers

SCHEMA = (
    """CREATE TABLE documents (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id),
    namespace TEXT NOT NULL,
    owning_agent_id TEXT REFERENCES agent_profiles(agent_id),
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    content_hash TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    source_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(source_refs_json)),
    availability TEXT NOT NULL DEFAULT 'ready' CHECK (availability IN ('ready','applying','conflicted')),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    UNIQUE (namespace, path),
    UNIQUE (project_id, id)
)""",
    "CREATE INDEX documents_scope ON documents(project_id, kind, owning_agent_id, id)",
)
# For the host to run after the schema that has ``inbox_changes``; no part of the contribution.
CHANGE_CAPTURE = capture_triggers("documents", "project_id id owning_agent_id kind path content_hash metadata_json availability archived "
                                               "source_refs_json revision")
TABLES = {"documents": TableSpec(("id",), "project_id")}
REQUIRED_LIFECYCLES = frozenset({RESOURCE_TYPE})


def storage_contribution() -> StorageContribution:
    return StorageContribution("documents", TABLES, schema=SCHEMA, required_lifecycles=REQUIRED_LIFECYCLES)
