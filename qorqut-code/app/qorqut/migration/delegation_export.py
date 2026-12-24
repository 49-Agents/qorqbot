"""Export of durable delegation's rows, before the upgrade drops them.

``export_delegation(connection, dest_dir)`` is a pure function of the store: it reads, writes files under ``dest_dir`` and
returns the count of each thing it wrote. It never changes the store and is never called inside a schema transform; the
upgrade's retire pre-step calls it with ``<archive>/delegation/`` before any drop, and stops the upgrade if it fails.

What it writes, one JSON file each (a list of row objects, in the order the rows were made):

* the five delegation tables (``operational_assignments``, ``operational_assignment_events``,
  ``operational_delegation_bindings``, ``operational_action_receipts``, ``operational_event_claims``); a credential hash of a
  binding is never written;
* ``agent_messages_delegation.json``: the messages that carry a delegation attribution (only when the store still has those
  columns);
* ``browser_turns_assignment.json``: the browser turns that name an assignment (only when the store still has that column);
* ``inbox_events_assignments.json``: the inbox events about assignments and their deliveries.

A store without the delegation tables (one already upgraded, or a fresh one) writes nothing and returns zero counts."""
from __future__ import annotations

import json
from pathlib import Path

TABLES = ('operational_assignments', 'operational_assignment_events', 'operational_delegation_bindings',
          'operational_action_receipts', 'operational_event_claims')
REDACTED = {'operational_delegation_bindings': ('credential_hash',)}
MESSAGE_COLUMNS = ('delegation_assignment_id', 'delegation_generation', 'delegation_binding_id', 'delegation_plan_revision')


def _tables(connection) -> set[str]:
    return {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _columns(connection, table) -> set[str]:
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _rows(connection, sql, parameters=(), redacted=()):
    cursor = connection.execute(sql, parameters)
    names = [column[0] for column in cursor.description]
    return [{name: (None if name in redacted and value is not None else value) for name, value in zip(names, row)}
            for row in cursor.fetchall()]


def _write(directory: Path, name: str, rows) -> None:
    (directory / name).write_text(json.dumps(rows, indent=1, sort_keys=True, default=str) + '\n', encoding='utf-8')


def export_delegation(connection, dest_dir) -> dict:
    """Write the delegation rows of ``connection`` under ``dest_dir`` (made if absent); return ``{name: row count}``."""
    directory = Path(dest_dir)
    present = _tables(connection)
    counts = {}
    found = [table for table in TABLES if table in present]
    extras = []
    if 'agent_messages' in present and set(MESSAGE_COLUMNS) <= _columns(connection, 'agent_messages'):
        extras.append(('agent_messages_delegation', _rows(
            connection, 'SELECT * FROM agent_messages WHERE delegation_assignment_id IS NOT NULL OR delegation_binding_id IS NOT NULL '
                        'ORDER BY rowid')))
    if 'browser_turns' in present and 'assignment_id' in _columns(connection, 'browser_turns'):
        extras.append(('browser_turns_assignment', _rows(
            connection, 'SELECT * FROM browser_turns WHERE assignment_id IS NOT NULL ORDER BY rowid')))
    if 'inbox_events' in present:
        events = _rows(connection, "SELECT * FROM inbox_events WHERE source_type='operational_assignments' ORDER BY id")
        if events and 'inbox_deliveries' in present:
            marks = ','.join('?' for _ in events)
            deliveries = _rows(connection, f'SELECT * FROM inbox_deliveries WHERE event_id IN ({marks}) ORDER BY event_id, agent_id',
                               [event['id'] for event in events])
        else:
            deliveries = []
        extras.append(('inbox_events_assignments', [{'event': event, 'deliveries': [d for d in deliveries if d['event_id'] == event['id']]}
                                                    for event in events]))
    if not found and not any(rows for _, rows in extras):
        return {name: 0 for name in (*TABLES, *(name for name, _ in extras))}
    directory.mkdir(parents=True, exist_ok=True)
    for table in TABLES:
        if table in present:
            rows = _rows(connection, f'SELECT * FROM "{table}" ORDER BY rowid', redacted=REDACTED.get(table, ()))
            _write(directory, table + '.json', rows)
            counts[table] = len(rows)
        else:
            counts[table] = 0
    for name, rows in extras:
        _write(directory, name + '.json', rows)
        counts[name] = len(rows)
    return counts
