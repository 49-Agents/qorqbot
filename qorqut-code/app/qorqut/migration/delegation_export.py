from __future__ import annotations

from pathlib import Path

from qorqut.migration._upgrade_archive import rows, tables, write_json
from qorqut.migration.delegation_columns import COLUMNS
from qorqut.migration.delegation_tables import TABLES

REDACTED = {'operational_delegation_bindings': ('credential_hash',)}


def _extras(connection, present):
    columns = lambda table: {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
    if 'agent_messages' in present and set(COLUMNS['agent_messages']) <= columns('agent_messages'):
        yield 'agent_messages_delegation', rows(connection, 'SELECT * FROM agent_messages WHERE delegation_assignment_id IS NOT NULL '
                                                            'OR delegation_binding_id IS NOT NULL ORDER BY rowid')
    if 'browser_turns' in present and 'assignment_id' in columns('browser_turns'):
        yield 'browser_turns_assignment', rows(connection, 'SELECT * FROM browser_turns WHERE assignment_id IS NOT NULL ORDER BY rowid')
    if 'inbox_events' in present:
        events = rows(connection, "SELECT * FROM inbox_events WHERE source_type='operational_assignments' ORDER BY id")
        deliveries = {}
        if events and 'inbox_deliveries' in present:
            for row in rows(connection, f"SELECT * FROM inbox_deliveries WHERE event_id IN ({','.join('?' * len(events))}) "
                                        'ORDER BY event_id, agent_id', [event['id'] for event in events]):
                deliveries.setdefault(row['event_id'], []).append(row)
        yield 'inbox_events_assignments', [{'event': event, 'deliveries': deliveries.get(event['id'], [])} for event in events]


def export_delegation(connection, dest_dir) -> dict:
    """Returns the number of rows by file name; nothing is written when there is no delegation table and no other row."""
    directory, present = Path(dest_dir), tables(connection)
    extras = dict(_extras(connection, present))
    sections = {table: rows(connection, f'SELECT * FROM "{table}" ORDER BY rowid') if table in present else [] for table in TABLES}
    for table, columns in REDACTED.items():
        for row in sections.get(table, ()):
            row.update((column, None) for column in columns if column in row)
    if not present.isdisjoint(TABLES) or any(extras.values()):
        directory.mkdir(parents=True, exist_ok=True)
        for name, found in (sections | extras).items():
            if name in present or name in extras:
                write_json(directory / f'{name}.json', found, default=str)
    return {name: len(found) for name, found in (sections | extras).items()}
