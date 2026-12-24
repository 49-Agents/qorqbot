"""The stores of the Learning Applier's two workflows.

``experience_runs`` is the queue of workflow runs: one row per run of the daily experience extraction or the weekly review
and application. A run is made when its schedule comes due (``runs.py``), is started in a fresh conversation when no
other run is running, and ends when the agent finishes it or it is given up as abandoned.

``experience_observations`` holds what an extraction filed: one issue, complaint or problem each, in the agent's words,
with pointers to where it was seen. An observation states what went wrong and never a change to make. A rule an agent
filed from the owner's words (kind ``owner_complaint``, filed with ``experience_observation_file``) carries the owner's
check of its wording: ``owner_check`` is ``unchecked`` while the card ``check_signoff_id`` waits, ``approved`` once the
owner approved it (an edited text then replaces the agent's), or ``rejected`` for a rule the owner rejected after a delta
proposal already named it; any other rejected rule is deleted. Every other observation has no check and is never edited.
Every observation is filed under one row of ``experience_clusters``, chosen when it is filed: an existing
cluster that states the same problem, or a new one. A cluster's rank is the number of observations filed under it.

``experience_classes`` names the kinds of problem an observation can be: each has a ``slug`` (the label in lowercase with
underscores), a ``label`` and a ``definition``. Six are there from the start (``SEED_CLASSES``); the Learning Applier adds
more when none fits. A class says what kind of problem an observation is, where a cluster says which one problem it is.
An observation carries ``class_id`` and ``events_json``, the ids of the Trace events that show it. An observation filed
before classes existed carries a class only where its ``kind`` maps to one (``KIND_CLASSES``), and no events (the
``observation_classes`` step of the ordered upgrade added the table and the columns).

``agentic_delta_proposals`` holds the solution proposals of the review: what to change in the agentic layer and why.
``agentic_delta_proposal_links`` names the observations and clusters a proposal addresses. A proposal is
``waiting_for_approval`` until the owner decides its approval request (a Signoff, ``signoff_id``), then ``approved`` or
``rejected``. Every proposal has one target, where its change lands: ``target_kind`` is ``core`` (Qorqbot itself),
``plugin`` or ``extension``, and ``target_name`` is the plugin's or extension's id, none for ``core``. A proposal filed
before the targets existed has neither (the ``delta_proposal_targets`` step of the ordered upgrade added the columns).
"""
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

OWNER = 'experience'
RUNS = 'experience_runs'
CLUSTERS = 'experience_clusters'
OBSERVATIONS = 'experience_observations'
PROPOSALS = 'agentic_delta_proposals'
LINKS = 'agentic_delta_proposal_links'
CLASSES = 'experience_classes'
FLARES = 'flares'
FLARE_ITEMS = 'flare_items'
FLARE_OBSERVATIONS = 'flare_observations'
DIRECTIVES = 'owner_directives'
RECEIPTS = 'instruction_receipts'
TABLES = (DIRECTIVES, RECEIPTS, RUNS, CLUSTERS, CLASSES, OBSERVATIONS, PROPOSALS, LINKS, FLARES, FLARE_ITEMS, FLARE_OBSERVATIONS)
INDEXES = ('experience_runs_state', 'experience_clusters_label', 'experience_classes_label', 'experience_observations_cluster',
           'experience_observations_run', 'experience_observations_class', 'agentic_delta_proposals_state',
           'agentic_delta_proposals_signoff', 'agentic_delta_proposal_links_target', 'flares_state_raised')

RUN_KINDS = ('extraction', 'review')
RUN_STATES = ('queued', 'running', 'done', 'abandoned')
OBSERVATION_KINDS = ('owner_complaint', 'agent_failure', 'tool_problem', 'tool_pattern', 'other')
# The owner's check of a rule an agent filed from the owner's words (``experience_rule_check``).
UNCHECKED, CHECK_APPROVED, CHECK_REJECTED = 'unchecked', 'approved', 'rejected'
OWNER_CHECKS = (UNCHECKED, CHECK_APPROVED, CHECK_REJECTED)
WAITING, APPROVED, REJECTED = 'waiting_for_approval', 'approved', 'rejected'
PROPOSAL_STATES = (WAITING, APPROVED, REJECTED)
# Where a proposal's change lands: Qorqbot itself, an agent plugin, or an installed extension.
CORE, PLUGIN, EXTENSION = 'core', 'plugin', 'extension'
TARGET_KINDS = (CORE, PLUGIN, EXTENSION)

# The classes every installation starts with: (slug, label, definition). The slug is the label in lowercase with underscores
# (``slug_of`` in ``operations.py``). The first three are what the observation kinds of the same name meant.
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
# Who and when the seeded classes were made, the same on a new store and on one the upgrade step reached. Each is one
# microsecond after the one before, so that classes listed by when they were made come in the order given above.
SEED_AUTHOR = 'system'
SEEDED_AT = tuple(f'2026-12-04T00:00:00.00000{number}Z' for number in range(len(SEED_CLASSES)))
# The class an observation filed before classes existed gets from its kind; the other kinds get none. A seeded class's id is
# its slug.
KIND_CLASSES = {'owner_complaint': 'owner_complaint', 'agent_failure': 'agent_failure', 'tool_problem': 'tool_problem'}


def _quoted(value):
    return "'" + value.replace("'", "''") + "'"


# The two columns an observation gained with classes, and the table, indexes and seed rows that come with them. The
# ``observation_classes`` step of the ordered upgrade makes these same statements on a store that predates them.
OBSERVATION_COLUMNS = (
    'class_id TEXT REFERENCES experience_classes(id)',
    "events_json TEXT NOT NULL DEFAULT '[]' "
    "CHECK(CASE WHEN json_valid(events_json) THEN json_type(events_json)='array' ELSE 0 END)")
# What follows ``checked_at`` in the observations table's definition once it carries them.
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
        _quoted(value) for value in (slug, slug, label, definition, SEED_AUTHOR, seeded)) + ')'
    for (slug, label, definition), seeded in zip(SEED_CLASSES, SEEDED_AT))
# The statements the ``observation_classes`` step adds or, for the observations table, changes: ``strip`` there takes them out.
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

# References only. The original conversation remains subject to its current read policy.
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
    plain = TableSpec(('id',), mutable=True, revision_column=None)
    return StorageContribution(OWNER, {
        DIRECTIVES: TableSpec(('id',), mutable=False, revision_column=None),
        RECEIPTS: TableSpec(('id',), mutable=False, revision_column=None),
        RUNS: plain, CLUSTERS: plain, CLASSES: TableSpec(('id',), mutable=False, revision_column=None), OBSERVATIONS: plain,
        PROPOSALS: plain,
        LINKS: TableSpec(('proposal_id', 'target_type', 'target_id'), mutable=True, revision_column=None),
        FLARES: plain, FLARE_ITEMS: TableSpec(('flare_id', 'kind', 'item_id'), mutable=True, revision_column=None),
        FLARE_OBSERVATIONS: TableSpec(('flare_id', 'observation_id'), mutable=True, revision_column=None)}, schema=SCHEMA)
