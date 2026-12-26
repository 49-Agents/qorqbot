from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut.migration import _steps

NAME = 'delegation_columns'
COLUMNS = {'agent_messages': ('delegation_assignment_id', 'delegation_generation', 'delegation_binding_id', 'delegation_plan_revision'),
           'browser_turns': ('assignment_id', 'execution_generation')}
OBJECTS = frozenset()
_UPDATE = ('trigger', 'agent_messages_immutable_update')
CHANGED = frozenset({*(('table', table) for table in COLUMNS), _UPDATE})
_OLD_TABLES = {'agent_messages': """CREATE TABLE "agent_messages" (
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
)""", 'browser_turns': """CREATE TABLE browser_turns (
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
)"""}
_OLD_UPDATE = """CREATE TRIGGER agent_messages_immutable_update BEFORE UPDATE ON agent_messages
WHEN NEW.id IS NOT OLD.id OR NEW.event_id IS NOT OLD.event_id OR NEW.project_id IS NOT OLD.project_id
 OR NEW.sender_id IS NOT OLD.sender_id OR NEW.recipient_id IS NOT OLD.recipient_id
 OR NEW.reply_to IS NOT OLD.reply_to OR NEW.thread_id IS NOT OLD.thread_id OR NEW.body IS NOT OLD.body
 OR NEW.created_at IS NOT OLD.created_at OR NEW.summary IS NOT OLD.summary
 OR NEW.delegation_assignment_id IS NOT OLD.delegation_assignment_id
 OR NEW.delegation_generation IS NOT OLD.delegation_generation
 OR NEW.delegation_binding_id IS NOT OLD.delegation_binding_id
 OR NEW.delegation_plan_revision IS NOT OLD.delegation_plan_revision BEGIN
 SELECT RAISE(ABORT,'Agent messages are immutable'); END"""
_OLD_INDEXES = {
    'agent_messages': 'CREATE INDEX agent_messages_delegation ON agent_messages(delegation_assignment_id,delegation_generation,event_id)',
    'browser_turns': 'CREATE INDEX browser_turns_assignment ON browser_turns(assignment_id,state,updated_at)'}
REMOVES = frozenset(_steps.keys(_OLD_INDEXES.values()))


def strip(contribution):
    if _steps.owned(contribution, 'inbox'):
        table, neighbour, parts = 'agent_messages', 'agent_messages_thread', 3
    elif _steps.owned(contribution, 'browser'):
        table, neighbour, parts = 'browser_turns', 'browser_turns_queue', 2
    else:
        return contribution
    schema, found = [], 0
    for sql in contribution.schema:
        before = None
        if sql.lstrip().startswith((f'CREATE TABLE {table} (', f'CREATE TABLE "{table}" (')):
            before = [_OLD_TABLES[table]]
        elif table == 'agent_messages' and sql.startswith(f'CREATE TRIGGER {_UPDATE[1]} '):
            before = [_OLD_UPDATE]
        elif sql.startswith(f'CREATE INDEX {neighbour} '):
            before = [sql, _OLD_INDEXES[table]]
        found += before is not None
        schema += before or [sql]
    if found != parts:
        raise DomainError('invalid_database', f'The {table} schema is not the one this transform follows')
    return replace(contribution, schema=tuple(schema))


def _attached(connection, table, kind):
    return connection.execute('SELECT name, sql FROM sqlite_master WHERE type=? AND tbl_name=? AND sql IS NOT NULL ORDER BY rowid',
                              (kind, table)).fetchall()


def _rebuild(connection, table, definition, attached):
    """Replace ``table`` by ``definition`` with every row and rowid: values of columns it lacks are lost, new columns are NULL.
    ``attached`` are the statements for its indexes and triggers. It is never renamed, so references to it stay."""
    hold = f'columns_hold_{table}'
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE "{hold}" AS SELECT rowid AS hold_rowid, * FROM "{table}" ORDER BY rowid')
    held = {column[1] for column in connection.execute(f'PRAGMA temp.table_info("{hold}")')}
    _steps.drop(connection, [('table', table)])
    connection.execute(definition)
    names = ','.join(f'"{column[1]}"' for column in connection.execute(f'PRAGMA table_info("{table}")') if column[1] in held)
    connection.execute(f'INSERT INTO "{table}"(rowid,{names}) SELECT hold_rowid,{names} FROM temp."{hold}" ORDER BY hold_rowid')
    held_count = connection.execute(f'SELECT count(*) FROM temp."{hold}"').fetchone()[0]
    if _steps.count(connection, [table]) != held_count:
        raise DomainError('invalid_database', f'The rebuilt {table} lost rows; no changes made')
    connection.execute(f'DROP TABLE temp."{hold}"')
    for sql in attached:
        connection.execute(sql)


def forward(connection, objects):
    for table, columns in COLUMNS.items():
        # The triggers refuse an update, so they go first; the rebuild brings them back.
        _steps.drop(connection, [('trigger', name) for name, _ in _attached(connection, table, 'trigger')])
        connection.execute(f'UPDATE "{table}" SET ' + ','.join(f'"{column}"=NULL' for column in columns))
        attached = [value[1] for kind in ('index', 'trigger') for key, value in objects.items()
                    if key[0] == kind and value[0] == table and key not in REMOVES]
        _rebuild(connection, table, objects[('table', table)][1], attached)


def backward(connection):
    for table, definition in _OLD_TABLES.items():
        indexes = [sql for _, sql in _attached(connection, table, 'index')]
        triggers = [_OLD_UPDATE if name == _UPDATE[1] else sql for name, sql in _attached(connection, table, 'trigger')]
        _rebuild(connection, table, definition, [*indexes, _OLD_INDEXES[table], *triggers])


def held_rows(connection):
    return 0
