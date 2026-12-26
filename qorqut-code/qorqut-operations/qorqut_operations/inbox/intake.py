"""The intake read of ``inbox_list``: the contract fields of a row, the older unfinished work and one event's detail.

The shapes are ``InboxListRow``, ``InboxDetail`` and ``FullInboxDetail`` of the host's intake contract. Everything here
reads: nothing claims work or changes a submission. ``service`` is the ``InboxService``; every call runs in its unit of
work, for the agent it already authorized.
"""
from __future__ import annotations

import json

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError

from ..global_agents import is_coordinator
from .event_ids import names as event_names
from .intake_ledger import LEDGER_EVENT, IntakeLedger, kind_of

SUMMARY_LIMIT = 200
# Refusals of one item that put its event in needs_attention.
ATTENTION_REFUSALS = 3
# The row and detail ``schema_version`` of an input that stores none.
UNSTORED_SCHEMA_VERSION = 1
# The item kind an open clause asks for, by the kind a submission stores it under.
CLAUSE_ASKS = {'informational': 'information', 'question': 'answer', 'request': 'track'}
# A reopened clause keeps its whole earlier disposition in ``was``.
EARLIER_ASKS = {'done': 'result', 'answered': 'answer', 'tracked': 'track', 'waiting': 'dependency',
                'blocked': 'blocker', 'no_action': 'information'}
LINK_TYPES = frozenset({'signoff', 'task', 'outcome', 'calendar_event', 'receipt'})


def submission(uow, identity):
    """One submission with its handling state and recorded refusals, or ``None`` when it has no state."""
    row = uow.connection.execute('SELECT s.status,s.lease_until,s.clauses_json,s.dispositions_json,p.status_revision,'
        'p.input_kind,p.payload_json,p.proposal_json FROM signoff_submissions p JOIN signoff_submission_state s '
        'ON s.submission_id=p.id WHERE p.id=?', (identity,)).fetchone()
    if row is None:
        return None
    ledger = IntakeLedger(uow).get(('signoff_submission', identity))
    return {**dict(row), 'clauses': json.loads(row['clauses_json'] or '[]'),
            'dispositions': {entry['clause_id']: entry for entry in json.loads(row['dispositions_json'] or '[]')},
            'refusals': ledger['refusals_json'] if ledger else {}}


def owner_message(uow, source):
    """The same of an owner note, private thread message or chat message, which the ledger alone keeps."""
    row = IntakeLedger(uow).get(source)
    if row is None:
        return {'status': 'pending', 'clauses': [], 'dispositions': {}, 'refusals': {}}
    return {'status': 'handled' if row['handled_at'] else 'pending', 'clauses': row['clauses_json'] or [],
            'dispositions': {entry['clause_id']: entry for entry in row['dispositions_json'] or []},
            'refusals': row['refusals_json']}


def recorded(entry):
    """Whether a clause's disposition is valid: not reopened, and not waiting for the host to fill in a chat reply."""
    return entry is not None and entry['kind'] != 'reopened' and 'pending_reply' not in entry


def status(found):
    if found is None:
        return 'unavailable'
    if found['status'] in {'handled', 'blocked'}:
        return found['status']
    kinds = [entry['kind'] for entry in found['dispositions'].values()]
    if 'reopened' in kinds or any(entry['count'] >= ATTENTION_REFUSALS for entry in found['refusals'].values()):
        return 'needs_attention'
    return 'partial' if kinds else 'open'


def owner_record(service, row, uow):
    """The owner's own words an event without a submission carries, as ``{kind, record, notes}``, or ``None``."""
    installation = uow.repository('installation').get('service')
    owner = installation and installation['owner_principal_id']
    record = {'type': service.item_types.get(row['source_type'], row['source_type']), 'id': row['source_id']}
    if row['source_type'] == LEDGER_EVENT:
        # The message came earlier; conversation_history_get reads it by this ID.
        return {'kind': kind_of(row['source_id']), 'record': record, 'notes': [{'id': row['source_id']}]}
    if row['source_type'] == 'agent_messages':
        # The owner's own message to an agent's inbox, as one from Telegram is.
        message = uow.connection.execute('SELECT id,body FROM agent_messages WHERE id=? AND sender_id=? AND current_sender_id=?',
                                         (row['source_id'], owner, owner)).fetchone()
        return None if message is None else {'kind': 'owner_chat', 'record': record,
                                             'notes': [{'id': 'message:' + message['id'], 'text': message['body']}]}
    if row['source_type'] == 'owner_conversations':
        message = service.host.owner_thread_message(row, uow)
        return None if message is None else {'kind': 'owner_thread', 'record': message['record'],
                                             'notes': [{'id': message['id'], 'text': message['text']}]}
    if row['source_type'] == 'signoffs':
        visibility = json.loads(row['visibility_json'] or '{}')
        named = [*visibility.get('note_ids', []), visibility.get('response_note_id')]
        prefix = 'signoff-note:'
        notes = uow.connection.execute('SELECT id,body FROM signoff_notes WHERE signoff_id=? AND created_by=? '
            'AND id IN (SELECT value FROM json_each(?)) ORDER BY sequence',
            (row['source_id'], owner, json.dumps([identity for identity in named if identity]))).fetchall()
    elif row['source_type'] == 'focus_cards':
        prefix = 'focus-note:'
        notes = uow.connection.execute('SELECT id,body FROM focus_notes WHERE card_id=? AND created_by=? '
            'AND created_at<=? ORDER BY created_at DESC LIMIT 1',
            (row['source_id'], owner, row['created_at'])).fetchall() if (
            row['actor_id'] == owner and 'note_added' in row['event_type'].split(',')) else []
    else:
        prefix = 'task-note:'
        # A comment's event is about the item it stands on. Naming every scope, the item types and the item lets the index find
        # the comments without reading the whole table.
        notes = uow.connection.execute('SELECT id,body FROM thread_messages WHERE (project_id IS NULL OR project_id IN '
            "(SELECT id FROM projects)) AND item_type IN ('task','action','table') AND item_id=? AND event_id=? "
            "AND kind='comment' AND author_id=? AND recorder_id=? ORDER BY created_at,id",
            (row['source_id'], row['id'], owner, owner)).fetchall()
    if not notes:
        return None
    return {'kind': 'owner_note', 'record': record,
            'notes': [{'id': prefix + note['id'], 'text': note['body']} for note in notes]}


def keeps_ledger(ctx, uow):
    """Whether the caller is the current Ordubashy in person, whose intake ledger holds the owner's notes and threads. For
    any other agent an event with a note is a notification."""
    return is_coordinator(uow.connection, ctx.principal_id)


def record_status(uow, record):
    """The state of an event that carries one or more of the owner's own messages."""
    states = [status(owner_message(uow, (record['kind'], note['id']))) for note in record['notes']]
    if len(set(states)) == 1:
        return states[0]
    return 'needs_attention' if 'needs_attention' in states else 'partial'


# The events the stored owner messages of a JSON list were delivered with, by the form of their source ID. No index leads
# from a message to its event: each statement sets the messages aside and passes over the events once for all of them.
_EVENTS = {
    'thread': 'WITH m AS MATERIALIZED (SELECT id,conversation_id,created_at FROM owner_conversation_messages '
              'WHERE id IN (SELECT value FROM json_each(?))) SELECT m.id,e.id FROM inbox_events e CROSS JOIN m '
              "ON e.source_id=m.conversation_id AND e.created_at=m.created_at WHERE e.source_type='owner_conversations' "
              "AND e.event_type='private_message'",
    # The key begins with the project: naming every scope lets it find the messages without reading the whole table.
    'task-note': 'SELECT id,event_id FROM thread_messages WHERE (project_id IS NULL OR project_id IN (SELECT id FROM projects)) '
                 'AND id IN (SELECT value FROM json_each(?)) AND event_id IS NOT NULL',
    'signoff-note': 'WITH n AS MATERIALIZED (SELECT id,signoff_id FROM signoff_notes WHERE id IN (SELECT value FROM json_each(?))) '
                    'SELECT n.id,e.id FROM inbox_events e CROSS JOIN n ON e.source_id=n.signoff_id '
                    "WHERE e.source_type='signoffs' AND e.visibility_json LIKE '%'||n.id||'%'",
    'focus-note': 'WITH n AS MATERIALIZED (SELECT id,card_id,created_at FROM focus_notes WHERE id IN (SELECT value FROM json_each(?))) '
                  'SELECT n.id,e.id FROM inbox_events e CROSS JOIN n ON e.source_id=n.card_id AND e.created_at>=n.created_at '
                  "WHERE e.source_type='focus_cards'",
    'message': 'SELECT id,event_id FROM agent_messages WHERE id IN (SELECT value FROM json_each(?))',
}


def message_events(uow, source_ids):
    """For each of these owner messages, the IDs of the inbox events written when it was. A chat message has none."""
    found = {identity: [] for identity in source_ids}
    for head, query in _EVENTS.items():
        named = [identity.partition(':')[2] for identity in found if identity.partition(':')[0] == head]
        if named:
            for identity, event in uow.connection.execute(query, (json.dumps(named),)).fetchall():
                found[f'{head}:{identity}'].append(event)
    return found


def all_events(uow, source_ids):
    """``message_events``, and the later events about each message itself, as when one of its clauses reopened."""
    found = message_events(uow, source_ids)
    for identity, event in uow.connection.execute('SELECT source_id,id FROM inbox_events WHERE source_type=? '
            'AND source_id IN (SELECT value FROM json_each(?))', (LEDGER_EVENT, json.dumps(list(found)))).fetchall():
        found[identity].append(event)
    return found


def events_of(service, ctx, source, uow, events=None):
    """``(event, its owner record)`` for each event that brought this owner message to the agent. A caller with many
    messages reads ``all_events`` once and passes this one's."""
    found = []
    for event in all_events(uow, [source[1]])[source[1]] if events is None else events:
        row = uow.connection.execute('SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
            'WHERE d.agent_id=? AND e.id=?', (ctx.principal_id, event)).fetchone()
        record = row and owner_record(service, row, uow)
        if record and any(note['id'] == source[1] for note in record['notes']):
            found.append((row, record))
    return found


def version(row, found):
    """The source version a write on this event must name, or ``None`` when the event has none."""
    value = found['status_revision'] if found else row['source_revision']
    return value if value is not None and value >= 1 else None


def add_row_fields(service, ctx, row, item, uow):
    """Put the contract's row fields on a pending item, beside today's fields."""
    identity = item.get('submission_id')
    found = submission(uow, identity) if identity else None
    record = None if identity else owner_record(service, row, uow)
    kind = 'signoff_submission' if identity else record['kind'] if record else 'notification'
    item.update(kind=kind, status=(status(found) if identity else
                        record_status(uow, record) if record and keeps_ledger(ctx, uow) else 'open'),
                schema_version=item.get('submission_schema_version', UNSTORED_SCHEMA_VERSION),
                owner_note=bool(item.get('has_owner_note')) or kind == 'owner_note', submission_id=identity,
                summary=(item['summary'] or '')[:SUMMARY_LIMIT])
    source_version = version(row, found)
    if source_version is not None:
        item['source_version'] = source_version


def unfinished(service, ctx, uow, *, through, cap):
    """Up to ``cap`` rows at or below the cursor whose owner input is not handled and that nobody is working on:
    pending, blocked, needing attention or left by an expired claim. Those needing attention come first, then the
    oldest."""
    now = timestamp(service.clock)
    waiting = []
    for row in uow.connection.execute('SELECT e.*,s.submission_id AS handling FROM inbox_events e '
            'JOIN inbox_deliveries d ON d.event_id=e.id JOIN signoff_submission_state s ON s.event_id=e.id '
            "WHERE d.agent_id=? AND e.id<=? AND s.status<>'handled' ORDER BY e.id", (ctx.principal_id, through)).fetchall():
        found = submission(uow, row['handling'])
        attention = status(found) == 'needs_attention'
        live = found['status'] == 'processing' and found['lease_until'] is not None and found['lease_until'] > now
        if attention or not live:
            waiting.append((not attention, row['id'], row))
    kept = uow.connection.execute("SELECT source_kind,source_id FROM intake_ledger WHERE handled_at IS NULL "
        "AND source_kind<>'signoff_submission'").fetchall() if keeps_ledger(ctx, uow) else ()
    events = all_events(uow, [source['source_id'] for source in kept]) if kept else {}
    for source in kept:
        # The newest event stands for the message: a reopened one has its first event and the one that says so.
        for row, record in sorted(events_of(service, ctx, tuple(source), uow, events[source['source_id']]),
                                  key=lambda found: found[0]['id'])[-1:]:
            if row['id'] <= through:
                waiting.append((record_status(uow, record) != 'needs_attention', row['id'], row))
    chosen = []
    for _, identity, row in sorted({entry[1]: entry for entry in waiting}.values(), key=lambda entry: entry[:2]):
        if len(chosen) >= cap:
            break
        row = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (identity,)).fetchone()
        if service.event_visible(ctx, row, uow):
            chosen.append(service.page_item(ctx, row, uow))
    return chosen


def listed(service, ctx, uow, *, after=0, limit=20):
    """Older unfinished work (inside ``limit``, at most half of it), then the page above ``after``. The cursor comes
    from that page alone, so paging ends."""
    older = unfinished(service, ctx, uow, through=after, cap=limit // 2) if after else []
    page = service.pending(ctx, uow, after=after, limit=limit - len(older))
    return {**page, 'items': shown(service, ctx, uow, older + page['items'])}


def shown(service, ctx, uow, items):
    """Page items as ``inbox_list`` shows them: with their intake fields and their public id."""
    public = event_names(uow, [item['id'] for item in items])
    for item in items:
        row = uow.connection.execute('SELECT * FROM inbox_events WHERE id=?', (item['id'],)).fetchone()
        add_row_fields(service, ctx, row, item, uow)
        item['id'] = public[item['id']]
    return items


def of_events(service, ctx, uow, events):
    """What ``listed`` shows of exactly ``events``, in its order: those still pending for this agent and visible to it."""
    rows = uow.connection.execute('SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
        'WHERE d.agent_id=? AND d.acknowledged_at IS NULL AND e.id IN (SELECT value FROM json_each(?)) ORDER BY e.id',
        (ctx.principal_id, json.dumps(list(events)))).fetchall()
    return shown(service, ctx, uow, [service.page_item(ctx, row, uow) for row in rows
                                     if service.event_visible(ctx, row, uow)])


def asks(found):
    """The persisted clauses with no valid disposition, each with its whole text; the transport cuts the compact form."""
    result = []
    for clause in found['clauses']:
        disposition = found['dispositions'].get(clause['id'])
        if disposition and disposition['kind'] != 'reopened':
            continue
        kind = EARLIER_ASKS[disposition['was']['kind']] if disposition else CLAUSE_ASKS[clause['kind']]
        result.append({'clause': 'c%d' % (int(clause['id'].rsplit(':', 1)[1]) + 1), 'kind': kind,
                       'text': clause['text']})
    return result


def links(uow, identity, found):
    """What the dispositions and the submission's Task bindings point at, each once, and the receipts among it."""
    refs = [entry['ref'] for entry in found['dispositions'].values() if entry.get('ref')]
    refs += [{'type': 'task', 'id': row['task_id']} for row in uow.connection.execute(
        'SELECT task_id FROM signoff_submission_tasks WHERE submission_id=? ORDER BY created_at,followup_key', (identity,))]
    linked = list({(ref['type'], ref['id']): {'type': ref['type'], 'id': ref['id']}
                   for ref in refs if ref['type'] in LINK_TYPES}.values())
    receipts = [ref['id'] for ref in linked if ref['type'] == 'receipt']
    receipts += [entry['evidence']['id'] for entry in found['dispositions'].values()
                 if (entry.get('evidence') or {}).get('kind') == 'receipt']
    return linked, list(dict.fromkeys(receipts))


def missing_evidence(found):
    """The recorded refusals, whose item keys are ``c<N>:<item kind>``."""
    result = []
    for key, entry in sorted(found['refusals'].items()):
        clause, kind = key.split(':', 1)
        result.append({'clause': clause, 'kind': kind, 'fields': entry['fields']})
    return result


def choices(uow, row):
    """What the owner chose on a Signoff answered before submissions were kept. The card holds its latest answer only."""
    latest = uow.connection.execute("SELECT max(id) FROM inbox_events WHERE source_type='signoffs' AND source_id=? "
        "AND ','||event_type||',' LIKE '%,response_submitted,%'", (row['source_id'],)).fetchone()[0]
    if latest != row['id']:
        return {'choices_replaced': 'A later response replaced this one; read the Signoff'}
    card = uow.connection.execute('SELECT preview_json,decision_json FROM signoffs WHERE id=?',
                                  (row['source_id'],)).fetchone()
    return {'form': json.loads(card['preview_json'] or '{}').get('input'),
            'decision': json.loads(card['decision_json'] or 'null')}


def detail(service, ctx, uow, event):
    """One event of this agent: the exact input and what it still needs."""
    row = uow.connection.execute('SELECT e.* FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id '
        'WHERE d.agent_id=? AND e.id=?', (ctx.principal_id, event)).fetchone()
    if not row or not service.event_visible(ctx, row, uow):
        raise DomainError('not_found', 'Inbox item is unavailable')
    item = service.page_item(ctx, row, uow, whole=True)
    public = event_names(uow, [row['id']])[row['id']]
    identity = submitted = item.get('submission_id')
    found = submission(uow, identity) if identity else None
    record = None if identity else owner_record(service, row, uow)
    if identity:
        if found is None:
            raise DomainError('not_found', 'Inbox item is unavailable')
        value = {'input_kind': found['input_kind'], 'payload': json.loads(found['payload_json']),
                 'proposal': json.loads(found['proposal_json'])}
    elif 'message' in item:
        value = item['message']
    elif record:
        value = {'record': record['record'], 'notes': record['notes']}
    else:
        value = {**item, 'id': public}
        if row['source_type'] == 'signoffs' and 'response_submitted' in row['event_type'].split(','):
            value.update(choices(uow, row))
    noted = record if record and keeps_ledger(ctx, uow) else None
    if noted and len(record['notes']) == 1:
        # One message: what is stored for it. Several are each resolved by their own source.
        identity = record['notes'][0]['id']
        found = owner_message(uow, (record['kind'], identity))
    result = {'input': value, 'asks': asks(found) if found else [], 'links': [], 'receipt_ids': [],
              'missing_evidence': missing_evidence(found) if found else []}
    if 'linked_tasks' in item:
        result['linked_tasks'] = item['linked_tasks']
    if found:
        result['links'], result['receipt_ids'] = links(uow, identity, found)
    source_version = version(row, found if submitted else None)
    if source_version is not None:
        result['source_version'] = source_version
    if noted and len(record['notes']) > 1:
        left = [note['id'] for note in record['notes']
                if owner_message(uow, (record['kind'], note['id']))['status'] != 'handled']
        if left:
            result['next_action'] = {'tool': 'inbox_resolve', 'arguments': {'source': {'kind': record['kind'], 'id': left[0]}}}
    elif not found or found['status'] != 'handled':
        arguments = {'event_id': public}
        if source_version is not None:
            arguments['expected_version'] = source_version
        result['next_action'] = {'tool': 'inbox_resolve', 'arguments': arguments}
    refs = ([{'type': 'task', 'id': row['source_id'], 'project_id': row['project_id']}]
            if row['source_type'] == 'tasks' else [])
    refs += [{'type': 'task', 'id': link['id'], 'project_id': None} for link in result['links'] if link['type'] == 'task']
    written = [item['message']['body']] if 'message' in item else []
    if record:
        written += [note['text'] for note in record['notes'] if note.get('text')]
    if submitted:
        payload = value['payload']
        written += [payload[key] for key in ('notes', 'text', 'feedback') if isinstance(payload.get(key), str)]
        written += [answer['notes'] for answer in payload.get('answers') or ()
                    if isinstance(answer, dict) and isinstance(answer.get('notes'), str)]
    named = service.host.named_tasks(ctx, refs, '\n'.join(filter(None, written)), uow)
    if named:
        result.update(named)
    return result
