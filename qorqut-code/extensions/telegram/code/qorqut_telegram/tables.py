"""The tables of Telegram's own, declared to the extension contract: the nine telegram_ tables of the bridge.

This is one storage contribution owned by ``telegram``, the declaration a contract extension gives with ``tables()``. The
statements are the ones Telegram's host storage shipped, in their order - the eight tables of the bridge (state, updates,
messages, outbox, events, Signoff posts, owner inputs and cleanup jobs), then the outbound file payload table - changed only by
the two things rule 11 of the extension contract refuses:

- the nine foreign keys that reached outside these tables are gone (seven through the dropped ``REFERENCES principals(id)``
  on the owner, agent and resolver columns, two through the dropped ``REFERENCES signoffs(id)``). The columns keep their
  type, NOT NULL and CHECKs, and every writer checks the principal or Signoff exists before it sets the column.
- the ``telegram_file_payloads_attach`` trigger no longer counts the outbox envelope with ``json_each`` (a table-valued
  function a trigger may not use). It compares it, after ``json()`` minifies it, with the one canonical envelope the store
  writes: ``{"payload_id": <the payload's id>, "version": 1}``, whose keys are sorted by ``canonical_bytes``.

One thing is added besides those two removals: ``telegram_updates.kind`` also accepts ``'callback_query'``, the update kind of
a press on a Signoff card's button. It is Telegram's own new kind, not a contract rule.

Nothing else differs: the statements, table specifications and immutable columns are the ones the store's tables were made
with, so a store rebuilt from them keeps its identity and its data."""

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

# The version of the release whose tables these are, kept equal to the ``version`` of this extension's manifest at each
# release: a start records the row with the manifest's version and the offline adoption with this one, so the two make the
# same store.
VERSION = "1.0.0"

TABLE_SPECS = {
    'telegram_state': TableSpec(('id',)),
    'telegram_updates': TableSpec(('bot_id', 'update_id')),
    'telegram_messages': TableSpec(('id',)),
    'telegram_outbox': TableSpec(('id',)),
    'telegram_events': TableSpec(('producer_id', 'event_key')),
    'telegram_signoff_posts': TableSpec(('id',)),
    'telegram_owner_inputs': TableSpec(('id',)),
    'telegram_cleanup_jobs': TableSpec(('id',)),
    'telegram_file_payloads': TableSpec(('id',)),
}

# The columns no update may change. A table the store keeps without them has none.
IMMUTABLE_FIELDS = {
    'telegram_state': frozenset({"activation_at", "bot_id", "installation_id"}),
    'telegram_updates': frozenset({"kind", "received_at"}),
    'telegram_messages': frozenset({"agent_id", "chat_id", "chat_name", "direction", "input_mode", "message_thread_id", "occurred_at", "purpose", "request_key"}),
    'telegram_outbox': frozenset({"chat_id", "chat_name", "event_key", "event_producer", "event_sequence", "kind", "message_id", "message_thread_id", "part", "payload_json", "source_key", "source_kind"}),
    'telegram_signoff_posts': frozenset({"category", "expected_status_revision", "generation", "input_form", "payload_hash", "proposal_revision", "signoff_id"}),
    'telegram_owner_inputs': frozenset({"agent_id", "binding_fingerprint", "config_generation", "correlation_id", "message_id", "owner_principal_id", "purpose", "sensitive", "target_fingerprint"}),
    'telegram_cleanup_jobs': frozenset({"message_id"}),
    'telegram_file_payloads': frozenset({"arguments_hash", "expected_sha256", "filename", "installation_id", "max_bytes", "operation_name", "principal_id", "request_key", "send_as", "source_binding_json", "storage_name"}),
}

SCHEMA = (
    """CREATE TABLE telegram_state (
    id TEXT PRIMARY KEY CHECK(id = 'telegram'),
    bot_id INTEGER NOT NULL CHECK(bot_id > 0),
    installation_id TEXT NOT NULL CHECK(length(installation_id) = 36),
    owner_principal_id TEXT NOT NULL,
    owner_telegram_user_id INTEGER NOT NULL CHECK(owner_telegram_user_id > 0),
    config_generation INTEGER NOT NULL CHECK(config_generation >= 1),
    binding_fingerprint TEXT NOT NULL CHECK(length(binding_fingerprint) = 64),
    binding_effective_at TEXT NOT NULL,
    activation_at TEXT NOT NULL,
    poll_offset INTEGER NOT NULL DEFAULT 0 CHECK(poll_offset >= 0),
    last_poll_at TEXT,
    last_update_received_at TEXT,
    last_error_json TEXT CHECK(last_error_json IS NULL OR json_valid(last_error_json)),
    outage_json TEXT CHECK(outage_json IS NULL OR json_valid(outage_json)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT""",
    """CREATE TRIGGER telegram_state_identity BEFORE UPDATE ON telegram_state
WHEN NEW.id IS NOT OLD.id OR NEW.bot_id IS NOT OLD.bot_id OR NEW.installation_id IS NOT OLD.installation_id
  OR NEW.activation_at IS NOT OLD.activation_at
  OR NEW.created_at IS NOT OLD.created_at OR NEW.poll_offset < OLD.poll_offset
  OR NEW.config_generation < OLD.config_generation OR NEW.binding_effective_at < OLD.binding_effective_at
BEGIN
    SELECT RAISE(ABORT, 'Telegram bot and installation identity, activation cutoff, binding cutoff and poll cursor never move backwards');
END""",
    """CREATE TRIGGER telegram_state_no_delete BEFORE DELETE ON telegram_state
BEGIN
    SELECT RAISE(ABORT, 'Telegram integration state keeps its cursor and cutoff');
END""",
    """CREATE TABLE telegram_updates (
    bot_id INTEGER NOT NULL CHECK(bot_id > 0),
    update_id INTEGER NOT NULL CHECK(update_id >= 0),
    kind TEXT NOT NULL CHECK(kind IN ('message','message_reaction','callback_query','ignored')),
    chat_id INTEGER,
    message_id INTEGER,
    actor_id INTEGER,
    sent_at TEXT,
    normalized_json TEXT NOT NULL CHECK(json_valid(normalized_json)),
    state TEXT NOT NULL DEFAULT 'received' CHECK(state IN ('received','done','ignored','failed')),
    reason TEXT,
    result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    received_at TEXT NOT NULL,
    processed_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_id, update_id),
    CHECK(state NOT IN ('done','ignored') OR processed_at IS NOT NULL)
) STRICT""",
    """CREATE INDEX telegram_updates_pending ON telegram_updates(bot_id, state, update_id)""",
    """CREATE INDEX telegram_updates_message ON telegram_updates(chat_id, message_id)""",
    """CREATE TRIGGER telegram_updates_identity BEFORE UPDATE ON telegram_updates
WHEN NEW.bot_id IS NOT OLD.bot_id OR NEW.update_id IS NOT OLD.update_id OR NEW.kind IS NOT OLD.kind
  OR (NEW.normalized_json IS NOT OLD.normalized_json AND NOT (OLD.state = 'received' AND NEW.state = 'ignored'))
  OR NEW.received_at IS NOT OLD.received_at
  OR (OLD.state IN ('done','ignored') AND NEW.state IS NOT OLD.state)
BEGIN
    SELECT RAISE(ABORT, 'A stored Telegram update keeps its normalized content (an ignored one loses only its text) and a finished update stays finished');
END""",
    """CREATE TABLE telegram_messages (
    id TEXT PRIMARY KEY,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    chat_name TEXT NOT NULL CHECK(chat_name IN ('ordubashy','signoffs','urgent')),
    chat_id INTEGER NOT NULL,
    telegram_message_id INTEGER CHECK(telegram_message_id IS NULL OR telegram_message_id > 0),
    agent_id TEXT,
    purpose TEXT NOT NULL CHECK(purpose IN ('reply','blocking_input','update','owner','notice','signoff_post','signoff_reply','urgent')),
    body TEXT,
    body_redacted INTEGER NOT NULL DEFAULT 0 CHECK(body_redacted IN (0,1)),
    sensitive INTEGER NOT NULL DEFAULT 0 CHECK(sensitive IN (0,1)),
    reply_to_id TEXT REFERENCES telegram_messages(id),
    reply_to_telegram_id INTEGER,
    request_key TEXT CHECK(request_key IS NULL OR length(request_key) BETWEEN 1 AND 200),
    input_mode TEXT CHECK(input_mode IS NULL OR input_mode IN ('text','secret','screen_action')),
    request_reason TEXT,
    request_state TEXT CHECK(request_state IS NULL OR request_state IN ('pending','answered','expired','cancelled')),
    request_expires_at TEXT,
    request_closed_at TEXT,
    update_id INTEGER,
    outbox_id TEXT,
    occurred_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, message_thread_id INTEGER CHECK(message_thread_id IS NULL OR message_thread_id > 1),
    CHECK(body_redacted = 1 OR body IS NOT NULL OR direction = 'outbound'),
    CHECK(sensitive = 0 OR body_redacted = 1),
    CHECK(sensitive = 0 OR body IS NULL),
    CHECK((request_key IS NULL) = (input_mode IS NULL) AND (request_key IS NULL) = (request_state IS NULL)),
    CHECK(purpose = 'blocking_input' OR request_key IS NULL),
    CHECK(request_state IS NULL OR request_state = 'pending' OR request_closed_at IS NOT NULL)
) STRICT""",
    """CREATE UNIQUE INDEX telegram_messages_provider ON telegram_messages(chat_id, telegram_message_id)
    WHERE telegram_message_id IS NOT NULL""",
    """CREATE UNIQUE INDEX telegram_messages_update ON telegram_messages(update_id) WHERE update_id IS NOT NULL""",
    """CREATE INDEX telegram_messages_history ON telegram_messages(chat_name, occurred_at, id)""",
    """CREATE UNIQUE INDEX telegram_messages_open_request ON telegram_messages(chat_name, request_key)
    WHERE request_state = 'pending'""",
    """CREATE UNIQUE INDEX telegram_messages_open_secret ON telegram_messages(chat_name)
    WHERE request_state = 'pending' AND input_mode = 'secret'""",
    """CREATE TRIGGER telegram_messages_no_delete BEFORE DELETE ON telegram_messages
BEGIN
    SELECT RAISE(ABORT, 'Telegram conversation records are retained');
END""",
    """CREATE TABLE telegram_outbox (
    id TEXT PRIMARY KEY,
    chat_name TEXT NOT NULL CHECK(chat_name IN ('ordubashy','signoffs','urgent')),
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('text','document','photo','edit')),
    source_kind TEXT NOT NULL CHECK(length(source_kind) BETWEEN 1 AND 64),
    source_key TEXT NOT NULL CHECK(length(source_key) BETWEEN 1 AND 300),
    part TEXT NOT NULL DEFAULT 'main' CHECK(length(part) BETWEEN 1 AND 64),
    message_id TEXT REFERENCES telegram_messages(id),
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','dispatching','uncertain','sent','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    next_attempt_at TEXT,
    dispatch_started_at TEXT,
    provider_message_id INTEGER CHECK(provider_message_id IS NULL OR provider_message_id > 0),
    error_code TEXT,
    error_message TEXT CHECK(error_message IS NULL OR length(error_message) <= 500),
    binding_fingerprint TEXT NOT NULL CHECK(length(binding_fingerprint) = 64),
    config_generation INTEGER NOT NULL CHECK(config_generation >= 1),
    agent_id TEXT,
    producer_id TEXT,
    event_producer TEXT,
    event_key TEXT,
    event_sequence INTEGER CHECK(event_sequence IS NULL OR event_sequence >= 1),
    resolved_by TEXT,
    resolved_at TEXT,
    sent_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, message_thread_id INTEGER CHECK(message_thread_id IS NULL OR message_thread_id > 1),
    UNIQUE (source_kind, source_key, part),
    CHECK((event_producer IS NULL) = (event_key IS NULL) AND (event_key IS NULL) = (event_sequence IS NULL)),
    CHECK(state != 'sent' OR (provider_message_id IS NOT NULL AND sent_at IS NOT NULL)),
    CHECK(state NOT IN ('dispatching','uncertain') OR dispatch_started_at IS NOT NULL)
) STRICT""",
    """CREATE INDEX telegram_outbox_due ON telegram_outbox(state, next_attempt_at, created_at)""",
    """CREATE INDEX telegram_outbox_chat ON telegram_outbox(chat_name, state, created_at)""",
    """CREATE INDEX telegram_outbox_message ON telegram_outbox(message_id)""",
    """CREATE INDEX telegram_outbox_event ON telegram_outbox(event_producer, event_key, event_sequence)""",
    """CREATE TRIGGER telegram_outbox_state BEFORE UPDATE OF state ON telegram_outbox
WHEN NEW.state != OLD.state AND NOT (
       (OLD.state = 'queued' AND NEW.state IN ('dispatching','cancelled','failed'))
    OR (OLD.state = 'dispatching' AND NEW.state IN ('sent','queued','failed','uncertain'))
    OR (OLD.state = 'uncertain' AND NEW.state IN ('sent','queued','failed'))
    OR (OLD.state = 'failed' AND NEW.state = 'queued'))
BEGIN
    SELECT RAISE(ABORT, 'Invalid Telegram outbox state transition');
END""",
    """CREATE TRIGGER telegram_outbox_no_delete BEFORE DELETE ON telegram_outbox
BEGIN
    SELECT RAISE(ABORT, 'Telegram delivery receipts are retained');
END""",
    """CREATE TABLE telegram_events (
    producer_id TEXT NOT NULL CHECK(length(producer_id) BETWEEN 1 AND 100),
    event_key TEXT NOT NULL CHECK(length(event_key) BETWEEN 1 AND 200),
    state TEXT NOT NULL CHECK(state IN ('firing','resolved')),
    content_hash TEXT NOT NULL CHECK(length(content_hash) = 64),
    message_id TEXT REFERENCES telegram_messages(id),
    last_outbox_id TEXT REFERENCES telegram_outbox(id),
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK(occurrences >= 1),
    first_seen_at TEXT NOT NULL,
    last_changed_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (producer_id, event_key)
) STRICT""",
    """CREATE TABLE telegram_signoff_posts (
    id TEXT PRIMARY KEY,
    signoff_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation >= 1),
    notification_id TEXT,
    category TEXT NOT NULL,
    proposal_revision INTEGER NOT NULL CHECK(proposal_revision >= 1),
    payload_hash TEXT NOT NULL CHECK(length(payload_hash) = 64),
    expected_status_revision INTEGER NOT NULL CHECK(expected_status_revision >= 1),
    input_form TEXT NOT NULL CHECK(input_form IN ('action','binary_input','input','status')),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','active','retired')),
    retire_reason TEXT,
    message_id TEXT REFERENCES telegram_messages(id),
    outbox_id TEXT REFERENCES telegram_outbox(id),
    activation_at TEXT NOT NULL,
    refresh_at TEXT,
    retired_at TEXT,
    decision_json TEXT CHECK(decision_json IS NULL OR json_valid(decision_json)),
    handoff_json TEXT CHECK(handoff_json IS NULL OR json_valid(handoff_json)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (signoff_id, generation),
    CHECK((state = 'retired') = (retired_at IS NOT NULL)),
    CHECK(state != 'retired' OR retire_reason IS NOT NULL)
) STRICT""",
    """CREATE UNIQUE INDEX telegram_signoff_posts_current ON telegram_signoff_posts(signoff_id)
    WHERE state IN ('queued','active') AND input_form != 'status'""",
    """CREATE INDEX telegram_signoff_posts_message ON telegram_signoff_posts(message_id)""",
    """CREATE INDEX telegram_signoff_posts_open ON telegram_signoff_posts(state, refresh_at)""",
    """CREATE TRIGGER telegram_signoff_posts_identity BEFORE UPDATE ON telegram_signoff_posts
WHEN NEW.id IS NOT OLD.id OR NEW.signoff_id IS NOT OLD.signoff_id OR NEW.generation IS NOT OLD.generation
  OR NEW.category IS NOT OLD.category OR NEW.proposal_revision IS NOT OLD.proposal_revision
  OR NEW.payload_hash IS NOT OLD.payload_hash OR NEW.expected_status_revision IS NOT OLD.expected_status_revision
  OR NEW.input_form IS NOT OLD.input_form OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.state = 'retired' AND NEW.state IS NOT 'retired')
BEGIN
    SELECT RAISE(ABORT, 'A posted Signoff source binding is immutable and a retired post stays retired');
END""",
    """CREATE TABLE telegram_owner_inputs (
    id TEXT PRIMARY KEY,
    purpose TEXT NOT NULL CHECK(purpose IN ('owner_message','signoff_reply')),
    correlation_id TEXT NOT NULL CHECK(length(correlation_id) BETWEEN 1 AND 100),
    message_id TEXT NOT NULL REFERENCES telegram_messages(id),
    agent_id TEXT NOT NULL,
    signoff_id TEXT,
    inbox_event_id TEXT,
    -- The identity this delivery was accepted under. It is never upgraded: a delivery whose generation, owner, binding or
    -- target registration no longer matches is failed, not retargeted or reattributed.
    owner_principal_id TEXT NOT NULL,
    config_generation INTEGER NOT NULL CHECK(config_generation >= 1),
    binding_fingerprint TEXT NOT NULL CHECK(length(binding_fingerprint) = 64),
    target_fingerprint TEXT NOT NULL CHECK(length(target_fingerprint) = 64),
    sensitive INTEGER NOT NULL DEFAULT 0 CHECK(sensitive IN (0,1)),
    spool_id TEXT CHECK(spool_id IS NULL OR length(spool_id) BETWEEN 16 AND 100),
    expires_at TEXT,
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','submitting','uncertain','submitted','failed','expired','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    next_attempt_at TEXT,
    deferral_reason TEXT,
    notice_sent_at TEXT,
    submitted_at TEXT,
    error_code TEXT,
    receipt_json TEXT CHECK(receipt_json IS NULL OR json_valid(receipt_json)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (correlation_id, agent_id),
    CHECK(sensitive = 0 OR (expires_at IS NOT NULL AND (spool_id IS NOT NULL OR state != 'queued'))),
    CHECK(sensitive = 1 OR spool_id IS NULL),
    CHECK(purpose != 'signoff_reply' OR signoff_id IS NOT NULL)
) STRICT""",
    """CREATE INDEX telegram_owner_inputs_due ON telegram_owner_inputs(agent_id, state, created_at)""",
    """CREATE INDEX telegram_owner_inputs_message ON telegram_owner_inputs(message_id)""",
    """CREATE TRIGGER telegram_owner_inputs_identity BEFORE UPDATE ON telegram_owner_inputs
WHEN NEW.id IS NOT OLD.id OR NEW.purpose IS NOT OLD.purpose OR NEW.correlation_id IS NOT OLD.correlation_id
  OR NEW.message_id IS NOT OLD.message_id OR NEW.agent_id IS NOT OLD.agent_id OR NEW.sensitive IS NOT OLD.sensitive
  OR NEW.owner_principal_id IS NOT OLD.owner_principal_id OR NEW.config_generation IS NOT OLD.config_generation
  OR NEW.binding_fingerprint IS NOT OLD.binding_fingerprint OR NEW.target_fingerprint IS NOT OLD.target_fingerprint
  OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.state IN ('submitted','expired','cancelled') AND NEW.state IS NOT OLD.state)
  OR (OLD.state = 'uncertain' AND NEW.state NOT IN ('uncertain','failed','submitted','expired','cancelled'))
BEGIN
    SELECT RAISE(ABORT, 'Owner input identity is immutable and terminal input is never replayed');
END""",
    """CREATE TABLE telegram_cleanup_jobs (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL UNIQUE REFERENCES telegram_messages(id),
    reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 100),
    state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','deleting','deleted','failed')),
    not_before TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    next_attempt_at TEXT,
    error_code TEXT,
    error_message TEXT CHECK(error_message IS NULL OR length(error_message) <= 500),
    completed_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK(state != 'deleted' OR completed_at IS NOT NULL)
) STRICT""",
    """CREATE INDEX telegram_cleanup_due ON telegram_cleanup_jobs(state, next_attempt_at, created_at)""",
    """CREATE TRIGGER telegram_cleanup_identity BEFORE UPDATE ON telegram_cleanup_jobs
WHEN NEW.id IS NOT OLD.id OR NEW.message_id IS NOT OLD.message_id OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.state = 'deleted' AND NEW.state IS NOT 'deleted')
BEGIN
    SELECT RAISE(ABORT, 'Cleanup identity is immutable and a completed deletion stays complete');
END""",
    """CREATE INDEX telegram_messages_destination ON telegram_messages(chat_id, message_thread_id, occurred_at)""",
    """CREATE INDEX telegram_outbox_destination ON telegram_outbox(chat_id, message_thread_id, state)""",
    """CREATE TRIGGER telegram_messages_identity BEFORE UPDATE ON telegram_messages
WHEN NEW.id IS NOT OLD.id OR NEW.direction IS NOT OLD.direction OR NEW.chat_name IS NOT OLD.chat_name
  OR NEW.chat_id IS NOT OLD.chat_id OR NEW.message_thread_id IS NOT OLD.message_thread_id
  OR NEW.agent_id IS NOT OLD.agent_id OR NEW.purpose IS NOT OLD.purpose
  OR NEW.occurred_at IS NOT OLD.occurred_at OR NEW.request_key IS NOT OLD.request_key
  OR NEW.input_mode IS NOT OLD.input_mode OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.telegram_message_id IS NOT NULL AND NEW.telegram_message_id IS NOT OLD.telegram_message_id)
  OR (OLD.sensitive = 1 AND NEW.sensitive = 0)
  OR (OLD.body_redacted = 1 AND NEW.body IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'Telegram conversation identity and destination are immutable and a redacted body is never restored');
END""",
    """CREATE TRIGGER telegram_outbox_identity BEFORE UPDATE ON telegram_outbox
WHEN NEW.id IS NOT OLD.id OR NEW.chat_name IS NOT OLD.chat_name OR NEW.chat_id IS NOT OLD.chat_id
  OR NEW.message_thread_id IS NOT OLD.message_thread_id
  OR NEW.kind IS NOT OLD.kind OR NEW.source_kind IS NOT OLD.source_kind OR NEW.source_key IS NOT OLD.source_key
  OR NEW.part IS NOT OLD.part OR NEW.created_at IS NOT OLD.created_at OR NEW.payload_json IS NOT OLD.payload_json
  OR NEW.message_id IS NOT OLD.message_id OR NEW.event_producer IS NOT OLD.event_producer
  OR NEW.event_key IS NOT OLD.event_key OR NEW.event_sequence IS NOT OLD.event_sequence
BEGIN
    SELECT RAISE(ABORT, 'A saved Telegram outbox intent and its destination are immutable');
END""",
    """CREATE TABLE telegram_file_payloads (
    id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
    installation_id TEXT NOT NULL CHECK(length(installation_id) = 36),
    principal_id TEXT NOT NULL,
    operation_name TEXT NOT NULL CHECK(operation_name = 'telegram_send_file'),
    request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 200),
    arguments_hash TEXT NOT NULL CHECK(length(arguments_hash) = 64 AND arguments_hash NOT GLOB '*[^0-9a-f]*'),
    source_binding_json TEXT NOT NULL CHECK(json_valid(source_binding_json) AND json_type(source_binding_json) = 'object'
        AND length(source_binding_json) <= 8192),
    expected_sha256 TEXT NOT NULL CHECK(length(expected_sha256) = 64 AND expected_sha256 NOT GLOB '*[^0-9a-f]*'),
    filename TEXT NOT NULL CHECK(length(CAST(filename AS BLOB)) BETWEEN 1 AND 255),
    send_as TEXT NOT NULL CHECK(send_as IN ('document','photo')),
    storage_name TEXT NOT NULL UNIQUE CHECK(length(storage_name) = 32 AND storage_name NOT GLOB '*[^0-9a-f]*'),
    max_bytes INTEGER NOT NULL CHECK(max_bytes BETWEEN 1 AND 50000000
        AND (send_as = 'document' OR max_bytes <= 10000000)),
    reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes BETWEEN 0 AND 50000000),
    state TEXT NOT NULL DEFAULT 'staging' CHECK(state IN ('staging','ready','attached','deleting','deleted')),
    size_bytes INTEGER CHECK(size_bytes IS NULL OR size_bytes BETWEEN 1 AND 50000000),
    sha256 TEXT CHECK(sha256 IS NULL OR (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*' AND sha256 = expected_sha256)),
    metadata_json TEXT CHECK(metadata_json IS NULL OR (json_valid(metadata_json) AND json_type(metadata_json) = 'object'
        AND length(metadata_json) <= 4096)),
    sealed_at TEXT,
    lease_owner TEXT CHECK(lease_owner IS NULL OR (length(lease_owner) = 32 AND lease_owner NOT GLOB '*[^0-9a-f]*')),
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
) STRICT""",
    """CREATE INDEX telegram_file_payloads_state ON telegram_file_payloads(state, expires_at)""",
    """CREATE UNIQUE INDEX telegram_file_payloads_message ON telegram_file_payloads(message_id) WHERE message_id IS NOT NULL""",
    """CREATE UNIQUE INDEX telegram_file_payloads_outbox ON telegram_file_payloads(outbox_id) WHERE outbox_id IS NOT NULL""",
    """CREATE TRIGGER telegram_file_payloads_identity BEFORE UPDATE ON telegram_file_payloads
WHEN NEW.id IS NOT OLD.id OR NEW.installation_id IS NOT OLD.installation_id OR NEW.principal_id IS NOT OLD.principal_id
  OR NEW.operation_name IS NOT OLD.operation_name OR NEW.request_key IS NOT OLD.request_key
  OR NEW.arguments_hash IS NOT OLD.arguments_hash OR NEW.source_binding_json IS NOT OLD.source_binding_json
  OR NEW.expected_sha256 IS NOT OLD.expected_sha256 OR NEW.filename IS NOT OLD.filename OR NEW.send_as IS NOT OLD.send_as
  OR NEW.storage_name IS NOT OLD.storage_name OR NEW.max_bytes IS NOT OLD.max_bytes OR NEW.created_at IS NOT OLD.created_at
  OR (OLD.sealed_at IS NOT NULL AND (NEW.size_bytes IS NOT OLD.size_bytes OR NEW.sha256 IS NOT OLD.sha256
      OR NEW.metadata_json IS NOT OLD.metadata_json OR NEW.sealed_at IS NOT OLD.sealed_at))
  OR (OLD.message_id IS NOT NULL AND (NEW.message_id IS NOT OLD.message_id OR NEW.outbox_id IS NOT OLD.outbox_id
      OR NEW.attached_at IS NOT OLD.attached_at))
  OR (OLD.failure_code IS NOT NULL AND (NEW.failure_code IS NOT OLD.failure_code OR NEW.failure_message IS NOT OLD.failure_message))
BEGIN
    SELECT RAISE(ABORT, 'A Telegram file payload keeps its request, manifest, sealed content and delivery association');
END""",
    """CREATE TRIGGER telegram_file_payloads_revision BEFORE UPDATE ON telegram_file_payloads
WHEN NEW.revision IS NOT OLD.revision + 1
BEGIN
    SELECT RAISE(ABORT, 'A Telegram file payload changes by compare-and-swap: each update raises the revision by one');
END""",
    """CREATE TRIGGER telegram_file_payloads_state BEFORE UPDATE OF state ON telegram_file_payloads
WHEN NEW.state != OLD.state AND NOT (
       (OLD.state = 'staging' AND NEW.state IN ('ready','deleting'))
    OR (OLD.state = 'ready' AND NEW.state IN ('attached','deleting'))
    OR (OLD.state = 'attached' AND NEW.state = 'deleting')
    OR (OLD.state = 'deleting' AND NEW.state = 'deleted'))
BEGIN
    SELECT RAISE(ABORT, 'Invalid Telegram file payload state transition');
END""",
    """CREATE TRIGGER telegram_file_payloads_insert BEFORE INSERT ON telegram_file_payloads
WHEN NEW.state IS NOT 'staging'
BEGIN
    SELECT RAISE(ABORT, 'A Telegram file payload starts in staging');
END""",
    """CREATE TRIGGER telegram_file_payloads_associate BEFORE UPDATE ON telegram_file_payloads
WHEN OLD.message_id IS NULL AND (NEW.message_id IS NOT NULL OR NEW.outbox_id IS NOT NULL OR NEW.attached_at IS NOT NULL)
  AND NOT (OLD.state = 'ready' AND NEW.state = 'attached')
BEGIN
    SELECT RAISE(ABORT, 'A Telegram file payload is associated with its delivery only when a ready payload attaches');
END""",
    """CREATE TRIGGER telegram_file_payloads_attach BEFORE UPDATE ON telegram_file_payloads
WHEN OLD.state = 'ready' AND NEW.state = 'attached' AND NOT EXISTS (
    SELECT 1 FROM telegram_outbox o JOIN telegram_messages m ON m.id = o.message_id
    WHERE o.id = NEW.outbox_id AND m.id = NEW.message_id
      AND o.source_kind = 'agent_file' AND o.kind = NEW.send_as AND o.agent_id = NEW.principal_id AND o.state = 'queued'
      AND m.direction = 'outbound' AND m.agent_id = NEW.principal_id AND (m.outbox_id IS NULL OR m.outbox_id = NEW.outbox_id)
      AND CASE WHEN json_valid(o.payload_json) AND json_type(o.payload_json) = 'object' THEN
              json(o.payload_json) = json_object('payload_id', NEW.id, 'version', 1)
              AND json_type(o.payload_json, '$.version') IS 'integer' AND json_extract(o.payload_json, '$.version') IS 1
              AND json_type(o.payload_json, '$.payload_id') IS 'text' AND json_extract(o.payload_json, '$.payload_id') IS NEW.id
          ELSE 0 END)
BEGIN
    SELECT RAISE(ABORT, 'A Telegram file payload attaches only to the queued agent file send of its own message');
END""",
    """CREATE TRIGGER telegram_file_payloads_open_delivery BEFORE UPDATE OF state ON telegram_file_payloads
WHEN OLD.state = 'attached' AND NEW.state = 'deleting'
  AND (SELECT state FROM telegram_outbox WHERE id = OLD.outbox_id) NOT IN ('sent','failed','cancelled')
BEGIN
    SELECT RAISE(ABORT, 'A queued, dispatching or uncertain Telegram delivery keeps its file payload');
END""",
    """CREATE TRIGGER telegram_file_payloads_no_delete BEFORE DELETE ON telegram_file_payloads
BEGIN
    SELECT RAISE(ABORT, 'Telegram file payload receipts are retained');
END""",
)


def contribution():
    """The nine tables as one contract storage contribution, owned by ``telegram``."""
    return StorageContribution("telegram", TABLE_SPECS, IMMUTABLE_FIELDS, SCHEMA)


__all__ = ["IMMUTABLE_FIELDS", "SCHEMA", "TABLE_SPECS", "VERSION", "contribution"]
