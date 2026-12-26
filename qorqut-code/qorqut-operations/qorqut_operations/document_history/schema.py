"""The tables of the ``qorqut-docs-versioning`` library, with its own text. Only its ``HistoryStore`` reads and writes them."""

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution

HISTORY_TABLES = ("qdv_document_versions", "qdv_project_events")


def _immutable(table):
    return tuple(f"""CREATE TRIGGER {table}_no_{event}
    BEFORE {event.upper()} ON {table}
    BEGIN
        SELECT RAISE(ABORT, '{table} rows are immutable');
    END""" for event in ("update", "delete"))


SCHEMA = (
    """CREATE TABLE qdv_document_versions (
        namespace TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        content TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        author_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        reason TEXT NOT NULL,
        restored_from_version INTEGER,
        PRIMARY KEY (namespace, document_id, version)
    )""",
    *_immutable("qdv_document_versions"),
    """CREATE TABLE qdv_project_events (
        sequence INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        summary TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        data_json TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX qdv_project_events_identity
    ON qdv_project_events (project_id, event_id)""",
    """CREATE INDEX qdv_project_events_project_sequence
    ON qdv_project_events (project_id, sequence)""",
    *_immutable("qdv_project_events"),
)


def validate_schema(connection):
    present = {name for name, in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not present.issuperset(HISTORY_TABLES):
        raise DomainError("invalid_database", "Existing database is missing shared history tables")


def storage_contribution() -> StorageContribution:
    return StorageContribution("document_history", schema=SCHEMA, validators=(validate_schema,))
