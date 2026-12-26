from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from ..stores import changed, guard, statements

# Never edited: these texts are part of the identity of every store that still carries the tables.
_HEX = "NOT GLOB '*[^0-9a-f]*'"
_PAYLOADS = "telegram_file_payloads"

CONTENT = StorageContribution("content", required_tables=frozenset({"principals", "projects"}), schema=statements(f"""
CREATE TABLE content_session_invocations (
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
 prepared_inputs_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(prepared_inputs_json)),
 state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','committed','finalized')),
 original_result_json TEXT CHECK(original_result_json IS NULL OR json_valid(original_result_json)),
 error_provenance_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(error_provenance_json)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(principal_id,project_id,operation_name,request_id),
 UNIQUE(recorder_operation_id),
 CHECK((state='reserved' AND original_result_json IS NULL) OR
       (state IN ('committed','finalized') AND original_result_json IS NOT NULL))
)

CREATE INDEX content_invocations_recovery ON content_session_invocations(state,session_id)

CREATE TRIGGER content_invocations_identity_immutable BEFORE UPDATE ON content_session_invocations
WHEN {changed("principal_id project_id")}
 OR {changed("operation_name request_id")}
 OR NEW.operation_version IS NOT OLD.operation_version
 OR NEW.normalized_request_sha256 IS NOT OLD.normalized_request_sha256
 OR {changed("recorder_operation_id session_id")}
 OR {changed("prepared_plan_json created_at")}
 OR (OLD.original_result_json IS NOT NULL AND NEW.original_result_json IS NOT OLD.original_result_json)
 OR (OLD.state='finalized' AND NEW.state!='finalized')
 OR (OLD.state='committed' AND NEW.state='reserved')
BEGIN SELECT RAISE(ABORT,'Content invocation identity and committed result are immutable'); END

CREATE UNIQUE INDEX inbox_content_source_revision ON inbox_events(source_type,source_id,source_revision)
 WHERE source_type='content_sessions'
"""))

def _guard(suffix, event, message, when=""):
    return guard(f"{_PAYLOADS}_{suffix}", event, _PAYLOADS, message, when)


TELEGRAM_MEDIA = StorageContribution(
    "telegram-media", {_PAYLOADS: TableSpec(("id",))},
    {_PAYLOADS: frozenset("arguments_hash expected_sha256 filename installation_id max_bytes operation_name "
                          "principal_id request_key send_as source_binding_json storage_name".split())},
    (
        *statements(f"""
CREATE TABLE telegram_file_payloads (
    id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id {_HEX}),
    installation_id TEXT NOT NULL CHECK(length(installation_id) = 36),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    operation_name TEXT NOT NULL CHECK(operation_name = 'telegram_send_file'),
    request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 200),
    arguments_hash TEXT NOT NULL CHECK(length(arguments_hash) = 64 AND arguments_hash {_HEX}),
    source_binding_json TEXT NOT NULL CHECK(json_valid(source_binding_json) AND json_type(source_binding_json) = 'object'
        AND length(source_binding_json) <= 8192),
    expected_sha256 TEXT NOT NULL CHECK(length(expected_sha256) = 64 AND expected_sha256 {_HEX}),
    filename TEXT NOT NULL CHECK(length(CAST(filename AS BLOB)) BETWEEN 1 AND 255),
    send_as TEXT NOT NULL CHECK(send_as IN ('document','photo')),
    storage_name TEXT NOT NULL UNIQUE CHECK(length(storage_name) = 32 AND storage_name {_HEX}),
    max_bytes INTEGER NOT NULL CHECK(max_bytes BETWEEN 1 AND 50000000
        AND (send_as = 'document' OR max_bytes <= 10000000)),
    reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes BETWEEN 0 AND 50000000),
    state TEXT NOT NULL DEFAULT 'staging' CHECK(state IN ('staging','ready','attached','deleting','deleted')),
    size_bytes INTEGER CHECK(size_bytes IS NULL OR size_bytes BETWEEN 1 AND 50000000),
    sha256 TEXT CHECK(sha256 IS NULL OR (length(sha256) = 64 AND sha256 {_HEX} AND sha256 = expected_sha256)),
    metadata_json TEXT CHECK(metadata_json IS NULL OR (json_valid(metadata_json) AND json_type(metadata_json) = 'object'
        AND length(metadata_json) <= 4096)),
    sealed_at TEXT,
    lease_owner TEXT CHECK(lease_owner IS NULL OR (length(lease_owner) = 32 AND lease_owner {_HEX})),
    lease_expires_at TEXT,
    expires_at TEXT,
    message_id TEXT REFERENCES telegram_messages(id),
    outbox_id TEXT REFERENCES telegram_outbox(id),
    attached_at TEXT,
    failure_code TEXT CHECK(failure_code IS NULL OR length(failure_code) BETWEEN 1 AND 64),
    failure_message TEXT CHECK(failure_message IS NULL OR length(failure_message) BETWEEN 1 AND 500),
    cleanup_reason TEXT CHECK(cleanup_reason IS NULL OR cleanup_reason IN ('failed','expired','delivered')),
    cleanup_attempts INTEGER NOT NULL DEFAULT 0 CHECK(cleanup_attempts >= 0),
    next_cleanup_at TEXT,
    error_code TEXT CHECK(error_code IS NULL OR length(error_code) BETWEEN 1 AND 64),
    error_message TEXT CHECK(error_message IS NULL OR length(error_message) BETWEEN 1 AND 500),
    error_at TEXT,
    deleted_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(installation_id, principal_id, operation_name, request_key),
    CHECK(size_bytes IS NULL OR size_bytes <= max_bytes),
    CHECK((size_bytes IS NULL) = (sha256 IS NULL) AND (sha256 IS NULL) = (sealed_at IS NULL)
        AND (sealed_at IS NULL) = (metadata_json IS NULL)),
    CHECK(state != 'staging' OR (sealed_at IS NULL AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL
        AND expires_at IS NOT NULL AND reserved_bytes = max_bytes AND message_id IS NULL)),
    CHECK(state = 'staging' OR (lease_owner IS NULL AND lease_expires_at IS NULL)),
    CHECK(state NOT IN ('ready','attached') OR (sealed_at IS NOT NULL AND reserved_bytes IS size_bytes)),
    CHECK(state != 'ready' OR (expires_at IS NOT NULL AND message_id IS NULL)),
    CHECK(state != 'attached' OR message_id IS NOT NULL),
    CHECK((message_id IS NULL) = (outbox_id IS NULL) AND (outbox_id IS NULL) = (attached_at IS NULL)),
    CHECK((failure_code IS NULL) = (failure_message IS NULL)),
    CHECK(failure_code IS NULL OR (sealed_at IS NULL AND message_id IS NULL AND cleanup_reason IS 'failed')),
    CHECK((error_code IS NULL) = (error_message IS NULL) AND (error_message IS NULL) = (error_at IS NULL)),
    CHECK(state NOT IN ('deleting','deleted') OR cleanup_reason IS NOT NULL),
    CHECK(state != 'deleted' OR (reserved_bytes = 0 AND deleted_at IS NOT NULL)),
    CHECK(state = 'deleted' OR deleted_at IS NULL)
) STRICT

CREATE INDEX telegram_file_payloads_state ON telegram_file_payloads(state, expires_at)

CREATE UNIQUE INDEX telegram_file_payloads_message ON telegram_file_payloads(message_id) WHERE message_id IS NOT NULL

CREATE UNIQUE INDEX telegram_file_payloads_outbox ON telegram_file_payloads(outbox_id) WHERE outbox_id IS NOT NULL
"""),
        _guard("identity", "UPDATE",
               "A Telegram file payload keeps its request, manifest, sealed content and delivery association",
               f"""WHEN {changed("id installation_id principal_id")}
  OR {changed("operation_name request_key")}
  OR {changed("arguments_hash source_binding_json")}
  OR {changed("expected_sha256 filename send_as")}
  OR {changed("storage_name max_bytes created_at")}
  OR (OLD.sealed_at IS NOT NULL AND ({changed("size_bytes sha256")}
      OR {changed("metadata_json sealed_at")}))
  OR (OLD.message_id IS NOT NULL AND ({changed("message_id outbox_id")}
      OR NEW.attached_at IS NOT OLD.attached_at))
  OR (OLD.failure_code IS NOT NULL AND ({changed("failure_code failure_message")}))
"""),
        _guard("revision", "UPDATE",
               "A Telegram file payload changes by compare-and-swap: each update raises the revision by one",
               "WHEN NEW.revision IS NOT OLD.revision + 1\n"),
        _guard("state", "UPDATE OF state", "Invalid Telegram file payload state transition",
               """WHEN NEW.state != OLD.state AND NOT (
       (OLD.state = 'staging' AND NEW.state IN ('ready','deleting'))
    OR (OLD.state = 'ready' AND NEW.state IN ('attached','deleting'))
    OR (OLD.state = 'attached' AND NEW.state = 'deleting')
    OR (OLD.state = 'deleting' AND NEW.state = 'deleted'))
"""),
        _guard("insert", "INSERT", "A Telegram file payload starts in staging", "WHEN NEW.state IS NOT 'staging'\n"),
        _guard("associate", "UPDATE",
               "A Telegram file payload is associated with its delivery only when a ready payload attaches",
               """WHEN OLD.message_id IS NULL AND (NEW.message_id IS NOT NULL OR NEW.outbox_id IS NOT NULL OR NEW.attached_at IS NOT NULL)
  AND NOT (OLD.state = 'ready' AND NEW.state = 'attached')
"""),
        _guard("attach", "UPDATE",
               "A Telegram file payload attaches only to the queued agent file send of its own message",
               """WHEN OLD.state = 'ready' AND NEW.state = 'attached' AND NOT EXISTS (
    SELECT 1 FROM telegram_outbox o JOIN telegram_messages m ON m.id = o.message_id
    WHERE o.id = NEW.outbox_id AND m.id = NEW.message_id
      AND o.source_kind = 'agent_file' AND o.kind = NEW.send_as AND o.agent_id = NEW.principal_id AND o.state = 'queued'
      AND m.direction = 'outbound' AND m.agent_id = NEW.principal_id AND (m.outbox_id IS NULL OR m.outbox_id = NEW.outbox_id)
      AND CASE WHEN json_valid(o.payload_json) AND json_type(o.payload_json) = 'object' THEN
              (SELECT count(*) FROM json_each(o.payload_json)) = 2
              AND json_type(o.payload_json, '$.version') IS 'integer' AND json_extract(o.payload_json, '$.version') IS 1
              AND json_type(o.payload_json, '$.payload_id') IS 'text' AND json_extract(o.payload_json, '$.payload_id') IS NEW.id
          ELSE 0 END)
"""),
        _guard("open_delivery", "UPDATE OF state",
               "A queued, dispatching or uncertain Telegram delivery keeps its file payload",
               """WHEN OLD.state = 'attached' AND NEW.state = 'deleting'
  AND (SELECT state FROM telegram_outbox WHERE id = OLD.outbox_id) NOT IN ('sent','failed','cancelled')
"""),
        _guard("no_delete", "DELETE", "Telegram file payload receipts are retained"),
    ))
