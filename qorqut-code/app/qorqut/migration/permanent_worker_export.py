import json
from pathlib import Path
import re

from qorqut.migration._upgrade_archive import recoverable, tables

# The tables of one agent's file, in its order; ``?`` is the agent and _WHERE has every other condition than ``agent_id=?``.
_AGENT_TABLES = '''principals agent_profiles agent_messages tasks relationships thread_messages thread_follows reminders
    reminder_occurrences broadcasts broadcast_deliveries workflow_runs workflow_schedules schedules signoffs signoff_notes
    signoff_submissions native_sessions native_inputs native_replies native_captures native_owner_turns native_input_events
    session_registrations machine_registrations compactions timeline_deliveries inbox_conversation_deliveries agent_activity
    agent_checkpoint_findings agent_attention attention_memberships attention_membership_events attention_reminders
    agent_current_work inbox_deliveries inbox_events inbox_nudge_needs inbox_nudge_attempts inbox_nudge_evidence
    global_chat_bindings global_chat_messages global_chat_events browser_turns browser_handles browser_turn_actions
    browser_cleanup_enrollments agent_viewbox_boards agent_viewbox_items native_session_owners'''.split()
_OF_CARD = 'signoff_id IN (SELECT id FROM signoffs WHERE proposer_principal_id=? OR proposer_agent_id=?)'
_OF_TURN = 'turn_id IN (SELECT id FROM browser_turns WHERE requester_id=? OR parent_principal_id=?)'
_WHERE = {
    'principals': 'id=?',
    'agent_messages': 'sender_id=? OR recipient_id=? OR current_sender_id=? OR current_recipient_id=?',
    'tasks': 'EXISTS (SELECT 1 FROM json_each(tasks.worker_ids_json) WHERE value=?) OR '
             "EXISTS (SELECT 1 FROM relationships r WHERE r.from_type='task' AND r.from_id=tasks.id "
             "AND r.project_id IS tasks.project_id AND r.to_type='agent' AND r.to_id=?)",
    'relationships': "(to_type='agent' AND to_id=?) OR (from_type='agent' AND from_id=?)",
    'thread_messages': 'author_id=? OR recorder_id=?',
    'thread_follows': 'principal_id=?',
    'reminders': 'recipient_id=? OR creator_id=?',
    'reminder_occurrences': 'recipient_id=?',
    'broadcasts': 'sender_id=? OR EXISTS (SELECT 1 FROM json_tree(broadcasts.recipients_json) WHERE value=?)',
    'broadcast_deliveries': 'recipient_id=?',
    'schedules': 'EXISTS (SELECT 1 FROM json_tree(schedules.action_ref_json) WHERE value=?) OR '
                 '(json_valid(legacy_ref) AND EXISTS (SELECT 1 FROM json_tree(schedules.legacy_ref) WHERE value=?))',
    'signoffs': 'proposer_principal_id=? OR proposer_agent_id=?',
    'signoff_notes': _OF_CARD,
    'signoff_submissions': _OF_CARD,
    'native_input_events': 'input_id IN (SELECT id FROM native_inputs WHERE agent_id=?)',
    'session_registrations': 'principal_id=?',
    'machine_registrations': 'principal_id=?',
    'inbox_events': 'id IN (SELECT event_id FROM inbox_deliveries WHERE agent_id=?)',
    'inbox_nudge_evidence': 'attempt_id IN (SELECT id FROM inbox_nudge_attempts WHERE agent_id=?)',
    'browser_turns': 'requester_id=? OR parent_principal_id=?',
    'browser_handles': _OF_TURN,
    'browser_turn_actions': _OF_TURN,
}


def _select(connection, what, table, where, parameters):
    return connection.execute(f'SELECT {what} FROM "{table}"' + (f' WHERE {where}' if where else ''), parameters)


def _agent_sections(connection, agent_id, what):
    present = tables(connection)
    for table in _AGENT_TABLES:
        if table in present:
            where = _WHERE.get(table, 'agent_id=?')
            yield table, _select(connection, what, table, where, (agent_id,) * where.count('?'))


def _write_rows(output, cursor):
    names, count = [column[0] for column in cursor.description], 0
    for count, row in enumerate(cursor, 1):
        output.write((',\n' if count > 1 else '')
                     + json.dumps(recoverable(dict(zip(names, row))), ensure_ascii=False, sort_keys=True))
    return count


def _open(dest):
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    return open(dest, 'w', encoding='utf-8')


def export_rows(connection, table, where, dest, parameters=()):
    """Writes a JSON array and returns its length; ``where`` may be empty."""
    if not isinstance(table, str) or not re.fullmatch('[A-Za-z_][A-Za-z0-9_]*', table):
        raise ValueError('Invalid export table name')
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
        raise ValueError(f'Export table {table} does not exist')
    cursor = _select(connection, '*', table, where, parameters)
    with _open(dest) as output:
        output.write('[\n')
        count = _write_rows(output, cursor)
        output.write('\n]\n')
    return count


def _export_tables(connection, names, dest_dir):
    present = tables(connection)
    return {table: export_rows(connection, table, '', Path(dest_dir) / f'{table}.json') if table in present else 0 for table in names}


def export_viewbox(connection, dest_dir):
    return _export_tables(connection, ('agent_viewbox_boards', 'agent_viewbox_items'), dest_dir)


def export_current_work(connection, dest_dir):
    return _export_tables(connection, ('agent_current_work',), dest_dir)


def export_agent(connection, agent_id, dest):
    """Writes one JSON object, an array for each table, and returns the row counts by table."""
    counts = {}
    with _open(dest) as output:
        output.write('{\n')
        for table, cursor in _agent_sections(connection, agent_id, '*'):
            output.write((',\n' if counts else '') + f'  "{table}": [\n')
            counts[table] = _write_rows(output, cursor)
            output.write('\n  ]')
        output.write('\n}\n')
    return counts


def count_agent_rows(connection, agent_id):
    return {table: cursor.fetchone()[0] for table, cursor in _agent_sections(connection, agent_id, 'count(*)')}
