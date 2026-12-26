from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from ...input_modes import ACTION_DIGEST_PREFIX
from ..queue.schema import INPUTS, abort

OWNER = "context-action-digest"
BACKLOG = "context_action_backlog"
DIGESTS = "context_action_digests"
_DIGIT = "[0-9]"

# The statements below are stored schema text: every character, line breaks included, is fixed.
SCHEMA = (
    f"""CREATE TABLE {BACKLOG} (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    UNIQUE (action_id, revision),
    FOREIGN KEY (action_id, revision) REFERENCES action_revisions(action_id, revision)
)""",
    abort(f"{BACKLOG}_immutable", f"UPDATE ON {BACKLOG}", "An Action digest backlog entry is immutable"),
    abort(f"{BACKLOG}_keep", f"DELETE ON {BACKLOG}", "Action digest backlog entries are retained"),
    f"""CREATE TABLE {DIGESTS} (
    id TEXT PRIMARY KEY CHECK (length(id) = 36),
    day TEXT NOT NULL CHECK (length(day) = 10 AND day GLOB '{_DIGIT * 4}-{_DIGIT * 2}-{_DIGIT * 2}'),
    part INTEGER NOT NULL CHECK (part >= 1),
    time_zone TEXT NOT NULL CHECK (length(time_zone) BETWEEN 1 AND 64),
    through_sequence INTEGER NOT NULL CHECK (through_sequence >= 1),
    entry_count INTEGER NOT NULL CHECK (entry_count >= 1),
    input_id TEXT NOT NULL UNIQUE REFERENCES {INPUTS}(id) DEFERRABLE INITIALLY DEFERRED,
    created_at TEXT NOT NULL,
    UNIQUE (day, part)
)""",
    abort(f"{DIGESTS}_immutable", f"UPDATE ON {DIGESTS}", "An Action digest is immutable"),
    abort(f"{DIGESTS}_keep", f"DELETE ON {DIGESTS}", "Action digests are retained"),
    abort("context_action_digest_inputs", f"""INSERT ON {INPUTS}
WHEN NEW.input_kind = 'general' AND json_extract(NEW.payload_json, '$.path') LIKE '{ACTION_DIGEST_PREFIX}%'
  AND NOT EXISTS (SELECT 1 FROM {DIGESTS} d WHERE d.input_id = NEW.id AND NEW.project_id IS NULL AND NEW.operation = 'add')""",
          "The Action digest directory holds only the inputs of their own digests"))
TRIGGERS = tuple(statement.split()[2] for statement in SCHEMA if statement.startswith("CREATE TRIGGER"))


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, {BACKLOG: TableSpec(("action_id", "revision"), None, False, None),
                                       DIGESTS: TableSpec(("id",), None, False, None)}, {}, SCHEMA,
                               required_tables=frozenset({"action_revisions", INPUTS}))
