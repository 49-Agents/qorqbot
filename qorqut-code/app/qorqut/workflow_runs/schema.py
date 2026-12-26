from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'workflow-runs'
TABLES = (RUNS,) = ('workflow_runs',)
INDEXES = ('workflow_runs_state', 'workflow_runs_agent')

SESSIONS = ('current', 'fresh')
RUN_STATES = ('queued', 'running', 'done', 'abandoned', 'cancelled')

# engine_settled_at: nothing is left to do to the engine run; closed_at: a finished fresh run's conversation was dealt with.
SCHEMA = (
    '''CREATE TABLE workflow_runs (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 workflow_ref TEXT NOT NULL CHECK(length(workflow_ref) BETWEEN 3 AND 200),
 description TEXT NOT NULL DEFAULT '',
 agent_id TEXT NOT NULL REFERENCES principals(id),
 session TEXT CHECK(session IS NULL OR session IN ('current','fresh')),
 state TEXT NOT NULL CHECK(state IN ('queued','running','done','abandoned','cancelled')),
 requested_by TEXT REFERENCES principals(id),
 requested_kind TEXT NOT NULL CHECK(requested_kind IN ('owner','coordinator','schedule')),
 schedule_id TEXT,
 arguments_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(arguments_json)),
 engine_run_id TEXT,
 engine_settled_at TEXT,
 conversation_id TEXT,
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
 queued_at TEXT NOT NULL,
 started_at TEXT,
 seen_at TEXT,
 finished_at TEXT,
 closed_at TEXT,
 result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
 CHECK((requested_kind='schedule')=(requested_by IS NULL))
)''',
    'CREATE INDEX workflow_runs_state ON workflow_runs(state, queued_at)',
    'CREATE INDEX workflow_runs_agent ON workflow_runs(agent_id, state)',
)


def storage_contribution() -> StorageContribution:
    plain = TableSpec(('id',), mutable=True, revision_column=None)
    return StorageContribution(OWNER, {RUNS: plain}, schema=SCHEMA)


def new_run(identity, workflow, agent_id, at, arguments, *, session, schedule_id, requested_by, requested_kind) -> dict:
    """A queued run row; its key order is the order a plan's preview lists the fields."""
    unset = dict.fromkeys(('engine_run_id', 'engine_settled_at', 'conversation_id'))
    later = dict.fromkeys(('started_at', 'seen_at', 'finished_at', 'closed_at', 'result_json'))
    return {'id': identity, 'workflow_ref': workflow, 'description': '', 'agent_id': agent_id, 'session': session,
            'state': 'queued', 'requested_by': requested_by, 'requested_kind': requested_kind, 'schedule_id': schedule_id,
            'arguments_json': arguments, **unset, 'attempts': 0, 'queued_at': at, **later}
