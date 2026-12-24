"""The class of an observation and the Trace events that show it: a table and two columns for the experience store.

Every observation of the Learning Applier's queue now says what kind of problem it is: ``class_id`` names a row of the new
table ``experience_classes``, and ``events_json`` lists the ids of the Trace events that show the problem. This step makes
the table with its six first classes (``SEED_CLASSES``) and adds the two columns to ``experience_observations``. An earlier
observation takes the class of its ``kind`` where the kind maps to one (``owner_complaint``, ``agent_failure`` and
``tool_problem``; ``KIND_CLASSES``); every other earlier observation has no class. No earlier observation has events.

This transform is a step of the ordered upgrade and has no command of its own:

    python -m qorqut.migration.upgrade inspect|apply|revert --instance-root ROOT

It adds the table ``experience_classes`` and its unique label index, and changes the stored definition of
``experience_observations`` (and adds the index on its ``class_id``). The two columns are added with ``ALTER TABLE``, which
leaves every stored row as it was, and the stored definition is then replaced with this build's own compiled one, which
differs from what SQLite wrote only in layout. Reverting drops the columns and the table and restores the earlier
definition. The rows this transform holds are the classes the Learning Applier added, the observations whose class is not the
one their kind gives and the observations that carry events: the ordered upgrade refuses to revert while any exist unless
told to discard them. The seeded classes and the classes the upgrade itself gave to earlier observations come back by
applying the step again, so they are not held.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.experience.schema import (CLASSES, CLASSES_STATEMENTS, KIND_CLASSES, OBSERVATION_COLUMNS, OBSERVATIONS,
                                      OBSERVATIONS_TAIL, OWNER, SEED_CLASSES, SEED_ROWS)

NAME = 'observation_classes'
CLASSES_INDEX, OBSERVATIONS_INDEX = 'experience_classes_label', 'experience_observations_class'
OBJECTS = frozenset({('table', CLASSES), ('index', CLASSES_INDEX), ('index', OBSERVATIONS_INDEX)})
# The one object whose definition differs between the states on either side of this transform.
CHANGED = frozenset({('table', OBSERVATIONS)})
# The table is the earlier one once these columns, which end its definition, are taken off.
ENDING = OBSERVATIONS_TAIL + '\n)'


def _earlier(definition):
    """The observations table definition as it stood before this transform."""
    if not definition.endswith(ENDING) or definition.count(OBSERVATION_COLUMNS[0]) != 1:
        raise DomainError('invalid_database', 'The observations table does not carry the class and the events')
    return definition[:-len(ENDING)] + '\n)'


def _is_table(sql):
    return sql.lstrip().startswith(f'CREATE TABLE {OBSERVATIONS} (')


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution, tables={name: spec for name, spec in contribution.tables.items() if name != CLASSES},
                   schema=tuple(_earlier(sql) if _is_table(sql) else sql for sql in contribution.schema
                                if sql not in CLASSES_STATEMENTS))


def _replace(connection, definition):
    """Store ``definition`` for the observations table and have SQLite read it. The caller owns the transaction."""
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        replaced = connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
                                      (definition, OBSERVATIONS)).rowcount
    finally:
        # Off before the schema is read again: while it is on, SQLite tolerates a definition it cannot parse.
        connection.execute('PRAGMA writable_schema=OFF')
    if replaced != 1:
        raise DomainError('invalid_database', 'The observations table definition could not be replaced; no changes made')
    # A new schema version makes this connection, and any opened later, parse the stored definition again.
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{OBSERVATIONS}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored observations do not satisfy the replaced definition; no changes made')


def forward(connection, objects):
    """Make the table with its classes, add the two columns and give earlier observations the class of their kind. The caller
    owns the transaction."""
    connection.execute(objects[('table', CLASSES)][1])
    connection.execute(objects[('index', CLASSES_INDEX)][1])
    for statement in SEED_ROWS:
        connection.execute(statement)
    for column in OBSERVATION_COLUMNS:
        connection.execute(f'ALTER TABLE {OBSERVATIONS} ADD COLUMN {column}')
    for kind, slug in KIND_CLASSES.items():
        connection.execute(f'UPDATE {OBSERVATIONS} SET class_id=(SELECT id FROM {CLASSES} WHERE slug=?) WHERE kind=?', (slug, kind))
    _replace(connection, objects[('table', OBSERVATIONS)][1])
    connection.execute(objects[('index', OBSERVATIONS_INDEX)][1])


def backward(connection):
    """The inverse of ``forward``: the classes and events go with their table and columns. The caller owns the transaction
    and decides whether they may go."""
    stored = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (OBSERVATIONS,)).fetchone()[0]
    earlier = _earlier(stored)
    connection.execute(f'DROP INDEX {OBSERVATIONS_INDEX}')
    for column in reversed(OBSERVATION_COLUMNS):
        connection.execute(f'ALTER TABLE {OBSERVATIONS} DROP COLUMN {column.split()[0]}')
    _replace(connection, earlier)
    connection.execute(f'DROP TABLE "{CLASSES}"')


def held_rows(connection):
    """How many classes and observations carry what ``backward`` would lose and ``forward`` would not make again."""
    seeded = [slug for slug, _, _ in SEED_CLASSES]
    marks = ', '.join('?' for _ in seeded)
    mapped = ' '.join(f"WHEN '{kind}' THEN '{slug}'" for kind, slug in KIND_CLASSES.items())
    classes = connection.execute(f'SELECT count(*) FROM {CLASSES} WHERE id NOT IN ({marks})', seeded).fetchone()[0]
    observations = connection.execute(
        f"SELECT count(*) FROM {OBSERVATIONS} WHERE json_array_length(events_json)>0 OR "
        f"coalesce(class_id,'')<>coalesce(CASE kind {mapped} END,'')").fetchone()[0]
    return classes + observations
