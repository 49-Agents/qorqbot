"""Unified scheduler tables (``schedules`` and ``schedule_firings``) replacing ``workflow_schedules``.

Forward creates ``schedules`` and ``schedule_firings``, migrates every ``workflow_schedules`` row into ``schedules``
(filling any empty timezone with the zone the old code would choose), and removes ``workflow_schedules``. Backward
recreates ``workflow_schedules`` with identical rows for cron workflow schedules (restoring empty timezones where forward
filled them in) and drops the new tables. Only schedules the old table cannot express (``once``, ``interval``, or
non-workflow kinds) are counted as ``held_rows``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timezone
import json

from qorqut_operations.background.schedule import RoutineError, next_slot
from qorqut_operations.contracts import canonical_bytes
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.experience.runs import zone_name
from qorqut.schedules.schema import FIRINGS, INDEXES, OWNER, SCHEDULES
from qorqut.workflow_runs import schema as workflow_runs_schema

NAME = 'schedules'
LEGACY_SCHEDULES = 'workflow_schedules'
LEGACY_SCHEDULE_INDEX = 'workflow_schedules_agent'
LEGACY_SCHEDULES_SCHEMA = (
    '''CREATE TABLE workflow_schedules (
 id TEXT PRIMARY KEY CHECK(length(id) BETWEEN 1 AND 100),
 workflow_ref TEXT NOT NULL CHECK(length(workflow_ref) BETWEEN 3 AND 200),
 agent_id TEXT NOT NULL REFERENCES principals(id),
 cron TEXT NOT NULL CHECK(length(cron) BETWEEN 9 AND 200),
 timezone TEXT,
 arguments_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(arguments_json)),
 status TEXT NOT NULL CHECK(status IN ('active','paused')),
 paused_reason TEXT,
 last_slot TEXT,
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)''',
    'CREATE INDEX workflow_schedules_agent ON workflow_schedules(agent_id, status)',
)

OBJECTS = frozenset({('table', SCHEDULES), ('table', FIRINGS), *(('index', name) for name in INDEXES)})
CHANGED = frozenset({('table', LEGACY_SCHEDULES), ('index', LEGACY_SCHEDULE_INDEX)})
_ORDER = (('table', SCHEDULES), ('index', 'schedules_status_next'),
          ('table', FIRINGS), ('index', 'schedule_firings_schedule'))


def strip(contribution):
    """``contribution`` as it stood before this transform; None when the transform introduced it."""
    if type(contribution) is not StorageContribution:
        return contribution
    if contribution.owner == OWNER:
        return None
    if contribution.owner == workflow_runs_schema.OWNER:
        plain = TableSpec(('id',), mutable=True, revision_column=None)
        return replace(contribution, tables={**contribution.tables, LEGACY_SCHEDULES: plain},
                       schema=(*contribution.schema, *LEGACY_SCHEDULES_SCHEMA))
    return contribution


def forward(connection, objects):
    """Create ``schedules`` and ``schedule_firings``, migrate ``workflow_schedules``, and drop it."""
    for key in _ORDER:
        connection.execute(objects[key][1])
    fallback_zone = zone_name()
    rows = connection.execute(
        f'SELECT id, workflow_ref, agent_id, cron, timezone, arguments_json, status, paused_reason, '
        f'last_slot, created_by, created_at, updated_at FROM "{LEGACY_SCHEDULES}" ORDER BY created_at, id'
    ).fetchall()
    for (identity, workflow_ref, agent_id, cron, tz_raw, arguments_json,
         status, paused_reason, last_slot, created_by, created_at, updated_at) in rows:
        tz_was_null = tz_raw is None
        tz = fallback_zone if tz_was_null else tz_raw
        when_json = canonical_bytes({'kind': 'cron', 'cron': cron, 'timezone': tz}).decode('utf-8')
        action_ref_json = canonical_bytes({
            'workflow_ref': workflow_ref, 'agent_id': agent_id, 'arguments': json.loads(arguments_json),
        }).decode('utf-8')
        legacy_ref = canonical_bytes({
            'table': LEGACY_SCHEDULES, 'id': identity, 'timezone_was_null': tz_was_null,
        }).decode('utf-8')
        next_at = None
        if status == 'active':
            anchor = last_slot or created_at
            try:
                next_at = (next_slot(cron, anchor, tz).astimezone(timezone.utc)
                           .isoformat(timespec='microseconds').replace('+00:00', 'Z'))
            except (RoutineError, ValueError):
                next_at = None
        connection.execute(
            f'INSERT INTO "{SCHEDULES}"(id,revision,scope,project_id,name,created_by,created_at,updated_by,updated_at,'
            'when_json,occurrence_count,next_at,last_slot,action_kind,action_ref_json,status,paused_reason,'
            'paused_by,approval_json,legacy_ref) VALUES(?,1,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)',
            (identity, 'global', None, workflow_ref, created_by, created_at, created_by, updated_at,
             when_json, next_at, last_slot, 'workflow', action_ref_json, status, paused_reason,
             None, None, legacy_ref))
    connection.execute(f'DROP TABLE "{LEGACY_SCHEDULES}"')


def backward(connection):
    """Recreate ``workflow_schedules`` from cron workflow rows in ``schedules`` and drop the new tables."""
    for statement in LEGACY_SCHEDULES_SCHEMA:
        connection.execute(statement)
    rows = connection.execute(
        f'SELECT id, when_json, action_ref_json, status, paused_reason, last_slot, created_by, created_at, '
        f'updated_at, legacy_ref FROM "{SCHEDULES}" '
        "WHERE action_kind='workflow' AND json_extract(when_json,'$.kind')='cron' ORDER BY created_at, id"
    ).fetchall()
    for (identity, when_text, action_text, status, paused_reason,
         last_slot, created_by, created_at, updated_at, legacy_text) in rows:
        when = json.loads(when_text)
        action = json.loads(action_text)
        legacy = json.loads(legacy_text) if legacy_text else None
        tz = None if (isinstance(legacy, dict) and legacy.get('timezone_was_null') is True) else when['timezone']
        arguments_json = canonical_bytes(action['arguments']).decode('utf-8')
        old_status = 'paused' if status == 'ended' else status
        connection.execute(
            f'INSERT INTO "{LEGACY_SCHEDULES}"(id,workflow_ref,agent_id,cron,timezone,arguments_json,status,'
            'paused_reason,last_slot,created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, action['workflow_ref'], action['agent_id'], when['cron'], tz, arguments_json,
             old_status, paused_reason, last_slot, created_by, created_at, updated_at))
    connection.execute(f'DROP TABLE "{FIRINGS}"')
    connection.execute(f'DROP TABLE "{SCHEDULES}"')


def held_rows(connection):
    """Count schedules that ``workflow_schedules`` cannot express (``once``, ``interval``, or non-workflow kinds)."""
    return connection.execute(
        f'SELECT count(*) FROM "{SCHEDULES}" '
        "WHERE action_kind!='workflow' OR json_extract(when_json,'$.kind')!='cron'"
    ).fetchone()[0]
