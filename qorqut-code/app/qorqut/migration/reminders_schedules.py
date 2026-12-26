from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.specs import TableSpec
from qorqut.agents.roles import LEARNING_APPLIER_ROLE, WATCHER_ROLE
from qorqut.migration._upgrade_archive import rows, tables
from qorqut.migration._steps import add_schedule, rebuild, swapped, text
from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.reminders import timing
from qorqut.schedules.schema import FIRINGS, SCHEDULES

NAME = 'reminders_schedules'
TABLE = 'reminders'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE), ('index', 'reminders_due'), ('index', 'reminders_recipient')})
_SHARED = """project_id TEXT REFERENCES projects(id),
        creator_id TEXT NOT NULL REFERENCES principals(id),
        authority_principal_id TEXT NOT NULL REFERENCES principals(id),
        recipient_id TEXT NOT NULL REFERENCES principals(id),
        text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 240),
        linked_item_json TEXT CHECK(linked_item_json IS NULL OR (json_valid(linked_item_json) AND json_type(linked_item_json)='object')),
        time_critical INTEGER NOT NULL DEFAULT 0 CHECK(time_critical IN (0,1)),"""
_GENERATION = 'generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),'
_TABLE = f"""CREATE TABLE reminders (
        id TEXT PRIMARY KEY,
        {_SHARED}
        {_GENERATION}
        due_at TEXT, current_occurrence_id TEXT, defer_until TEXT,
        created_at TEXT NOT NULL
    )"""
_OLD_TABLE = f"""CREATE TABLE reminders (
        id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
        {_SHARED}
        schedule TEXT, timezone TEXT,
        state TEXT NOT NULL CHECK(state IN ('scheduled','due','dismissed','cancelled')),
        {_GENERATION}
        next_at TEXT, snoozed_until TEXT, due_at TEXT, current_occurrence_id TEXT, defer_until TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        CHECK((schedule IS NULL) = (timezone IS NULL)),
        CHECK((state = 'due') = (current_occurrence_id IS NOT NULL))
    )"""
_RECIPIENT_INDEX = 'CREATE INDEX reminders_recipient ON reminders(recipient_id, project_id)'
_OLD_INDEXES = ("CREATE INDEX reminders_due ON reminders(next_at, id) WHERE next_at IS NOT NULL AND state IN ('scheduled','due')",
                'CREATE INDEX reminders_recipient ON reminders(recipient_id, state, project_id)')
_NO_DELETE = "CREATE TRIGGER reminders_no_delete BEFORE DELETE ON reminders BEGIN SELECT RAISE(ABORT,'Reminders are retained'); END"
_OLD_COLUMNS = ('id', 'revision', 'project_id', 'creator_id', 'authority_principal_id', 'recipient_id', 'text', 'linked_item_json',
                'time_critical', 'schedule', 'timezone', 'state', 'generation', 'next_at', 'snoozed_until', 'due_at',
                'current_occurrence_id', 'defer_until', 'created_at', 'updated_at')
_MOVED = ('revision', 'schedule', 'timezone', 'state', 'next_at', 'snoozed_until', 'updated_at')
_KEPT = tuple(column for column in _OLD_COLUMNS if column not in _MOVED)
_IS_REMINDER = "json_extract(s.action_ref_json,'$.reminder_id') IS NOT NULL"
_ENDED_HERE = "json_extract(s.legacy_ref,'$.ended_by') IS NOT NULL"     # ended by ``_end_unreceivable``
_CRON = "json_extract(s.when_json,'$.kind')='cron'"
_ONCE = "json_extract(s.when_json,'$.kind')='once'"


def strip(contribution):
    earlier = swapped(contribution, 'host-reminders',
                      {_TABLE: (_OLD_TABLE, _OLD_INDEXES[0]), _RECIPIENT_INDEX: (_OLD_INDEXES[1],)},
                      'The reminders schema does not carry the expected reminders table')
    if earlier is contribution:
        return contribution
    return replace(earlier, tables={**earlier.tables, TABLE: TableSpec(('id',), 'project_id')})


def _now():
    return datetime.now(timezone.utc)


def _owner(connection):
    return (connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone() or (None,))[0]


def _imported(connection, row, owner, now):
    """The reminder for a queued outbox row, None when its creator may not have one: the creator has to be the owner or an
    active agent, and the project that its source key names has to exist."""
    space, _, identity = (row['source_key'] or '').partition('/')
    project = space.removeprefix('project:') if space.startswith('project:') else None
    if not identity or owner is None or (project is None and space != 'global'):
        return None
    try:
        words = str(json.loads(row['payload_json']).get('text') or '').strip()[:240]
    except (ValueError, AttributeError):
        return None
    creator = row['agent_id']
    kind = connection.execute('SELECT kind FROM principals WHERE id=? AND active=1', (creator,)).fetchone()
    if not words or kind is None or (kind[0] != 'agent' and creator != owner):
        return None
    if project is not None and not connection.execute('SELECT 1 FROM projects WHERE id=?', (project,)).fetchone():
        return None
    return {**dict.fromkeys(_OLD_COLUMNS), 'id': identity, 'revision': 1, 'project_id': project, 'creator_id': creator,
            'authority_principal_id': creator, 'recipient_id': owner, 'text': words, 'state': 'scheduled', 'generation': 1,
            'time_critical': int(row['chat_name'] == 'urgent'), 'next_at': row['next_attempt_at'] or now,
            'created_at': row['created_at'] or now, 'updated_at': now}


def _admit_legacy_outbox(connection) -> None:
    """Every queued owner reminder of the Telegram outbox is cancelled, so that it is never sent twice; one that no reminder
    stands for yet is imported first when its creator still may have it."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_outbox'").fetchone():
        return
    columns = {row[1] for row in connection.execute('PRAGMA table_info(telegram_outbox)')}
    importable = {'source_key', 'payload_json', 'next_attempt_at', 'agent_id', 'chat_name', 'created_at'} <= columns
    queued = rows(connection, "SELECT * FROM telegram_outbox WHERE source_kind='owner_reminder' AND state='queued'")
    owner = _owner(connection) if 'installation' in tables(connection) else None
    now = timing.stamp(_now())
    migrated = 'reminder_migrated', 'Reminder is delivered by the shared reminder service'
    for row in queued:
        key = row['source_key'].partition('/')[2] if importable and row['source_key'] else None
        if connection.execute(f'SELECT 1 FROM "{TABLE}" WHERE id IN (?, ?)', (row['id'], key)).fetchone():
            outcome = migrated
        elif not importable:
            outcome = 'legacy_reminder_removed', 'The legacy owner reminder store was removed before this was sent'
        elif values := _imported(connection, row, owner, now):
            connection.execute(f'INSERT INTO "{TABLE}"({", ".join(values)}) VALUES({", ".join("?" * len(values))})',
                               tuple(values.values()))
            outcome = migrated
        else:
            outcome = 'permission_revoked', 'Reminder creator is no longer authorized'
        connection.execute("UPDATE telegram_outbox SET state='cancelled', error_code=?, error_message=?, revision=revision+1 WHERE id=?",
                           (*outcome, row['id']))


def forward(connection, objects) -> None:
    _admit_legacy_outbox(connection)
    reminders = rows(connection, 'SELECT id, revision, project_id, creator_id, recipient_id, text, schedule, timezone, state, next_at, '
                                 f'snoozed_until, due_at, created_at, updated_at, (SELECT count(*) FROM reminder_occurrences o WHERE o.reminder_id = reminders.id) '
                                 f'FROM "{TABLE}" ORDER BY created_at, id')
    owner = _owner(connection)
    for row in reminders:
        identity, state, project = row['id'], row['state'], row['project_id']
        legacy = {'table': TABLE, 'id': identity, 'state': state}
        status, reason, next_at, last_slot = 'active', None, row['next_at'], None
        if state in ('dismissed', 'cancelled'):
            status, next_at = 'ended', None
            legacy.update(next_at=row['next_at'], snoozed_until=row['snoozed_until'])
        elif state == 'due' and not row['schedule']:
            status, reason, next_at, last_slot = 'paused', 'finished', None, row['due_at']
        if row['schedule']:
            when = {'kind': 'cron', 'cron': row['schedule'], 'timezone': row['timezone']}
        else:
            at = row['next_at'] or row['snoozed_until'] or row['due_at'] or row['created_at']
            when = {'kind': 'once', 'at': at, 'timezone': 'UTC'}
        target = 'owner' if row['recipient_id'] == owner else 'agent'
        add_schedule(connection, (
            identity, row['revision'], 'global' if project is None else 'project', project, row['text'][:100], row['creator_id'],
            row['created_at'], None, row['updated_at'], text(when), [*row.values()][-1], next_at, last_slot, 'message',
            text({'reminder_id': identity, 'target': target}), status, reason, None, None, text(legacy)))
    _end_unreceivable(connection)
    _close_removed_cards(connection)
    rebuild(connection, TABLE, objects[('table', TABLE)][1], _KEPT, ', '.join(f'reminders.{column}' for column in _KEPT),
            extras=[objects[key][1] for key in (('index', 'reminders_recipient'), ('trigger', 'reminders_no_delete'))])
    # The old table allows no 'due' reminder without its occurrence, so the rows let go of it only here.
    connection.execute(f'UPDATE "{TABLE}" SET current_occurrence_id=NULL, defer_until=NULL WHERE id IN '
                       f'(SELECT s.id FROM "{SCHEDULES}" s WHERE s.status=\'ended\' AND {_ENDED_HERE})')


def _end_unreceivable(connection):
    """End the browser-cleanup reminders of the two roles that receive none; ``legacy_ref`` keeps what ``backward`` needs."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_cleanup_enrollments'").fetchone():
        return
    now = timing.stamp(_now())
    for identity, legacy, next_at, snoozed_until, occurrence, defer_until in connection.execute(
            'SELECT s.id, s.legacy_ref, r.next_at, r.snoozed_until, r.current_occurrence_id, r.defer_until '
            f'FROM "{SCHEDULES}" s JOIN "{TABLE}" r ON r.id=s.id '
            'JOIN browser_cleanup_enrollments e ON e.reminder_id=s.id AND e.agent_id=r.recipient_id '
            "JOIN agent_profiles a ON a.agent_id=r.recipient_id WHERE s.status!='ended' "
            "AND json_extract(a.profile_json,'$.role.id') IN (?, ?)", (WATCHER_ROLE, LEARNING_APPLIER_ROLE)).fetchall():
        reopen = bool(occurrence) and bool(connection.execute(
            "UPDATE reminder_occurrences SET closed_at=?, close_reason='cancelled' WHERE id=? AND close_reason IS NULL",
            (now, occurrence)).rowcount)
        legacy = {**json.loads(legacy), 'ended_by': 'recipient receives no reminders', 'next_at': next_at,
                  'snoozed_until': snoozed_until, 'occurrence_id': occurrence, 'defer_until': defer_until, 'reopen': reopen}
        connection.execute(f'UPDATE "{SCHEDULES}" SET status=\'ended\', next_at=NULL, paused_reason=NULL, legacy_ref=? WHERE id=?',
                           (text(legacy), identity))


def _restore_unreceivable(connection):
    ended = connection.execute(
        "SELECT s.id, json_extract(s.legacy_ref,'$.occurrence_id'), json_extract(s.legacy_ref,'$.defer_until'), "
        f'json_extract(s.legacy_ref,\'$.reopen\') FROM "{SCHEDULES}" s WHERE s.status=\'ended\' AND {_ENDED_HERE} '
        f'AND {_IS_REMINDER}').fetchall()
    if not ended:
        return
    # This trigger refuses any change of a closed occurrence.
    trigger = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='reminder_occurrences_close_once'").fetchone()
    if trigger:
        connection.execute('DROP TRIGGER reminder_occurrences_close_once')
    for identity, occurrence, defer_until, reopen in ended:
        if occurrence and reopen:
            connection.execute("UPDATE reminder_occurrences SET closed_at=NULL, close_reason=NULL WHERE id=? AND close_reason='cancelled'",
                               (occurrence,))
        connection.execute(f'UPDATE "{TABLE}" SET current_occurrence_id=?, defer_until=? WHERE id=?', (occurrence, defer_until, identity))
    if trigger:
        connection.execute(trigger[0])


def _fill_next(connection):
    """The old service never fires a repeating reminder without a next time; one with an unreadable cron stays without."""
    now = _now()
    for identity, when in connection.execute(
            f'SELECT s.id, s.when_json FROM "{SCHEDULES}" s WHERE {_IS_REMINDER} AND s.status != \'ended\' AND s.next_at IS NULL '
            f'AND {_CRON}').fetchall():
        try:
            when = json.loads(when)
            slot = timing.first_slot_after(when['cron'], when['timezone'], now)
        except (ValueError, KeyError, DomainError):
            continue
        connection.execute(f'UPDATE "{SCHEDULES}" SET next_at=? WHERE id=?', (timing.stamp(slot), identity))


def backward(connection) -> None:
    _fill_next(connection)
    _restore_unreceivable(connection)
    # The old model has no open occurrence on an ended reminder.
    connection.execute(
        f'UPDATE reminder_occurrences SET closed_at=COALESCE((SELECT s.updated_at FROM "{SCHEDULES}" s WHERE s.id=reminder_id), '
        "created_at), close_reason='cancelled' WHERE close_reason IS NULL AND reminder_id IN "
        f'(SELECT s.id FROM "{SCHEDULES}" s WHERE s.status=\'ended\' AND NOT ({_ENDED_HERE}) AND {_IS_REMINDER})')
    legacy = lambda field: f"json_extract(s.legacy_ref,'$.{field}')"
    last_close = ('(SELECT o.close_reason FROM reminder_occurrences o WHERE o.reminder_id=reminders.id '
                  'ORDER BY o.created_at DESC, o.id DESC LIMIT 1)')
    moved = {
        'revision': 's.revision',
        'schedule': f"CASE WHEN {_CRON} THEN json_extract(s.when_json,'$.cron') END",
        'timezone': f"CASE WHEN {_CRON} THEN json_extract(s.when_json,'$.timezone') END",
        'state': f"CASE WHEN s.status='ended' THEN CASE WHEN {_ENDED_HERE} THEN {legacy('state')} "
                 f"WHEN {legacy('state')} IN ('dismissed','cancelled') THEN {legacy('state')} "
                 f"WHEN {last_close}='dismissed' THEN 'dismissed' ELSE 'cancelled' END "
                 "WHEN reminders.current_occurrence_id IS NOT NULL THEN 'due' ELSE 'scheduled' END",
        'next_at': f"CASE WHEN s.status='ended' THEN {legacy('next_at')} "
                   f'WHEN reminders.current_occurrence_id IS NOT NULL AND {_ONCE} THEN NULL '
                   f"ELSE COALESCE(s.next_at, CASE WHEN {_ONCE} THEN json_extract(s.when_json,'$.at') END) END",
        'snoozed_until': f"CASE WHEN s.status='ended' THEN {legacy('snoozed_until')} "
                         f"WHEN reminders.current_occurrence_id IS NULL AND {last_close}='snoozed' THEN s.next_at END",
        'current_occurrence_id': f"CASE WHEN s.status='ended' AND {legacy('ended_by')} IS NULL THEN NULL "
                                 'ELSE reminders.current_occurrence_id END',
        'updated_at': 's.updated_at'}
    select = ', '.join(f'{moved[column]} AS {column}' if column in moved else f'reminders.{column}' for column in _OLD_COLUMNS)
    rebuild(connection, TABLE, _OLD_TABLE, _OLD_COLUMNS, select, joins=f'JOIN "{SCHEDULES}" s ON s.id = reminders.id',
            extras=(*_OLD_INDEXES, _NO_DELETE))
    connection.execute(f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT s.id FROM "{SCHEDULES}" s WHERE {_IS_REMINDER})')
    connection.execute(f'DELETE FROM "{SCHEDULES}" WHERE json_extract(action_ref_json,\'$.reminder_id\') IS NOT NULL')


def held_rows(connection) -> int:
    """The reminder schedules without a reminder, with another kind of time, or paused by a person."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" s WHERE {_IS_REMINDER} AND (NOT EXISTS (SELECT 1 FROM "{TABLE}" r WHERE r.id = s.id) '
        "OR json_extract(s.when_json,'$.kind') NOT IN ('cron','once') "
        "OR (s.status = 'paused' AND s.paused_reason IS NOT 'finished'))").fetchone()[0]
