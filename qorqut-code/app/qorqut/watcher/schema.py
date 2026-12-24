"""The stores of the Watcher's runs and their reports: the log of everything the Watcher did.

``watcher_runs`` is the queue of the watch: one row per run. A run is made when its slot comes due
(``runs.py``), is started in a fresh conversation of the Watcher, and ends when the Watcher sends its report or is given
up. ``watcher_items`` holds the items of one report: what was dropped, in the Watcher's words, with the evidence for it.
The report itself is one direct message to Ordubashy, composed in ``operations.py``; the run's ``result_json`` keeps
the body as sent. Nothing deletes a run or its items.
"""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'watcher'
RUNS = 'watcher_runs'
ITEMS = 'watcher_items'
TABLES = (RUNS, ITEMS)
INDEXES = ('watcher_runs_state', 'watcher_items_run')

RUN_STATES = ('queued', 'running', 'done', 'abandoned')
ITEM_KINDS = ('unrecorded_ask', 'stalled_work', 'someone_waiting')
# How an item's kind is written on Ordubashy's message.
KIND_LABELS = {'unrecorded_ask': 'Ask with no record', 'stalled_work': 'Stalled work', 'someone_waiting': 'Someone waiting'}
# The note the report starts with, word for word from docs/WATCHER.md.
NOTE = ('From the watcher. Do not trust everything it says: it does not lie, but it is inexperienced and can misunderstand '
        'or misrepresent things. Act on this list carefully.')

SCHEMA = (
    '''CREATE TABLE watcher_runs (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 state TEXT NOT NULL CHECK(state IN ('queued','running','done','abandoned')),
 slot TEXT NOT NULL,
 window_start TEXT NOT NULL,
 window_end TEXT NOT NULL,
 agent_id TEXT REFERENCES principals(id),
 conversation_id TEXT,
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
 queued_at TEXT NOT NULL,
 started_at TEXT,
 seen_at TEXT,
 finished_at TEXT,
 result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
 UNIQUE(slot)
)''',
    'CREATE INDEX watcher_runs_state ON watcher_runs(state, slot)',
    '''CREATE TABLE watcher_items (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 run_id TEXT NOT NULL REFERENCES watcher_runs(id),
 position INTEGER NOT NULL CHECK(position>=1),
 kind TEXT NOT NULL CHECK(kind IN ('unrecorded_ask','stalled_work','someone_waiting')),
 text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 600),
 evidence TEXT NOT NULL CHECK(length(evidence) BETWEEN 1 AND 600),
 created_at TEXT NOT NULL
)''',
    'CREATE INDEX watcher_items_run ON watcher_items(run_id, position)',
)


def storage_contribution() -> StorageContribution:
    plain = TableSpec(('id',), mutable=True, revision_column=None)
    return StorageContribution(OWNER, {RUNS: plain, ITEMS: plain}, schema=SCHEMA)