import copy
from dataclasses import fields
import json
import threading

from qorqut_operations.contracts import DomainError
from qorqut.extensions import Extension
from qorqut.management.identity import installation_owner, private_participants
from qorqut.native_chat import store as native_store

COMMUNICATION_PAGE = 200
# every table `_items` reads; a test checks the reads with SQLite's authorizer
ITEM_TABLES = frozenset({
    'installation', 'principals', 'agent_profiles', 'projects', 'owner_conversations', 'owner_conversation_messages',
    'owner_conversation_reads', 'native_replies', 'native_reads', 'tasks', 'task_moves', 'data_tables', 'signoffs',
    'focus_cards',
})
COMMUNICATION_TABLES = frozenset({'agent_messages', 'principals', 'agent_profiles'})  # what `_communications` adds
# a commit to one raises the change kind `attention`, so the dashboard reads again at once
ATTENTION_TABLES = frozenset({
    'owner_conversation_messages', 'owner_conversation_reads', 'native_replies', 'native_reads', 'agent_messages',
})
# last items per caller, shared by the two routes that poll them: (version of their tables, items)
_SHARED_LOCK = threading.Lock()
_SHARED = {}
_SHARED_LIMIT = 8


def _hook_tables(extensions):
    found = set()
    for extension in extensions:
        if type(extension).reply_notifications is Extension.reply_notifications:
            continue
        declared = getattr(extension, 'reply_notification_tables', None)
        if declared is None:
            return None
        found.update(declared)
    return frozenset(found)


def hook_tables(runtime):
    return _hook_tables(runtime.selection.extensions)


def source_version(changes, tables):
    """Every write counts while `tables` is unknown (None). Read it before the read it versions."""
    return list(changes.database_version() if tables is None else changes.tables_version(tables))


def _version_of(runtime, changes, tables):
    hooks = hook_tables(runtime)
    return source_version(changes, None if hooks is None else tables | hooks)


def items_version(runtime, changes):
    return _version_of(runtime, changes, ITEM_TABLES)


def replies_version(runtime, changes):
    return _version_of(runtime, changes, ITEM_TABLES | COMMUNICATION_TABLES)


def _communications(uow, after):
    """Visibility hints for agent-to-agent messages, without bodies; the cursor is agent_messages.event_id."""
    newest = uow.connection.execute('SELECT COALESCE(MAX(event_id),0) FROM agent_messages').fetchone()[0]
    if after is None:
        return {'items': [], 'next_cursor': newest, 'has_more': False}
    rows = uow.connection.execute("""SELECT m.event_id,m.id,m.sender_id,m.recipient_id,m.created_at,
        COALESCE(NULLIF(sp.display_name,''),NULLIF(s.display_name,''),'Agent') AS sender_name,
        COALESCE(NULLIF(rp.display_name,''),NULLIF(r.display_name,''),'Agent') AS recipient_name
        FROM agent_messages m JOIN principals s ON s.id=m.sender_id AND s.kind='agent'
        JOIN principals r ON r.id=m.recipient_id AND r.kind='agent'
        LEFT JOIN (SELECT agent_id,json_extract(profile_json,'$.display_name') AS display_name FROM agent_profiles) sp ON sp.agent_id=m.sender_id
        LEFT JOIN (SELECT agent_id,json_extract(profile_json,'$.display_name') AS display_name FROM agent_profiles) rp ON rp.agent_id=m.recipient_id
        WHERE m.event_id>? AND m.sender_id<>m.recipient_id ORDER BY m.event_id LIMIT ?""",
        (after, COMMUNICATION_PAGE + 1)).fetchall()
    more = len(rows) > COMMUNICATION_PAGE
    keys = ('event_id', 'id', 'sender_id', 'recipient_id', 'sender_name', 'recipient_name', 'created_at')
    items = [{key: row[key] for key in keys} for row in rows[:COMMUNICATION_PAGE]]
    return {'items': items, 'next_cursor': items[-1]['event_id'] if more else max(newest, after), 'has_more': more}


def _name(profile, *fallbacks):
    return next(filter(None, (profile.get('display_name'), profile.get('name'), *fallbacks)), 'Agent')


def _items(runtime, ctx, uow):
    service = runtime.application.private_conversations
    coordinator = private_participants(uow)[1]
    # only the one Ordubashy channel (no peer) notifies; the joined profile and slug are presentation only
    rows = uow.connection.execute("""SELECT c.*,m.id AS message_id,m.body,m.summary,m.created_at AS message_at,
        m.created_by,p.profile_json AS peer_profile_json,b.slug AS project_slug
        FROM owner_conversations c JOIN owner_conversation_messages m ON m.conversation_id=c.id
        LEFT JOIN owner_conversation_reads r ON r.conversation_id=c.id AND r.principal_id=?
        LEFT JOIN agent_profiles p ON p.agent_id=?
        LEFT JOIN projects b ON b.id=c.project_id
        WHERE c.peer_agent_id IS NULL AND m.author_role='coordinator' AND m.sequence>COALESCE(r.last_read_sequence,0)
        AND m.sequence=(SELECT MAX(latest.sequence) FROM owner_conversation_messages latest WHERE latest.conversation_id=c.id AND latest.author_role='coordinator')
        ORDER BY m.sequence DESC""", (ctx.principal_id, coordinator)).fetchall()
    items = []
    selections, memo = {}, {}  # one selection per project, refusals too; every channel is still checked
    for row in rows:
        project = row['project_id']
        source = {'type': row['source_type'], 'id': row['source_id'], 'project_id': project}
        if project not in selections:
            try:
                selections[project] = service.select(ctx, project, uow)
            except DomainError:
                selections[project] = None
        if selections[project] is None:
            continue
        try:
            if not service.channel_available(selections[project], source, uow, memo):
                continue
        except DomainError:
            continue
        items.append({'id': 'dm:' + row['message_id'], 'kind': 'thread', 'source': source,
                      'project': row['project_slug'], 'agent_id': coordinator,
                      'agent_name': _name(json.loads(row['peer_profile_json']) if row['peer_profile_json'] is not None else {}),
                      'text': (row['summary'] or row['body'])[:180], 'created_at': row['message_at'], 'unread': True})
    # completed replies indexed from the archive only, never partial output
    items += [{'id': 'gchat:' + reply['id'], 'kind': 'global', 'chat': True, 'agent_id': reply['agent_id'],
               'agent_name': _name(json.loads(reply['profile_json']), reply['agent_name']), 'text': reply['preview'][:180],
               'created_at': reply['completed_at'], 'unread': True, 'sequence': reply['completion_sequence']}
              for reply in native_store.unread_replies(uow.connection, ctx.principal_id)]
    for extension in runtime.selection.extensions:
        if runtime.selection.ready(extension.id):
            items.extend(extension.reply_notifications(uow))
    return items


def _shared_items(runtime, ctx, uow, changes, version):
    if changes is None:
        return _items(runtime, ctx, uow)
    # the request id differs on every request and decides nothing shown
    caller = (changes.nonce, tuple(getattr(ctx, item.name) for item in fields(ctx) if item.name != 'request_id'))
    with _SHARED_LOCK:
        found = _SHARED.get(caller)
    if found is not None and found[0] == version:
        return copy.deepcopy(found[1])
    items = _items(runtime, ctx, uow)
    entry = (version, copy.deepcopy(items))
    with _SHARED_LOCK:
        _SHARED.pop(caller, None)
        _SHARED[caller] = entry
        while len(_SHARED) > _SHARED_LIMIT:
            del _SHARED[next(iter(_SHARED))]
    return items


def replies(runtime, ctx, include_communications=False, communications_after=None, *, owner=None):
    """`owner` is the installation owner when the request already resolved it."""
    after = communications_after
    if after is not None and (isinstance(after, bool) or not isinstance(after, int) or after < 0):
        raise DomainError('validation_error', 'communications_after must be a non-negative integer')
    changes = getattr(runtime, 'changes', None)
    # before the read unit opens: a write during the build leaves the shared entry behind, never ahead
    version = items_version(runtime, changes) if changes is not None else None
    refusal = DomainError('forbidden', 'Reply notifications are owner-only')
    if owner is not None and (ctx.principal_kind != 'human' or ctx.principal_id != owner):
        raise refusal
    with runtime.database.read() as uow:
        if owner is None and (ctx.principal_kind != 'human' or ctx.principal_id != installation_owner(uow)):
            raise refusal
        items = _shared_items(runtime, ctx, uow, changes, version)
        communications = _communications(uow, after) if include_communications else None
    result = {'items': sorted(items, key=lambda item: (item['created_at'], item['id']))}
    if include_communications:
        result['communications'] = communications
    return result
