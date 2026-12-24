"""The Content sessions' storage as it was last shipped, frozen: the receipt table of the recorded-session operations
(``content_session_invocations``), its index and trigger, and the unique index on ``inbox_events`` that made each recorded-session
delivery single-source-revision. The statements are copied unchanged and never edited: they are part of the identity of every store
that carries them."""

OWNER = "content"

SCHEMA = (
    """CREATE TABLE content_session_invocations (
 principal_id TEXT NOT NULL REFERENCES principals(id),
 project_id TEXT NOT NULL REFERENCES projects(id),
 operation_name TEXT NOT NULL,
 request_id TEXT NOT NULL,
 operation_version INTEGER NOT NULL CHECK(operation_version > 0),
 normalized_request_sha256 TEXT NOT NULL CHECK(length(normalized_request_sha256)=64),
 recorder_operation_id TEXT NOT NULL,
 session_id TEXT NOT NULL,
 prepared_plan_json TEXT NOT NULL CHECK(json_valid(prepared_plan_json)),
 prepared_request_path TEXT,
 prepared_inputs_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(prepared_inputs_json)),
 state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','committed','finalized')),
 original_result_json TEXT CHECK(original_result_json IS NULL OR json_valid(original_result_json)),
 error_provenance_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(error_provenance_json)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(principal_id,project_id,operation_name,request_id),
 UNIQUE(recorder_operation_id),
 CHECK((state='reserved' AND original_result_json IS NULL) OR
       (state IN ('committed','finalized') AND original_result_json IS NOT NULL))
)""",
    """CREATE INDEX content_invocations_recovery ON content_session_invocations(state,session_id)""",
    """CREATE TRIGGER content_invocations_identity_immutable BEFORE UPDATE ON content_session_invocations
WHEN NEW.principal_id IS NOT OLD.principal_id OR NEW.project_id IS NOT OLD.project_id
 OR NEW.operation_name IS NOT OLD.operation_name OR NEW.request_id IS NOT OLD.request_id
 OR NEW.operation_version IS NOT OLD.operation_version
 OR NEW.normalized_request_sha256 IS NOT OLD.normalized_request_sha256
 OR NEW.recorder_operation_id IS NOT OLD.recorder_operation_id OR NEW.session_id IS NOT OLD.session_id
 OR NEW.prepared_plan_json IS NOT OLD.prepared_plan_json OR NEW.created_at IS NOT OLD.created_at
 OR (OLD.original_result_json IS NOT NULL AND NEW.original_result_json IS NOT OLD.original_result_json)
 OR (OLD.state='finalized' AND NEW.state!='finalized')
 OR (OLD.state='committed' AND NEW.state='reserved')
BEGIN SELECT RAISE(ABORT,'Content invocation identity and committed result are immutable'); END""",
    """CREATE UNIQUE INDEX inbox_content_source_revision ON inbox_events(source_type,source_id,source_revision)
 WHERE source_type='content_sessions'""",
)

# Host tables the receipts reference (checked when the store is composed and validated).
REQUIRED_TABLES = frozenset({"principals", "projects"})
