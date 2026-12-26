from qorqut_operations import tables as operations_tables
from qorqut_operations.document_history import schema as history_schema
from qorqut_operations.documents import schema as documents_schema
from qorqut_operations.inbox import schema as inbox_schema
from qorqut_operations.records import schema as records_schema

from .stores import append_only, changed, guard, statements

OWNER_TABLES = {
    "access": "credentials machine_registrations session_registrations session_deliveries artifacts".split(),
    "project": "project_configs workspace_presentations management_routing".split(),
    "documents": ("documents", "working_memory_versions", "working_memory_provenance", "qdv_document_versions",
                  "qdv_project_events", *operations_tables.TABLE_NAMES),
    "ledger": ("agent_activity",),
    "focus": "agent_focus focus_cards focus_notes".split(),
    "inbox": ("inbox_changes native_session_owners broadcasts broadcast_deliveries agent_messages "
              "owner_conversations owner_conversation_messages owner_conversation_reads").split(),
    "browser": "browser_turns browser_turn_actions browser_handles".split(),
    "learning": "learning_candidates learning_decisions learning_runs learning_scan_state learning_history".split(),
    "checkpoints": ("agent_checkpoint_findings",),
    "global-chat": ("global_chat_bindings global_chat_runner global_chat_messages global_chat_turns "
                    "global_chat_actions global_chat_events global_chat_reads").split(),
    "maintenance": "imports backup_runs journal_reviews journal_reconciliations".split(),
    "legacy-context": tuple(records_schema.TABLES),
}

_REVISED = """revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL"""
_SCOPE_KEY = ("scope_key TEXT GENERATED ALWAYS AS (CASE WHEN project_id IS NULL THEN 'global'"
              " ELSE 'project:' || project_id END) STORED")


def _json(column):
    return f"{column} TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid({column}))"


def _working_memory(table, history, content=""):
    return (f"""CREATE TABLE {table} (
 document_id TEXT NOT NULL REFERENCES documents(id),
 version INTEGER NOT NULL CHECK(version > 0),
 project_id TEXT REFERENCES projects(id),
{content} content_hash TEXT NOT NULL,
 source_refs_json TEXT NOT NULL CHECK(json_valid(source_refs_json)),
 legacy_plan_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(legacy_plan_json)),
 author_id TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 PRIMARY KEY(document_id,version)
)""", *(f"""CREATE TRIGGER working_memory_{history}_{event.lower()} BEFORE {event} ON {table} BEGIN
 SELECT RAISE(ABORT,'Working memory {history} is immutable'); END""" for event in ("UPDATE", "DELETE")))


OWNER_SCHEMA = {
    "access": (
        *statements(f"""
CREATE TABLE artifacts (
    kind TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    version TEXT NOT NULL,
    digest TEXT NOT NULL,
    manifest_schema_version INTEGER NOT NULL DEFAULT 1,
    stored_path TEXT NOT NULL,
    {_json("metadata_json")},
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, artifact_id, version),
    UNIQUE (kind, artifact_id, digest)
)

CREATE TABLE credentials (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT,
    revoked_at TEXT,
    {_json("metadata_json")},
    {_REVISED}
)

CREATE TABLE machine_registrations (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    workspace TEXT NOT NULL UNIQUE,
    service_url TEXT NOT NULL,
    credential_id TEXT REFERENCES credentials(id),
    profile_revision INTEGER NOT NULL,
    settings_digest TEXT,
    skills_digest TEXT,
    {_json("projection_json")},
    {_json("compatibility_json")},
    {_REVISED}
)

CREATE TABLE session_registrations (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    registration_id TEXT REFERENCES machine_registrations(id),
    session_id TEXT,
    workspace TEXT NOT NULL,
    {_json("metadata_json")},
    {_REVISED},
    UNIQUE (registration_id, session_id)
)

CREATE TABLE session_deliveries (
    id TEXT PRIMARY KEY,
    registration_id TEXT NOT NULL REFERENCES machine_registrations(id),
    session_id TEXT NOT NULL,
    effective_config_id TEXT NOT NULL,
    bundle_hash TEXT NOT NULL,
    lifecycle_event TEXT NOT NULL,
    emitted_at TEXT NOT NULL,
    {_json("metadata_json")},
    {_REVISED},
    UNIQUE (registration_id, session_id)
)
"""),
        guard("artifacts_no_update", "UPDATE", "artifacts", "published artifact records are immutable"),
        guard("artifacts_no_delete", "DELETE", "artifacts", "published artifact records are immutable"),
    ),
    "project": statements(f"""
CREATE TABLE "project_configs" (
    project_id TEXT REFERENCES projects(id),
    domain TEXT NOT NULL,
    config_json TEXT NOT NULL CHECK (json_valid(config_json)),
    {_REVISED},
    CHECK (project_id IS NOT NULL OR domain IN ('tasks','task_customer_states')),
    PRIMARY KEY (project_id, domain)
)

CREATE UNIQUE INDEX project_configs_global_key ON project_configs(domain) WHERE project_id IS NULL

CREATE TABLE management_routing (
    id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL CHECK(source_type IN ('signoffs','agent_messages')),
    source_id TEXT NOT NULL,
    project_id TEXT REFERENCES projects(id),
    coordinator_id TEXT NOT NULL REFERENCES principals(id),
    attention_destination TEXT NOT NULL CHECK(attention_destination IN ('management','owner')),
    escalation_reason TEXT NOT NULL DEFAULT '' CHECK(length(escalation_reason)<=4000),
    recommendation TEXT NOT NULL DEFAULT '' CHECK(length(recommendation)<=8000),
    deadline TEXT,
    management_allowed INTEGER NOT NULL DEFAULT 0 CHECK(management_allowed IN (0,1)),
    disposition TEXT NOT NULL DEFAULT 'pending' CHECK(disposition IN ('pending','resolved','dismissed')),
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT REFERENCES principals(id),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
    UNIQUE(source_type, source_id)
)

CREATE INDEX management_routing_scope ON management_routing(project_id,attention_destination,disposition,updated_at)

CREATE TABLE workspace_presentations (
    project_id TEXT NOT NULL REFERENCES projects(id),
    id TEXT NOT NULL,
    agent_id TEXT NOT NULL REFERENCES principals(id),
    workspace_key TEXT NOT NULL,
    presentation_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(presentation_json)),
    {_REVISED},
    PRIMARY KEY(project_id, id),
    UNIQUE(project_id, agent_id, workspace_key)
)

CREATE UNIQUE INDEX workspace_presentations_id_unique ON workspace_presentations(id)

CREATE INDEX workspace_presentations_agent ON workspace_presentations(agent_id, project_id, workspace_key)
"""),
    "documents": (
        *documents_schema.SCHEMA,
        *documents_schema.CHANGE_CAPTURE,
        *statements("""
CREATE UNIQUE INDEX working_memory_scope ON documents(owning_agent_id, coalesce(project_id,''))
WHERE kind='working_memory'
"""),
        *(f"""CREATE TRIGGER working_memory_owner_{event.lower()} BEFORE {event} ON documents
WHEN NEW.kind='working_memory' AND NEW.owning_agent_id IS NULL BEGIN
 SELECT RAISE(ABORT,'Working memory requires an agent owner'); END""" for event in ("INSERT", "UPDATE")),
        *_working_memory("working_memory_versions", "history", " file_bytes TEXT NOT NULL,\n"),
        "CREATE INDEX jobs_project_kind_upload ON jobs(project_id, kind, json_extract(arguments_json, '$.upload_id'))",
        *_working_memory("working_memory_provenance", "provenance"),
        *history_schema.SCHEMA,
        *operations_tables.SCHEMA,
    ),
    "ledger": statements("""
CREATE TABLE agent_activity (
 agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
 session_id TEXT NOT NULL,
 registration_id TEXT NOT NULL REFERENCES machine_registrations(id),
 runtime TEXT NOT NULL CHECK(runtime IN ('claude-code','codex')),
 state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('running','idle','offline','unknown')),
 sequence INTEGER NOT NULL DEFAULT 0,
 last_seen_at TEXT,
 activity_at TEXT,
 items_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(items_json)),
 work_updated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1, work_reviewed_at TEXT, work_reviewed_turn TEXT, work_reviewed_sequence INTEGER NOT NULL DEFAULT 0, checkpoint_state TEXT NOT NULL DEFAULT 'unobserved', checkpoint_checked_at TEXT,
 PRIMARY KEY(agent_id,session_id)
)

CREATE INDEX agent_activity_seen ON agent_activity(agent_id,last_seen_at)
"""),
    "focus": (
        *statements("""
CREATE TABLE agent_focus (
 agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
 revision INTEGER NOT NULL DEFAULT 0,
 consumer_id TEXT,
 status TEXT NOT NULL DEFAULT '',
 items_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(items_json)),
 browser_json TEXT CHECK(browser_json IS NULL OR json_valid(browser_json)),
 activity_json TEXT CHECK(activity_json IS NULL OR json_valid(activity_json)),
 updated_at TEXT
)

CREATE TABLE focus_cards (
 id TEXT PRIMARY KEY,
 source_key TEXT NOT NULL UNIQUE,
 source_json TEXT CHECK(source_json IS NULL OR json_valid(source_json)),
 reference_json TEXT CHECK(reference_json IS NULL OR json_valid(reference_json)),
 context_json TEXT CHECK(context_json IS NULL OR json_valid(context_json)),
 reason TEXT NOT NULL DEFAULT '',
 requested_response TEXT NOT NULL DEFAULT '',
 recommendation TEXT NOT NULL DEFAULT '',
 references_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(references_json)),
 position INTEGER NOT NULL,
 deferred_until TEXT,
 archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)),
 revision INTEGER NOT NULL DEFAULT 1,
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
, display_name TEXT NOT NULL DEFAULT '', blocker INTEGER NOT NULL DEFAULT 0 CHECK(blocker IN (0,1)), urgent INTEGER NOT NULL DEFAULT 0 CHECK(urgent IN (0,1)))

CREATE INDEX focus_cards_order ON focus_cards(archived,position,id)

CREATE TABLE focus_notes (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 id TEXT NOT NULL UNIQUE,
 card_id TEXT NOT NULL REFERENCES focus_cards(id),
 refs_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(refs_json)),
 body TEXT NOT NULL CHECK(length(trim(body))>0 AND length(body)<=20000),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
, summary TEXT)

CREATE INDEX focus_notes_thread ON focus_notes(card_id,sequence)
"""),
        *append_only("focus_notes", "Notes are immutable"),
        *statements("""
INSERT INTO change_sequences(name, value) VALUES ('focus_board', 0)
"""),
    ),
    "inbox": (
        *inbox_schema.CHANGE_SCHEMA,
        *statements("""
CREATE TABLE native_session_owners (
 agent_id TEXT PRIMARY KEY REFERENCES agent_profiles(agent_id),
 consumer_id TEXT NOT NULL,
 binding_json TEXT NOT NULL CHECK(json_valid(binding_json) AND json_type(binding_json)='object' AND binding_json<>'{}'),
 generation INTEGER NOT NULL CHECK(generation>=1),
 desired_state TEXT NOT NULL DEFAULT 'running' CHECK(desired_state IN ('running','paused','stopped'))
)
"""),
        *inbox_schema.CAPTURE_SCHEMA,
        *inbox_schema.BROADCAST_SCHEMA,
        *statements("""
CREATE TABLE owner_conversations (
 id TEXT PRIMARY KEY,
 source_key TEXT NOT NULL UNIQUE,
 project_id TEXT REFERENCES projects(id),
 source_type TEXT NOT NULL CHECK(source_type IN ('task','signoff','reference','project','table')),
 source_id TEXT NOT NULL,
 audience TEXT NOT NULL CHECK(audience='owner_ordubashy'),
 revision INTEGER NOT NULL DEFAULT 1,
 latest_sequence INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
, peer_agent_id TEXT REFERENCES principals(id))

CREATE TABLE owner_conversation_messages (
 sequence INTEGER PRIMARY KEY AUTOINCREMENT,
 id TEXT NOT NULL UNIQUE,
 conversation_id TEXT NOT NULL REFERENCES owner_conversations(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 author_role TEXT NOT NULL CHECK(author_role IN ('owner','coordinator')),
 body TEXT NOT NULL CHECK(length(trim(body))>0 AND length(body)<=20000),
 summary TEXT CHECK(summary IS NULL OR (length(trim(summary))>0 AND length(summary)<=500)),
 created_at TEXT NOT NULL,
 refs_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(refs_json))
)

CREATE INDEX owner_conversation_messages_thread ON owner_conversation_messages(conversation_id,sequence)
"""),
        *append_only("owner_conversation_messages", "Private messages are immutable"),
        *statements("""
CREATE TABLE owner_conversation_reads (
 conversation_id TEXT NOT NULL REFERENCES owner_conversations(id),
 principal_id TEXT NOT NULL REFERENCES principals(id),
 last_read_sequence INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL,
 PRIMARY KEY(conversation_id,principal_id)
)
"""),
        *inbox_schema.PRINCIPAL_CAPTURE_SCHEMA,
        *inbox_schema.MESSAGE_SCHEMA,
        *statements("""
CREATE INDEX owner_conversation_peer ON owner_conversations(peer_agent_id,source_type,source_id)
"""),
        *inbox_schema.RELATIONSHIP_CAPTURE_SCHEMA,
    ),
    "browser": statements("""
CREATE UNIQUE INDEX projects_browser_cdp_port
ON projects(json_extract(config_json, '$.browser.cdp_port'))
WHERE json_extract(config_json, '$.browser.cdp_port') IS NOT NULL

CREATE TABLE browser_turns (
 id TEXT PRIMARY KEY,
 browser_key TEXT NOT NULL,
 project_id TEXT REFERENCES projects(id),
 parent_principal_id TEXT NOT NULL REFERENCES principals(id),
 requester_kind TEXT NOT NULL CHECK(requester_kind IN ('assignment','agent','owner')),
 requester_id TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','owning','released','blocked')),
 lease_id TEXT,
 lease_until TEXT,
 checkpoint_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(checkpoint_json)),
 last_action TEXT,
 pending_outcome_json TEXT CHECK(pending_outcome_json IS NULL OR json_valid(pending_outcome_json)),
 reason TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 released_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1), command_id TEXT, command_until TEXT,
 CHECK((state='owning' AND lease_id IS NOT NULL AND lease_until IS NOT NULL)
       OR (state<>'owning' AND lease_id IS NULL AND lease_until IS NULL))
)

CREATE UNIQUE INDEX browser_turns_one_owner ON browser_turns(browser_key) WHERE state='owning'

CREATE INDEX browser_turns_queue ON browser_turns(browser_key,state,created_at,id)

CREATE TABLE browser_turn_actions (
 id TEXT PRIMARY KEY,
 turn_id TEXT NOT NULL REFERENCES browser_turns(id),
 action_id TEXT NOT NULL UNIQUE,
 command_json TEXT NOT NULL CHECK(json_valid(command_json)),
 state TEXT NOT NULL CHECK(state IN ('pending','running','succeeded','failed','uncertain','reconciled')),
 outcome_json TEXT CHECK(outcome_json IS NULL OR json_valid(outcome_json)),
 error TEXT,
 created_at TEXT NOT NULL,
 started_at TEXT,
 updated_at TEXT NOT NULL,
 finished_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1)
)

CREATE INDEX browser_turn_actions_turn ON browser_turn_actions(turn_id,created_at,id)

CREATE INDEX browser_turns_command_fence ON browser_turns(browser_key,state,command_until)

CREATE TABLE browser_handles (
 id TEXT PRIMARY KEY,
 turn_id TEXT NOT NULL REFERENCES browser_turns(id),
 binding_json TEXT NOT NULL CHECK(json_valid(binding_json)),
 arguments_json TEXT NOT NULL CHECK(json_valid(arguments_json)),
 superseded INTEGER NOT NULL DEFAULT 0 CHECK(superseded IN (0,1))
)

CREATE INDEX browser_handles_turn ON browser_handles(turn_id)
"""),
    "learning": statements(f"""
CREATE TABLE "learning_candidates" (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    candidate_json TEXT NOT NULL CHECK (json_valid(candidate_json)),
    {_REVISED},
    work_state TEXT CHECK(work_state IN ('in-progress', 'implemented', 'rejected-in-work')),
    agent_note TEXT NOT NULL DEFAULT '',
    work_targets_json TEXT NOT NULL DEFAULT '[]',
    work_outcome_json TEXT NOT NULL DEFAULT '{{}}',
    filing_json TEXT NOT NULL DEFAULT '{{}}',
    {_SCOPE_KEY},
    PRIMARY KEY (project_id, id)
)

CREATE UNIQUE INDEX learning_candidates_workspace ON learning_candidates(scope_key, id)

CREATE UNIQUE INDEX learning_candidates_id_unique ON learning_candidates(id)

CREATE TABLE "learning_decisions" (
    project_id TEXT,
    candidate_id TEXT NOT NULL,
    state TEXT NOT NULL,
    feedback TEXT,
    {_json("changes_json")},
    decided_by TEXT NOT NULL REFERENCES principals(id),
    {_REVISED},
    {_SCOPE_KEY},
    PRIMARY KEY (project_id, candidate_id),
    FOREIGN KEY (scope_key, candidate_id) REFERENCES learning_candidates(scope_key, id)
)

CREATE UNIQUE INDEX learning_decisions_workspace ON learning_decisions(scope_key, candidate_id)

CREATE TABLE "learning_runs" (
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    result_json TEXT NOT NULL CHECK (json_valid(result_json)),
    created_at TEXT NOT NULL,
    {_SCOPE_KEY},
    PRIMARY KEY (project_id, id)
)

CREATE UNIQUE INDEX learning_runs_workspace ON learning_runs(scope_key, id)

CREATE UNIQUE INDEX learning_runs_id_unique ON learning_runs(id)

CREATE TABLE "learning_scan_state" (
    project_id TEXT REFERENCES projects(id),
    session_id TEXT NOT NULL,
    transcript_hash TEXT NOT NULL,
    state_json TEXT NOT NULL CHECK (json_valid(state_json)),
    {_REVISED},
    {_SCOPE_KEY},
    PRIMARY KEY (project_id, session_id)
)

CREATE UNIQUE INDEX learning_scan_state_workspace ON learning_scan_state(scope_key, session_id)

CREATE TABLE "learning_history" (
    project_id TEXT,
    id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    event TEXT NOT NULL,
    actor_id TEXT NOT NULL REFERENCES principals(id),
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    {_SCOPE_KEY},
    PRIMARY KEY (project_id, id),
    FOREIGN KEY (scope_key, candidate_id) REFERENCES learning_candidates(scope_key, id)
)

CREATE UNIQUE INDEX learning_history_workspace ON learning_history(scope_key, id)

CREATE INDEX learning_history_candidate ON learning_history(project_id, candidate_id, created_at, id)
"""),
    "checkpoints": statements("""
CREATE TABLE agent_checkpoint_findings (
 agent_id TEXT NOT NULL REFERENCES agent_profiles(agent_id),
 check_key TEXT NOT NULL CHECK(length(check_key)<=200),
 code TEXT NOT NULL,
 project_id TEXT REFERENCES projects(id),
 task_id TEXT,
 session_id TEXT NOT NULL,
 episode INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL CHECK(state IN ('open','resolved')),
 message TEXT NOT NULL CHECK(length(message)<=1000),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 resolved_at TEXT,
 claimed_at TEXT,
 claim_id TEXT,
 PRIMARY KEY(agent_id,check_key)
)

CREATE INDEX agent_checkpoint_open ON agent_checkpoint_findings(agent_id,state)
"""),
    "global-chat": (
        *statements("""
CREATE TABLE global_chat_bindings (
    agent_id TEXT PRIMARY KEY REFERENCES principals(id),
    runtime TEXT NOT NULL CHECK(runtime IN ('claude-code','codex')),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
    desired_state TEXT NOT NULL DEFAULT 'stopped' CHECK(desired_state IN ('stopped','running')),
    native_session_id TEXT CHECK(native_session_id IS NULL OR length(native_session_id) BETWEEN 1 AND 200),
    native_runtime TEXT CHECK(native_runtime IS NULL OR native_runtime IN ('claude-code','codex')),
    native_state TEXT CHECK(native_state IS NULL OR native_state IN ('reserved','confirmed')),
    runner_state TEXT NOT NULL DEFAULT 'offline' CHECK(runner_state IN ('offline','starting','ready','error')),
    runner_detail TEXT CHECK(runner_detail IS NULL OR length(runner_detail) <= 500),
    next_sequence INTEGER NOT NULL DEFAULT 1 CHECK(next_sequence >= 1),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    enabled_by TEXT REFERENCES principals(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT

CREATE TABLE global_chat_runner (
    id TEXT PRIMARY KEY CHECK(id = 'runner'),
    token TEXT NOT NULL CHECK(length(token) >= 16),
    pid INTEGER NOT NULL CHECK(pid > 0),
    process_start TEXT,
    host TEXT NOT NULL,
    started_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    lease_until TEXT NOT NULL
) STRICT

CREATE TABLE global_chat_messages (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES global_chat_bindings(agent_id),
    sequence INTEGER NOT NULL CHECK(sequence >= 1),
    role TEXT NOT NULL CHECK(role IN ('owner','agent','notice')),
    body TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','completed','failed','interrupted','uncertain')),
    origin TEXT NOT NULL CHECK(origin IN ('chat','telegram','inbox','broadcast','ping','system')),
    turn_id TEXT,
    caller_id TEXT REFERENCES principals(id),
    idempotency_key TEXT CHECK(idempotency_key IS NULL OR length(idempotency_key) BETWEEN 8 AND 120),
    request_hash TEXT,
    correlation_id TEXT,
    error_code TEXT,
    error_message TEXT CHECK(error_message IS NULL OR length(error_message) <= 500),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(agent_id, sequence)
) STRICT

CREATE UNIQUE INDEX global_chat_message_idempotency ON global_chat_messages(agent_id, caller_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL

CREATE UNIQUE INDEX global_chat_message_correlation ON global_chat_messages(agent_id, origin, correlation_id)
    WHERE correlation_id IS NOT NULL

CREATE INDEX global_chat_message_turn ON global_chat_messages(turn_id)

CREATE TABLE global_chat_turns (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES global_chat_bindings(agent_id),
    origin TEXT NOT NULL CHECK(origin IN ('chat','telegram','inbox','broadcast','ping','system')),
    input_message_id TEXT REFERENCES global_chat_messages(id),
    input_text TEXT NOT NULL CHECK(length(input_text) BETWEEN 1 AND 70000),
    reply_message_id TEXT REFERENCES global_chat_messages(id),
    state TEXT NOT NULL CHECK(state IN ('queued','dispatching','running','completed','failed','interrupted','uncertain','cancelled')),
    correlation_json TEXT CHECK(correlation_json IS NULL OR json_valid(correlation_json)),
    native_session_id TEXT,
    native_turn_id TEXT,
    stop_requested INTEGER NOT NULL DEFAULT 0 CHECK(stop_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT CHECK(error_message IS NULL OR length(error_message) <= 500),
    created_at TEXT NOT NULL,
    dispatch_intent_at TEXT,
    started_at TEXT,
    finished_at TEXT
) STRICT

CREATE INDEX global_chat_turn_queue ON global_chat_turns(agent_id, state)

CREATE TABLE global_chat_actions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES global_chat_bindings(agent_id),
    turn_id TEXT NOT NULL REFERENCES global_chat_turns(id),
    kind TEXT NOT NULL CHECK(kind IN ('permission','question')),
    state TEXT NOT NULL CHECK(state IN ('pending','answered','expired','cancelled')),
    request_json TEXT NOT NULL CHECK(json_valid(request_json)),
    response_json TEXT CHECK(response_json IS NULL OR json_valid(response_json)),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT REFERENCES principals(id)
) STRICT

CREATE INDEX global_chat_action_pending ON global_chat_actions(agent_id, state)

CREATE TABLE global_chat_events (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES global_chat_bindings(agent_id),
    kind TEXT NOT NULL CHECK(kind IN ('message','delta','turn','action','runtime')),
    message_id TEXT,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    created_at TEXT NOT NULL
) STRICT

CREATE INDEX global_chat_event_agent ON global_chat_events(agent_id, cursor)

CREATE INDEX global_chat_event_message ON global_chat_events(message_id, kind)

CREATE TABLE global_chat_reads (
    agent_id TEXT NOT NULL REFERENCES global_chat_bindings(agent_id),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    last_read_sequence INTEGER NOT NULL DEFAULT 0 CHECK(last_read_sequence >= 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, principal_id)
) STRICT
"""),
        guard("global_chat_message_immutable", "UPDATE", "global_chat_messages",
              "Chat message identity, order and authorship never change", f"""WHEN {changed("id agent_id sequence role")}
  OR {changed("origin created_at caller_id")}
  OR NEW.idempotency_key IS NOT OLD.idempotency_key
"""),
        guard("global_chat_message_no_delete", "DELETE", "global_chat_messages", "Chat history is never deleted"),
    ),
    "maintenance": statements(f"""
CREATE TABLE imports (
    id TEXT PRIMARY KEY,
    source_fingerprint TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    manifest_json TEXT NOT NULL CHECK (json_valid(manifest_json)),
    {_json("report_json")},
    {_json("identity_map_json")},
    {_REVISED}
)

CREATE TABLE backup_runs (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    state TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    checksum TEXT,
    {_json("manifest_json")},
    error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
    {_REVISED}
)

CREATE TABLE journal_reviews (
 id TEXT PRIMARY KEY,
 document_id TEXT NOT NULL REFERENCES documents(id),
 reviewer_id TEXT NOT NULL REFERENCES principals(id),
 document_revision INTEGER NOT NULL,
 content_hash TEXT NOT NULL,
 reviewed_at TEXT NOT NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1,
 UNIQUE(document_id,reviewer_id)
)

CREATE TABLE journal_reconciliations (
 id TEXT PRIMARY KEY,
 document_id TEXT NOT NULL REFERENCES documents(id),
 reviewer_id TEXT NOT NULL REFERENCES principals(id),
 document_revision INTEGER NOT NULL,
 content_hash TEXT NOT NULL,
 assignment_id TEXT NOT NULL UNIQUE,
 outcome TEXT CHECK(outcome IN ('accounted_for','partial','missing','uncertain','nothing_to_file')),
 report_json TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid(report_json)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1
)

CREATE INDEX journal_reconciliations_entry ON journal_reconciliations(document_id,created_at)
"""),
    "legacy-context": (*records_schema.SCHEMA, *records_schema.CHANGE_CAPTURE),
}
