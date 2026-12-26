from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = "native-chat"

# Columns that never change, in the order of the guard triggers; a line break here is one in the trigger's text.
_IDENTITY = {
    "native_sessions": "id agent_id provider\nconversation_id generation\ntransport process_pid\nprocess_started owner",
    "native_inputs": "id agent_id session_id\norigin input_type source_key\nattempt request_hash principal_id\n"
                     "sensitive steer marker sequence\ncreated_at",
    "native_held_inputs": "id agent_id principal_id\ncompaction_id source_key\nrequest_hash body sensitive\n"
                          "metadata_json sequence created_at",
    "native_captures": "agent_id provider conversation_id\ntranscript_path created_at",
}
IMMUTABLE_FIELDS = {table: frozenset(names.split()) for table, names in _IDENTITY.items()}
IMMUTABLE_FIELDS["native_sessions"] |= {"observed_at"}

_APPEND_ONLY = "native_input_events", "native_replies", "native_owner_turns"
TABLE_SPECS = {table: TableSpec(tuple(keys.split()), mutable=table not in _APPEND_ONLY, revision_column=None) for table, keys in {
    "native_agent_counters": "agent_id", "native_sessions": "id", "native_captures": "agent_id provider conversation_id",
    "native_inputs": "id", "native_held_inputs": "id", "native_input_events": "id", "native_replies": "id",
    "native_reads": "agent_id principal_id", "native_owner_turns": "id"}.items()}


# The host compares every statement below with the stored text of an existing database, so each stays byte for byte.

def _table(name, *columns):
    return f"CREATE TABLE {name} (\n    " + ",\n    ".join(columns) + "\n) STRICT"


def _trigger(table, suffix, event, message, when=""):
    condition = f"WHEN {when}\n" if when else ""
    return (f"CREATE TRIGGER {table}_{suffix} BEFORE {event} ON {table}\n{condition}"
            f"BEGIN\n    SELECT RAISE(ABORT, '{message}');\nEND")


def _keep(table, message, *events):
    return [_trigger(table, f"no_{event.lower()}", event, message) for event in events or ("DELETE",)]


def _changed(names):
    return "\n  OR ".join(" OR ".join(f"NEW.{name} IS NOT OLD.{name}" for name in line.split()) for line in names.split("\n"))


def _back(*names):
    return " OR ".join(f"NEW.{name} < OLD.{name}" for name in names)


def _in(values):
    return "(" + ",".join(f"'{value}'" for value in values.split()) + ")"


def _count(name):
    return f"{name} INTEGER NOT NULL DEFAULT 0 CHECK({name} >= 0)"


def _positive(name):
    return f"{name} INTEGER NOT NULL CHECK({name} >= 1)"


def _flag(name):
    return f"{name} INTEGER NOT NULL DEFAULT 0 CHECK({name} IN (0,1))"


def _json(name):
    return f"{name} TEXT NOT NULL DEFAULT '{{}}' CHECK(json_valid({name}))"


def _text(name, longest):
    return f"{name} TEXT NOT NULL CHECK(length({name}) BETWEEN 1 AND {longest})"


def _optional(name, longest):
    return f"{name} TEXT CHECK({name} IS NULL OR length({name}) <= {longest})"


def _choice(name, values, default=""):
    return f"{name} TEXT NOT NULL {default}CHECK({name} IN {_in(values)})"


def _principal(name):
    return f"{name} TEXT NOT NULL REFERENCES principals(id)"


_ID = "id TEXT PRIMARY KEY"
_DIGEST_ID = "id TEXT PRIMARY KEY CHECK(length(id) = 64)"
_AGENT, _PRINCIPAL = _principal("agent_id"), _principal("principal_id")
_CONVERSATION = _choice("provider", "claude codex"), _text("conversation_id", 256)
_SESSION = "session_id TEXT REFERENCES native_sessions(id)"
_CREATED, _UPDATED, _SETTLED = "created_at TEXT NOT NULL", "updated_at TEXT NOT NULL", "settled_at TEXT"
_REQUEST_HASH = "request_hash TEXT NOT NULL CHECK(length(request_hash) = 64)"
_STATE = _choice("state", "waiting submitting submitted uncertain failed undelivered")
_PRIVATE = "CHECK(sensitive = 0 OR body IS NULL)"
_RECORD = (*_CONVERSATION, _text("archive_id", 400), _choice("identity_kind", "native_id raw_range"), _text("identity_key", 400))
_POSITION = ("receipt_id TEXT NOT NULL", "raw_offset INTEGER NOT NULL CHECK(raw_offset >= 0)",
             "raw_length INTEGER NOT NULL CHECK(raw_length > 0)")
_ONE_PER_RECORD = "UNIQUE(agent_id, provider, conversation_id, archive_id, identity_kind, identity_key)"
_READ_COMPLETION = "SELECT 1 FROM native_replies WHERE agent_id = NEW.agent_id AND completion_sequence = NEW.last_read_sequence)"

SCHEMA = (
    _table("native_agent_counters", "agent_id TEXT PRIMARY KEY REFERENCES principals(id)",
           *map(_count, ("session_generation", "completion_sequence", "input_sequence", "work_sequence", "user_sequence", "revision")),
           _UPDATED),
    _table("native_sessions", _ID, _AGENT, *_CONVERSATION, _positive("generation"),
           _choice("transport", "terminal codex_queue managed"),
           "process_pid INTEGER NOT NULL CHECK(process_pid > 0)", _text("process_started", 40), _optional("owner", 200),
           "transcript_path TEXT CHECK(transcript_path IS NULL OR length(transcript_path) BETWEEN 1 AND 4096)",
           "observed_at TEXT NOT NULL", "verified_at TEXT NOT NULL", "ended_at TEXT", _optional("end_reason", 120),
           "final_captured_at TEXT", "UNIQUE(agent_id, generation)"),
    _table("native_captures", _AGENT, *_CONVERSATION, _text("transcript_path", 4096), _SESSION, "receipt_id TEXT",
           *map(_count, ("receipt_sequence", "captured_length", "indexed_offset")), _json("index_state_json"),
           _flag("complete"), _flag("finalized"), _optional("error_code", 120), _CREATED, _UPDATED,
           "PRIMARY KEY(agent_id, provider, conversation_id)"),
    _table("native_inputs", _ID, _AGENT, "session_id TEXT NOT NULL REFERENCES native_sessions(id)",
           _choice("origin", "owner system"),
           _choice("input_type", "chat telegram broadcast direct_message inbox_nudge bootstrap_recovery"), _text("source_key", 200),
           "attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt >= 1)", _REQUEST_HASH,
           "principal_id TEXT REFERENCES principals(id)", _optional("body", 70000), _flag("sensitive"), _flag("steer"),
           "marker TEXT CHECK(marker IS NULL OR length(marker) BETWEEN 8 AND 120)", _json("metadata_json"), _STATE,
           _optional("reason", 200), _json("evidence_json"), _positive("sequence"), _CREATED, _UPDATED, _SETTLED,
           "CHECK((origin = 'system') = (input_type IN ('inbox_nudge','bootstrap_recovery')))", _PRIVATE,
           "CHECK(marker IS NULL OR origin = 'system')", "UNIQUE(agent_id, source_key, attempt)", "UNIQUE(agent_id, sequence)"),
    "CREATE UNIQUE INDEX native_inputs_marker ON native_inputs(marker) WHERE marker IS NOT NULL",
    "CREATE INDEX native_inputs_queue ON native_inputs(agent_id, state, sequence)",
    "CREATE INDEX native_inputs_session ON native_inputs(session_id, state)",
    _table("native_held_inputs", _ID, _AGENT, _PRINCIPAL, "compaction_id TEXT NOT NULL REFERENCES compactions(id)",
           _text("source_key", 200), _REQUEST_HASH, _optional("body", 70000), _flag("sensitive"), _json("metadata_json"),
           _positive("sequence"), _choice("state", "held released undelivered"), _optional("reason", 200),
           "input_id TEXT REFERENCES native_inputs(id)", _CREATED, _SETTLED, _PRIVATE,
           """CHECK((state = 'held' AND input_id IS NULL AND settled_at IS NULL AND reason IS NULL)
       OR (state = 'released' AND input_id IS NOT NULL AND settled_at IS NOT NULL)
       OR (state = 'undelivered' AND input_id IS NULL AND settled_at IS NOT NULL AND reason IS NOT NULL))""",
           "UNIQUE(agent_id, source_key)", "UNIQUE(agent_id, sequence)"),
    "CREATE INDEX native_held_inputs_queue ON native_held_inputs(agent_id, state, sequence)",
    "CREATE INDEX native_held_inputs_compaction ON native_held_inputs(compaction_id, state, sequence)",
    _trigger("native_held_inputs", "guard", "UPDATE", "A held native input keeps its identity and final state",
             _changed(_IDENTITY["native_held_inputs"])
             + "\n  OR (OLD.state IN ('released','undelivered') AND ("
             + _changed("state reason\ninput_id settled_at").replace("\n", "\n    ")
             + "))\n  OR (OLD.state = 'held' AND NEW.state NOT IN ('held','released','undelivered'))"),
    *_keep("native_held_inputs", "Held native inputs are never deleted"),
    _table("native_input_events", "id INTEGER PRIMARY KEY AUTOINCREMENT", "input_id TEXT NOT NULL REFERENCES native_inputs(id)",
           _STATE, _optional("reason", 200), _json("evidence_json"), _CREATED),
    "CREATE INDEX native_input_events_input ON native_input_events(input_id, id)",
    _table("native_replies", _DIGEST_ID, _AGENT, *_RECORD, _positive("completion_sequence"), _SESSION, *_POSITION,
           "completed_at TEXT NOT NULL", "indexed_at TEXT NOT NULL", "preview TEXT NOT NULL CHECK(length(preview) <= 180)",
           _choice("origin", "user nudge system unknown", "DEFAULT 'unknown' "), _flag("user_work"), _ONE_PER_RECORD,
           "UNIQUE(agent_id, completion_sequence)"),
    "CREATE INDEX native_replies_agent ON native_replies(agent_id, completion_sequence)",
    "CREATE INDEX native_replies_position ON native_replies(agent_id, provider, conversation_id, raw_offset)",
    _table("native_reads", _AGENT, _PRINCIPAL, _count("last_read_sequence"), _UPDATED, "PRIMARY KEY(agent_id, principal_id)"),
    _trigger("native_agent_counters", "forward", "UPDATE", "Native chat counters only move forward",
             "\n  OR ".join((_changed("agent_id") + " OR " + _back("session_generation"), _back("completion_sequence", "input_sequence"),
                             _back("work_sequence", "user_sequence"), _back("revision")))),
    *_keep("native_agent_counters", "Native chat counters are never deleted"),
    _trigger("native_sessions", "identity", "UPDATE", "A native session binding keeps its identity and its end",
             _changed(_IDENTITY["native_sessions"])
             + f"\n  OR (OLD.transcript_path IS NOT NULL AND {_changed('transcript_path')}) OR {_changed('observed_at')}"
             + f"\n  OR (OLD.ended_at IS NOT NULL AND ({_changed('ended_at end_reason')}))"
             + f"\n  OR (OLD.final_captured_at IS NOT NULL AND {_changed('final_captured_at')})"),
    *_keep("native_sessions", "Native session bindings are never deleted"),
    _trigger("native_captures", "forward", "UPDATE", "A native capture cursor only moves forward",
             _changed(_IDENTITY["native_captures"]) + "\n  OR " + _back("receipt_sequence", "captured_length")
             + "\n  OR " + _back("indexed_offset") + " OR (OLD.finalized = 1 AND NEW.finalized = 0)"),
    *_keep("native_captures", "Native capture cursors are never deleted"),
    _trigger("native_inputs", "guard", "UPDATE", "A native input keeps its identity and never leaves a final state",
             _changed(_IDENTITY["native_inputs"])
             + f"\n  OR (OLD.state IN ('submitted','uncertain','failed','undelivered') AND {_changed('state')})"
             "\n  OR (OLD.state = 'waiting' AND NEW.state NOT IN ('waiting','submitting','failed','undelivered'))"
             "\n  OR (OLD.state = 'submitting' AND NEW.state = 'undelivered')"),
    *_keep("native_inputs", "Native inputs are never deleted"),
    *_keep("native_input_events", "The native input ledger is append-only", "UPDATE", "DELETE"),
    *_keep("native_replies", "A reply completion is never changed", "UPDATE"),
    *_keep("native_replies", "A reply completion is never deleted"),
    _trigger("native_reads", "boundary_insert", "INSERT", "A read boundary must be an existing completion",
             f"NEW.last_read_sequence > 0 AND NOT EXISTS (\n    {_READ_COMPLETION}"),
    _trigger("native_reads", "boundary_update", "UPDATE", "A read boundary only moves forward to an existing completion",
             _changed("agent_id principal_id") + "\n  OR " + _back("last_read_sequence")
             + f"\n  OR (NEW.last_read_sequence > 0 AND NOT EXISTS (\n      {_READ_COMPLETION})"),
    *_keep("native_reads", "Read boundaries are never deleted"),
    # ``via`` is the type of the input a user turn was matched to, or ``typed``; a ``redacted`` turn may be a private input.
    _table("native_owner_turns", _DIGEST_ID, _AGENT, *_RECORD, _SESSION, *_POSITION, "occurred_at TEXT NOT NULL",
           "indexed_at TEXT NOT NULL", "chars INTEGER NOT NULL CHECK(chars >= 0)", "input_id TEXT REFERENCES native_inputs(id)",
           _choice("via", "chat telegram broadcast direct_message typed"), _flag("redacted"),
           "CHECK((via = 'typed') = (input_id IS NULL))", "CHECK(redacted = 0 OR (chars = 0 AND input_id IS NULL))",
           _ONE_PER_RECORD),
    "CREATE INDEX native_owner_turns_time ON native_owner_turns(occurred_at, id)",
    "CREATE INDEX native_owner_turns_agent ON native_owner_turns(agent_id, occurred_at)",
    "CREATE UNIQUE INDEX native_owner_turns_input ON native_owner_turns(input_id) WHERE input_id IS NOT NULL",
    *_keep("native_owner_turns", "A native user turn is never changed", "UPDATE"),
    *_keep("native_owner_turns", "A native user turn is never deleted"),
)


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, TABLE_SPECS, IMMUTABLE_FIELDS, SCHEMA)
