from qorqut_operations import tables as operations_tables
from qorqut_operations.documents.schema import TABLES as DOCUMENT_TABLES
from qorqut_operations.inbox.schema import TABLE_SPECS as INBOX_TABLES
from qorqut_operations.records.schema import TABLES as RECORD_TABLES
from qorqut_operations.storage.specs import TableSpec

IMMUTABLE_FIELDS = operations_tables.IMMUTABLE_FIELDS
_BY_ID = TableSpec(("id",))
_PROJECT_ROW = TableSpec(("project_id", "id"), "project_id")
_PROJECT_LOG = TableSpec(("project_id", "id"), "project_id", False, None)
_DOCUMENT_VERSION = TableSpec(("document_id", "version"), "project_id", False, None)

TABLE_SPECS = {
    "journal_reviews": _BY_ID,
    "journal_reconciliations": _BY_ID,
    "agent_focus": TableSpec(("agent_id",)),
    "working_memory_versions": _DOCUMENT_VERSION,
    "working_memory_provenance": _DOCUMENT_VERSION,
    **{name: INBOX_TABLES[name] for name in ("agent_messages", "broadcasts", "broadcast_deliveries", "inbox_changes")},
    "native_session_owners": TableSpec(("agent_id",), revision_column=None),
    **RECORD_TABLES,
    **operations_tables.TABLES,
    "management_routing": _BY_ID,
    "artifacts": TableSpec(("kind", "artifact_id", "version"), mutable=False, revision_column=None),
    "agent_activity": TableSpec(("agent_id", "session_id")),
    "browser_turns": _BY_ID,
    "browser_turn_actions": _BY_ID,
    "credentials": _BY_ID,
    "workspace_presentations": _PROJECT_ROW,
    "machine_registrations": _BY_ID,
    "session_registrations": _BY_ID,
    "session_deliveries": _BY_ID,
    "project_configs": TableSpec(("project_id", "domain"), "project_id"),
    **DOCUMENT_TABLES,
    "learning_candidates": _PROJECT_ROW,
    "learning_decisions": TableSpec(("project_id", "candidate_id"), "project_id"),
    "learning_history": _PROJECT_LOG,
    "learning_runs": _PROJECT_LOG,
    "learning_scan_state": TableSpec(("project_id", "session_id"), "project_id"),
    "imports": _BY_ID,
    "backup_runs": _BY_ID,
}
