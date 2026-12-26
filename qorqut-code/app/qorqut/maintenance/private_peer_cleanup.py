"""Offline only. A row outside the reviewed set that refers into it blocks the apply; nothing is cascaded or backed up."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

from qorqut.inbox.owner_forwarding import NOTICE_SUMMARY, forwarded_id

ORIGINAL = 'Original: private Task conversation message '  # header of a forwarded notice
FORMAT = 'qorqut-v1.2-private-peer-cleanup'
VERSION = 1
NOTICE_KIND = 'private_conversation'
RECEIPT_OPERATIONS = ('owner_conversation_send', 'owner_conversation_mark_read')
CHUNK = 400
LISTED = 50
# Parent tables of removed rows, with the key column that foreign keys must name.
PARENTS = {'owner_conversations': 'id', 'owner_conversation_messages': 'id', 'agent_messages': 'id',
           'inbox_events': 'id'}
# The only triggers a touched table may carry; True marks the delete guards lifted during apply.
EXPECTED_TRIGGERS = {
    'owner_conversations': {},
    'owner_conversation_reads': {},
    'owner_conversation_messages': {'owner_conversation_messages_no_update': False,
                                    'owner_conversation_messages_no_delete': True},
    'inbox_events': {'inbox_events_immutable_update': False, 'inbox_events_immutable_delete': True},
    'inbox_deliveries': {'inbox_ack_immutable': False, 'inbox_delivery_required_immutable': False},
    'agent_messages': {'agent_messages_immutable_update': False, 'agent_messages_immutable_delete': True},
    'idempotency_receipts': {'idempotency_receipts_no_update': False},
}
# In delete order: receipts and deliveries first, parents last.
TABLES = ('idempotency_receipts', 'inbox_deliveries', 'agent_messages', 'inbox_events', 'owner_conversation_reads',
          'owner_conversation_messages', 'owner_conversations')


class CleanupError(Exception):
    """``details`` never carry message text."""

    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details


@dataclass(frozen=True)
class MaintenanceAuthorization:
    maintenance_authorized: bool
    writers_quiesced: bool
    reviewed_digest: str
    reference: str  # opaque id of the approval


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def sha(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def rows(connection, sql, parameters=()):
    return connection.execute(sql, parameters).fetchall()


def rollback(connection):
    if connection.in_transaction:
        try:
            connection.execute('ROLLBACK')
        except sqlite3.Error:
            pass
    return not connection.in_transaction


def chunks(values):
    values = list(values)
    for start in range(0, len(values), CHUNK):
        yield values[start:start + CHUNK]


def in_clause(values):
    return '(' + ','.join('?' * len(values)) + ')'


def _select_in(connection, sql, values):
    return [tuple(row) for part in chunks(values) for row in rows(connection, f'{sql} IN {in_clause(part)}', part)]


def table_exists(connection, name):
    return bool(rows(connection, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def _table_names(connection):
    return [row[0] for row in rows(
        connection, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def schema_inventory(connection):
    return [list(row) for row in rows(
        connection,
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]


def schema_fingerprint(connection):
    return sha(schema_inventory(connection))


def primary_key(connection, table):
    keyed = sorted((row[5], row[1]) for row in rows(connection, f'PRAGMA table_info({table})') if row[5])
    return tuple(name for _, name in keyed) or ('rowid',)


def _where(key):
    return ' AND '.join(f'{column}=?' for column in key)


def check_identity(connection, ordubashy_id):
    def refuse(message):
        return CleanupError('invalid_identity', message)

    if not isinstance(ordubashy_id, str) or not ordubashy_id:
        raise refuse('Name the resolved Ordubashy identity')
    installation = rows(connection, "SELECT owner_principal_id,management_coordinator_id FROM installation WHERE id='service'")
    if not installation or installation[0][1] != ordubashy_id or not installation[0][0]:
        raise refuse("The stated identity is not the registered owner's configured Ordubashy")
    profile = rows(connection, 'SELECT profile_json FROM agent_profiles WHERE agent_id=?', (ordubashy_id,))
    try:
        role = json.loads(profile[0][0])['role']['id'] if profile else None
    except (ValueError, KeyError, TypeError):
        role = None
    if role != 'ordubashy':
        raise refuse('The stated identity does not hold the Ordubashy role')
    return installation[0][0]


def deletion_set(connection, ordubashy_id, owner):
    conversations = {row[0]: (row[1], row[2]) for row in rows(
        connection, 'SELECT id,source_key,peer_agent_id FROM owner_conversations ORDER BY id')}
    peers = [peer for _, peer in conversations.values()]
    selected = sorted(identity for identity, (_, peer) in conversations.items() if peer not in (None, ordubashy_id))
    protected = {'null_peer': peers.count(None), 'explicit_ordubashy': peers.count(ordubashy_id)}
    # A source key that disagrees with its peer is ambiguous: refuse rather than guess.
    anomalies = sorted(identity for identity, (key, peer) in conversations.items()
                       if (peer is None and key.startswith('peer:'))
                       or (peer not in (None, ordubashy_id) and not key.startswith(f'peer:{peer}:')))
    messages = sorted(_select_in(
        connection, 'SELECT sequence,id,author_role FROM owner_conversation_messages WHERE conversation_id', selected))
    reads = sorted(_select_in(
        connection, 'SELECT conversation_id,principal_id FROM owner_conversation_reads WHERE conversation_id', selected))
    events = sorted(row[0] for row in _select_in(
        connection, "SELECT id FROM inbox_events WHERE source_type='owner_conversations' AND source_id", selected))
    message_ids = [message[1] for message in messages]
    notices, notice_events, mismatched = forwarded_notices(
        connection, owner, ordubashy_id, [message[1] for message in messages if message[2] == 'owner'])
    every_event = sorted({*events, *notice_events})
    chosen = {
        'owner_conversations': [(identity,) for identity in selected],
        'owner_conversation_messages': [(message[0],) for message in messages],
        'owner_conversation_reads': reads,
        'inbox_events': [(identity,) for identity in every_event],
        'inbox_deliveries': sorted(_select_in(
            connection, 'SELECT agent_id,event_id FROM inbox_deliveries WHERE event_id', every_event)),
        'agent_messages': [(identity,) for identity in notices],
        'idempotency_receipts': retired_receipts(connection, ordubashy_id, set(selected), set(message_ids)),
    }
    blockers = foreign_dependents(connection, chosen, {
        'owner_conversations': set(selected), 'owner_conversation_messages': set(message_ids),
        'agent_messages': set(notices), 'inbox_events': set(every_event)})
    for table, reason, found in (('owner_conversations', 'key_peer_mismatch', anomalies),
                                 ('agent_messages', 'notice_relationship_mismatch', sorted(mismatched))):
        if found:
            blockers.append({'table': table, 'reason': reason, 'count': len(found), 'ids': found[:LISTED]})
    blockers += trigger_blockers(connection)
    return {'chosen': chosen, 'blockers': blockers, 'protected': protected, 'conversations': selected,
            'messages': message_ids, 'events': events, 'notice_events': notice_events,
            'retained': retained_references(connection, set(every_event), set(message_ids))}


def forwarded_notices(connection, owner, ordubashy_id, owner_messages):
    """``(notice ids, event ids, mismatched ids)``"""
    if not owner_messages:
        return [], [], []
    recipients = {ordubashy_id} | {row[0] for row in rows(
        connection, 'SELECT DISTINCT recipient_id FROM agent_messages WHERE sender_id=? AND reply_to IS NULL '
                    'AND thread_id=id', (owner,))}
    candidates = {forwarded_id(NOTICE_KIND, message, recipient): (message, recipient)
                  for message in owner_messages for recipient in recipients}
    notices, events, mismatched = [], [], []
    for identity, event, *stored in _select_in(
            connection, 'SELECT id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,current_sender_id,'
                        'current_recipient_id FROM agent_messages WHERE id', sorted(candidates)):
        message, recipient = candidates[identity]
        headed = connection.execute('SELECT instr(body,?)>0 FROM agent_messages WHERE id=?',
                                    (f'{ORIGINAL}{message}, accepted ', identity)).fetchone()[0]
        announced = rows(connection, 'SELECT project_id,source_type,source_id,actor_id,event_type,summary '
                                     'FROM inbox_events WHERE id=?', (event,))
        delivered = rows(connection, 'SELECT agent_id FROM inbox_deliveries WHERE event_id=?', (event,))
        if (headed == 1 and stored == [None, owner, recipient, None, identity, owner, recipient] and announced
                and tuple(announced[0]) == (None, 'agent_messages', identity, owner, 'direct_message', NOTICE_SUMMARY)
                and [row[0] for row in delivered] == [recipient]):
            notices.append(identity)
            events.append(event)
        else:
            mismatched.append(identity)
    return sorted(notices), sorted(events), mismatched


def retired_receipts(connection, ordubashy_id, conversations, messages):
    found = []
    for *key, result in rows(
            connection, 'SELECT principal_id,target_namespace,operation_name,idempotency_key,result_json '
                        f'FROM idempotency_receipts WHERE operation_name IN {in_clause(RECEIPT_OPERATIONS)}',
            RECEIPT_OPERATIONS):
        try:
            data = (json.loads(result) or {}).get('data') or {}
            conversation, message = data.get('conversation') or {}, data.get('message') or {}
        except (ValueError, AttributeError):
            continue
        peer = conversation.get('agent_id')
        if (conversation.get('id') in conversations or message.get('id') in messages
                or (conversation.get('id') is None and peer not in (None, ordubashy_id))):
            found.append(tuple(key))
    return sorted(found)


def foreign_dependents(connection, chosen, parent_values):
    blockers = []
    for table in _table_names(connection):
        key = primary_key(connection, table)
        inside = set(chosen.get(table, ()))
        for foreign in rows(connection, f'PRAGMA foreign_key_list({table})'):
            parent, column, target = foreign[2], foreign[3], foreign[4]
            if parent not in PARENTS:
                continue
            blocker = {'table': table, 'column': column, 'parent': parent}
            if target not in (None, PARENTS[parent]):
                blockers.append({**blocker, 'reason': 'unsupported_foreign_key'})
                continue
            found = [row for row in _select_in(
                connection, f"SELECT {','.join(key)} FROM {table} WHERE {column}", sorted(parent_values[parent]))
                if row not in inside]
            if found:
                blockers.append({**blocker, 'reason': 'dependent_row', 'count': len(found),
                                 'ids': [list(row) for row in sorted(found)[:LISTED]]})
    return blockers


def trigger_blockers(connection):
    blockers = []
    for table, expected in EXPECTED_TRIGGERS.items():
        present = dict(tuple(row) for row in rows(
            connection, "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)))
        unexpected, missing = sorted(set(present) - set(expected)), sorted(set(expected) - set(present))
        changed = sorted(
            name for name, lifted in expected.items() if lifted and name in present
            and not (f'BEFORE DELETE ON {table}' in ' '.join(present[name].split()) and 'RAISE(ABORT' in present[name]))
        if unexpected or missing or changed:
            blockers.append({'table': table, 'reason': 'unexpected_triggers', 'unexpected': unexpected,
                             'missing': missing, 'changed': changed})
    return blockers


def _count_listed(connection, sql, count):
    total = 0
    for (text,) in rows(connection, sql):
        try:
            total += count(json.loads(text))
        except (ValueError, TypeError):
            continue
    return total


def retained_references(connection, events, messages):
    retained = {}
    if table_exists(connection, 'inbox_nudge_attempts'):
        retained['inbox_nudge_attempts_naming_a_deleted_event'] = _count_listed(
            connection, 'SELECT event_ids_json FROM inbox_nudge_attempts',
            lambda listed: bool(events & {item for item in listed if isinstance(item, int)}))
    for (table,) in rows(connection, "SELECT m.name FROM sqlite_master m JOIN pragma_table_info(m.name) c "
                                     "ON c.name='source_refs_json' WHERE m.type='table' "
                                     "AND m.name NOT LIKE 'sqlite_%' ORDER BY m.name"):
        retained[f'{table}_owner_message_sources_now_unavailable'] = _count_listed(
            connection, f'SELECT source_refs_json FROM "{table}" WHERE source_refs_json LIKE \'%owner_message%\'',
            lambda listed: sum(1 for item in listed if isinstance(item, dict)
                               and item.get('type') == 'owner_message' and item.get('id') in messages))
    return retained


def content_digests(connection, chosen):
    digests = {}
    for table in TABLES:
        sql = f'SELECT * FROM {table} WHERE {_where(primary_key(connection, table))}'
        hasher = hashlib.sha256()
        for identity in sorted(chosen[table]):
            hasher.update(canonical([[value.hex() if isinstance(value, bytes) else value for value in row]
                                     for row in rows(connection, sql, identity)]))
        digests[table] = hasher.hexdigest()
    return digests


def plan_of(connection, ordubashy_id, owner):
    found = deletion_set(connection, ordubashy_id, owner)
    chosen = found['chosen']
    plan = {'format': FORMAT, 'version': VERSION, 'ordubashy_id': ordubashy_id,
            'schema_fingerprint': schema_fingerprint(connection),
            'selection': {table: [list(item) for item in sorted(chosen[table])] for table in TABLES},
            'blockers': found['blockers'], 'content': content_digests(connection, chosen)}
    return plan, found


def empty(plan):
    return not any(plan['selection'].values())


@contextmanager
def _target(database, *, write):
    owned = not isinstance(database, sqlite3.Connection)
    if owned:
        path = Path(database) if isinstance(database, (str, Path)) else None
        if path is None or not path.is_absolute() or not path.is_file():
            raise CleanupError('invalid_target',
                               'Select one existing database file by absolute path or pass an open connection')
        connection = sqlite3.connect(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True,
                                     isolation_level=None, timeout=30)
        connection.execute('PRAGMA foreign_keys=ON')
    else:
        connection = database
        if connection.in_transaction:
            raise CleanupError('invalid_target', 'The supplied connection must not be inside a transaction')
        previous, connection.isolation_level = connection.isolation_level, None
    try:
        if connection.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
            raise CleanupError('foreign_keys_disabled',
                               'Foreign key enforcement must stay enabled on the target connection')
        yield connection
    finally:
        rollback(connection)
        if owned:
            connection.close()
        elif not connection.in_transaction:  # restoring it inside a transaction could commit failed work
            connection.isolation_level = previous


def inspect_target(database, *, ordubashy_id):
    with _target(database, write=False) as connection:
        connection.execute('BEGIN')
        try:
            plan, found = plan_of(connection, ordubashy_id, check_identity(connection, ordubashy_id))
        finally:
            connection.execute('ROLLBACK')
    return {'format': FORMAT, 'version': VERSION, 'plan': plan, 'digest': sha(plan), 'blocked': bool(plan['blockers']),
            'counts': {table: len(plan['selection'][table]) for table in TABLES}, 'protected': found['protected'],
            'retained_references': found['retained']}


def require_authorization(authorization, digest):
    if not (isinstance(authorization, MaintenanceAuthorization) and authorization.maintenance_authorized is True
            and authorization.writers_quiesced is True and isinstance(authorization.reference, str)
            and authorization.reference.strip() and authorization.reviewed_digest == digest):
        raise CleanupError('not_authorized',
                           'Apply needs the explicit maintenance and quiescence authorization for the reviewed digest')


def apply_cleanup(database, *, ordubashy_id, reviewed, authorization):
    """``reviewed`` is the unmodified ``inspect_target`` result."""
    plan, digest = (reviewed or {}).get('plan'), (reviewed or {}).get('digest')
    if not (isinstance(plan, dict) and isinstance(digest, str) and sha(plan) == digest and plan.get('format') == FORMAT
            and plan.get('version') == VERSION and plan.get('ordubashy_id') == ordubashy_id):
        raise CleanupError('invalid_plan', 'Supply the unmodified reviewed inspection for this Ordubashy identity')
    require_authorization(authorization, digest)
    with _target(database, write=True) as connection:
        try:
            connection.execute('BEGIN IMMEDIATE')
            result = apply_in_transaction(connection, ordubashy_id, plan, digest)
            connection.execute('COMMIT')
        except BaseException as error:
            undone = rollback(connection)  # before the connection settings are restored
            if not isinstance(error, sqlite3.Error):
                raise
            prefix = ('The cleanup was rolled back' if undone else
                      'The cleanup failed and its transaction could not be rolled back; close the connection '
                      'without committing')
            raise CleanupError('apply_failed', f'{prefix}: {error}') from None
    return result


def _counts(connection):
    return {table: connection.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in TABLES}


def apply_in_transaction(connection, ordubashy_id, reviewed_plan, digest):
    owner = check_identity(connection, ordubashy_id)
    current, found = plan_of(connection, ordubashy_id, owner)
    if current['blockers']:
        raise CleanupError('blocked', 'Dependents outside the reviewed set refer to it; nothing was changed',
                           blockers=current['blockers'])
    if current['schema_fingerprint'] != reviewed_plan['schema_fingerprint']:
        raise CleanupError('schema_changed', 'The target schema differs from the reviewed schema')
    if empty(current):
        if empty(reviewed_plan) or not any(exists(connection, table, identity) for table in TABLES
                                           for identity in reviewed_plan['selection'][table]):
            return {'applied': False, 'noop': True, 'digest': digest, 'removed': dict.fromkeys(TABLES, 0),
                    'schema_fingerprint': current['schema_fingerprint']}
        raise CleanupError('target_changed', 'The target differs from the reviewed deletion set')
    if sha(current) != digest:
        raise CleanupError('target_changed', 'The target differs from the reviewed deletion set; inspect it again')
    before = _counts(connection)
    violations = rows(connection, 'PRAGMA foreign_key_check')
    chosen = found['chosen']
    lifted = lifted_triggers(connection, chosen)
    for name, _ in lifted:
        connection.execute(f'DROP TRIGGER {name}')
    removed = {}
    for table in TABLES:
        statement = f'DELETE FROM {table} WHERE {_where(primary_key(connection, table))}'
        removed[table] = sum(delete_row(connection, statement, identity) for identity in sorted(chosen[table]))
        if removed[table] != len(chosen[table]):
            raise CleanupError('apply_failed', f'{table} did not delete exactly the reviewed rows')
    for _, sql in lifted:
        connection.execute(sql)
    fingerprint = schema_fingerprint(connection)
    remaining, _ = plan_of(connection, ordubashy_id, owner)
    if fingerprint != reviewed_plan['schema_fingerprint'] or not empty(remaining) or remaining['blockers']:
        raise CleanupError('apply_failed', 'The cleanup did not leave the reviewed schema and an empty deletion set')
    if rows(connection, 'PRAGMA foreign_key_check') != violations:
        raise CleanupError('apply_failed', 'The cleanup changed the foreign-key state')
    if _counts(connection) != {table: before[table] - removed[table] for table in TABLES}:
        raise CleanupError('apply_failed', 'Surviving row counts differ from the reviewed outcome')
    return {'applied': True, 'noop': False, 'digest': digest, 'removed': removed, 'schema_fingerprint': fingerprint}


def delete_row(connection, statement, identity):
    return connection.execute(statement, identity).rowcount


def lifted_triggers(connection, chosen):
    wanted = [name for table, guards in EXPECTED_TRIGGERS.items() if chosen.get(table)
              for name, lifted in guards.items() if lifted]
    found = dict(tuple(row) for row in rows(connection, "SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    if not all(found.get(name) for name in wanted):
        raise CleanupError('schema_changed', 'An expected immutability trigger is missing')
    return [(name, found[name]) for name in wanted]


def exists(connection, table, identity):
    return bool(rows(connection, f'SELECT 1 FROM {table} WHERE {_where(primary_key(connection, table))}', identity))
