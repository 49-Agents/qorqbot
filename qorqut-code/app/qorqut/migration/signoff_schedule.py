"""Scheduled work: a run time on ``signoffs`` and the queue reads that serve it.

A Signoff may carry the time its approved work runs. ``run_at`` is UTC ISO text; it is outside the approved payload and
the store changes it only while the row is ``pending`` (the trigger below). Waiting is an ``approved`` row whose
``run_at`` is still in the future, so no new state is added. See ``qorqut_operations.signoffs.service``.

This transform is a step of the ordered upgrade and has no command of its own:

    python -m qorqut.migration.upgrade inspect|apply|revert --instance-root ROOT

It adds the nullable column with ``ALTER TABLE``, which leaves every stored row as it was (no proposal made before this
step waits for a time), adds the trigger that keeps the time editable only while pending, replaces the approved-work
queue index so it carries the run time, and adds the index the two schedule sweeps read. The stored definition of
``signoffs`` is then replaced with this build's own compiled one. Reverting drops the column, the trigger and the new
index and restores the earlier queue index. Waiting proposals are the rows this transform holds: the ordered upgrade
refuses to revert while any exist unless told to discard them.
"""
from __future__ import annotations

from dataclasses import replace

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import CORE_OWNER, StorageContribution
from qorqut_operations.storage.queue_indexes import OWNER as QUEUE_OWNER

NAME = 'signoff_schedule'
TABLE = 'signoffs'
TRIGGER = 'signoffs_schedule_pending_only'
QUEUE_INDEX = 'signoffs_approved_queue'
SCHEDULED_INDEX = 'signoffs_scheduled_run'
COLUMN = 'run_at TEXT'
INBOX_OWNER = 'inbox'
# The three Signoff capture triggers carry the run time to the event finalizer and the history feed.
CAPTURES = ('inbox_capture_signoffs_insert', 'inbox_capture_signoffs_update', 'inbox_capture_signoffs_delete')
OBJECTS = frozenset({('trigger', TRIGGER), ('index', SCHEDULED_INDEX)})
# The table gains the column and the trigger; the approved-work queue index gains the run time; the three capture
# triggers name it.
CHANGED = frozenset({('table', TABLE), ('index', QUEUE_INDEX), *(( 'trigger', name) for name in CAPTURES)})
EARLIER_END = '    request_key TEXT,\n    CHECK ('
CURRENT_END = '    request_key TEXT,\n    run_at TEXT,\n    CHECK ('
CURRENT_QUEUE = f"""CREATE INDEX {QUEUE_INDEX} ON signoffs(run_at,updated_sequence,id)
WHERE state='approved'"""
EARLIER_QUEUE = f"""CREATE INDEX {QUEUE_INDEX} ON signoffs(updated_sequence,id)
WHERE state='approved'"""
TRIGGER_SQL = f"""CREATE TRIGGER {TRIGGER} BEFORE UPDATE OF run_at ON signoffs
WHEN OLD.run_at IS NOT NEW.run_at AND OLD.state <> 'pending'
BEGIN SELECT RAISE(ABORT, 'signoff run time may change only while pending'); END"""


def _earlier(definition):
    """The table definition as it stood before this transform."""
    if definition.count(CURRENT_END) != 1:
        raise DomainError('invalid_database', 'The signoffs table does not carry the scheduled run time')
    return definition.replace(CURRENT_END, EARLIER_END)


def _is_table(sql):
    return sql.lstrip().startswith(f'CREATE TABLE "{TABLE}" (')


def _capture(sql):
    """The Signoff capture trigger name of ``sql``, or None for any other statement."""
    if not sql.startswith('CREATE TRIGGER '):
        return None
    name = sql[len('CREATE TRIGGER '):].split(' ', 1)[0]
    return name if name in CAPTURES else None


def _earlier_capture(sql):
    """A Signoff capture trigger as it stood before this transform: it does not name the run time."""
    earlier = sql
    for side in ('NEW', 'OLD'):
        earlier = earlier.replace(f",'run_at',{side}.run_at", '')
    if "'run_at'" in earlier:
        raise DomainError('invalid_database', 'A Signoff capture trigger names the run time more than once')
    return earlier


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution:
        return contribution
    if contribution.owner == CORE_OWNER:
        if TRIGGER_SQL not in contribution.schema or contribution.schema.count(TRIGGER_SQL) != 1:
            raise DomainError('invalid_database', 'The core schema does not carry the pending-only run time trigger')
        return replace(contribution, schema=tuple(
            _earlier(sql) if _is_table(sql) else sql for sql in contribution.schema if sql != TRIGGER_SQL))
    if contribution.owner == INBOX_OWNER:
        found = [_capture(sql) for sql in contribution.schema if _capture(sql)]
        if sorted(found) != sorted(CAPTURES):
            raise DomainError('invalid_database', 'The inbox schema does not carry the three Signoff capture triggers')
        return replace(contribution, schema=tuple(
            _earlier_capture(sql) if _capture(sql) else sql for sql in contribution.schema))
    if contribution.owner == QUEUE_OWNER:
        if contribution.schema.count(CURRENT_QUEUE) != 1:
            raise DomainError('invalid_database', 'The queue schema does not carry the scheduled approved-work index')
        earlier = [sql for sql in contribution.schema if not sql.lstrip().startswith(f'CREATE INDEX {SCHEDULED_INDEX} ')]
        if len(earlier) != len(contribution.schema) - 1:
            raise DomainError('invalid_database', 'The queue schema does not carry the scheduled run index')
        return replace(contribution, schema=tuple(
            EARLIER_QUEUE if sql == CURRENT_QUEUE else sql for sql in earlier))
    return contribution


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
        raise DomainError('invalid_database', 'The signoffs table definition could not be replaced; no changes made')
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{TABLE}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored proposals do not satisfy the replaced definition; no changes made')


def forward(connection, objects):
    """Add the column, the trigger, the queue reads and the run time in the capture triggers. The caller owns the
    transaction."""
    connection.execute(f'ALTER TABLE {TABLE} ADD COLUMN {COLUMN}')
    _replace(connection, objects[('table', TABLE)][1])
    connection.execute(objects[('trigger', TRIGGER)][1])
    for name in CAPTURES:
        connection.execute(f'DROP TRIGGER {name}')
        connection.execute(objects[('trigger', name)][1])
    connection.execute(f'DROP INDEX {QUEUE_INDEX}')
    connection.execute(objects[('index', QUEUE_INDEX)][1])
    connection.execute(objects[('index', SCHEDULED_INDEX)][1])


def backward(connection):
    """The inverse of ``forward``. The caller owns the transaction and decides whether the waiting rows may go."""
    stored = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()[0]
    earlier = _earlier(stored)
    connection.execute(f'DROP TRIGGER {TRIGGER}')
    for name in CAPTURES:
        stored_capture = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                                            (name,)).fetchone()[0]
        connection.execute(f'DROP TRIGGER {name}')
        connection.execute(_earlier_capture(stored_capture))
    connection.execute(f'DROP INDEX {SCHEDULED_INDEX}')
    connection.execute(f'DROP INDEX {QUEUE_INDEX}')
    connection.execute(EARLIER_QUEUE)
    connection.execute(f'ALTER TABLE {TABLE} DROP COLUMN run_at')
    _replace(connection, earlier)


def held_rows(connection):
    """How many Signoffs wait for a run time that ``backward`` would drop."""
    return connection.execute(f'SELECT count(*) FROM {TABLE} WHERE run_at IS NOT NULL').fetchone()[0]