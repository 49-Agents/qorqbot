"""Migrate reminder timing and status into ``schedules`` (``action_kind = 'message'``, ``action_ref_json.reminder_id``).

Forward admits any still-queued legacy ``owner_reminder`` Telegram outbox rows (the hook that did it is gone), then gives every
``reminders`` row a ``schedules`` row with the SAME id and rebuilds ``reminders`` without the columns the engine now owns
(``schedule``, ``timezone``, ``next_at``, ``state``, ``snoozed_until``, ``updated_at``, ``revision``), the ``state`` CHECKs and
the ``reminders_due`` index. No occurrence is created, closed or touched: an open occurrence stays open and is not claimed
again, because the engine only fires a kept ``next_at``. Backward rebuilds the columns from ``schedules`` and removes the
reminder schedules and their firings.

Status mapping (old state -> schedule):
  scheduled, once        active, next_at = old next_at (the snooze time when snoozed)
  scheduled, recurring   active, next_at = old next_at
  due, once              paused / finished, open occurrence kept (snooze re-activates it, dismiss ends it)
  due, recurring         active, next_at = old next_at (the next slot), open occurrence kept
  dismissed, cancelled   ended

Then the browser-cleanup reminders (rows of ``browser_cleanup_enrollments``) of the Watcher and the Learning Applier, roles that
receive no reminders, are ended with the reason "recipient receives no reminders" and their open occurrence is closed
``cancelled``. ``legacy_ref`` keeps what backward needs to give them back exactly (``ended_by``, the former state, times,
occurrence and ``defer_until``).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import sqlite3

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.agents.roles import LEARNING_APPLIER_ROLE, WATCHER_ROLE
from qorqut.reminders import timing
from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.schedules.schema import FIRINGS, SCHEDULES

NAME = 'reminders_schedules'
OWNER = 'host-reminders'
TABLE = 'reminders'
DUE_INDEX = 'reminders_due'
RECIPIENT_INDEX = 'reminders_recipient'
NO_DELETE = 'reminders_no_delete'

OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE), ('index', DUE_INDEX), ('index', RECIPIENT_INDEX)})

CURRENT_TABLE_DDL = """CREATE TABLE reminders (
        id TEXT PRIMARY KEY,
        project_id TEXT REFERENCES projects(id),
        creator_id TEXT NOT NULL REFERENCES principals(id),
        authority_principal_id TEXT NOT NULL REFERENCES principals(id),
        recipient_id TEXT NOT NULL REFERENCES principals(id),
        text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 240),
        linked_item_json TEXT CHECK(linked_item_json IS NULL OR (json_valid(linked_item_json) AND json_type(linked_item_json)='object')),
        time_critical INTEGER NOT NULL DEFAULT 0 CHECK(time_critical IN (0,1)),
        generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),
        due_at TEXT, current_occurrence_id TEXT, defer_until TEXT,
        created_at TEXT NOT NULL
    )"""
CURRENT_RECIPIENT_INDEX = "CREATE INDEX reminders_recipient ON reminders(recipient_id, project_id)"

LEGACY_TABLE_DDL = """CREATE TABLE reminders (
        id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
        project_id TEXT REFERENCES projects(id),
        creator_id TEXT NOT NULL REFERENCES principals(id),
        authority_principal_id TEXT NOT NULL REFERENCES principals(id),
        recipient_id TEXT NOT NULL REFERENCES principals(id),
        text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 240),
        linked_item_json TEXT CHECK(linked_item_json IS NULL OR (json_valid(linked_item_json) AND json_type(linked_item_json)='object')),
        time_critical INTEGER NOT NULL DEFAULT 0 CHECK(time_critical IN (0,1)),
        schedule TEXT, timezone TEXT,
        state TEXT NOT NULL CHECK(state IN ('scheduled','due','dismissed','cancelled')),
        generation INTEGER NOT NULL DEFAULT 1 CHECK(generation >= 1),
        next_at TEXT, snoozed_until TEXT, due_at TEXT, current_occurrence_id TEXT, defer_until TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        CHECK((schedule IS NULL) = (timezone IS NULL)),
        CHECK((state = 'due') = (current_occurrence_id IS NOT NULL))
    )"""
LEGACY_DUE_INDEX = "CREATE INDEX reminders_due ON reminders(next_at, id) WHERE next_at IS NOT NULL AND state IN ('scheduled','due')"
LEGACY_RECIPIENT_INDEX = "CREATE INDEX reminders_recipient ON reminders(recipient_id, state, project_id)"
NO_DELETE_DDL = "CREATE TRIGGER reminders_no_delete BEFORE DELETE ON reminders BEGIN SELECT RAISE(ABORT,'Reminders are retained'); END"

KEPT = ('id', 'project_id', 'creator_id', 'authority_principal_id', 'recipient_id', 'text', 'linked_item_json', 'time_critical',
        'generation', 'due_at', 'current_occurrence_id', 'defer_until', 'created_at')
LEGACY_NEW_COLUMNS = ('revision', 'schedule', 'timezone', 'state', 'next_at', 'snoozed_until', 'updated_at')
NO_RECEIVE_REASON = 'recipient receives no reminders'
NO_RECEIVE_ROLES = (WATCHER_ROLE, LEARNING_APPLIER_ROLE)
ENDED_BY = "json_extract(s.legacy_ref,'$.ended_by') IS NOT NULL"
REMINDER_WHERE = "json_extract(s.action_ref_json,'$.reminder_id') IS NOT NULL"


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != OWNER:
        return contribution
    if contribution.schema.count(CURRENT_TABLE_DDL) != 1 or contribution.schema.count(CURRENT_RECIPIENT_INDEX) != 1:
        raise DomainError('invalid_database', 'The reminders schema does not carry the expected reminders table')
    restored = []
    for sql in contribution.schema:
        if sql == CURRENT_TABLE_DDL:
            restored += [LEGACY_TABLE_DDL, LEGACY_DUE_INDEX]
        elif sql == CURRENT_RECIPIENT_INDEX:
            restored.append(LEGACY_RECIPIENT_INDEX)
        else:
            restored.append(sql)
    legacy_spec = TableSpec(('id',), 'project_id')
    return replace(contribution, tables={**contribution.tables, TABLE: legacy_spec}, schema=tuple(restored))


IMPORT_COLUMNS = {'source_key', 'payload_json', 'next_attempt_at', 'agent_id', 'chat_name', 'created_at'}


def _legacy_row(connection, row, owner, now):
    """The legacy ``reminders`` values for a queued ``owner_reminder`` outbox row that the removed hook would have admitted, or
    None when it would have closed it. The hook's rule: the row's own reminder already exists -> cancel (the service delivers it);
    else the creator must still be an active principal who may manage owner reminders (the owner or an agent), in the project
    (if any) that its source key names. Offline the policy decision itself cannot be asked; an active owner or agent stands for it."""
    namespace, _, identity = (row['source_key'] or '').partition('/')
    project = namespace.removeprefix('project:') if namespace.startswith('project:') else None
    if not identity or (namespace != 'global' and project is None) or owner is None:
        return None
    try:
        text = str(json.loads(row['payload_json']).get('text') or '').strip()[:240]
    except (ValueError, AttributeError):
        return None
    creator = connection.execute("SELECT kind FROM principals WHERE id=? AND active=1", (row['agent_id'],)).fetchone()
    if not text or creator is None or (creator[0] != 'agent' and row['agent_id'] != owner):
        return None
    if project is not None and connection.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone() is None:
        return None
    return {'id': identity, 'revision': 1, 'project_id': project, 'creator_id': row['agent_id'],
            'authority_principal_id': row['agent_id'], 'recipient_id': owner, 'text': text, 'linked_item_json': None,
            'time_critical': int(row['chat_name'] == 'urgent'), 'schedule': None, 'timezone': None, 'state': 'scheduled',
            'generation': 1, 'next_at': row['next_attempt_at'] or now, 'snoozed_until': None, 'due_at': None,
            'current_occurrence_id': None, 'defer_until': None, 'created_at': row['created_at'] or now, 'updated_at': now}


def _admit_legacy_outbox(connection) -> None:
    """The Telegram ``owner_reminder`` admit hook is removed: do here what it did for every row it would still admit (a ``queued``
    one; a sent, failed, dispatching or uncertain row was already past admission). A row whose reminder exists is delivered by
    the reminder service and is cancelled so it never sends twice. A row with no reminder is imported as a one-off owner reminder
    (its text, its time, urgent chat = time critical) when the hook would have let it through, then cancelled; one the hook would
    have closed is cancelled as before."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_outbox'").fetchone() is None:
        return
    columns = {row[1] for row in connection.execute('PRAGMA table_info(telegram_outbox)')}
    can_import = IMPORT_COLUMNS <= columns
    was = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute("SELECT * FROM telegram_outbox WHERE source_kind='owner_reminder' AND state='queued'").fetchall()
        has = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        owner = connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone() if 'installation' in has else None
        owner = owner[0] if owner else None
        now = timing.stamp(datetime.now(timezone.utc))
        for row in rows:
            code, message = ('legacy_reminder_removed', 'The legacy owner reminder store was removed before this was sent')
            keyed = row['source_key'].partition('/')[2] if can_import and row['source_key'] else None
            exists = connection.execute(f'SELECT 1 FROM "{TABLE}" WHERE id IN (?, ?)', (row['id'], keyed)).fetchone() is not None
            if exists:
                code, message = 'reminder_migrated', 'Reminder is delivered by the shared reminder service'
            elif can_import:
                values = _legacy_row(connection, row, owner, now)
                if values is None:
                    code, message = 'permission_revoked', 'Reminder creator is no longer authorized'
                else:
                    connection.execute(f'INSERT INTO "{TABLE}"({", ".join(values)}) VALUES({", ".join("?" * len(values))})',
                                       tuple(values.values()))
                    code, message = 'reminder_migrated', 'Reminder is delivered by the shared reminder service'
            connection.execute("UPDATE telegram_outbox SET state='cancelled', error_code=?, error_message=?, revision=revision+1 WHERE id=?",
                               (code, message, row['id']))
    finally:
        connection.row_factory = was


def forward(connection, objects) -> None:
    """Give every reminder a schedule, then drop the engine-owned columns from ``reminders``."""
    _admit_legacy_outbox(connection)
    rows = connection.execute(
        f'SELECT id, revision, project_id, creator_id, recipient_id, text, schedule, timezone, state, next_at, snoozed_until, '
        f'due_at, created_at, updated_at, (SELECT count(*) FROM reminder_occurrences o WHERE o.reminder_id = reminders.id) '
        f'FROM "{TABLE}" ORDER BY created_at, id').fetchall()
    owner = connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    owner = owner[0] if owner else None
    for (identity, revision, project_id, creator_id, recipient_id, text, schedule, timezone, state, next_at, snoozed_until,
         due_at, created_at, updated_at, occurrences) in rows:
        if schedule:
            when = {'kind': 'cron', 'cron': schedule, 'timezone': timezone}
        else:
            at = next_at or snoozed_until or due_at or created_at
            when = {'kind': 'once', 'at': at, 'timezone': 'UTC'}
        last_slot = None
        if state in ('dismissed', 'cancelled'):
            status, reason, new_next = 'ended', None, None
        elif state == 'due' and not schedule:
            status, reason, new_next, last_slot = 'paused', 'finished', None, due_at
        else:
            status, reason, new_next = 'active', None, next_at
        legacy = {'table': TABLE, 'id': identity, 'state': state}
        if status == 'ended':
            legacy.update(next_at=next_at, snoozed_until=snoozed_until)
        connection.execute(
            f'INSERT INTO "{SCHEDULES}"(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,'
            'when_json,occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,'
            'paused_by,approval_json,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, revision, 'global' if project_id is None else 'project', project_id, text[:100], creator_id, created_at,
             None, updated_at, canonical_bytes(when).decode('utf-8'), occurrences, new_next, last_slot, 'message',
             canonical_bytes({'reminder_id': identity, 'target': 'owner' if recipient_id == owner else 'agent'}).decode('utf-8'),
             status, reason, None, None, canonical_bytes(legacy).decode('utf-8')))
    _end_no_receive(connection)
    _close_removed_cards(connection)
    _rebuild(connection, KEPT, objects[('table', TABLE)][1], [objects[('index', RECIPIENT_INDEX)][1], objects[('trigger', NO_DELETE)][1]])
    # The legacy table ties ``current_occurrence_id`` to ``state='due'``, so the payload lets go of it only in the new table.
    connection.execute(f'UPDATE "{TABLE}" SET current_occurrence_id=NULL, defer_until=NULL WHERE id IN '
                       f'(SELECT s.id FROM "{SCHEDULES}" s WHERE s.status=\'ended\' AND {ENDED_BY})')


def _end_no_receive(connection) -> None:
    """End every live browser-cleanup reminder whose recipient holds a role that receives no reminders (the Watcher, the
    Learning Applier; matched by the stored role, never by id). Its open occurrence is closed ``cancelled`` and the payload row
    lets go of it (after the rebuild), as a cancel does; ``legacy_ref`` records the former values for backward. Runs while ``reminders`` still has
    its legacy columns."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_cleanup_enrollments'").fetchone() is None:
        return
    roles = ', '.join('?' * len(NO_RECEIVE_ROLES))
    rows = connection.execute(
        f'SELECT s.id, s.legacy_ref, r.next_at, r.snoozed_until, r.current_occurrence_id, r.defer_until '
        f'FROM "{SCHEDULES}" s JOIN "{TABLE}" r ON r.id=s.id '
        'JOIN browser_cleanup_enrollments e ON e.reminder_id=s.id AND e.agent_id=r.recipient_id '
        'JOIN agent_profiles a ON a.agent_id=r.recipient_id '
        f"WHERE s.status!='ended' AND json_extract(a.profile_json,'$.role.id') IN ({roles})", NO_RECEIVE_ROLES).fetchall()
    stamp = timing.stamp(datetime.now(timezone.utc))
    for identity, legacy_ref, next_at, snoozed_until, occurrence, defer_until in rows:
        legacy = json.loads(legacy_ref)
        legacy.update(ended_by=NO_RECEIVE_REASON, next_at=next_at, snoozed_until=snoozed_until, occurrence_id=occurrence,
                      defer_until=defer_until, reopen=False)
        if occurrence:
            legacy['reopen'] = bool(connection.execute(
                "UPDATE reminder_occurrences SET closed_at=?, close_reason='cancelled' WHERE id=? AND close_reason IS NULL",
                (stamp, occurrence)).rowcount)
        connection.execute(f'UPDATE "{SCHEDULES}" SET status=\'ended\', next_at=NULL, paused_reason=NULL, legacy_ref=? WHERE id=?',
                           (canonical_bytes(legacy).decode('utf-8'), identity))


def _reopen_no_receive(connection) -> None:
    """Backward: reopen the occurrences ``_end_no_receive`` closed (the table forbids changing a closed one, so its trigger is
    lifted for this one statement) and give the payload rows their occurrence and ``defer_until`` back."""
    rows = connection.execute(
        f'SELECT s.id, json_extract(s.legacy_ref,\'$.occurrence_id\'), json_extract(s.legacy_ref,\'$.defer_until\'), '
        f'json_extract(s.legacy_ref,\'$.reopen\') FROM "{SCHEDULES}" s WHERE s.status=\'ended\' AND {ENDED_BY} AND {REMINDER_WHERE}').fetchall()
    if not rows:
        return
    trigger = connection.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='reminder_occurrences_close_once'").fetchone()
    if trigger:
        connection.execute('DROP TRIGGER reminder_occurrences_close_once')
    for identity, occurrence, defer_until, reopen in rows:
        if occurrence and reopen:
            connection.execute("UPDATE reminder_occurrences SET closed_at=NULL, close_reason=NULL WHERE id=? AND close_reason='cancelled'",
                               (occurrence,))
        connection.execute(f'UPDATE "{TABLE}" SET current_occurrence_id=?, defer_until=? WHERE id=?', (occurrence, defer_until, identity))
    if trigger:
        connection.execute(trigger[0])


def _rebuild(connection, columns, table_ddl, extras, *, select=None, joins='') -> None:
    """Replace ``reminders`` with ``table_ddl`` holding ``select`` (default: ``columns`` of the old rows), then recreate the
    index and trigger in ``extras``. Foreign keys are not enforced here; the upgrade checks them at the end."""
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE reminders_copy AS SELECT {select or ", ".join(f"reminders.{c}" for c in columns)} '
                       f'FROM "{TABLE}" {joins}')
    connection.execute(f'DROP TABLE "{TABLE}"')
    connection.execute(table_ddl)
    names = ', '.join(columns)
    connection.execute(f'INSERT INTO "{TABLE}"({names}) SELECT {names} FROM reminders_copy')
    connection.execute('DROP TABLE reminders_copy')
    for sql in extras:
        connection.execute(sql)


def _next_slots(connection) -> None:
    """A live cron reminder whose ``next_at`` is NULL (created or retimed just before the stop, or paused by the engine as
    invalid) gets its next slot after now: the old ``fire_due`` never picks up a repeating reminder without one. One whose
    cron no longer parses stays NULL."""
    now = datetime.now(timezone.utc)
    for identity, when in connection.execute(
            f'SELECT s.id, s.when_json FROM "{SCHEDULES}" s WHERE {REMINDER_WHERE} AND s.status != \'ended\' AND s.next_at IS NULL '
            f"AND json_extract(s.when_json,'$.kind')='cron'").fetchall():
        try:
            when = json.loads(when)
            slot = timing.first_slot_after(when['cron'], when['timezone'], now)
        except (ValueError, KeyError, DomainError):
            continue
        connection.execute(f'UPDATE "{SCHEDULES}" SET next_at=? WHERE id=?', (timing.stamp(slot), identity))


def backward(connection) -> None:
    """Rebuild the legacy columns from ``schedules`` and remove the reminder schedules and their firings."""
    _next_slots(connection)
    _reopen_no_receive(connection)
    # An ended schedule keeps the state it had when it was migrated while that was final (dismissed/cancelled).
    state = (f"CASE WHEN s.status='ended' THEN CASE WHEN json_extract(s.legacy_ref,'$.ended_by') IS NOT NULL THEN json_extract(s.legacy_ref,'$.state') "
             f"WHEN json_extract(s.legacy_ref,'$.state') IN ('dismissed','cancelled') "
             f"THEN json_extract(s.legacy_ref,'$.state') WHEN (SELECT o.close_reason FROM reminder_occurrences o "
             f"WHERE o.reminder_id=reminders.id ORDER BY o.created_at DESC, o.id DESC LIMIT 1)='dismissed' THEN 'dismissed' "
             f"ELSE 'cancelled' END "
             f"WHEN reminders.current_occurrence_id IS NOT NULL THEN 'due' ELSE 'scheduled' END")
    last_close = ("(SELECT o.close_reason FROM reminder_occurrences o WHERE o.reminder_id=reminders.id "
                  "ORDER BY o.created_at DESC, o.id DESC LIMIT 1)")
    # An ended reminder has no open occurrence in the legacy model: close any left open by a removal that bypassed the service.
    connection.execute(
        f"UPDATE reminder_occurrences SET closed_at=COALESCE((SELECT s.updated_at FROM \"{SCHEDULES}\" s WHERE s.id=reminder_id), created_at), "
        f"close_reason='cancelled' WHERE close_reason IS NULL AND reminder_id IN (SELECT s.id FROM \"{SCHEDULES}\" s "
        f"WHERE s.status='ended' AND NOT ({ENDED_BY}) AND {REMINDER_WHERE})")
    select = (
        "reminders.id, s.revision AS revision, reminders.project_id, reminders.creator_id, reminders.authority_principal_id, "
        "reminders.recipient_id, reminders.text, reminders.linked_item_json, reminders.time_critical, "
        "CASE WHEN json_extract(s.when_json,'$.kind')='cron' THEN json_extract(s.when_json,'$.cron') END AS schedule, "
        "CASE WHEN json_extract(s.when_json,'$.kind')='cron' THEN json_extract(s.when_json,'$.timezone') END AS timezone, "
        f"{state} AS state, reminders.generation, "
        "CASE WHEN s.status='ended' THEN json_extract(s.legacy_ref,'$.next_at') "
        "WHEN reminders.current_occurrence_id IS NOT NULL AND json_extract(s.when_json,'$.kind')='once' THEN NULL "
        "ELSE COALESCE(s.next_at, CASE WHEN json_extract(s.when_json,'$.kind')='once' THEN json_extract(s.when_json,'$.at') END) END AS next_at, "
        f"CASE WHEN s.status='ended' THEN json_extract(s.legacy_ref,'$.snoozed_until') "
        f"WHEN reminders.current_occurrence_id IS NULL AND {last_close}='snoozed' THEN s.next_at END AS snoozed_until, "
        "reminders.due_at, CASE WHEN s.status='ended' AND json_extract(s.legacy_ref,'$.ended_by') IS NULL THEN NULL ELSE reminders.current_occurrence_id END AS current_occurrence_id, "
        "reminders.defer_until, reminders.created_at, s.updated_at AS updated_at")
    columns = ('id', 'revision', 'project_id', 'creator_id', 'authority_principal_id', 'recipient_id', 'text', 'linked_item_json',
               'time_critical', 'schedule', 'timezone', 'state', 'generation', 'next_at', 'snoozed_until', 'due_at',
               'current_occurrence_id', 'defer_until', 'created_at', 'updated_at')
    _rebuild(connection, columns, LEGACY_TABLE_DDL, [LEGACY_DUE_INDEX, LEGACY_RECIPIENT_INDEX, NO_DELETE_DDL], select=select,
             joins=f'JOIN "{SCHEDULES}" s ON s.id = reminders.id')
    connection.execute(f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT s.id FROM "{SCHEDULES}" s WHERE {REMINDER_WHERE})')
    connection.execute(f'DELETE FROM "{SCHEDULES}" WHERE json_extract(action_ref_json,\'$.reminder_id\') IS NOT NULL')


def held_rows(connection) -> int:
    """Count reminder schedules that cannot round-trip back to ``reminders``: no payload row, a time that is not once/cron, or a
    pause a person chose (``schedules_pause``; the old model has no paused reminder; ``finished`` is the migration's own)."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" s WHERE {REMINDER_WHERE} AND ('
        f'NOT EXISTS (SELECT 1 FROM "{TABLE}" r WHERE r.id = s.id) '
        "OR json_extract(s.when_json,'$.kind') NOT IN ('cron','once') "
        "OR (s.status = 'paused' AND s.paused_reason IS NOT 'finished'))").fetchone()[0]
