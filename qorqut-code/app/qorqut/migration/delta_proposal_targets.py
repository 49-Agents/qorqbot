"""The target of a delta proposal: two columns on ``agentic_delta_proposals``.

Every delta proposal of the Learning Applier now says where its change lands. ``target_kind`` is ``core`` (Qorqbot itself),
``plugin`` or ``extension``; ``target_name`` is the plugin's or extension's id, and none for ``core``. A proposal filed
before this step has neither.

This transform is a step of the ordered upgrade and has no command of its own:

    python -m qorqut.migration.upgrade inspect|apply|revert --instance-root ROOT

It adds no object: it changes the stored definition of ``agentic_delta_proposals``. The two nullable columns are added
with ``ALTER TABLE``, which leaves every stored row as it was (no earlier proposal has a target, and none is filled in),
and the stored definition is then replaced with this build's own compiled one, which differs from what SQLite wrote only
in layout. Reverting drops the two columns and restores the earlier definition. The targets are the rows this transform
holds: the ordered upgrade refuses to revert while any exist unless told to discard them.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.experience.schema import OWNER, PROPOSALS

NAME = 'delta_proposal_targets'
TABLE = PROPOSALS
OBJECTS = frozenset()
# The one object whose definition differs between the states on either side of this transform.
CHANGED = frozenset({('table', TABLE)})
COLUMNS = ("target_kind TEXT CHECK(target_kind IS NULL OR target_kind IN ('core','plugin','extension'))",
           "target_name TEXT CHECK(CASE WHEN target_name IS NULL THEN coalesce(target_kind,'core')='core' ELSE "
           "length(target_name) BETWEEN 1 AND 100 AND coalesce(target_kind IN ('plugin','extension'),0) END)")
# The columns follow the last one the table had; the table's own constraint stays after them.
BEFORE = ' updated_at TEXT NOT NULL,\n'
ADDED = ''.join(f' {column},\n' for column in COLUMNS)


def _earlier(definition):
    """The table definition as it stood before this transform."""
    if definition.count(BEFORE + ADDED) != 1:
        raise DomainError('invalid_database', 'The delta proposals table does not carry the proposal target')
    return definition.replace(BEFORE + ADDED, BEFORE)


def _is_table(sql):
    return sql.lstrip().startswith(f'CREATE TABLE {TABLE} (')


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    return replace(contribution, schema=tuple(_earlier(sql) if _is_table(sql) else sql for sql in contribution.schema))


def _replace(connection, definition):
    """Store ``definition`` for the table and have SQLite read it. The caller owns the transaction."""
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        replaced = connection.execute("UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
                                      (definition, TABLE)).rowcount
    finally:
        # Off before the schema is read again: while it is on, SQLite tolerates a definition it cannot parse.
        connection.execute('PRAGMA writable_schema=OFF')
    if replaced != 1:
        raise DomainError('invalid_database', 'The delta proposals table definition could not be replaced; no changes made')
    # A new schema version makes this connection, and any opened later, parse the stored definition again.
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{TABLE}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored delta proposals do not satisfy the replaced definition; no changes made')


def forward(connection, objects):
    """Add the two columns, then store the compiled definition. The caller owns the transaction."""
    for column in COLUMNS:
        connection.execute(f'ALTER TABLE {TABLE} ADD COLUMN {column}')
    _replace(connection, objects[('table', TABLE)][1])


def backward(connection):
    """The inverse of ``forward``: the targets go with their columns. The caller owns the transaction and decides whether
    they may go. The name's own constraint reads the kind, so the name goes first."""
    stored = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()[0]
    earlier = _earlier(stored)
    for column in reversed(COLUMNS):
        connection.execute(f'ALTER TABLE {TABLE} DROP COLUMN {column.split()[0]}')
    _replace(connection, earlier)


def held_rows(connection):
    """How many proposals carry a target that ``backward`` would drop."""
    return connection.execute(f'SELECT count(*) FROM {TABLE} WHERE target_kind IS NOT NULL OR target_name IS NOT NULL').fetchone()[0]
