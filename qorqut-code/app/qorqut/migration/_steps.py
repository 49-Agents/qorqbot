"""What the schema transforms share. The caller owns the transaction of every function here."""
from dataclasses import replace
import re

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.assembly import StorageContribution
from qorqut.schedules.schema import SCHEDULES


def key(sql):
    """The ``(type, name)`` a CREATE statement defines, None for any other statement."""
    found = re.match(r'CREATE (?:UNIQUE )?(TABLE|INDEX|TRIGGER) (\w+)', sql.strip())
    return found and (found[1].lower(), found[2])


def keys(schema):
    return tuple(filter(None, map(key, schema)))


def owned(contribution, owner):
    return type(contribution) is StorageContribution and contribution.owner == owner


def without(contribution, owner, order):
    """The contribution of ``owner`` without the objects named in ``order``, whatever their definitions."""
    if not owned(contribution, owner):
        return contribution
    left = lambda mapping: {name: value for name, value in mapping.items() if ('table', name) not in order}
    return replace(contribution, tables=left(contribution.tables), immutable_fields=left(contribution.immutable_fields),
                   schema=tuple(sql for sql in contribution.schema if key(sql) not in order))


def swapped(contribution, owner, swaps, problem):
    """``swaps`` maps a statement the schema of ``owner`` must hold exactly once to the statements that stood in its place."""
    if not owned(contribution, owner):
        return contribution
    if any(contribution.schema.count(sql) != 1 for sql in swaps):
        raise DomainError('invalid_database', problem)
    return replace(contribution, schema=tuple(old for sql in contribution.schema for old in swaps.get(sql, (sql,))))


def with_earlier(contribution, owner, table, earlier):
    if not owned(contribution, owner):
        return contribution
    return replace(contribution, schema=tuple(earlier(sql) if defines(sql, table) else sql for sql in contribution.schema))


def with_inserted(contribution, prefix, definitions, specs):
    """``definitions`` go ahead of the first statement that starts with ``prefix``."""
    schema = list(contribution.schema)
    place = next(index for index, sql in enumerate(schema) if sql.startswith(prefix))
    schema[place:place] = definitions
    return replace(contribution, tables={**contribution.tables, **specs}, schema=tuple(schema))


def defines(sql, table):
    return sql.lstrip().startswith(f'CREATE TABLE {table} (')


def reended(definition, ending, earlier, problem, once=None):
    """``definition`` with ``ending`` replaced by ``earlier``; ``once`` (default ``ending``) must occur exactly once."""
    if not definition.endswith(ending) or definition.count(once or ending) != 1:
        raise DomainError('invalid_database', problem)
    return definition[:-len(ending)] + earlier


def count(connection, tables):
    return sum(connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in tables)


def create(connection, objects, order):
    for item in order:
        connection.execute(objects[item][1])


def drop(connection, order):
    for kind, name in order:
        connection.execute(f'DROP {kind.upper()} "{name}"')


def adding(owner, order, *, whole=True, held=None, drops=None):
    """``(strip, forward, backward, held_rows)`` of a step that adds the objects of ``order`` to ``owner``, or with ``whole``
    the contribution itself. ``held`` is the one table whose rows count, quoted or not as its statement has it (default all
    tables, quoted), ``drops`` what goes (default the tables, newest first)."""
    tables = [item for item in order if item[0] == 'table']

    def strip(contribution):
        if whole:
            return None if owned(contribution, owner) else contribution
        return without(contribution, owner, order)

    def forward(connection, objects):
        create(connection, objects, order)

    def backward(connection):
        drop(connection, drops or tables[::-1])

    def held_rows(connection):
        if held:
            return connection.execute(f'SELECT count(*) FROM {held}').fetchone()[0]
        return count(connection, [name for _, name in tables])
    return strip, forward, backward, held_rows


def stored(connection, table):
    return connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]


def store(connection, table, definition, label):
    """Make ``definition`` the stored one of ``table`` without touching its rows, then check that they satisfy it."""
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        changed = connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?", (definition, table)).rowcount
    finally:
        connection.execute('PRAGMA writable_schema=OFF')    # while ON, SQLite tolerates a definition it cannot parse
    if changed != 1:
        raise DomainError('invalid_database', f'The {label} table definition could not be replaced; no changes made')
    connection.execute(f'PRAGMA schema_version={version + 1}')      # makes every connection parse the schema again
    if connection.execute(f'PRAGMA quick_check("{table}")').fetchall() != [('ok',)]:
        verb = 'does' if label == 'attention' else 'do'
        raise DomainError('invalid_database', f'Stored {label} {verb} not satisfy the replaced definition; no changes made')


def add_columns(connection, table, columns):
    for column in columns:
        connection.execute(f'ALTER TABLE {table} ADD COLUMN {column}')


def drop_columns(connection, table, columns, earlier, label):
    for column in reversed(columns):
        connection.execute(f'ALTER TABLE {table} DROP COLUMN {column.split()[0]}')
    store(connection, table, earlier, label)


def widening(owner, table, columns, label, earlier):
    """``(strip, forward, backward, held_rows)`` of a step that adds ``columns`` to ``table`` of ``owner``. ``earlier`` gives the
    definition from before the step. A row with a value in any of the columns is held.
    Pass a lambda for ``earlier`` where callers may replace the function on its module."""
    def strip(contribution):
        return with_earlier(contribution, owner, table, earlier)

    def forward(connection, objects):
        add_columns(connection, table, columns)
        store(connection, table, objects[('table', table)][1], label)

    def backward(connection):
        drop_columns(connection, table, columns, earlier(stored(connection, table)), label)

    def held_rows(connection):
        where = ' OR '.join(f'{column.split()[0]} IS NOT NULL' for column in columns)
        return connection.execute(f'SELECT count(*) FROM {table} WHERE {where}').fetchone()[0]
    return strip, forward, backward, held_rows


def rebuild(connection, table, definition, columns, select, *, joins='', taken=None, extras=()):
    """Replace ``table`` by ``definition`` holding ``select`` of the old rows, then run ``extras``. Foreign keys are left to
    the check at the end of the upgrade."""
    names = ', '.join(columns)
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE {table}_copy AS SELECT {select} FROM "{table}" {joins}')
    connection.execute(f'DROP TABLE "{table}"')
    connection.execute(definition)
    connection.execute(f'INSERT INTO "{table}"({names}) SELECT {taken or names} FROM {table}_copy')
    connection.execute(f'DROP TABLE {table}_copy')
    for sql in extras:
        connection.execute(sql)


def text(value):
    return canonical_bytes(value).decode('utf-8')


def add_schedule(connection, values, marks=','.join('?' * 20)):
    connection.execute(
        f'INSERT INTO "{SCHEDULES}"(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,when_json,'
        'occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,paused_by,approval_json,legacy_ref) '
        f'VALUES({marks})', values)
