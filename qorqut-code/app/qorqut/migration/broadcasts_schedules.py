"""Migrate ``broadcasts`` scheduling state into ``schedules`` (``action_kind = 'message'``).

Forward copies every ``broadcasts`` row into ``schedules``, converts ``timing_json`` into ``when_json`` (with explicit
``timezone='UTC'`` on intervals and once schedules), materializes any ``manual_count > 0`` into pending
``broadcast_deliveries`` rows, and drops the migrated timing/status columns and ``broadcasts_due`` index from
``broadcasts``. Backward reconstructs those columns and index from ``schedules`` (restoring null timezones and legacy
``next`` fields recorded in ``legacy_ref``) and removes message rows from ``schedules`` and ``schedule_firings``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.inbox.broadcasts import _stamp
from qorqut_operations.inbox.dispatch import insert_pending_deliveries
from qorqut_operations.storage.assembly import StorageContribution

from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.schedules.schema import FIRINGS, SCHEDULES
from qorqut.schedules.timing import UNIT_SECONDS, first_slot_with_grace

NAME = 'broadcasts_schedules'
OWNER = 'inbox'
TABLE = 'broadcasts'
LEGACY_INDEX = 'broadcasts_due'

OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE), ('index', LEGACY_INDEX)})

DROPPED_COLUMNS = (
    'name', 'timing_json', 'status', 'max_occurrences',
    'occurrence_count', 'manual_count', 'next_due_at', 'revision', 'updated_at',
)

CURRENT_TABLE_DDL = """CREATE TABLE broadcasts (
 id TEXT PRIMARY KEY,
 project_id TEXT REFERENCES projects(id),
 sender_id TEXT NOT NULL REFERENCES principals(id),
 created_by TEXT NOT NULL REFERENCES principals(id),
 delivery TEXT NOT NULL CHECK(delivery IN ('inbox','input')),
 message TEXT NOT NULL CHECK(length(message) BETWEEN 1 AND 16000),
 recipients_json TEXT NOT NULL CHECK(json_valid(recipients_json)),
 created_at TEXT NOT NULL
)"""

LEGACY_TABLE_DDL = """CREATE TABLE broadcasts (
 id TEXT PRIMARY KEY,
 project_id TEXT REFERENCES projects(id),
 sender_id TEXT NOT NULL REFERENCES principals(id),
 name TEXT NOT NULL,
 created_by TEXT NOT NULL REFERENCES principals(id),
 delivery TEXT NOT NULL CHECK(delivery IN ('inbox','input')),
 message TEXT NOT NULL CHECK(length(message) BETWEEN 1 AND 16000),
 recipients_json TEXT NOT NULL CHECK(json_valid(recipients_json)),
 timing_json TEXT NOT NULL CHECK(json_valid(timing_json)),
 status TEXT NOT NULL CHECK(status IN ('active','paused','cancelled')),
 max_occurrences INTEGER CHECK(max_occurrences IS NULL OR max_occurrences > 0),
 occurrence_count INTEGER NOT NULL DEFAULT 0 CHECK(occurrence_count >= 0),
 manual_count INTEGER NOT NULL DEFAULT 0 CHECK(manual_count >= 0),
 next_due_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)"""

LEGACY_INDEX_DDL = """CREATE INDEX broadcasts_due ON broadcasts(status,next_due_at)"""

_INTERVAL_DIVISORS = (('days', 86400), ('hours', 3600), ('minutes', 60))


def _interval_parts(every_seconds) -> tuple[int, str] | None:
    if type(every_seconds) is not int or every_seconds <= 0:
        return None
    for unit, divisor in _INTERVAL_DIVISORS:
        if every_seconds % divisor == 0:
            return every_seconds // divisor, unit
    return None


def _replace(connection, definition: str) -> None:
    """Store ``definition`` for ``broadcasts`` and verify existing rows satisfy it."""
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    connection.execute('PRAGMA writable_schema=ON')
    try:
        replaced = connection.execute(
            "UPDATE sqlite_master SET sql=? WHERE type='table' AND name=?",
            (definition, TABLE),
        ).rowcount
    finally:
        connection.execute('PRAGMA writable_schema=OFF')
    if replaced != 1:
        raise DomainError('invalid_database', 'The broadcasts table definition could not be replaced; no changes made')
    connection.execute(f'PRAGMA schema_version={version + 1}')
    if connection.execute(f'PRAGMA quick_check("{TABLE}")').fetchall() != [('ok',)]:
        raise DomainError('invalid_database', 'Stored broadcasts do not satisfy the replaced definition; no changes made')


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    if contribution.schema.count(CURRENT_TABLE_DDL) != 1:
        raise DomainError('invalid_database', 'The inbox schema does not carry the expected broadcasts table')
    restored = []
    for sql in contribution.schema:
        if sql == CURRENT_TABLE_DDL:
            restored.append(LEGACY_TABLE_DDL)
            restored.append(LEGACY_INDEX_DDL)
        else:
            restored.append(sql)
    legacy_spec = replace(contribution.tables[TABLE], revision_column='revision')
    return replace(
        contribution,
        tables={**contribution.tables, TABLE: legacy_spec},
        schema=tuple(restored),
    )


def forward(connection, objects) -> None:
    """Migrate ``broadcasts`` rows into ``schedules``, materialize ``manual_count``, and drop migrated columns."""
    rows = connection.execute(
        f'SELECT id, project_id, sender_id, name, created_by, delivery, message, recipients_json, '
        f'timing_json, status, max_occurrences, occurrence_count, manual_count, next_due_at, '
        f'revision, created_at, updated_at FROM "{TABLE}" ORDER BY created_at, id'
    ).fetchall()

    now_text = _stamp(datetime.now(timezone.utc))
    for (identity, project_id, sender_id, name, created_by, delivery, message, recipients_json,
         timing_text, status, max_occurrences, occurrence_count, manual_count, next_due_at,
         revision, created_at, updated_at) in rows:
        timing = json.loads(timing_text)
        kind = timing.get('kind')
        tz_raw = timing.get('timezone')
        tz_was_null = tz_raw is None
        if kind == 'cron':
            if not isinstance(timing.get('schedule'), str) or not tz_raw:
                raise DomainError('validation_error', f'Cannot migrate broadcast {identity}: invalid cron timing')
            when = {'kind': 'cron', 'cron': timing['schedule'], 'timezone': tz_raw}
        elif kind == 'interval':
            parts = _interval_parts(timing.get('every_seconds'))
            if parts is None:
                raise DomainError(
                    'validation_error',
                    f'Cannot migrate broadcast {identity}: interval seconds {timing.get("every_seconds")!r} not divisible by 60',
                )
            every, unit = parts
            when = {'kind': 'interval', 'every': every, 'unit': unit, 'timezone': tz_raw or 'UTC'}
            if timing.get('at') is not None:
                when['at'] = timing['at']
        elif kind == 'once':
            if timing.get('at') is None:
                raise DomainError('validation_error', f'Cannot migrate broadcast {identity}: once missing at')
            when = {'kind': 'once', 'at': timing['at'], 'timezone': tz_raw or 'UTC'}
        else:
            raise DomainError('validation_error', f'Cannot migrate broadcast {identity}: unknown timing kind {kind!r}')

        if max_occurrences is not None:
            when['max_occurrences'] = max_occurrences

        exhausted = (kind == 'once' and occurrence_count > 0) or (
            max_occurrences is not None and occurrence_count >= max_occurrences
        )
        if status == 'active':
            new_status, paused_reason, next_at = 'active', None, next_due_at
        elif status == 'paused' and exhausted:
            new_status, paused_reason, next_at = 'paused', 'finished', None
        elif status == 'paused':
            new_status, paused_reason, next_at = 'paused', None, next_due_at
        elif status == 'cancelled':
            new_status, paused_reason, next_at = 'ended', None, None
        else:
            raise DomainError('validation_error', f'Cannot migrate broadcast {identity}: unknown status {status!r}')

        legacy = {'table': TABLE, 'id': identity, 'timezone_was_null': tz_was_null}
        if 'next' in timing:
            legacy['timing_next'] = timing['next']
        if next_due_at != next_at:
            legacy['next_due_at'] = next_due_at

        connection.execute(
            f'INSERT INTO "{SCHEDULES}"(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,'
            'when_json,occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,'
            'paused_by,approval_json,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                identity,
                revision,
                'global' if project_id is None else 'project',
                project_id,
                name,
                created_by,
                created_at,
                None,
                updated_at,
                canonical_bytes(when).decode('utf-8'),
                occurrence_count,
                next_at,
                None,
                'message',
                canonical_bytes({'broadcast_id': identity}).decode('utf-8'),
                new_status,
                paused_reason,
                None,
                None,
                canonical_bytes(legacy).decode('utf-8'),
            ),
        )

        if manual_count > 0 and status != 'cancelled':
            recipients = json.loads(recipients_json)
            for _ in range(manual_count):
                insert_pending_deliveries(
                    connection,
                    broadcast_id=identity,
                    sender_id=sender_id,
                    delivery=delivery,
                    message=message,
                    project_id=project_id,
                    recipients=recipients,
                    trigger='manual',
                    scheduled_at=now_text,
                    created_at=now_text,
                )

    connection.execute(
        "UPDATE broadcast_deliveries SET state='denied', detail='scheduled terminal input was removed', finished_at=? "
        "WHERE state='pending' AND json_extract(payload_json, '$.delivery')='input'", (now_text,))

    _close_removed_cards(connection)
    connection.execute(f'DROP INDEX {LEGACY_INDEX}')
    for column in DROPPED_COLUMNS:
        connection.execute(f'ALTER TABLE "{TABLE}" DROP COLUMN {column}')
    _replace(connection, objects[('table', TABLE)][1])


LEGACY_REBUILD_DDL = LEGACY_TABLE_DDL.replace('CREATE TABLE broadcasts (', 'CREATE TABLE broadcasts_legacy (', 1)


def _next_slot_text(when: dict, timing: dict) -> str | None:
    """Next slot for an active row that has none, using the schedules timing helpers."""
    helper_when = dict(when)
    if timing.get('at') is not None:
        helper_when['at'] = timing['at']
    if helper_when.get('kind') == 'cron' and not helper_when.get('timezone'):
        helper_when['timezone'] = 'UTC'
    decision = first_slot_with_grace(helper_when, datetime.now(timezone.utc), timedelta(0))
    if decision.next_at is None:
        return helper_when['at'] if helper_when.get('kind') == 'once' else None
    return _stamp(decision.next_at)


def backward(connection) -> None:
    """Restore the legacy ``broadcasts`` table/index from ``schedules`` and remove message rows."""
    connection.execute(LEGACY_REBUILD_DDL)

    rows = connection.execute(
        f'SELECT s.id, b.project_id, b.sender_id, s.name, b.created_by, b.delivery, b.message, b.recipients_json, '
        f'b.created_at, s.updated_at, s.when_json, s.occurrence_count, s.next_at, s.revision, s.status, s.legacy_ref, s.last_slot '
        f'FROM "{SCHEDULES}" s JOIN "{TABLE}" b ON b.id = s.id '
        "WHERE s.action_kind='message' ORDER BY s.created_at, s.id"
    ).fetchall()

    for (identity, project_id, sender_id, name, created_by, delivery, message, recipients_json,
         created_at, updated_at, when_text, occurrence_count, next_at, revision, status, legacy_text, last_slot) in rows:
        when = json.loads(when_text)
        legacy = json.loads(legacy_text) if legacy_text else {}
        kind = when.get('kind')
        tz_was_null = legacy.get('timezone_was_null') is True if legacy else (kind in ('interval', 'once') and when.get('timezone') == 'UTC')
        if kind == 'cron':
            timing = {'kind': 'cron', 'schedule': when['cron']}
            if not tz_was_null and when.get('timezone') is not None:
                timing['timezone'] = when['timezone']
        elif kind == 'interval':
            every = when.get('every')
            unit = when.get('unit')
            if type(every) is not int or every < 1 or unit not in UNIT_SECONDS:
                raise DomainError('validation_error', f'Cannot revert message schedule {identity}: invalid interval {when!r}')
            timing = {'kind': 'interval', 'every_seconds': every * UNIT_SECONDS[unit]}
            anchor = when.get('at') or last_slot or next_at
            if anchor is None:
                # No anchor anywhere: the old dispatcher reads timing["at"], so give it one.
                anchor = _stamp(datetime.now(timezone.utc))
            timing['at'] = anchor
            if not tz_was_null and when.get('timezone') is not None:
                timing['timezone'] = when['timezone']
        elif kind == 'once':
            timing = {'kind': 'once', 'at': when['at']}
            if not tz_was_null and when.get('timezone') is not None:
                timing['timezone'] = when['timezone']
        else:
            raise DomainError('validation_error', f'Cannot revert message schedule {identity}: unknown kind {kind!r}')

        if 'timing_next' in legacy:
            timing['next'] = legacy['timing_next']
        elif next_at is not None:
            timing['next'] = next_at
        elif kind in ('interval', 'once') and when.get('at') is not None:
            timing['next'] = when['at']

        old_status = 'cancelled' if status == 'ended' else status
        restored_next_due_at = legacy['next_due_at'] if 'next_due_at' in legacy else next_at
        if restored_next_due_at is None and status == 'active' and 'next_due_at' not in legacy:
            restored_next_due_at = _next_slot_text(when, timing)
        connection.execute(
            'INSERT INTO broadcasts_legacy(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,'
            'timing_json,status,max_occurrences,occurrence_count,manual_count,next_due_at,revision,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)',
            (
                identity,
                project_id,
                sender_id,
                name,
                created_by,
                delivery,
                message,
                recipients_json,
                canonical_bytes(timing).decode('utf-8'),
                old_status,
                when.get('max_occurrences'),
                occurrence_count,
                restored_next_due_at,
                revision,
                created_at,
                updated_at,
            ),
        )

    connection.execute(f'DROP TABLE "{TABLE}"')
    connection.execute(f'ALTER TABLE broadcasts_legacy RENAME TO "{TABLE}"')
    _replace(connection, LEGACY_TABLE_DDL)
    connection.execute(LEGACY_INDEX_DDL)
    connection.execute(
        f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT id FROM "{SCHEDULES}" WHERE action_kind=\'message\')'
    )
    connection.execute(f'DELETE FROM "{SCHEDULES}" WHERE action_kind=\'message\'')


def held_rows(connection) -> int:
    """Count message schedules whose timing or missing payload cannot round-trip back to ``broadcasts``."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" s '
        "WHERE s.action_kind='message' AND json_extract(s.action_ref_json,'$.reminder_id') IS NULL AND ("
        f"NOT EXISTS (SELECT 1 FROM \"{TABLE}\" b WHERE b.id = s.id) "
        "OR json_extract(s.when_json,'$.kind') NOT IN ('cron','interval','once') "
        "OR (json_extract(s.when_json,'$.kind')='interval' "
        "AND json_extract(s.when_json,'$.unit') NOT IN ('minutes','hours','days')))"
    ).fetchone()[0]
