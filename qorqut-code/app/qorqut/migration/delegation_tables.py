"""Offline, reversible removal of durable delegation: its five tables and their indexes.

Durable delegation (``operational_assignments`` and the rows that hung on them) is gone. This transform only changes the
schema, forward: it drops the tables; backward: it creates them again, empty, from the definitions recorded below. The rows
are not touched here. They are exported first, by ``export_delegation`` (``qorqut/migration/delegation_export.py``), which the
upgrade's pre-step calls with the archive folder before any drop.

It runs after the transform that takes the delegation columns and foreign keys out of ``agent_messages`` and ``browser_turns``
(nothing that stays refers to these tables then), and the chain derives the states from before it with ``restore``: the
owner group ``delegation`` comes back in the place it had, between ``inbox`` and ``browser``.
"""
from __future__ import annotations

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.migration import removal

NAME = 'delegation_tables'
OWNER = 'delegation'
TABLES = ('operational_assignments', 'operational_assignment_events', 'operational_delegation_bindings',
          'operational_action_receipts', 'operational_event_claims')
# The tables as they were, in creation order, each followed by its indexes.
DEFINITIONS = (
    """CREATE TABLE operational_assignments (
 id TEXT PRIMARY KEY,
 parent_principal_id TEXT NOT NULL REFERENCES principals(id),
 project_id TEXT REFERENCES projects(id),
 scope_json TEXT NOT NULL CHECK(json_valid(scope_json)),
 objective TEXT NOT NULL CHECK(length(objective) BETWEEN 1 AND 10000),
 plan_json TEXT NOT NULL CHECK(json_valid(plan_json)),
 plan_revision INTEGER NOT NULL CHECK(plan_revision >= 1),
 links_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(links_json)),
 allowed_operations_json TEXT NOT NULL CHECK(json_valid(allowed_operations_json)),
 constraints_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(constraints_json)),
 internal_recipients_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(internal_recipients_json)),
 completion_evidence_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(completion_evidence_json)),
 escalation_rules_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(escalation_rules_json)),
 resource_bounds_json TEXT NOT NULL CHECK(json_valid(resource_bounds_json)),
 selected_model TEXT NOT NULL,
 reasoning_effort TEXT NOT NULL CHECK(reasoning_effort IN ('low','medium','high','xhigh')),
 state TEXT NOT NULL CHECK(state IN ('queued','running','waiting','blocked','paused','completed','cancelled')),
 dispatch_reason TEXT,
 checkpoint_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(checkpoint_json)),
 next_step TEXT,
 wake_at TEXT,
 wake_condition_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(wake_condition_json)),
 result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
 execution_generation INTEGER NOT NULL DEFAULT 0 CHECK(execution_generation >= 0),
 lease_id TEXT,
 lease_until TEXT,
 attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
 max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 20),
 runtime_thread_id TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1), execution_started_at TEXT, runtime_used_seconds INTEGER NOT NULL DEFAULT 0
    CHECK(runtime_used_seconds >= 0), retry_count INTEGER NOT NULL DEFAULT 0
    CHECK(retry_count >= 0),
 CHECK((state='running' AND lease_id IS NOT NULL AND lease_until IS NOT NULL)
       OR (state<>'running' AND lease_id IS NULL AND lease_until IS NULL))
)""",
    """CREATE INDEX operational_assignments_parent ON operational_assignments(parent_principal_id,state,updated_at)""",
    """CREATE INDEX operational_assignments_due ON operational_assignments(state,wake_at,lease_until)""",
    """CREATE TABLE operational_assignment_events (
 id TEXT PRIMARY KEY,
 assignment_id TEXT NOT NULL REFERENCES operational_assignments(id),
 sequence INTEGER NOT NULL CHECK(sequence >= 1),
 execution_generation INTEGER NOT NULL CHECK(execution_generation >= 0),
 actor_principal_id TEXT NOT NULL REFERENCES principals(id),
 event_type TEXT NOT NULL,
 payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
 created_at TEXT NOT NULL,
 UNIQUE(assignment_id,sequence)
)""",
    """CREATE INDEX operational_assignment_events_history ON operational_assignment_events(assignment_id,sequence)""",
    """CREATE TABLE operational_delegation_bindings (
 id TEXT PRIMARY KEY,
 assignment_id TEXT NOT NULL REFERENCES operational_assignments(id),
 parent_principal_id TEXT NOT NULL REFERENCES principals(id),
 execution_generation INTEGER NOT NULL CHECK(execution_generation >= 1),
 credential_hash TEXT NOT NULL UNIQUE,
 registration_id TEXT NOT NULL REFERENCES machine_registrations(id),
 runtime_thread_id TEXT,
 expires_at TEXT NOT NULL,
 revoked_at TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
 UNIQUE(assignment_id,execution_generation)
)""",
    """CREATE INDEX operational_delegation_bindings_assignment ON operational_delegation_bindings(assignment_id,revoked_at)""",
    """CREATE TABLE operational_action_receipts (
 id TEXT PRIMARY KEY,
 assignment_id TEXT NOT NULL REFERENCES operational_assignments(id),
 action_key TEXT NOT NULL CHECK(length(action_key) BETWEEN 1 AND 200),
 execution_generation INTEGER NOT NULL CHECK(execution_generation >= 1),
 operation_name TEXT NOT NULL,
 payload_hash TEXT NOT NULL CHECK(length(payload_hash)=64),
 state TEXT NOT NULL CHECK(state IN ('started','uncertain','applied')),
 effect_ref_json TEXT CHECK(effect_ref_json IS NULL OR json_valid(effect_ref_json)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1), parent_principal_id TEXT REFERENCES principals(id), delegation_binding_id TEXT REFERENCES operational_delegation_bindings(id), plan_revision INTEGER CHECK(plan_revision IS NULL OR plan_revision >= 1),
 UNIQUE(assignment_id,action_key)
)""",
    """CREATE INDEX operational_action_receipts_state ON operational_action_receipts(assignment_id,state)""",
    """CREATE TABLE operational_event_claims (
 event_id INTEGER PRIMARY KEY REFERENCES inbox_events(id),
 assignment_id TEXT NOT NULL REFERENCES operational_assignments(id),
 execution_generation INTEGER NOT NULL CHECK(execution_generation >= 1),
 state TEXT NOT NULL CHECK(state IN ('claimed','handled','released')),
 lease_until TEXT,
 outcome TEXT,
 handled_at TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
 CHECK((state='claimed' AND lease_until IS NOT NULL AND handled_at IS NULL)
       OR (state='handled' AND lease_until IS NULL AND handled_at IS NOT NULL)
       OR (state='released' AND lease_until IS NULL AND handled_at IS NULL))
)""",
    """CREATE INDEX operational_event_claims_assignment ON operational_event_claims(assignment_id,state,event_id)""",
)
OBJECTS = frozenset()
REMOVES = frozenset(
    ('table', name) for name in TABLES
) | frozenset(('index', sql.split()[2]) for sql in DEFINITIONS if sql.startswith('CREATE INDEX'))
# Where the owner group stood: ahead of the contribution of this owner.
BEFORE = 'browser'
SPECS = {
    'operational_assignments': TableSpec(('id',)),
    'operational_assignment_events': TableSpec(('id',), mutable=False, revision_column=None),
    'operational_delegation_bindings': TableSpec(('id',)),
    'operational_action_receipts': TableSpec(('id',)),
    'operational_event_claims': TableSpec(('event_id',), revision_column='revision'),
}


def strip(contribution):
    return contribution


def restore(contributions):
    return removal.restored(contributions, StorageContribution(OWNER, SPECS, {}, DEFINITIONS), before=BEFORE)


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, DEFINITIONS)


def held_rows(connection):
    """Reverting recreates the tables empty, so it drops nothing."""
    return 0
