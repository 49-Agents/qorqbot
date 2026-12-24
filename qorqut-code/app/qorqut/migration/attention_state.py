"""Add the focus revision and the last reminded board key to attention state."""
from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.composition.attention import ATTENTION_COLUMNS, ATTENTION_TAIL

NAME = 'attention_state'
TABLE = 'agent_attention'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE)})
ENDING = ATTENTION_TAIL + '\n    )'


def _earlier(definition):
    if not definition.endswith(ENDING) or definition.count(ATTENTION_COLUMNS[0]) != 1:
        raise DomainError('invalid_database', 'The attention table does not carry the focus revision and reminded key')
    return definition[:-len(ENDING)] + '\n    )'


def strip(contribution):
    if type(contribution) is not StorageContribution or contribution.owner != 'ordubashy-attention':
        return contribution
    return replace(contribution, schema=tuple(_earlier(sql) if sql.lstrip().startswith(f'CREATE TABLE {TABLE} (')
                                               else sql for sql in contribution.schema))


def _replace(connection, definition):
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        changed = connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
                                     (definition, TABLE)).rowcount
    finally:
        connection.execute('PRAGMA writable_schema=OFF')
    if changed != 1:
        raise DomainError('invalid_database', 'The attention table definition could not be replaced; no changes made')
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{TABLE}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored attention does not satisfy the replaced definition; no changes made')


def forward(connection, objects):
    for column in ATTENTION_COLUMNS:
        connection.execute(f'ALTER TABLE {TABLE} ADD COLUMN {column}')
    _replace(connection, objects[('table', TABLE)][1])


def backward(connection):
    stored = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()[0]
    earlier = _earlier(stored)
    for column in reversed(ATTENTION_COLUMNS):
        connection.execute(f'ALTER TABLE {TABLE} DROP COLUMN {column.split()[0]}')
    _replace(connection, earlier)


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM {TABLE} WHERE focus_revision<>0 OR board_reminded_key IS NOT NULL').fetchone()[0]
