"""The stores of the unified scheduler: ``schedules`` and ``schedule_firings``.

``schedules`` holds every scheduled work definition across session, message and script action kinds. A ``session`` schedule's
action is a saved ``sessions_start`` (title, brief or workflow, arguments, type, toolkits, client, model, effort).
``schedule_firings`` records each firing attempt and its claim outcome.
"""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'schedules'
SCHEDULES = 'schedules'
FIRINGS = 'schedule_firings'
TABLES = (SCHEDULES, FIRINGS)
INDEXES = ('schedules_status_next', 'schedule_firings_schedule')

SCOPES = ('global', 'project')
ACTION_KINDS = ('session', 'message', 'script')
STATUSES = ('active', 'paused', 'ended')
CLAIM_OUTCOMES = ('claimed', 'skipped_overlap', 'skipped_invalid', 'claim_failed')

TABLE_SPECS = {
    SCHEDULES: TableSpec(('id',), 'project_id'),
    FIRINGS: TableSpec(('id',), mutable=False, revision_column=None),
}

IMMUTABLE = {
    SCHEDULES: frozenset({'id', 'scope', 'project_id', 'created_by', 'created_at', 'action_kind'}),
}

SCHEMA = (
    '''CREATE TABLE schedules (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
 scope TEXT NOT NULL CHECK(scope IN ('global','project')),
 project_id TEXT REFERENCES projects(id),
 name TEXT NOT NULL DEFAULT '',
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_by TEXT REFERENCES principals(id),
 updated_at TEXT NOT NULL,
 when_json TEXT NOT NULL CHECK(json_valid(when_json) AND json_type(when_json)='object'),
 occurrence_count INTEGER NOT NULL DEFAULT 0 CHECK(occurrence_count >= 0),
 next_at TEXT,
 last_slot TEXT,
 action_kind TEXT NOT NULL CHECK(action_kind IN ('session','message','script')),
 action_ref_json TEXT NOT NULL CHECK(json_valid(action_ref_json) AND json_type(action_ref_json)='object'),
 status TEXT NOT NULL CHECK(status IN ('active','paused','ended')),
 paused_reason TEXT,
 paused_by TEXT REFERENCES principals(id),
 approval_json TEXT CHECK(approval_json IS NULL OR (json_valid(approval_json) AND json_type(approval_json)='object')),
 legacy_ref TEXT,
 CHECK((scope='global')=(project_id IS NULL))
)''',
    'CREATE INDEX schedules_status_next ON schedules(status, next_at)',
    '''CREATE TABLE schedule_firings (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 schedule_id TEXT NOT NULL,
 schedule_revision INTEGER NOT NULL CHECK(schedule_revision >= 1),
 slot TEXT NOT NULL,
 wall_slot TEXT,
 fired_at TEXT NOT NULL,
 claim_outcome TEXT NOT NULL CHECK(claim_outcome IN ('claimed','skipped_overlap','skipped_invalid','claim_failed')),
 skipped_count INTEGER NOT NULL DEFAULT 0 CHECK(skipped_count >= 0),
 produced_ref_json TEXT CHECK(produced_ref_json IS NULL OR (json_valid(produced_ref_json) AND json_type(produced_ref_json)='object')),
 detail TEXT
)''',
    'CREATE INDEX schedule_firings_schedule ON schedule_firings(schedule_id, fired_at)',
)


def storage_contribution() -> StorageContribution:
    return StorageContribution(OWNER, TABLE_SPECS, IMMUTABLE, SCHEMA)
