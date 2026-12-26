from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

STAGES = ("bootstrap", "propagation")
STATES = ("started", "completed", "failed")
SYNC_STATUSES = ("partial", "ready", "unavailable")
TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")

# The statements below are stored schema text: every character, line breaks included, is fixed.
_CALLS, _SYNC = "context_usage_calls", "context_usage_sync"
_CALL_IDENTITY = """call_id, project_id, input_id, context_event_id, attempt_id, library_attempt_sequence, stage, started_at,
    configured_model, configured_effort, configured_service_tier, bootstrap_call_id, recorded_at"""
_SYNC_IDENTITY = "input_id, context_event_id, project_id"
_OWNER = """input_id TEXT NOT NULL REFERENCES context_inputs(id),
    context_event_id TEXT NOT NULL CHECK (length(context_event_id) = 5 AND context_event_id NOT GLOB '*[^a-z0-9]*'),"""
_ERROR_MESSAGE = "error_message TEXT CHECK (error_message IS NULL OR length(error_message) <= 300)"


def _time(name):
    day, clock = "-".join("[0-9]" * n for n in (4, 2, 2)), ":".join(["[0-9]" * 2] * 3)
    return f"length({name}) = 27 AND {name} GLOB '{day}T{clock}.{'[0-9]' * 6}Z'"


def _text(name, limit):
    return f"{name} TEXT CHECK ({name} IS NULL OR length({name}) BETWEEN 1 AND {limit})"


def _integer(name, minimum):
    return f"typeof({name}) = 'integer' AND {name} >= {minimum}"


def _lines(columns):
    return ",\n    ".join(columns)


def _abort(table, name, event, message):
    return f"CREATE TRIGGER {table}_{name}\nBEFORE {event}\nBEGIN\n    SELECT RAISE(ABORT, '{message}');\nEND"


def _binding(table, subject):
    return _abort(table, "binding", f"""INSERT ON {table}
WHEN NEW.project_id IS NOT (SELECT project_id FROM context_inputs WHERE id = NEW.input_id)
    OR NOT EXISTS (SELECT 1 FROM context_input_attempts a
                   WHERE a.input_id = NEW.input_id AND a.context_event_id = NEW.context_event_id)""",
                  f"{subject} belongs to its queue input''s namespace and a Context event that input reserved")


_SCHEMA = (
    f"""CREATE TABLE {_CALLS} (
    call_id TEXT PRIMARY KEY CHECK (call_id = attempt_id || ':' || stage),
    project_id TEXT REFERENCES projects(id),
    {_OWNER}
    attempt_id TEXT NOT NULL CHECK (length(attempt_id) = 32 AND attempt_id NOT GLOB '*[^0-9a-f]*'),
    library_attempt_sequence INTEGER NOT NULL CHECK ({_integer("library_attempt_sequence", 1)}),
    stage TEXT NOT NULL CHECK (stage IN ('bootstrap','propagation')),
    state TEXT NOT NULL CHECK (state IN ('started','completed','failed')),
    started_at TEXT NOT NULL CHECK ({_time("started_at")}),
    finished_at TEXT CHECK (finished_at IS NULL OR ({_time("finished_at")})),
    {_lines(f"configured_{name} TEXT NOT NULL CHECK (length(configured_{name}) BETWEEN 1 AND 200)"
            for name in ("model", "effort", "service_tier"))},
    {_lines(_text(name, 200) for name in ("observed_provider", "observed_model", "native_thread_id", "native_turn_id"))},
    {_lines(f"{name} INTEGER CHECK ({name} IS NULL OR ({_integer(name, 0)}))" for name in TOKEN_FIELDS)},
    cost_usd TEXT CHECK (cost_usd IS NULL OR (typeof(cost_usd) = 'text' AND length(cost_usd) BETWEEN 1 AND 40
        AND cost_usd GLOB '[0-9]*' AND cost_usd NOT GLOB '*[^0-9.]*')),
    {_text("usage_source", 64)},
    usage_scope TEXT CHECK (usage_scope IS NULL OR usage_scope IN ('native','call')),
    {_lines(f"{name} INTEGER NOT NULL CHECK ({_integer(name, 0)})" for name in ("usage_updates", "ignored_updates"))},
    bootstrap_call_id TEXT CHECK (bootstrap_call_id IS NULL OR (stage = 'propagation' AND bootstrap_call_id GLOB '{"[0-9a-f]" * 32}:bootstrap')),
    {_text("error_type", 80)},
    {_ERROR_MESSAGE},
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((state = 'started') = (finished_at IS NULL)),
    CHECK ((state = 'failed') = (error_type IS NOT NULL)),
    CHECK ((error_type IS NULL) = (error_message IS NULL)),
    CHECK ((usage_updates > 0) = (usage_source IS NOT NULL) AND (usage_source IS NOT NULL) = (usage_scope IS NOT NULL)),
    CHECK (usage_scope IS NOT 'native' OR (native_thread_id IS NOT NULL AND native_turn_id IS NOT NULL))
)""",
    *(f"CREATE INDEX {_CALLS}_by_{name} ON {_CALLS}({columns})" for name, columns in (
        ("input", "input_id, started_at, call_id"), ("start", "started_at, call_id"), ("bootstrap", "bootstrap_call_id"))),
    _binding(_CALLS, "A usage call"),
    _abort(_CALLS, "bootstrap_link", f"""INSERT ON {_CALLS}
WHEN EXISTS (
    SELECT 1 FROM {_CALLS} other
    WHERE ((NEW.bootstrap_call_id IS NOT NULL AND other.call_id = NEW.bootstrap_call_id)
        OR (NEW.bootstrap_call_id IS NOT NULL AND other.bootstrap_call_id = NEW.bootstrap_call_id)
        OR (NEW.stage = 'bootstrap' AND other.bootstrap_call_id = NEW.call_id))
      AND (other.input_id <> NEW.input_id OR other.context_event_id <> NEW.context_event_id))""",
           "A bootstrap call and every call that references it belong to one input and Context event"),
    _abort(_CALLS, "immutable_identity", f"UPDATE OF {_CALL_IDENTITY}\nON {_CALLS}", "A usage call identity is immutable"),
    _abort(_CALLS, "final", f"UPDATE ON {_CALLS}\nWHEN OLD.state IN ('completed','failed')",
           "A completed or failed usage call is final"),
    _abort(_CALLS, "native_identity", f"""UPDATE OF native_thread_id, native_turn_id ON {_CALLS}
WHEN (OLD.native_thread_id IS NOT NULL AND NEW.native_thread_id IS NOT OLD.native_thread_id)
  OR (OLD.native_turn_id IS NOT NULL AND NEW.native_turn_id IS NOT OLD.native_turn_id)""",
           "A native thread or turn identity cannot be reassigned"),
    _abort(_CALLS, "no_rollback", f"""UPDATE ON {_CALLS}
WHEN NEW.usage_updates < OLD.usage_updates OR NEW.ignored_updates < OLD.ignored_updates""",
           "A newer usage observation cannot be rolled back"),
    _abort(_CALLS, "keep_history", f"DELETE ON {_CALLS}", "Usage call history is retained"),
    f"""CREATE TABLE {_SYNC} (
    {_OWNER}
    project_id TEXT REFERENCES projects(id),
    status TEXT NOT NULL CHECK (status IN ('partial','ready','unavailable')),
    {_text("error_code", 64)},
    {_ERROR_MESSAGE},
    checked_at TEXT NOT NULL CHECK ({_time("checked_at")}),
    PRIMARY KEY (input_id, context_event_id),
    CHECK ((error_code IS NULL) = (error_message IS NULL)),
    CHECK (status != 'ready' OR error_code IS NULL),
    CHECK (status != 'unavailable' OR error_code IS NOT NULL)
)""",
    _binding(_SYNC, "A usage sync record"),
    _abort(_SYNC, "immutable_identity", f"UPDATE OF {_SYNC_IDENTITY} ON {_SYNC}", "A usage sync record identity is immutable"),
    _abort(_SYNC, "keep_history", f"DELETE ON {_SYNC}", "Usage sync history is retained"),
)


def storage_contribution() -> StorageContribution:
    return StorageContribution(
        "context-usage",
        {_CALLS: TableSpec(("call_id",), "project_id", True, None),
         _SYNC: TableSpec(("input_id", "context_event_id"), "project_id", True, None)},
        {_CALLS: frozenset(_CALL_IDENTITY.replace(",", "").split()), _SYNC: frozenset(_SYNC_IDENTITY.split(", "))},
        _SCHEMA, required_tables=frozenset({"context_inputs", "context_input_attempts"}))
