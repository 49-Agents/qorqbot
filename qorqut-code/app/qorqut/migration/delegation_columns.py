"""Offline, reversible removal of the delegation columns of the shared tables, and of their foreign keys.

Durable delegation is gone. Two shared tables still carry columns that pointed at it, and foreign keys to its tables:

* ``agent_messages``: ``delegation_assignment_id``, ``delegation_generation``, ``delegation_binding_id`` and
  ``delegation_plan_revision``, the index ``agent_messages_delegation`` and the clauses of the ``agent_messages_immutable_update``
  trigger that guarded them;
* ``browser_turns``: ``assignment_id`` and ``execution_generation`` and the index ``browser_turns_assignment``.

Forward: for each table, every row's delegation columns are set to NULL (any number of rows; the protection triggers are
dropped first, so the append-only table can be touched), then the table is rebuilt under its own name from this build's
definition: the rows are copied (rowid included) through a temporary table, every other column, index and trigger comes from
the build's definition, so the protection triggers that refuse an update and a delete are created again as the build defines them.
Backward: the same rebuild from the definitions recorded below, the columns coming back NULL. The old values are not kept here:
``export_delegation`` writes them to the archive first (``delegation_export.py``), which the upgrade's pre-step calls.

It runs BEFORE ``delegation_tables``: nothing may still refer to the five tables when they are dropped, and these foreign
keys are what made every ``agent_messages`` insert fail once those tables were gone.

The table is rebuilt in place and never renamed, so the stored definition is exactly the compiled one, and a foreign-key
check that needs the rows to be momentarily absent is deferred to the end of the transaction.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution

NAME = 'delegation_columns'
MESSAGES, TURNS = 'agent_messages', 'browser_turns'
MESSAGE_OWNER, TURN_OWNER = 'inbox', 'browser'
TABLES = (MESSAGES, TURNS)
# The columns the transform takes out, per table.
COLUMNS = {MESSAGES: ('delegation_assignment_id', 'delegation_generation', 'delegation_binding_id', 'delegation_plan_revision'),
           TURNS: ('assignment_id', 'execution_generation')}
OBJECTS = frozenset()
# Changed definitions; the two indexes on the dropped columns are removed with them.
CHANGED = frozenset({('table', MESSAGES), ('table', TURNS), ('trigger', 'agent_messages_immutable_update')})
REMOVES = frozenset({('index', 'agent_messages_delegation'), ('index', 'browser_turns_assignment')})

# The definitions as they were.
OLD_MESSAGES = """CREATE TABLE "agent_messages" (
 id TEXT PRIMARY KEY,
 event_id INTEGER NOT NULL UNIQUE REFERENCES inbox_events(id),
 project_id TEXT REFERENCES projects(id),
 sender_id TEXT NOT NULL REFERENCES principals(id),
 recipient_id TEXT NOT NULL REFERENCES principals(id),
 reply_to TEXT REFERENCES agent_messages(id),
 thread_id TEXT NOT NULL REFERENCES agent_messages(id),
 body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 24000),
 created_at TEXT NOT NULL,
 summary TEXT,
 delegation_assignment_id TEXT REFERENCES operational_assignments(id),
 delegation_generation INTEGER CHECK(delegation_generation IS NULL OR delegation_generation >= 1),
 delegation_binding_id TEXT REFERENCES operational_delegation_bindings(id),
 delegation_plan_revision INTEGER CHECK(delegation_plan_revision IS NULL OR delegation_plan_revision >= 1),
 current_sender_id TEXT NOT NULL REFERENCES principals(id),
 current_recipient_id TEXT NOT NULL REFERENCES principals(id)
)"""
OLD_MESSAGES_UPDATE = """CREATE TRIGGER agent_messages_immutable_update BEFORE UPDATE ON agent_messages
WHEN NEW.id IS NOT OLD.id OR NEW.event_id IS NOT OLD.event_id OR NEW.project_id IS NOT OLD.project_id
 OR NEW.sender_id IS NOT OLD.sender_id OR NEW.recipient_id IS NOT OLD.recipient_id
 OR NEW.reply_to IS NOT OLD.reply_to OR NEW.thread_id IS NOT OLD.thread_id OR NEW.body IS NOT OLD.body
 OR NEW.created_at IS NOT OLD.created_at OR NEW.summary IS NOT OLD.summary
 OR NEW.delegation_assignment_id IS NOT OLD.delegation_assignment_id
 OR NEW.delegation_generation IS NOT OLD.delegation_generation
 OR NEW.delegation_binding_id IS NOT OLD.delegation_binding_id
 OR NEW.delegation_plan_revision IS NOT OLD.delegation_plan_revision BEGIN
 SELECT RAISE(ABORT,'Agent messages are immutable'); END"""
OLD_MESSAGES_INDEX = """CREATE INDEX agent_messages_delegation ON agent_messages(delegation_assignment_id,delegation_generation,event_id)"""
OLD_TURNS = """CREATE TABLE browser_turns (
 id TEXT PRIMARY KEY,
 browser_key TEXT NOT NULL,
 project_id TEXT REFERENCES projects(id),
 assignment_id TEXT REFERENCES operational_assignments(id),
 parent_principal_id TEXT NOT NULL REFERENCES principals(id),
 execution_generation INTEGER,
 requester_kind TEXT NOT NULL CHECK(requester_kind IN ('assignment','agent','owner')),
 requester_id TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','owning','released','blocked')),
 lease_id TEXT,
 lease_until TEXT,
 checkpoint_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(checkpoint_json)),
 last_action TEXT,
 pending_outcome_json TEXT CHECK(pending_outcome_json IS NULL OR json_valid(pending_outcome_json)),
 reason TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 released_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1), command_id TEXT, command_until TEXT,
 CHECK((state='owning' AND lease_id IS NOT NULL AND lease_until IS NOT NULL)
       OR (state<>'owning' AND lease_id IS NULL AND lease_until IS NULL))
)"""
OLD_TURNS_INDEX = """CREATE INDEX browser_turns_assignment ON browser_turns(assignment_id,state,updated_at)"""
OLD_TABLE = {MESSAGES: OLD_MESSAGES, TURNS: OLD_TURNS}


def _is_table(sql, table):
    return sql.lstrip().startswith((f'CREATE TABLE {table} (', f'CREATE TABLE "{table}" ('))


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner not in (MESSAGE_OWNER, TURN_OWNER):
        return contribution
    messages = contribution.owner == MESSAGE_OWNER
    table, old_table, index = ((MESSAGES, OLD_MESSAGES, OLD_MESSAGES_INDEX) if messages else (TURNS, OLD_TURNS, OLD_TURNS_INDEX))
    anchor = 'CREATE INDEX agent_messages_thread ' if messages else 'CREATE INDEX browser_turns_queue '
    schema, found = [], 0
    for sql in contribution.schema:
        if _is_table(sql, table):
            sql, found = old_table, found + 1
        elif messages and sql.startswith('CREATE TRIGGER agent_messages_immutable_update '):
            sql, found = OLD_MESSAGES_UPDATE, found + 1
        schema.append(sql)
        if sql.startswith(anchor):
            # The index on the dropped columns stood right after this one.
            schema.append(index)
            found += 1
    if found != (3 if messages else 2):
        raise DomainError('invalid_database', f'The {table} schema is not the one this transform follows')
    return replace(contribution, schema=tuple(schema))


def _rows(connection, table):
    return connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]


def _attached(connection, table, kind):
    return [(name, sql) for name, sql in connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type=? AND tbl_name=? AND sql IS NOT NULL ORDER BY rowid", (kind, table))]


def _rebuild(connection, table, definition, attached):
    """Replace ``table`` by ``definition`` keeping every row (rowid included) and every column the new definition has; the
    columns it lacks are dropped with their values, the ones it adds are NULL. ``attached``: the indexes and triggers to
    create on it. The table keeps its name, so what refers to it is untouched."""
    holder = f'columns_hold_{table}'
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE "{holder}" AS SELECT rowid AS hold_rowid, * FROM "{table}" ORDER BY rowid')
    kept = {row[1] for row in connection.execute(f'PRAGMA temp.table_info("{holder}")')}
    connection.execute(f'DROP TABLE "{table}"')
    connection.execute(definition)
    columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")') if row[1] in kept]
    names = ','.join(f'"{name}"' for name in columns)
    connection.execute(f'INSERT INTO "{table}"(rowid,{names}) SELECT hold_rowid,{names} FROM temp."{holder}" ORDER BY hold_rowid')
    expected = connection.execute(f'SELECT count(*) FROM temp."{holder}"').fetchone()[0]
    if _rows(connection, table) != expected:
        raise DomainError('invalid_database', f'The rebuilt {table} lost rows; no changes made')
    connection.execute(f'DROP TABLE temp."{holder}"')
    for sql in attached:
        connection.execute(sql)


def _clear(connection, table):
    """Set every row's delegation columns to NULL, with the table's triggers out of the way (the ones that refuse an update)."""
    for name, _ in _attached(connection, table, 'trigger'):
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute(f'UPDATE "{table}" SET ' + ','.join(f'"{column}"=NULL' for column in COLUMNS[table]))


def forward(connection, objects):
    """Null, then rebuild each table from the build's own definitions. The caller owns the transaction."""
    for table in TABLES:
        attached = [objects[key][1] for key in objects if objects[key][0] == table and key[0] in ('index', 'trigger')
                    and key not in REMOVES]
        # Indexes before triggers, each in the order the build creates them.
        attached.sort(key=lambda sql: 0 if sql.startswith('CREATE') and ' INDEX ' in sql.split('\n', 1)[0] else 1)
        _clear(connection, table)
        _rebuild(connection, table, objects[('table', table)][1], attached)


def backward(connection):
    """The inverse of ``forward``: the columns come back NULL, with their foreign keys, the index on them and the trigger's
    old clauses; everything else is recreated as it stands."""
    for table, index in ((MESSAGES, OLD_MESSAGES_INDEX), (TURNS, OLD_TURNS_INDEX)):
        indexes = [sql for _, sql in _attached(connection, table, 'index')]
        triggers = [OLD_MESSAGES_UPDATE if name == 'agent_messages_immutable_update' else sql
                    for name, sql in _attached(connection, table, 'trigger')]
        _rebuild(connection, table, OLD_TABLE[table], [*indexes, index, *triggers])


def held_rows(connection):
    """Reverting brings the columns back NULL, so it drops nothing."""
    return 0
