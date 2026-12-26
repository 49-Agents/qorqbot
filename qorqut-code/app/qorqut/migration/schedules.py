from dataclasses import replace
from datetime import timezone
import json

from qorqut_operations.background.schedule import RoutineError, next_slot
from qorqut_operations.storage.specs import TableSpec
from qorqut.experience.runs import zone_name
from qorqut.migration._steps import add_schedule, create, drop, keys, owned, text
from qorqut.schedules.schema import FIRINGS, OWNER, SCHEDULES, storage_contribution
from qorqut.workflow_runs.schema import OWNER as RUNS_OWNER

NAME = 'schedules'
_OLD = 'workflow_schedules'
_OLD_SCHEMA = (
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
    'CREATE INDEX workflow_schedules_agent ON workflow_schedules(agent_id, status)')
_SCHEMA = storage_contribution().schema
OBJECTS = frozenset(keys(_SCHEMA))
CHANGED = frozenset(keys(_OLD_SCHEMA))


def strip(contribution):
    if owned(contribution, OWNER):
        return None
    if not owned(contribution, RUNS_OWNER):
        return contribution
    return replace(contribution, tables={**contribution.tables, _OLD: TableSpec(('id',), mutable=True, revision_column=None)},
                   schema=contribution.schema + _OLD_SCHEMA)


def _next(cron, after, zone):
    try:
        slot = next_slot(cron, after, zone).astimezone(timezone.utc)
    except (RoutineError, ValueError):
        return None
    return slot.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def forward(connection, objects):
    create(connection, objects, keys(_SCHEMA))
    fallback = zone_name()
    for (identity, workflow, agent, cron, stored_zone, arguments, status, reason, last_slot, creator, created, updated) in connection.execute(
            'SELECT id, workflow_ref, agent_id, cron, timezone, arguments_json, status, paused_reason, last_slot, created_by, '
            f'created_at, updated_at FROM "{_OLD}" ORDER BY created_at, id').fetchall():
        zone = fallback if stored_zone is None else stored_zone
        when = text({'kind': 'cron', 'cron': cron, 'timezone': zone})
        action = text({'workflow_ref': workflow, 'agent_id': agent, 'arguments': json.loads(arguments)})
        following = _next(cron, last_slot or created, zone) if status == 'active' else None
        add_schedule(connection, (
            identity, 'global', None, workflow, creator, created, creator, updated, when, following, last_slot, 'workflow', action,
            status, reason, None, None, text({'table': _OLD, 'id': identity, 'timezone_was_null': stored_zone is None})),
            '?,1,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?')
    drop(connection, [('table', _OLD)])


def backward(connection):
    for statement in _OLD_SCHEMA:
        connection.execute(statement)
    for (identity, when, action, status, reason, last_slot, creator, created, updated, legacy) in connection.execute(
            'SELECT id, when_json, action_ref_json, status, paused_reason, last_slot, created_by, created_at, updated_at, legacy_ref '
            f'FROM "{SCHEDULES}" WHERE action_kind=\'workflow\' AND json_extract(when_json,\'$.kind\')=\'cron\' '
            'ORDER BY created_at, id').fetchall():
        when, action, legacy = json.loads(when), json.loads(action), json.loads(legacy or 'null')
        filled = isinstance(legacy, dict) and legacy.get('timezone_was_null') is True
        connection.execute(
            f'INSERT INTO "{_OLD}"(id,workflow_ref,agent_id,cron,timezone,arguments_json,status,paused_reason,last_slot,created_by,'
            'created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, action['workflow_ref'], action['agent_id'], when['cron'], None if filled else when['timezone'],
             text(action['arguments']), 'paused' if status == 'ended' else status, reason, last_slot, creator, created, updated))
    drop(connection, [('table', FIRINGS), ('table', SCHEDULES)])


def held_rows(connection):
    return connection.execute(f'SELECT count(*) FROM "{SCHEDULES}" WHERE action_kind!=\'workflow\' '
                              "OR json_extract(when_json,'$.kind')!='cron'").fetchone()[0]
