"""The host puts these statements into its ``documents`` schema group. A general Table has rows; a CRM Table has stages, and the
``crm`` package keeps its entries."""

from qorqut_operations.history_exports import SEPARATE_HISTORY, Integer, TableClassification, TableExport, Text
from qorqut_operations.storage.specs import TableSpec, capture_triggers

TABLE_NAMES = ("data_tables", "data_rows", "table_versions")
_CAPTURED = ("delete", "insert", "update")


def _global_parent(table, noun):
    return tuple(f"""CREATE TRIGGER {table}_global_parent_{event} BEFORE {event.upper()} ON {table}
WHEN NEW.project_id IS NULL AND NOT EXISTS (SELECT 1 FROM data_tables WHERE project_id IS NULL AND id=NEW.table_id)
BEGIN SELECT RAISE(ABORT,'{noun} requires a Global table'); END""" for event in ("insert", "update"))


SCHEMA = (
    """CREATE TABLE "data_tables" (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    columns_json TEXT NOT NULL CHECK(json_valid(columns_json)),
    tags_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(tags_json)),
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
    created_by TEXT NOT NULL REFERENCES principals(id),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    table_kind TEXT NOT NULL DEFAULT 'general' CHECK(table_kind IN ('general','crm')),
    crm_config_json TEXT CHECK(crm_config_json IS NULL OR json_valid(crm_config_json)),
    PRIMARY KEY(project_id,id),
    CHECK((table_kind='crm') = (crm_config_json IS NOT NULL))
)""",
    """CREATE TABLE "data_rows" (
    project_id TEXT,
    id TEXT NOT NULL,
    table_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position>=0),
    cells_json TEXT NOT NULL CHECK(json_valid(cells_json)),
    source_upload_id TEXT,
    created_by TEXT NOT NULL REFERENCES principals(id),
    updated_by TEXT NOT NULL REFERENCES principals(id),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK(project_id IS NOT NULL OR source_upload_id IS NULL),
    PRIMARY KEY(project_id,id),
    FOREIGN KEY(project_id,table_id) REFERENCES data_tables(project_id,id),
    FOREIGN KEY(project_id,source_upload_id) REFERENCES documents(project_id,id)
)""",
    """CREATE TABLE "table_versions" (
    project_id TEXT,
    id TEXT NOT NULL,
    table_id TEXT NOT NULL,
    table_revision INTEGER NOT NULL,
    sequence INTEGER NOT NULL UNIQUE,
    actor_id TEXT NOT NULL REFERENCES principals(id),
    operation TEXT NOT NULL,
    path TEXT NOT NULL,
    snapshot_json TEXT CHECK(snapshot_json IS NULL OR json_valid(snapshot_json)),
    snapshot_hash TEXT NOT NULL,
    git_commit TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(project_id,id),
    UNIQUE(project_id,table_id,table_revision),
    FOREIGN KEY(project_id,table_id) REFERENCES data_tables(project_id,id),
    CHECK(snapshot_json IS NOT NULL OR git_commit IS NOT NULL)
)""",
    "CREATE UNIQUE INDEX data_rows_table ON data_rows(project_id,table_id,position)",
    "CREATE INDEX table_versions_pending ON table_versions(project_id,sequence) WHERE git_commit IS NULL",
    *capture_triggers("data_rows", "project_id id table_id position cells_json source_upload_id updated_by revision", _CAPTURED),
    *capture_triggers("data_tables", "project_id id title description columns_json tags_json archived table_kind crm_config_json revision",
                      _CAPTURED),
    "CREATE UNIQUE INDEX data_tables_id_unique ON data_tables(id)",
    "CREATE UNIQUE INDEX data_rows_id_unique ON data_rows(id)",
    "CREATE UNIQUE INDEX data_rows_global_position ON data_rows(table_id,position) WHERE project_id IS NULL",
    "CREATE UNIQUE INDEX table_versions_global_key ON table_versions(id) WHERE project_id IS NULL",
    "CREATE UNIQUE INDEX table_versions_global_revision ON table_versions(table_id,table_revision) WHERE project_id IS NULL",
    *_global_parent("data_rows", "Global row"),
    *_global_parent("table_versions", "Global table version"),
    """CREATE TRIGGER data_tables_global_delete_guard BEFORE DELETE ON data_tables
WHEN OLD.project_id IS NULL AND (EXISTS (SELECT 1 FROM data_rows WHERE project_id IS NULL AND table_id=OLD.id)
    OR EXISTS (SELECT 1 FROM table_versions WHERE project_id IS NULL AND table_id=OLD.id))
BEGIN SELECT RAISE(ABORT,'Global table has retained rows or history'); END""",
    """CREATE TRIGGER data_tables_global_parent_update_guard BEFORE UPDATE OF id,project_id ON data_tables
WHEN OLD.project_id IS NULL AND (NEW.id IS NOT OLD.id OR NEW.project_id IS NOT NULL)
AND (EXISTS (SELECT 1 FROM data_rows WHERE project_id IS NULL AND table_id=OLD.id)
    OR EXISTS (SELECT 1 FROM table_versions WHERE project_id IS NULL AND table_id=OLD.id))
BEGIN SELECT RAISE(ABORT,'Global table has retained rows or history'); END""",
    """CREATE TRIGGER data_rows_general_only BEFORE INSERT ON data_rows
WHEN EXISTS (SELECT 1 FROM data_tables WHERE project_id IS NEW.project_id AND id=NEW.table_id AND table_kind='crm')
BEGIN SELECT RAISE(ABORT,'A CRM table holds memberships, not data rows'); END""",
    """CREATE TRIGGER data_tables_kind_immutable BEFORE UPDATE OF table_kind ON data_tables
WHEN NEW.table_kind IS NOT OLD.table_kind
BEGIN SELECT RAISE(ABORT,'A table keeps the kind it was created with'); END""",
    "INSERT INTO change_sequences(name, value) VALUES ('tables', 0)",
)

_SPEC = TableSpec(("project_id", "id"), "project_id")
TABLES = {"data_tables": _SPEC, "data_rows": _SPEC, "table_versions": TableSpec(("project_id", "id"), "project_id", True, None)}
IMMUTABLE_FIELDS = {
    "data_tables": frozenset({"table_kind"}),
    "data_rows": frozenset({"table_id"}),
    "table_versions": frozenset({"table_id", "table_revision", "sequence", "actor_id", "operation", "path", "snapshot_hash"}),
}

# What the operational history exports of Tables; ``history`` versions their contents.
EXPORTS = (TableExport("data_tables", {
    "project_id": Text(nullable=True), "id": Text(), "title": Text(), "description": Text(), "archived": Integer(), "table_kind": Text(),
    "created_by": Text(), "revision": Integer(), "created_at": Text(), "updated_at": Text()}, ("project_id", "id")),)
CLASSIFICATIONS = tuple(TableClassification(
    table, SEPARATE_HISTORY, "Exact per-table snapshots and rows are versioned by the existing table history.", "qorqut-tables")
    for table in ("data_rows", "table_versions"))
