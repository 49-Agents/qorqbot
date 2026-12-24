"""Read-only row exports used by the permanent-worker retirement pre-step.

``export_rows(connection, table, where, dest, parameters=())`` writes a JSON
array of rows and returns its length. SQLite blobs are represented as objects
with a single ``$base64`` field so they can be recovered losslessly.
``export_viewbox(connection, dest_dir)`` exports both complete link-board
tables, including the owner's board, before their schema is removed.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re

_IDENTIFIER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
VIEWBOX_TABLES = ('agent_viewbox_boards', 'agent_viewbox_items')

# The export precedes the hand-over and the later cleanup steps, so it includes
# historical rows as well as the records still open at upgrade time.
AGENT_ROWS = {
    'principals': 'id=?',
    'agent_profiles': 'agent_id=?',
    'agent_messages': 'sender_id=? OR recipient_id=? OR current_sender_id=? OR current_recipient_id=?',
    'tasks': "EXISTS (SELECT 1 FROM json_each(tasks.worker_ids_json) WHERE value=?) OR "
             "EXISTS (SELECT 1 FROM relationships r WHERE r.from_type='task' AND r.from_id=tasks.id "
             "AND r.project_id IS tasks.project_id AND r.to_type='agent' AND r.to_id=?)",
    'relationships': "(to_type='agent' AND to_id=?) OR (from_type='agent' AND from_id=?)",
    'thread_messages': 'author_id=? OR recorder_id=?',
    'thread_follows': 'principal_id=?',
    'reminders': 'recipient_id=? OR creator_id=?',
    'reminder_occurrences': 'recipient_id=?',
    'broadcasts': 'sender_id=? OR EXISTS (SELECT 1 FROM json_tree(broadcasts.recipients_json) WHERE value=?)',
    'broadcast_deliveries': 'recipient_id=?',
    'workflow_runs': 'agent_id=?',
    'workflow_schedules': 'agent_id=?',
    'schedules': "EXISTS (SELECT 1 FROM json_tree(schedules.action_ref_json) WHERE value=?) OR "
                 "(json_valid(legacy_ref) AND EXISTS (SELECT 1 FROM json_tree(schedules.legacy_ref) WHERE value=?))",
    'signoffs': 'proposer_principal_id=? OR proposer_agent_id=?',
    'signoff_notes': 'signoff_id IN (SELECT id FROM signoffs WHERE proposer_principal_id=? OR proposer_agent_id=?)',
    'signoff_submissions': 'signoff_id IN (SELECT id FROM signoffs WHERE proposer_principal_id=? OR proposer_agent_id=?)',
    'native_sessions': 'agent_id=?',
    'native_inputs': 'agent_id=?',
    'native_replies': 'agent_id=?',
    'native_captures': 'agent_id=?',
    'native_owner_turns': 'agent_id=?',
    'native_input_events': 'input_id IN (SELECT id FROM native_inputs WHERE agent_id=?)',
    'session_registrations': 'principal_id=?',
    'machine_registrations': 'principal_id=?',
    'compactions': 'agent_id=?',
    'timeline_deliveries': 'agent_id=?',
    'inbox_conversation_deliveries': 'agent_id=?',
    'agent_activity': 'agent_id=?',
    'agent_checkpoint_findings': 'agent_id=?',
    'agent_attention': 'agent_id=?',
    'attention_memberships': 'agent_id=?',
    'attention_membership_events': 'agent_id=?',
    'attention_reminders': 'agent_id=?',
    'agent_current_work': 'agent_id=?',
    'inbox_deliveries': 'agent_id=?',
    'inbox_events': 'id IN (SELECT event_id FROM inbox_deliveries WHERE agent_id=?)',
    'inbox_nudge_needs': 'agent_id=?',
    'inbox_nudge_attempts': 'agent_id=?',
    'inbox_nudge_evidence': 'attempt_id IN (SELECT id FROM inbox_nudge_attempts WHERE agent_id=?)',
    'global_chat_bindings': 'agent_id=?',
    'global_chat_messages': 'agent_id=?',
    'global_chat_events': 'agent_id=?',
    'browser_turns': 'requester_id=? OR parent_principal_id=?',
    'browser_handles': 'turn_id IN (SELECT id FROM browser_turns WHERE requester_id=? OR parent_principal_id=?)',
    'browser_turn_actions': 'turn_id IN (SELECT id FROM browser_turns WHERE requester_id=? OR parent_principal_id=?)',
    'browser_cleanup_enrollments': 'agent_id=?',
    'agent_viewbox_boards': 'agent_id=?',
    'agent_viewbox_items': 'agent_id=?',
    'native_session_owners': 'agent_id=?',
}


def _value(value):
    if isinstance(value, bytes):
        return {'$base64': base64.b64encode(value).decode('ascii')}
    return value


def export_rows(connection, table, where, dest, parameters=()):
    """Write the selected rows of ``table`` to ``dest`` without changing the DB."""
    if not isinstance(table, str) or not _IDENTIFIER.fullmatch(table):
        raise ValueError('Invalid export table name')
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        raise ValueError(f'Export table {table} does not exist')
    cursor = connection.execute(f'SELECT * FROM "{table}"' + (f' WHERE {where}' if where else ''), parameters)
    columns = [item[0] for item in cursor.description]
    path = Path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open('w', encoding='utf-8') as output:
        output.write('[\n')
        for row in cursor:
            if count:
                output.write(',\n')
            json.dump({name: _value(value) for name, value in zip(columns, row)}, output,
                      ensure_ascii=False, sort_keys=True)
            count += 1
        output.write('\n]\n')
    return count


def export_viewbox(connection, dest_dir):
    """Export every board and item, or report zero for already removed tables."""
    directory = Path(dest_dir)
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: export_rows(connection, table, '', directory / f'{table}.json') if table in present else 0
            for table in VIEWBOX_TABLES}


def export_current_work(connection, dest_dir):
    """Export every row of ``agent_current_work`` (any owner), or report zero when the table is already gone."""
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {'agent_current_work': export_rows(connection, 'agent_current_work', '', Path(dest_dir) / 'agent_current_work.json')
            if 'agent_current_work' in present else 0}


def export_agent(connection, agent_id, dest):
    """Write one agent's records as a single JSON object; return section counts."""
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    path = Path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    counts = {}
    with path.open('w', encoding='utf-8') as output:
        output.write('{\n')
        for table, where in AGENT_ROWS.items():
            if table not in present:
                continue
            if counts:
                output.write(',\n')
            output.write('  ' + json.dumps(table) + ': [\n')
            cursor = connection.execute(f'SELECT * FROM "{table}" WHERE {where}', (agent_id,) * where.count('?'))
            columns = [item[0] for item in cursor.description]
            count = 0
            for row in cursor:
                if count:
                    output.write(',\n')
                json.dump({name: _value(value) for name, value in zip(columns, row)}, output,
                          ensure_ascii=False, sort_keys=True)
                count += 1
            output.write('\n  ]')
            counts[table] = count
        output.write('\n}\n')
    return counts


def count_agent_rows(connection, agent_id):
    """Count the same sections as ``export_agent`` without writing files."""
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: connection.execute(f'SELECT count(*) FROM "{table}" WHERE {where}',
                                      (agent_id,) * where.count('?')).fetchone()[0]
            for table, where in AGENT_ROWS.items() if table in present}
