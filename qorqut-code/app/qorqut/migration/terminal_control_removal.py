from datetime import datetime, timezone
import json
from pathlib import Path

from qorqut_operations.storage.specs import TableSpec
from qorqut.migration import _upgrade_archive, removal
from qorqut.migration._steps import owned, with_inserted

NAME = 'terminal_control_removal'
_DEFINITIONS = (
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
# A literal set: ``removal.drop`` drops the tables in the set's own order, which depends on how it was built.
REMOVES = frozenset({('table', 'terminal_commands'), ('table', 'terminal_actions'),
                     ('index', 'terminal_actions_queue'), ('index', 'terminal_actions_batch')})
_TABLES = ('terminal_commands', 'terminal_actions')


def _pinned(grant):
    return grant.get('id') == 'agent-terminal-control'


def export_terminal_control(connection, dest_dir):
    present = _upgrade_archive.tables(connection)
    data = {table: _upgrade_archive.rows(connection, f'SELECT * FROM "{table}" ORDER BY rowid') if table in present else []
            for table in _TABLES}
    data['profiles'] = [
        row for row in _upgrade_archive.rows(connection, 'SELECT agent_id, profile_json, revision FROM agent_profiles ORDER BY agent_id')
        if any(map(_pinned, json.loads(row['profile_json']).get('plugins', ())))] if 'agent_profiles' in present else []
    if any(data.values()) or not present.isdisjoint(_TABLES):
        directory = Path(dest_dir)
        directory.mkdir(parents=True, exist_ok=True)
        for name, rows in data.items():
            _upgrade_archive.write_json(directory / f'{name}.json', rows, default=str)
    return {name: len(rows) for name, rows in data.items()}


def unpin_terminal_control(connection):
    """Returns how many profiles held the pin."""
    changed = 0
    for agent, raw, revision in connection.execute(
            'SELECT agent_id, profile_json, revision FROM agent_profiles ORDER BY agent_id').fetchall():
        profile = json.loads(raw)
        plugins = profile.get('plugins', [])
        if not any(map(_pinned, plugins)):
            continue
        profile.update(plugins=[grant for grant in plugins if not _pinned(grant)], profile_revision=revision + 1)
        connection.execute('UPDATE agent_profiles SET profile_json=?, revision=?, updated_at=? WHERE agent_id=?',
                           (json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(',', ':')), revision + 1,
                            datetime.now(timezone.utc).isoformat(), agent))
        changed += 1
    return changed


def strip(contribution):
    return contribution


def restore(contributions):
    specs = {table: TableSpec(('id',)) for table in _TABLES}
    return [with_inserted(item, 'CREATE TABLE journal_reviews', _DEFINITIONS, specs) if owned(item, 'maintenance') else item
            for item in contributions]


def forward(connection, objects):
    removal.drop(connection, REMOVES)


def backward(connection):
    removal.recreate(connection, _DEFINITIONS)


def held_rows(connection):
    return 0
