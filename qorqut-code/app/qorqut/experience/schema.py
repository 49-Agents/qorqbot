from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'experience'
TABLES = (DIRECTIVES, RECEIPTS, RUNS, CLUSTERS, CLASSES, OBSERVATIONS, PROPOSALS, LINKS, FLARES, FLARE_ITEMS,
          FLARE_OBSERVATIONS) = (
    'owner_directives', 'instruction_receipts', 'experience_runs', 'experience_clusters', 'experience_classes',
    'experience_observations', 'agentic_delta_proposals', 'agentic_delta_proposal_links', 'flares', 'flare_items',
    'flare_observations')
INDEXES = ('experience_runs_state', 'experience_clusters_label', 'experience_classes_label', 'experience_observations_cluster',
           'experience_observations_run', 'experience_observations_class', 'agentic_delta_proposals_state',
           'agentic_delta_proposals_signoff', 'agentic_delta_proposal_links_target', 'flares_state_raised')

OBSERVATION_KINDS = ('owner_complaint', 'agent_failure', 'tool_problem', 'tool_pattern', 'other')
PROPOSAL_STATES = (WAITING, APPROVED, REJECTED) = ('waiting_for_approval', 'approved', 'rejected')
TARGET_KINDS = (CORE, PLUGIN, EXTENSION) = ('core', 'plugin', 'extension')

SEED_CLASSES = (
    ('owner_complaint', 'Owner complaint',
     'The owner\'s complaint: the owner said that something went wrong, or gave a rule or a correction.'),
    ('agent_failure', 'Agent failure', 'An agent did something wrong, or did not do something it should have done.'),
    ('tool_problem', 'Tool problem', 'A tool failed, misled the agent, or needed a workaround.'),
    ('inconsistent_recording', 'Inconsistent recording',
     'The same kind of information was written in different places or in different ways across clients, projects or agents, '
     'or the same information was stored twice.'),
    ('instruction_not_followed', 'Instruction not followed',
     'An agent had an instruction, rule or skill that covered the situation and did not follow it.'),
    ('wasted_effort', 'Wasted effort',
     'Work that was repeated, thrown away or not needed, or done by hand when it could be avoided.'),
)
SEED_AUTHOR = 'system'
# A microsecond apart, so that a listing by creation time keeps the order above.
SEEDED_AT = tuple(f'2026-12-04T00:00:00.00000{number}Z' for number in range(len(SEED_CLASSES)))
KIND_CLASSES = {kind: kind for kind in ('owner_complaint', 'agent_failure', 'tool_problem')}

OBSERVATION_COLUMNS = (
    'class_id TEXT REFERENCES experience_classes(id)',
    "events_json TEXT NOT NULL DEFAULT '[]' "
    "CHECK(CASE WHEN json_valid(events_json) THEN json_type(events_json)='array' ELSE 0 END)")
OBSERVATIONS_TAIL = ''.join(f',\n {column}' for column in OBSERVATION_COLUMNS)
CLASSES_TABLE = '''CREATE TABLE experience_classes (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 slug TEXT NOT NULL UNIQUE CHECK(length(slug) BETWEEN 1 AND 100),
 label TEXT NOT NULL CHECK(length(label) BETWEEN 1 AND 200),
 definition TEXT NOT NULL CHECK(length(definition) BETWEEN 1 AND 1000),
 created_by TEXT NOT NULL,
 created_at TEXT NOT NULL
)'''
CLASSES_LABEL_INDEX = 'CREATE UNIQUE INDEX experience_classes_label ON experience_classes(lower(label))'
OBSERVATIONS_CLASS_INDEX = 'CREATE INDEX experience_observations_class ON experience_observations(class_id, created_at)'
SEED_ROWS = tuple(
    'INSERT INTO experience_classes(id, slug, label, definition, created_by, created_at) VALUES(' + ', '.join(
        "'" + value.replace("'", "''") + "'" for value in (slug, slug, label, definition, SEED_AUTHOR, at)) + ')'
    for (slug, label, definition), at in zip(SEED_CLASSES, SEEDED_AT))
CLASSES_STATEMENTS = (CLASSES_TABLE, CLASSES_LABEL_INDEX, OBSERVATIONS_CLASS_INDEX, *SEED_ROWS)

FLARE_STATEMENTS = (
    """CREATE TABLE flares (
 id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, conversation_id TEXT, raised_at TEXT NOT NULL,
 state TEXT NOT NULL CHECK (state IN ('open','closed')), closed_at TEXT, closed_by TEXT, run_id TEXT, note TEXT)""",
    'CREATE INDEX flares_state_raised ON flares(state, raised_at)',
    """CREATE TABLE flare_items (flare_id TEXT NOT NULL REFERENCES flares(id), kind TEXT NOT NULL, item_id TEXT NOT NULL,
 PRIMARY KEY (flare_id, kind, item_id))""",
    """CREATE TABLE flare_observations (flare_id TEXT NOT NULL REFERENCES flares(id), observation_id TEXT NOT NULL,
 PRIMARY KEY (flare_id, observation_id))""",
)

INSTRUCTION_SQL = (
    """CREATE TABLE owner_directives (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES principals(id),
 recorded_by TEXT NOT NULL REFERENCES principals(id), recorded_at TEXT NOT NULL,
 source_id TEXT NOT NULL, source_hash TEXT NOT NULL,
 clause_start INTEGER NOT NULL CHECK(clause_start >= 0), clause_end INTEGER NOT NULL CHECK(clause_end > clause_start),
 scope_hint TEXT NOT NULL CHECK(length(scope_hint) BETWEEN 1 AND 200),
 UNIQUE(owner_id, source_id, source_hash, clause_start, clause_end))""",
    """CREATE TABLE instruction_receipts (
 id TEXT PRIMARY KEY, subject_kind TEXT NOT NULL CHECK(subject_kind IN ('directive','proposal')),
 subject_id TEXT NOT NULL, subject_hash TEXT NOT NULL,
 sequence INTEGER NOT NULL CHECK(sequence > 0),
 state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected','published','verified','withdrawn')),
 actor_id TEXT NOT NULL REFERENCES principals(id), recorded_at TEXT NOT NULL,
 evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
 UNIQUE(subject_kind, subject_id, sequence))""",
    *(f"""CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON {table}
       BEGIN SELECT RAISE(ABORT, 'Instruction history is immutable'); END"""
      for table in (DIRECTIVES, RECEIPTS) for operation in ('update', 'delete')),
)

SCHEMA = (
    *INSTRUCTION_SQL,
    *FLARE_STATEMENTS,
    '''CREATE TABLE experience_runs (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 kind TEXT NOT NULL CHECK(kind IN ('extraction','review')),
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
 UNIQUE(kind, slot)
)''',
    'CREATE INDEX experience_runs_state ON experience_runs(state, slot)',
    '''CREATE TABLE experience_clusters (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 label TEXT NOT NULL CHECK(length(label) BETWEEN 1 AND 200),
 description TEXT NOT NULL DEFAULT '' CHECK(length(description)<=1000),
 run_id TEXT REFERENCES experience_runs(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
)''',
    'CREATE UNIQUE INDEX experience_clusters_label ON experience_clusters(lower(label))',
    CLASSES_TABLE,
    CLASSES_LABEL_INDEX,
    *SEED_ROWS,
    '''CREATE TABLE experience_observations (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 run_id TEXT REFERENCES experience_runs(id),
 cluster_id TEXT NOT NULL REFERENCES experience_clusters(id),
 kind TEXT NOT NULL CHECK(kind IN ('owner_complaint','agent_failure','tool_problem','tool_pattern','other')),
 subject TEXT NOT NULL CHECK(length(subject) BETWEEN 1 AND 200),
 text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 2000),
 evidence_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_json)),
 occurred_at TEXT,
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 owner_check TEXT CHECK(owner_check IS NULL OR owner_check IN ('unchecked','approved','rejected')),
 check_signoff_id TEXT,
 checked_at TEXT''' + OBSERVATIONS_TAIL + '\n)',
    'CREATE INDEX experience_observations_cluster ON experience_observations(cluster_id, created_at)',
    'CREATE INDEX experience_observations_run ON experience_observations(run_id)',
    OBSERVATIONS_CLASS_INDEX,
    '''CREATE TABLE agentic_delta_proposals (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 number INTEGER NOT NULL UNIQUE CHECK(number>=1),
 run_id TEXT REFERENCES experience_runs(id),
 replaces_id TEXT REFERENCES agentic_delta_proposals(id),
 title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 200),
 problem TEXT NOT NULL CHECK(length(problem) BETWEEN 1 AND 2000),
 change TEXT NOT NULL CHECK(length(change) BETWEEN 1 AND 4000),
 state TEXT NOT NULL DEFAULT 'waiting_for_approval' CHECK(state IN ('waiting_for_approval','approved','rejected')),
 signoff_id TEXT,
 requests INTEGER NOT NULL DEFAULT 0 CHECK(requests>=0),
 decided_at TEXT,
 decided_by TEXT REFERENCES principals(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 target_kind TEXT CHECK(target_kind IS NULL OR target_kind IN ('core','plugin','extension')),
 target_name TEXT CHECK(CASE WHEN target_name IS NULL THEN coalesce(target_kind,'core')='core' ELSE length(target_name) BETWEEN 1 AND 100 AND coalesce(target_kind IN ('plugin','extension'),0) END),
 CHECK((state='waiting_for_approval')=(decided_at IS NULL))
)''',
    'CREATE INDEX agentic_delta_proposals_state ON agentic_delta_proposals(state, created_at)',
    'CREATE INDEX agentic_delta_proposals_signoff ON agentic_delta_proposals(signoff_id)',
    '''CREATE TABLE agentic_delta_proposal_links (
 proposal_id TEXT NOT NULL REFERENCES agentic_delta_proposals(id),
 target_type TEXT NOT NULL CHECK(target_type IN ('observation','cluster')),
 target_id TEXT NOT NULL CHECK(length(target_id) BETWEEN 1 AND 100),
 PRIMARY KEY(proposal_id, target_type, target_id)
)''',
    'CREATE INDEX agentic_delta_proposal_links_target ON agentic_delta_proposal_links(target_type, target_id)',
)


def storage_contribution() -> StorageContribution:
    keys = {LINKS: ('proposal_id', 'target_type', 'target_id'), FLARE_ITEMS: ('flare_id', 'kind', 'item_id'),
            FLARE_OBSERVATIONS: ('flare_id', 'observation_id')}
    specs = {table: TableSpec(keys.get(table, ('id',)), mutable=table not in (DIRECTIVES, RECEIPTS, CLASSES),
                              revision_column=None) for table in TABLES}
    return StorageContribution(OWNER, specs, schema=SCHEMA)
