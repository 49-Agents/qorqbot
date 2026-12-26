from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.inbox.broadcasts import _stamp
from qorqut_operations.inbox.dispatch import insert_pending_deliveries
from qorqut.migration._steps import add_schedule, drop, store, swapped, text
from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.schedules.schema import FIRINGS, SCHEDULES
from qorqut.schedules.timing import UNIT_SECONDS, first_slot_with_grace

NAME = 'broadcasts_schedules'
TABLE = 'broadcasts'
LEGACY_INDEX = 'broadcasts_due'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE), ('index', LEGACY_INDEX)})
_DROPPED = ('name', 'timing_json', 'status', 'max_occurrences', 'occurrence_count', 'manual_count', 'next_due_at', 'revision',
            'updated_at')
_OLD_TABLE = """CREATE TABLE broadcasts (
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
_OLD_INDEX = 'CREATE INDEX broadcasts_due ON broadcasts(status,next_due_at)'
_TABLE = '\n'.join(line for line in _OLD_TABLE.split('\n') if line.split()[0] not in _DROPPED).replace(',\n)', '\n)')


def strip(contribution):
    earlier = swapped(contribution, 'inbox', {_TABLE: (_OLD_TABLE, _OLD_INDEX)},
                      'The inbox schema does not carry the expected broadcasts table')
    if earlier is contribution:
        return contribution
    return replace(earlier, tables={**earlier.tables, TABLE: replace(earlier.tables[TABLE], revision_column='revision')})


def _now():
    return datetime.now(timezone.utc)


def _when(timing):
    """The new form of a stored timing; a ValueError says what is wrong with it."""
    kind, zone, at = timing.get('kind'), timing.get('timezone'), timing.get('at')
    if kind == 'cron':
        if not isinstance(timing.get('schedule'), str) or not zone:
            raise ValueError('invalid cron timing')
        return {'kind': 'cron', 'cron': timing['schedule'], 'timezone': zone}
    if kind == 'interval':
        seconds = timing.get('every_seconds')
        if type(seconds) is int and seconds > 0:
            for unit in ('days', 'hours', 'minutes'):
                every, rest = divmod(seconds, UNIT_SECONDS[unit])
                if not rest:
                    return {'kind': 'interval', 'every': every, 'unit': unit, 'timezone': zone or 'UTC',
                            **({} if at is None else {'at': at})}
        raise ValueError(f'interval seconds {seconds!r} not divisible by 60')
    if kind == 'once':
        if at is None:
            raise ValueError('once missing at')
        return {'kind': 'once', 'at': at, 'timezone': zone or 'UTC'}
    raise ValueError(f'unknown timing kind {kind!r}')


def _state(status, finished, due):
    """``(status, paused_reason, next_at)`` of the schedule."""
    if status == 'cancelled':
        return 'ended', None, None
    if status == 'paused' and finished:
        return 'paused', 'finished', None
    if status in ('active', 'paused'):
        return status, None, due
    raise ValueError(f'unknown status {status!r}')


def forward(connection, objects) -> None:
    now = _stamp(_now())
    for (identity, project, sender, name, creator, delivery, message, recipients, timing, old_status, limit, occurrences, manual, due,
         revision, created, updated) in connection.execute(
            'SELECT id, project_id, sender_id, name, created_by, delivery, message, recipients_json, timing_json, status, '
            'max_occurrences, occurrence_count, manual_count, next_due_at, revision, created_at, updated_at '
            f'FROM "{TABLE}" ORDER BY created_at, id').fetchall():
        timing = json.loads(timing)
        try:
            when = _when(timing)
            finished = (when['kind'] == 'once' and occurrences > 0) or (limit is not None and occurrences >= limit)
            status, reason, next_at = _state(old_status, finished, due)
        except ValueError as error:
            raise DomainError('validation_error', f'Cannot migrate broadcast {identity}: {error}') from None
        if limit is not None:
            when['max_occurrences'] = limit
        legacy = {'table': TABLE, 'id': identity, 'timezone_was_null': timing.get('timezone') is None}
        if 'next' in timing:
            legacy['timing_next'] = timing['next']
        if due != next_at:
            legacy['next_due_at'] = due
        add_schedule(connection, (
            identity, revision, 'global' if project is None else 'project', project, name, creator, created, None, updated, text(when),
            occurrences, next_at, None, 'message', text({'broadcast_id': identity}), status, reason, None, None, text(legacy)))
        for _ in range(manual if old_status != 'cancelled' else 0):
            insert_pending_deliveries(
                connection, broadcast_id=identity, sender_id=sender, delivery=delivery, message=message, project_id=project,
                recipients=json.loads(recipients), trigger='manual', scheduled_at=now, created_at=now)
    connection.execute("UPDATE broadcast_deliveries SET state='denied', detail='scheduled terminal input was removed', finished_at=? "
                       "WHERE state='pending' AND json_extract(payload_json, '$.delivery')='input'", (now,))
    _close_removed_cards(connection)
    connection.execute(f'DROP INDEX {LEGACY_INDEX}')
    for column in _DROPPED:
        connection.execute(f'ALTER TABLE "{TABLE}" DROP COLUMN {column}')
    store(connection, TABLE, objects[('table', TABLE)][1], 'broadcasts')


def _timing(when, legacy, last_slot, next_at):
    """The old timing of a message schedule; a ValueError says what is wrong with it."""
    kind = when.get('kind')
    if kind == 'cron':
        timing = {'schedule': when['cron']}
    elif kind == 'interval':
        every, unit = when.get('every'), when.get('unit')
        if type(every) is not int or every < 1 or unit not in UNIT_SECONDS:
            raise ValueError(f'invalid interval {when!r}')
        # The old dispatcher always reads the anchor ``at`` of an interval.
        timing = {'every_seconds': every * UNIT_SECONDS[unit], 'at': when.get('at') or last_slot or next_at or _stamp(_now())}
    elif kind == 'once':
        timing = {'at': when['at']}
    else:
        raise ValueError(f'unknown kind {kind!r}')
    timing['kind'] = kind
    zone = when.get('timezone')
    filled = legacy.get('timezone_was_null') is True if legacy else kind != 'cron' and zone == 'UTC'
    if zone is not None and not filled:
        timing['timezone'] = zone
    if 'timing_next' in legacy:
        timing['next'] = legacy['timing_next']
    elif next_at is not None:
        timing['next'] = next_at
    elif kind != 'cron' and when.get('at') is not None:
        timing['next'] = when['at']
    return timing


def _next_due(when, timing):
    when = dict(when)
    if when['kind'] == 'cron':
        when['timezone'] = when.get('timezone') or 'UTC'
    if timing.get('at') is not None:
        when['at'] = timing['at']
    slot = first_slot_with_grace(when, _now(), timedelta(0)).next_at
    if slot is not None:
        return _stamp(slot)
    return when['at'] if when['kind'] == 'once' else None


def backward(connection) -> None:
    connection.execute(_OLD_TABLE.replace('broadcasts', 'broadcasts_legacy', 1))
    for (identity, project, sender, name, creator, delivery, message, recipients, created, updated, when, occurrences, next_at,
         revision, status, legacy, last_slot) in connection.execute(
            'SELECT s.id, b.project_id, b.sender_id, s.name, b.created_by, b.delivery, b.message, b.recipients_json, b.created_at, '
            's.updated_at, s.when_json, s.occurrence_count, s.next_at, s.revision, s.status, s.legacy_ref, s.last_slot '
            f'FROM "{SCHEDULES}" s JOIN "{TABLE}" b ON b.id = s.id WHERE s.action_kind=\'message\' ORDER BY s.created_at, s.id').fetchall():
        when, legacy = json.loads(when), json.loads(legacy) if legacy else {}
        try:
            timing = _timing(when, legacy, last_slot, next_at)
        except ValueError as error:
            raise DomainError('validation_error', f'Cannot revert message schedule {identity}: {error}') from None
        due = legacy.get('next_due_at', next_at)
        if due is None and status == 'active' and 'next_due_at' not in legacy:
            due = _next_due(when, timing)
        connection.execute(
            'INSERT INTO broadcasts_legacy(id,project_id,sender_id,name,created_by,delivery,message,recipients_json,timing_json,status,'
            'max_occurrences,occurrence_count,manual_count,next_due_at,revision,created_at,updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)',
            (identity, project, sender, name, creator, delivery, message, recipients, text(timing),
             'cancelled' if status == 'ended' else status, when.get('max_occurrences'), occurrences, due, revision, created, updated))
    drop(connection, [('table', TABLE)])
    connection.execute(f'ALTER TABLE broadcasts_legacy RENAME TO "{TABLE}"')
    store(connection, TABLE, _OLD_TABLE, 'broadcasts')
    connection.execute(_OLD_INDEX)
    connection.execute(f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT id FROM "{SCHEDULES}" WHERE action_kind=\'message\')')
    connection.execute(f'DELETE FROM "{SCHEDULES}" WHERE action_kind=\'message\'')


def held_rows(connection) -> int:
    """The message schedules, reminders aside, without a broadcast or with a timing it cannot have."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" s WHERE s.action_kind=\'message\' '
        "AND json_extract(s.action_ref_json,'$.reminder_id') IS NULL "
        f'AND (NOT EXISTS (SELECT 1 FROM "{TABLE}" b WHERE b.id = s.id) '
        "OR json_extract(s.when_json,'$.kind') NOT IN ('cron','interval','once') OR (json_extract(s.when_json,'$.kind')='interval' "
        "AND json_extract(s.when_json,'$.unit') NOT IN ('minutes','hours','days')))").fetchone()[0]
