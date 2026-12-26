from __future__ import annotations

import json

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import CORE_OWNER
from qorqut_operations.storage.specs import TableSpec
from qorqut.migration._steps import add_schedule, defines, owned, rebuild, text, with_earlier
from qorqut.migration.session_schedules import _close_removed_cards
from qorqut.schedules.schema import FIRINGS, SCHEDULES
from qorqut.schedules.timing import next_non_fold_slot, parse_instant, stamp

NAME = 'routines_schedules'
TABLE = 'routines'
OBJECTS = frozenset()
CHANGED = frozenset({('table', TABLE)})
_ARCHIVED = 'Its project is archived'
_OLD_TABLE = """CREATE TABLE routines (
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
_KEPT = ('namespace', 'project_id', 'id', 'name', 'scope', 'target', 'job_kind', 'arguments_json', 'timeout_seconds',
         'metadata_json', 'created_at')
_IS_ROUTINE = "json_extract(s.action_ref_json,'$.routine_id') IS NOT NULL"


def strip(contribution):
    if owned(contribution, CORE_OWNER) and sum(defines(sql, TABLE) for sql in contribution.schema) != 1:
        raise DomainError('invalid_database', 'The core schema does not carry the expected routines table')
    return with_earlier(contribution, CORE_OWNER, TABLE, lambda _: _OLD_TABLE)


def strip_core_tables(tables):
    return {**tables, TABLE: TableSpec(('namespace', 'id'), 'project_id')}


def _following(cron, last, zone):
    try:
        return stamp(next_non_fold_slot(cron, parse_instant(last), zone))
    except Exception:  # noqa: BLE001 - the scheduler pauses a routine without a next time and says why
        return None


def forward(connection, objects) -> None:
    owner = (connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone() or (None,))[0]
    if not owner:
        owner = (connection.execute('SELECT id FROM principals ORDER BY created_at, id LIMIT 1').fetchone() or (None,))[0]
    for (_, identity, project, name, scope, cron, zone, old_status, stored_metadata, revision, created, updated, last, occurrences,
         archived) in connection.execute(
            'SELECT r.namespace, r.id, r.project_id, r.name, r.scope, r.schedule, r.timezone, r.status, r.metadata_json, r.revision, '
            'r.created_at, r.updated_at, (SELECT max(slot) FROM routine_slots t WHERE t.namespace = r.namespace AND t.routine_id = r.id), '
            '(SELECT count(DISTINCT slot) FROM routine_runs x WHERE x.namespace = r.namespace AND x.routine_id = r.id '
            "AND x.trigger = 'schedule'), (SELECT archived_at FROM projects p WHERE p.id = r.project_id) "
            f'FROM "{TABLE}" r ORDER BY r.created_at, r.id').fetchall():
        metadata = json.loads(stored_metadata)
        last = stamp(parse_instant(last)) if last else None
        following = _following(cron, last, zone) if last else None
        status, reason = 'active', None
        if metadata.get('retired'):
            status, following = 'ended', None
        elif old_status == 'paused':
            status = 'paused'
        elif archived is not None:
            status, reason = 'paused', _ARCHIVED
        legacy = {'table': TABLE, 'id': identity, 'status': old_status, 'schedule_revision': metadata.get('schedule_revision'),
                  'metadata': stored_metadata, 'cron': cron, 'timezone': zone}
        add_schedule(connection, (
            identity, revision, scope, project, name[:100], owner, created, None, updated,
            text({'kind': 'cron', 'cron': cron, 'timezone': zone}), occurrences, following, last, 'script',
            text({'routine_id': identity}), status, reason, None, None, text(legacy)))
    _close_removed_cards(connection)
    select = ', '.join("json_remove(metadata_json,'$.schedule_revision') AS metadata_json" if column == 'metadata_json'
                       else f'"{TABLE}".{column}' for column in _KEPT)
    rebuild(connection, TABLE, objects[('table', TABLE)][1], _KEPT, select, extras=[objects[('index', 'routines_id_unique')][1]])


def backward(connection) -> None:
    legacy = lambda field: f"json_extract(s.legacy_ref,'$.{field}')"
    when = lambda field: f"json_extract(s.when_json,'$.{field}')"
    versions = connection.execute(
        f'SELECT s.id, {legacy("schedule_revision")}, (SELECT max(t.schedule_revision) FROM routine_slots t WHERE t.routine_id = s.id), '
        f's.revision, s.status, {legacy("metadata")}, {legacy("cron")} IS NOT NULL AND ({legacy("cron")} IS NOT {when("cron")} '
        f'OR {legacy("timezone")} IS NOT {when("timezone")}) FROM "{SCHEDULES}" s WHERE {_IS_ROUTINE}').fetchall()
    # A routine paused only because its project is archived was active before.
    status = (f"CASE WHEN s.status='active' THEN 'active' WHEN s.paused_reason='{_ARCHIVED}' "
              f"THEN COALESCE({legacy('status')},'active') ELSE 'paused' END")
    kept = [f'routines.{column}' for column in _KEPT]
    rebuild(connection, TABLE, _OLD_TABLE,
            (*_KEPT[:6], 'schedule', 'timezone', 'status', *_KEPT[6:], 'revision', 'updated_at'),
            ', '.join((*kept[:6], when('cron'), when('timezone'), status, *kept[6:], 's.revision', 's.updated_at')),
            joins=f'JOIN "{SCHEDULES}" s ON s.id = routines.id', taken='*')
    for identity, kept_revision, slots, revision, state, original, retimed in versions:
        current = json.loads(connection.execute(f'SELECT metadata_json FROM "{TABLE}" WHERE id=?', (identity,)).fetchone()[0])
        untouched = original is not None and state != 'ended' and not retimed and current == {
            name: value for name, value in json.loads(original).items() if name != 'schedule_revision'}
        if not untouched:
            # The old scheduler starts a new baseline when this revision differs from the one of the slots.
            known = next((number for number in (kept_revision, slots) if number is not None), revision)
            current['schedule_revision'] = max(known, slots or 0) + 1 if retimed else known
            if state == 'ended':
                current['retired'] = True
        connection.execute(f'UPDATE "{TABLE}" SET metadata_json=? WHERE id=?', (original if untouched else text(current), identity))
    connection.execute('CREATE UNIQUE INDEX routines_id_unique ON routines(id)')
    connection.execute(f'DELETE FROM "{FIRINGS}" WHERE schedule_id IN (SELECT s.id FROM "{SCHEDULES}" s WHERE {_IS_ROUTINE})')
    connection.execute(f"DELETE FROM \"{SCHEDULES}\" WHERE json_extract(action_ref_json,'$.routine_id') IS NOT NULL")


def held_rows(connection) -> int:
    """The routine schedules without a routine or with a time that is not a cron."""
    return connection.execute(f'SELECT count(*) FROM "{SCHEDULES}" s WHERE {_IS_ROUTINE} AND (NOT EXISTS (SELECT 1 FROM "{TABLE}" r '
                              "WHERE r.id = s.id) OR json_extract(s.when_json,'$.kind') IS NOT 'cron')").fetchone()[0]
