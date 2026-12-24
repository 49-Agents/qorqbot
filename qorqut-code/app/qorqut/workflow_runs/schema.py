"""The stores of workflow runs: the runs themselves and the schedules that make them.

``workflow_runs`` is the record of one run of a saved workflow by one agent. The owner or Ordubashy asks for it, or a
schedule makes it. It is ``queued`` until it may start, ``running`` while the agent works it, and ends ``done`` (the agent
finished it), ``abandoned`` (a run in a fresh conversation whose conversation was lost, or could not be started) or
``cancelled``. ``session`` says where it is worked: ``current`` in the agent's conversation, or ``fresh`` in a conversation
opened for this run alone; it is empty only for a run a schedule made that has no engine run yet, because the workflow's own
run block decides it. The steps of the run are the workflow engine's own: ``engine_run_id`` names that run, which the
host starts when the run is made (a run a schedule made is started a little later, outside the database) and which holds the
arguments, the steps and the output. ``engine_settled_at`` is when nothing is left to do to the engine run: the run is finished
and its output recorded, or the engine run was cancelled with the run. ``conversation_id`` and ``attempts``
belong to a fresh run only; ``closed_at`` is when the conversation of a finished fresh run was dealt with. ``description`` is
the workflow's description as it was when the run was made, so a notice can say what the run is without reading the catalog.

``workflow_schedules`` is a rule that makes runs: a workflow, an agent, five cron fields in a time zone, and the arguments each
run is given. ``last_slot`` is the latest time the rule has looked at, so a time is never run twice. A schedule that cannot make
runs any more is ``paused`` and says why in ``paused_reason``.
"""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'workflow-runs'
RUNS = 'workflow_runs'
SCHEDULES = 'workflow_schedules'
TABLES = (RUNS, SCHEDULES)
INDEXES = ('workflow_runs_state', 'workflow_runs_agent', 'workflow_schedules_agent')

SESSIONS = ('current', 'fresh')
RUN_STATES = ('queued', 'running', 'done', 'abandoned', 'cancelled')
REQUEST_KINDS = ('owner', 'coordinator', 'schedule')
SCHEDULE_STATUSES = ('active', 'paused')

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
    '''CREATE TABLE workflow_schedules (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 workflow_ref TEXT NOT NULL CHECK(length(workflow_ref) BETWEEN 3 AND 200),
 agent_id TEXT NOT NULL REFERENCES principals(id),
 cron TEXT NOT NULL CHECK(length(cron) BETWEEN 9 AND 200),
 timezone TEXT,
 arguments_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(arguments_json)),
 status TEXT NOT NULL CHECK(status IN ('active','paused')),
 paused_reason TEXT,
 last_slot TEXT,
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)''',
    'CREATE INDEX workflow_schedules_agent ON workflow_schedules(agent_id, status)',
)


def storage_contribution() -> StorageContribution:
    plain = TableSpec(('id',), mutable=True, revision_column=None)
    return StorageContribution(OWNER, {RUNS: plain, SCHEDULES: plain}, schema=SCHEMA)
