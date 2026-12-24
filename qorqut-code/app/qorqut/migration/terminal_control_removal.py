"""Export and remove permanent-worker terminal-control storage during the offline upgrade.

The retirement pre-step must call ``export_terminal_control`` and then
``unpin_terminal_control`` before this schema transform. The caller owns the
transaction. Reverting the transform recreates the original tables empty; the
export and instance backup retain the old data.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path

from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec

from qorqut.migration import removal

NAME = 'terminal_control_removal'
TABLES = ('terminal_commands', 'terminal_actions')
DEFINITIONS = (
        """CREATE TABLE terminal_commands (
 id TEXT PRIMARY KEY,
 issuer_id TEXT NOT NULL REFERENCES principals(id),
 targets_json TEXT NOT NULL CHECK(json_valid(targets_json)),
 action TEXT NOT NULL CHECK(action IN ('start','restart','kill','ping')),
 message TEXT,
 expires_at TEXT NOT NULL,
 consumed_by TEXT,
 revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)""",
        """CREATE TABLE terminal_actions (
 id TEXT PRIMARY KEY,
 batch_id TEXT NOT NULL,
 proposer_id TEXT NOT NULL REFERENCES principals(id),
 target_id TEXT NOT NULL REFERENCES principals(id),
 action TEXT NOT NULL CHECK(action IN ('start','restart','kill','ping')),
 message TEXT,
 binding_json TEXT NOT NULL CHECK(json_valid(binding_json)),
 state TEXT NOT NULL CHECK(state IN ('queued','uncertain','completed','failed')),
 detail TEXT,
 revision INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
)""",
        """CREATE INDEX terminal_actions_queue ON terminal_actions(state,created_at)""",
        """CREATE INDEX terminal_actions_batch ON terminal_actions(batch_id,created_at,id)""",
)
OBJECTS = frozenset()
REMOVES = frozenset({('table', 'terminal_commands'), ('table', 'terminal_actions'),
                     ('index', 'terminal_actions_queue'), ('index', 'terminal_actions_batch')})


def export_terminal_control(connection, dest_dir):
    """Export every terminal-control row and affected profile before their removal."""
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    data = {}
    for table in TABLES:
        if table not in present:
            data[table] = []
            continue
        cursor = connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
        names = [column[0] for column in cursor.description]
        data[table] = [dict(zip(names, row)) for row in cursor]
    if 'agent_profiles' in present:
        cursor = connection.execute('SELECT agent_id, profile_json, revision FROM agent_profiles ORDER BY agent_id')
        data['profiles'] = [dict(zip(('agent_id', 'profile_json', 'revision'), row)) for row in cursor
                            if any(grant.get('id') == 'agent-terminal-control'
                                   for grant in json.loads(row[1]).get('plugins', ()))]
    else:
        data['profiles'] = []
    if any(data.values()) or any(table in present for table in TABLES):
        directory = Path(dest_dir)
        directory.mkdir(parents=True, exist_ok=True)
        for name, rows in data.items():
            (directory / (name + '.json')).write_text(json.dumps(rows, indent=1, sort_keys=True, default=str) + '\n',
                                                      encoding='utf-8')
    return {name: len(rows) for name, rows in data.items()}


def unpin_terminal_control(connection):
    """Remove the obsolete pin from every profile, preserving all other grants and advancing revisions."""
    changed = 0
    rows = connection.execute('SELECT agent_id, profile_json, revision FROM agent_profiles ORDER BY agent_id').fetchall()
    for agent_id, raw, revision in rows:
        profile = json.loads(raw)
        plugins = profile.get('plugins', [])
        kept = [grant for grant in plugins if grant.get('id') != 'agent-terminal-control']
        if len(kept) == len(plugins):
            continue
        profile['plugins'] = kept
        profile['profile_revision'] = revision + 1
        connection.execute('UPDATE agent_profiles SET profile_json=?, revision=?, updated_at=? WHERE agent_id=?',
                           (json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
                            revision + 1, datetime.now(timezone.utc).isoformat(), agent_id))
        changed += 1
    return changed


def strip(contribution):
    return contribution


def restore(contributions):
    result = []
    for contribution in contributions:
        if type(contribution) is StorageContribution and contribution.owner == 'maintenance':
            schema = list(contribution.schema)
            before = next(i for i, sql in enumerate(schema) if sql.startswith('CREATE TABLE journal_reviews'))
            schema[before:before] = DEFINITIONS
            contribution = replace(contribution, tables={**contribution.tables, **{name: TableSpec(('id',)) for name in TABLES}},
                                   schema=tuple(schema))
        result.append(contribution)
    return result


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, DEFINITIONS)


def held_rows(connection):
    return 0
