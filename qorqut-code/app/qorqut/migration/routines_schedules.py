"""Migrate routine timing and status into ``schedules`` (``action_kind = 'script'``, ``action_ref_json.routine_id``).

Forward gives every ``routines`` row a ``schedules`` row with the SAME id (so ``routines_id_unique`` and every foreign key hold)
and rebuilds ``routines`` without the columns the engine now owns (``schedule``, ``timezone``, ``status``, ``revision``,
``updated_at``, and ``metadata_json.schedule_revision``). ``routine_slots``, ``routine_runs`` and ``jobs`` are not touched in either
direction. Nothing runs twice: the routines tick is gone, a routine's cursor comes from ``routine_slots`` (the latest slot of any
target), so a routine that was down at upgrade is caught up once, as it was, and a queued or running job keeps it busy.

Status mapping (old -> schedule):
  active                                       active, cursor from ``routine_slots``
  active, its project is archived              paused "Its project is archived" (the old scheduler skipped it without a word)
  paused                                       paused, no reason, cursor kept
  paused with the retirement marker            ended

``legacy_ref`` keeps what backward needs: the old status and ``metadata_json.schedule_revision``. Backward rebuilds the columns
from ``schedules`` (an ended routine comes back paused with the retirement marker, so the old scheduler never reads it) and removes
the script schedules and their firings.
"""
from __future__ import annotations

from dataclasses import replace
import json

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.storage.assembly import CORE_OWNER, StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.schedules.schema import FIRINGS, SCHEDULES
from qorqut.schedules.timing import next_non_fold_slot, parse_instant, stamp

NAME = 'routines_schedules'
TABLE = 'routines'
UNIQUE_INDEX = 'routines_id_unique'

OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE)})

ARCHIVED_REASON = 'Its project is archived'

LEGACY_TABLE_DDL = """CREATE TABLE routines (
    namespace TEXT NOT NULL,
    project_id TEXT REFERENCES projects(id),
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('project','global')),
    target TEXT NOT NULL,
    schedule TEXT NOT NULL,
    timezone TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','paused')),
    job_kind TEXT NOT NULL,
    arguments_json TEXT NOT NULL CHECK (json_valid(arguments_json)),
    timeout_seconds INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, id),
    CHECK ((scope = 'project' AND project_id IS NOT NULL AND namespace = project_id)
        OR (scope = 'global' AND project_id IS NULL))
)"""

KEPT = ('namespace', 'project_id', 'id', 'name', 'scope', 'target', 'job_kind', 'arguments_json', 'timeout_seconds', 'metadata_json',
        'created_at')
ROUTINE_WHERE = "json_extract(s.action_ref_json,'$.routine_id') IS NOT NULL"


def _is_table(sql) -> bool:
    return sql.lstrip().startswith('CREATE TABLE routines (')


def strip(contribution):
    """``contribution`` as it stood before this transform."""
    if type(contribution) is not StorageContribution or contribution.owner != CORE_OWNER:
        return contribution
    if sum(1 for sql in contribution.schema if _is_table(sql)) != 1:
        raise DomainError('invalid_database', 'The core schema does not carry the expected routines table')
    return replace(contribution, schema=tuple(LEGACY_TABLE_DDL if _is_table(sql) else sql for sql in contribution.schema))


def strip_core_tables(tables):
    """The engine's table specs as they stood before this transform: a routine had a revision column."""
    return {**tables, TABLE: TableSpec(('namespace', 'id'), 'project_id')}


def _rebuild(connection, table_ddl, columns, index_ddl, *, select, joins='') -> None:
    """Replace ``routines`` with ``table_ddl`` holding ``select``, then recreate its unique index. Foreign keys are not enforced
    here; the upgrade checks them at the end."""
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE routines_copy AS SELECT {select} FROM "{TABLE}" {joins}')
    connection.execute(f'DROP TABLE "{TABLE}"')
    connection.execute(table_ddl)
    names = ', '.join(columns)
    connection.execute(f'INSERT INTO "{TABLE}"({names}) SELECT {names} FROM routines_copy')
    connection.execute('DROP TABLE routines_copy')
    connection.execute(index_ddl)


def _owner(connection):
    row = connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
    if row and row[0]:
        return row[0]
    row = connection.execute("SELECT id FROM principals ORDER BY created_at, id LIMIT 1").fetchone()
    return row[0] if row else None


def forward(connection, objects) -> None:
    """Give every routine a schedule, then drop the engine-owned columns from ``routines``."""
    owner = _owner(connection)
    rows = connection.execute(
        f'SELECT r.namespace, r.id, r.project_id, r.name, r.scope, r.schedule, r.timezone, r.status, r.metadata_json, r.revision, '
        f'r.created_at, r.updated_at, (SELECT max(slot) FROM routine_slots t WHERE t.namespace = r.namespace AND t.routine_id = r.id), '
        f"(SELECT count(DISTINCT slot) FROM routine_runs x WHERE x.namespace = r.namespace AND x.routine_id = r.id AND x.trigger = 'schedule'), "
        f'(SELECT archived_at FROM projects p WHERE p.id = r.project_id) FROM "{TABLE}" r ORDER BY r.created_at, r.id').fetchall()
    for (namespace, identity, project_id, name, scope, cron, tz, status, metadata, revision, created_at, updated_at, last_slot,
         occurrences, archived_at) in rows:
        metadata_text, metadata = metadata, json.loads(metadata)
        last = stamp(parse_instant(last_slot)) if last_slot else None
        following = None
        if last is not None:
            try:
                following = stamp(next_non_fold_slot(cron, parse_instant(last), tz))
            except Exception:  # noqa: BLE001 - a time that cannot be read stays NULL; the engine pauses it with its reason
                following = None
        reason = None
        if metadata.get('retired'):
            new_status, following = 'ended', None
        elif status == 'paused':
            new_status = 'paused'
        elif archived_at is not None:
            new_status, reason = 'paused', ARCHIVED_REASON
        else:
            new_status = 'active'
        legacy = {'table': TABLE, 'id': identity, 'status': status, 'schedule_revision': metadata.get('schedule_revision'),
                  'metadata': metadata_text, 'cron': cron, 'timezone': tz}
        connection.execute(
            f'INSERT INTO "{SCHEDULES}"(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,'
            'when_json,occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,'
            'paused_by,approval_json,legacy_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, revision, scope, project_id, name[:100], owner, created_at, None, updated_at,
             canonical_bytes({'kind': 'cron', 'cron': cron, 'timezone': tz}).decode('utf-8'), occurrences, following, last,
             'script', canonical_bytes({'routine_id': identity}).decode('utf-8'), new_status, reason, None, None,
             canonical_bytes(legacy).decode('utf-8')))
    _close_removed_cards(connection)
    _rebuild(connection, objects[('table', TABLE)][1], KEPT, objects[('index', UNIQUE_INDEX)][1],
             select=', '.join(f'"{TABLE}".{column}' if column != 'metadata_json'
                              else "json_remove(metadata_json,'$.schedule_revision') AS metadata_json" for column in KEPT))


def backward(connection) -> None:
    """Rebuild the legacy columns from ``schedules`` and remove the routine schedules and their firings."""
    columns = KEPT[:6] + ('schedule', 'timezone', 'status') + KEPT[6:] + ('revision', 'updated_at')
    # What the old scheduler skipped without a word (a project archived under an active routine) comes back active.
    status = (f"CASE WHEN s.status='active' THEN 'active' WHEN s.paused_reason='{ARCHIVED_REASON}' "
              "THEN COALESCE(json_extract(s.legacy_ref,'$.status'),'active') ELSE 'paused' END")
    select = ', '.join((
        'routines.namespace', 'routines.project_id', 'routines.id', 'routines.name', 'routines.scope', 'routines.target',
        "json_extract(s.when_json,'$.cron')", "json_extract(s.when_json,'$.timezone')", status,
        'routines.job_kind', 'routines.arguments_json', 'routines.timeout_seconds', 'routines.metadata_json',
        'routines.created_at', 's.revision', 's.updated_at'))
    versions = connection.execute(
        f'SELECT s.id, json_extract(s.legacy_ref,\'$.schedule_revision\'), (SELECT max(t.schedule_revision) FROM routine_slots t '
        f'WHERE t.routine_id = s.id), s.revision, s.status, json_extract(s.legacy_ref,\'$.metadata\'), '
        f'json_extract(s.legacy_ref,\'$.cron\') IS NOT NULL AND (json_extract(s.legacy_ref,\'$.cron\') IS NOT json_extract(s.when_json,\'$.cron\') '
        f'OR json_extract(s.legacy_ref,\'$.timezone\') IS NOT json_extract(s.when_json,\'$.timezone\')) '
        f'FROM "{SCHEDULES}" s WHERE {ROUTINE_WHERE}').fetchall()
    connection.execute('PRAGMA defer_foreign_keys=ON')
    connection.execute(f'CREATE TEMP TABLE routines_copy AS SELECT {select} FROM "{TABLE}" JOIN "{SCHEDULES}" s ON s.id = routines.id')
    connection.execute(f'DROP TABLE "{TABLE}"')
    connection.execute(LEGACY_TABLE_DDL)
    connection.execute(f'INSERT INTO "{TABLE}"({", ".join(columns)}) SELECT * FROM routines_copy')
    connection.execute('DROP TABLE routines_copy')
    # The old scheduler baselines a routine again when its ``schedule_revision`` differs from its slots', so the revision the slots
    # carry comes back; an ended routine comes back paused and retired, so the old scheduler never reads it.
    for identity, kept, slots, revision, state, original, retimed in versions:
        current = json.loads(connection.execute(f'SELECT metadata_json FROM "{TABLE}" WHERE id=?', (identity,)).fetchone()[0])
        if original is not None and state != 'ended' and not retimed and current == {k: v for k, v in json.loads(original).items() if k != 'schedule_revision'}:
            # Untouched since the upgrade: the stored text comes back exactly as it was.
            connection.execute(f'UPDATE "{TABLE}" SET metadata_json=? WHERE id=?', (original, identity))
            continue
        current['schedule_revision'] = kept if kept is not None else slots if slots is not None else revision
        if retimed:
            # Retimed since the upgrade: the old scheduler must baseline the new time, not fire at once on a revision its slots hold.
            current['schedule_revision'] = max(current['schedule_revision'], slots or 0) + 1
        if state == 'ended':
            current['retired'] = True
        connection.execute(f'UPDATE "{TABLE}" SET metadata_json=? WHERE id=?', (canonical_bytes(current).decode('utf-8'), identity))
    connection.execute('CREATE UNIQUE INDEX routines_id_unique ON routines(id)')
    connection.execute(f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT s.id FROM "{SCHEDULES}" s WHERE {ROUTINE_WHERE})')
    connection.execute(f"DELETE FROM \"{SCHEDULES}\" WHERE json_extract(action_ref_json,'$.routine_id') IS NOT NULL")


def held_rows(connection) -> int:
    """Count routine schedules that cannot round-trip back to ``routines``: no payload row, or a time that is not a cron."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" s WHERE {ROUTINE_WHERE} AND ('
        f'NOT EXISTS (SELECT 1 FROM "{TABLE}" r WHERE r.id = s.id) '
        "OR json_extract(s.when_json,'$.kind') IS NOT 'cron')").fetchone()[0]
