from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

STATES = ("queued", "processing", "blocked", "published", "discard_requested", "discarded")

# The statements below are stored schema text: every character, line breaks included, is fixed.
INPUTS, CONTROLS, ATTEMPTS = "context_inputs", "context_input_controls", "context_input_attempts"
SCOPE = "project_id TEXT REFERENCES projects(id)"
_STATE_IN = f"IN ({','.join(map(repr, STATES))})"
_OWN_ID = f"id TEXT NOT NULL UNIQUE CHECK (length(id) = 36),\n    {SCOPE}"
_EVENT = """context_event_id TEXT{} CHECK (context_event_id IS NULL OR (length(context_event_id) = 5 \
AND context_event_id NOT GLOB '*[^a-z0-9]*'))"""


def json_column(name):
    return f"{name} TEXT CHECK ({name} IS NULL OR json_valid({name}))"


def abort(name, event, message):
    """The trigger ``name`` that refuses ``event`` (with its table and any WHEN clause); quotes in ``message`` are doubled."""
    return f"CREATE TRIGGER {name}\nBEFORE {event}\nBEGIN\n    SELECT RAISE(ABORT, '{message}');\nEND"


_OUTCOME = f"{json_column('result_json')},\n    {json_column('error_json')}"
SCHEMA = (
    f"""CREATE TABLE {INPUTS} (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    {_OWN_ID},
    input_kind TEXT NOT NULL CHECK (input_kind IN ('general','action')),
    item_id TEXT,
    revision INTEGER,
    operation TEXT NOT NULL CHECK (operation IN ('add','edit','remove')),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object'),
    submitted_by TEXT NOT NULL REFERENCES principals(id),
    created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state {_STATE_IN}),
    {_EVENT.format(' UNIQUE')},
    attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    {_OUTCOME},
    UNIQUE (item_id, revision),
    CHECK ((input_kind = 'action' AND item_id IS NOT NULL AND revision IS NOT NULL)
        OR (input_kind = 'general' AND item_id IS NULL AND revision IS NULL)),
    CHECK (state IN ('published','discarded') OR result_json IS NULL),
    CHECK (state != 'published' OR context_event_id IS NOT NULL),
    FOREIGN KEY (item_id, revision) REFERENCES action_revisions(action_id, revision)
)""",
    f"CREATE INDEX context_inputs_by_state ON {INPUTS}(state, sequence)",
    f"CREATE INDEX context_inputs_by_scope ON {INPUTS}(project_id, sequence)",
    f"CREATE UNIQUE INDEX context_inputs_single_processing ON {INPUTS}((1))\n    WHERE state = 'processing'",
    abort("context_inputs_action_revision", f"""INSERT ON {INPUTS}
WHEN NEW.input_kind = 'action' AND NOT EXISTS (
    SELECT 1 FROM action_revisions r
    WHERE r.action_id = NEW.item_id AND r.revision = NEW.revision AND r.project_id IS NEW.project_id
      AND r.operation = NEW.operation AND r.recorded_by = NEW.submitted_by)""",
          "An Action input must snapshot its stored revision in the same namespace"),
    abort("context_inputs_immutable_input", "UPDATE OF sequence, id, project_id, input_kind, item_id, revision, "
          f"operation, payload_json, submitted_by, created_at\nON {INPUTS}", "Context input is immutable"),
    abort("context_inputs_final", f"UPDATE ON {INPUTS}\nWHEN OLD.state IN ('published','discarded')",
          "A published or discarded Context input is final"),
    abort("context_inputs_legal_transition", f"""UPDATE OF state ON {INPUTS}
WHEN NEW.state IS NOT OLD.state AND NOT (
       (OLD.state = 'queued' AND NEW.state IN ('processing','blocked','discarded'))
    OR (OLD.state = 'processing' AND NEW.state IN ('published','blocked'))
    OR (OLD.state = 'blocked' AND NEW.state IN ('processing','discard_requested'))
    OR (OLD.state = 'discard_requested' AND NEW.state IN ('discarded','published')))""",
          "Illegal Context input state transition"),
    abort("context_inputs_keep_history", f"DELETE ON {INPUTS}", "Context input history is retained"),
    f"""CREATE TABLE {CONTROLS} (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    {_OWN_ID},
    input_id TEXT NOT NULL REFERENCES {INPUTS}(id),
    intent TEXT NOT NULL CHECK (intent IN ('retry','discard')),
    expected_state TEXT NOT NULL
        CHECK (expected_state {_STATE_IN}),
    requested_by TEXT NOT NULL REFERENCES principals(id),
    requested_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','rejected')),
    resolved_at TEXT,
    {json_column('result_json')},
    CHECK ((status = 'pending') = (resolved_at IS NULL))
)""",
    f"CREATE UNIQUE INDEX context_input_one_pending_control ON {CONTROLS}(input_id)\n    WHERE status = 'pending'",
    abort("context_input_controls_scope", f"INSERT ON {CONTROLS}\nWHEN NEW.project_id IS NOT (SELECT project_id "
          f"FROM {INPUTS} WHERE id = NEW.input_id)", "A control request belongs to its input''s namespace"),
    abort("context_input_controls_immutable_request", "UPDATE OF sequence, id, project_id, input_id, intent, "
          f"expected_state, requested_by, requested_at\nON {CONTROLS}", "Context control request is immutable"),
    abort("context_input_controls_resolve_once", f"UPDATE ON {CONTROLS}\nWHEN OLD.status != 'pending'",
          "A resolved Context control request is final"),
    abort("context_input_controls_keep_history", f"DELETE ON {CONTROLS}", "Context control history is retained"),
    f"""CREATE TABLE {ATTEMPTS} (
    input_id TEXT NOT NULL REFERENCES {INPUTS}(id),
    attempt INTEGER NOT NULL CHECK (attempt >= 1),
    {_EVENT.format('')},
    cause TEXT NOT NULL CHECK (cause IN ('queue','retry')),
    control_id TEXT REFERENCES {CONTROLS}(id),
    started_at TEXT NOT NULL,
    outcome TEXT CHECK (outcome IN ('published','blocked')),
    finished_at TEXT,
    {_OUTCOME},
    PRIMARY KEY (input_id, attempt),
    CHECK ((outcome IS NULL) = (finished_at IS NULL)),
    CHECK ((cause = 'retry') = (control_id IS NOT NULL)),
    CHECK (context_event_id IS NOT NULL OR COALESCE(outcome, '') = 'blocked')
)""",
    abort("context_input_attempts_immutable_start", "UPDATE OF input_id, attempt, context_event_id, cause, control_id, "
          f"started_at\nON {ATTEMPTS}", "Context attempt start is immutable"),
    abort("context_input_attempts_outcome_once", f"UPDATE ON {ATTEMPTS}\nWHEN OLD.outcome IS NOT NULL",
          "A finished Context attempt is final"),
    abort("context_input_attempts_keep_history", f"DELETE ON {ATTEMPTS}", "Context attempt history is retained"))


def storage_contribution() -> StorageContribution:
    return StorageContribution("context-queue", {
        INPUTS: TableSpec(("id",), "project_id", True, None),
        CONTROLS: TableSpec(("id",), "project_id", False, None),
        ATTEMPTS: TableSpec(("input_id", "attempt"), mutable=False, revision_column=None)},
        {INPUTS: frozenset({"sequence", "input_kind", "item_id", "revision", "operation", "payload_json", "submitted_by"})},
        SCHEMA, required_tables=frozenset({"action_revisions"}))
