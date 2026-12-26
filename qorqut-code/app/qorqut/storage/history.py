import base64
import hashlib

from qorqut_docs_versioning import HistoryStore, ImportConflict
from qorqut_operations.contracts import DomainError
from qorqut_operations.document_history.files import DocumentReceiptHistory
from qorqut_operations.document_history.records import RecordHistory
from qorqut_operations.document_history.text import SqlDocuments, aware, namespace

WORKING_MEMORY = "working_memory"
# Table: (document kind, id column, text columns). Revisions, times and counters stay out of the content on purpose.
SQL_DOCUMENTS = {"learning_candidates": ("learning-candidate", "id", ("candidate_json", "agent_note")),
                 "learning_decisions": ("learning-decision", "candidate_id", ("feedback", "changes_json"))}
SOURCE_KINDS = {"learning_candidate": "learning_candidates", "learning_decision": "learning_decisions"}
_SQL = SqlDocuments(SQL_DOCUMENTS)


def sql_document_id(table, row):
    return _SQL.document_id(table, row)


def _legacy_text(legacy, committed):
    def conflict(problem):
        return DomainError("migration_conflict", "Working-memory version " + problem)

    try:
        data = base64.b64decode(legacy["file_bytes"], validate=True)
    except (ValueError, TypeError) as error:
        raise conflict("bytes are invalid") from error
    if hashlib.sha256(data).hexdigest() != legacy["content_hash"].removeprefix("sha256:"):
        raise conflict("bytes do not match their hash")
    try:
        text = data.decode()
    except UnicodeDecodeError as error:
        raise conflict("is not UTF-8 text") from error
    if text != committed:
        raise DomainError("apply_incomplete", "Working-memory version differs from the committed file")
    if aware(legacy["created_at"]) is None:
        raise conflict("has no timezone-aware creation time")
    return text


def _capture_working_memory(connection, row, text, receipt_id):
    """The version in the shared history is the document's revision."""
    space, version, history = namespace(row["project_id"]), row["revision"], HistoryStore(connection)
    key, where = (row["id"], version), "WHERE document_id=? AND version=?"
    provenance = connection.execute("SELECT * FROM working_memory_provenance " + where, key).fetchone()
    if provenance is not None:
        if provenance["content_hash"].removeprefix("sha256:") != hashlib.sha256(text.encode()).hexdigest():
            raise DomainError("apply_incomplete", "Working-memory provenance does not match the committed bytes")
        return history.save_document(space, row["id"], text, provenance["author_id"], expected_version=version - 1,
                                     reason=f"working_memory_update; documents revision {version}; receipt {receipt_id}")
    # A receipt frozen by an earlier version left its version in the old table only.
    legacy = connection.execute("SELECT * FROM working_memory_versions " + where, key).fetchone()
    if legacy is None:
        raise DomainError("apply_incomplete", "Working-memory version has no committed provenance")
    columns = "document_id,version,project_id,content_hash,source_refs_json,legacy_plan_json,author_id,created_at"
    connection.execute(f"INSERT INTO working_memory_provenance({columns}) SELECT {columns} FROM working_memory_versions "
                       + where, key)
    try:
        return history.import_document_version(space, *key, _legacy_text(legacy, text), legacy["author_id"],
                                               created_at=legacy["created_at"], reason="Imported from working_memory_versions")
    except ImportConflict as error:
        raise DomainError("migration_conflict", "Working-memory history is gapped or conflicts with shared history") from error


def _learning_fact(row, *, operation):
    return {"project_id": row["project_id"], "event_id": f"learning-history:{row['id']}", "kind": "learning.changed",
            "actor_id": row["actor_id"], "summary": "Learning changed", "subject_type": "learning",
            "subject_id": row["candidate_id"], "occurred_at": row["created_at"],
            "data": {"learning_id": row["candidate_id"], "learning_history_id": row["id"], "event": row["event"],
                     "operation": operation}}


_RECORDS = RecordHistory(sql_documents=_SQL, facts={"learning_history": _learning_fact})
RECEIPTS = DocumentReceiptHistory(byte_capture={WORKING_MEMORY: _capture_working_memory})
TRACKED_TABLES = _RECORDS.tracked_tables


def record_applied(uow, plan, table, before, after, *, actor_id=None):
    return _RECORDS.record_applied(uow, plan, table, before, after, actor_id=actor_id)
