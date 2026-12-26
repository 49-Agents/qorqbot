from dataclasses import replace
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, UUID, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, Principal, new_id, plain
from qorqut_operations.conversations import SUMMARY, author, normalize_summary, participants
from qorqut_operations.discussion.threads import RELAY, attribution, read_attribution, save_attribution
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind
from qorqut_operations.signoffs.notes import note_refs_schema

from qorqut.agents.global_scope import active_project_participant
from qorqut.management.identity import installation_owner, private_participants

AUDIENCE = 'owner_ordubashy'
EVENT_SOURCE = 'owner_conversations'
EVENT_SUMMARY = 'Private message from the owner'
SIGNOFF_MESSAGE = 'signoff_owner_message_v1'
DELIVERY_BATCH = 100
SOURCE = schema({'type': {'enum': ['task', 'signoff', 'reference', 'project', 'table']},
                 'id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                 'project_id': {'type': ['string', 'null']}}, ('type', 'id'))
# ``agent_id`` and ``peer_role`` may only restate the one Ordubashy channel.
FIELDS = {'agent_id': UUID, 'peer_role': {'enum': ['ordubashy']}, 'scope': {'enum': ['project', 'global']}, 'source': SOURCE}
# Refusals that mean "this source cannot be read now": lists skip such a source instead of failing.
UNAVAILABLE = {'forbidden', 'not_found', 'policy_denied', 'validation_error', 'operation_unavailable',
               'management_unavailable', 'busy', 'document_unavailable', 'context_refresh_required', 'record_moved'}
EMPTY_STATE = {'private_unread': False, 'private_message_count': 0}
MAX_SEQUENCE = 9223372036854775807


def source_key(kind, project_id, identity):
    return 'reference:' + identity if kind == 'reference' else 'source:' + (project_id or 'global') + ':' + kind + ':' + identity


# Only a NULL ``peer_agent_id`` row is a channel; the others are retired per-worker channels and are never read.
def conversation_row(uow, key):
    return uow.connection.execute('SELECT * FROM owner_conversations WHERE source_key=? AND peer_agent_id IS NULL',
                                  (key,)).fetchone()


def message_count(uow, conversation_id):
    return uow.connection.execute('SELECT count(*) FROM owner_conversation_messages WHERE conversation_id=?',
                                  (conversation_id,)).fetchone()[0]


def _cursor_row(uow, conversation_id, principal_id):
    return uow.connection.execute('SELECT last_read_sequence FROM owner_conversation_reads '
                                  'WHERE conversation_id=? AND principal_id=?', (conversation_id, principal_id)).fetchone()


def read_cursor(uow, conversation_id, principal_id):
    row = _cursor_row(uow, conversation_id, principal_id)
    return row['last_read_sequence'] if row else 0


def has_unread(uow, conversation_id, last_read_sequence):
    return bool(uow.connection.execute("SELECT 1 FROM owner_conversation_messages WHERE conversation_id=? "
                                       "AND author_role='coordinator' AND sequence>? LIMIT 1",
                                       (conversation_id, last_read_sequence)).fetchone())


def private_index(ctx, bindings, uow):
    """``{source_key: counters}`` for many card bindings in one query; unread is shown to the owner alone."""
    keys = {source_key(b['type'], b.get('project_id'), b['id']) for b in bindings}
    if not keys:
        return {}
    owner = installation_owner(uow)
    reader = owner if owner and ctx.principal_kind == 'human' and ctx.principal_id == owner else None
    coordinator = private_participants(uow)[1]
    if not reader and not (coordinator and ctx.principal_kind == 'agent' and ctx.principal_id == coordinator):
        return {}
    rows = uow.connection.execute(
        'SELECT c.source_key AS key,'
        ' (SELECT count(*) FROM owner_conversation_messages m WHERE m.conversation_id=c.id) AS total,'
        " (SELECT count(*) FROM owner_conversation_messages m WHERE m.conversation_id=c.id"
        "    AND m.author_role='coordinator' AND m.sequence>COALESCE("
        '      (SELECT r.last_read_sequence FROM owner_conversation_reads r'
        '        WHERE r.conversation_id=c.id AND r.principal_id=?),0)) AS unread'
        ' FROM owner_conversations c WHERE c.peer_agent_id IS NULL AND c.source_key IN ('
        + ','.join('?' * len(keys)) + ')', (reader, *keys)).fetchall()
    return {row['key']: {'private_unread': bool(reader) and bool(row['unread']), 'private_message_count': row['total']}
            for row in rows}


def private_state(ctx, binding, uow):
    key = source_key(binding['type'], binding.get('project_id'), binding['id'])
    return private_index(ctx, [binding], uow).get(key, dict(EMPTY_STATE))


def visible_conversation(app, ctx, conversation_id, uow):
    service = getattr(app, 'private_conversations', None)
    return bool(service and service.readable(ctx, conversation_id, uow))


def _once(memo, key, compute):
    if memo is None:
        return compute()
    if key not in memo:
        try:
            memo[key] = (True, compute())
        except DomainError as error:
            memo[key] = (False, error)
    done, value = memo[key]
    if not done:
        raise value.with_traceback(None)
    return value


def _scope_args(selected):
    return {'scope': 'global'} if selected.project_id is None else {}


class PrivateConversations:
    def __init__(self, inbox, *, clock=None, references=None):
        # ``references`` is the Signoff notes' reference reader, so messages link records exactly as notes do.
        self.inbox, self.app, self.domains, self.references = inbox, inbox.app, inbox.domains, references
        self.clock = clock or getattr(inbox, 'clock', utc_clock)

    def register(self, registry=None):
        from .thread_views import directory, related
        registry = registry or self.app.registry
        found = References(Ref(('source',), absent='keep'), kinds={**KINDS, 'signoff': reference_kind(self.app.signoffs)})

        def complete(app, ctx, arguments, uow):
            # A selected project owns an unnamed source; only Global looks the project up from the id.
            return arguments if ctx.project_id is not None else found(app, ctx, arguments, uow)

        def namespace(ctx, args):
            return 'global' if args.get('scope') == 'global' else 'project:' + (ctx.project_id or '')

        def add(name, fields, required=('source',), *, owner_only=False, **options):
            settings = dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
                            complete_references=complete, global_capability='read_global_context',
                            resolve_namespace=namespace)
            if owner_only:
                settings.update(owner_only=True, exposure=frozenset({'dashboard', 'worker'}))
            registry.register(OperationDescriptor(name, schema(fields, required), **{**settings, **options}))

        def read(method):
            return {'effect_kind': 'read', 'read': lambda c, a, o, u: method(c, a, u)}

        add('owner_conversation_peers', FIELDS, owner_only=True, **read(self.peers),
            description=instruction_text('private-conversations-show-the-owner-s-one-private-channel'))
        add('owner_conversation_get', {**FIELDS, 'before': {'type': 'integer', 'minimum': 1},
                                       'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
            **read(self.read), description=instruction_text('private-conversations-read-the-private-owner-ordubashy-conversation-on'))
        add('owner_conversation_send', {
            **FIELDS, 'text': {'type': 'string', 'minLength': 1, 'maxLength': 20000}, 'summary': SUMMARY, 'relay': RELAY,
            **self.refs_field(), 'expected_conversation_revision': {'type': 'integer', 'minimum': 1}}, ('source', 'text'),
            prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay,
            description=instruction_text('private-conversations-send-one-private-message-to-the-owner'))
        add('owner_conversation_mark_read', {**FIELDS, 'sequence': {'type': 'integer', 'minimum': 0}},
            ('source', 'sequence'), owner_only=True, prepare=self.prepare_mark, apply=self.apply_mark,
            replay_validator=self.validate_replay, description=instruction_text('private-conversations-record-the-owner-s-private-read-position'))
        add('owner_conversations_list', {'scope': {'const': 'global'}, 'before': {'type': 'integer', 'minimum': 1},
                                         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, (), owner_only=True,
            scope_kinds=frozenset({'global'}), complete_references=None, resolve_namespace=lambda c, a: 'global',
            **read(lambda c, a, u: directory(self, c, a, u)),
            description=instruction_text('private-conversations-list-readable-owner-ordubashy-threads-by-their'))
        add('owner_conversation_related', {**FIELDS, 'offset': {'type': 'integer', 'minimum': 0},
                                           'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
                                           'notes_audience': {'enum': ['owner', 'all']}}, owner_only=True,
            **read(lambda c, a, u: related(self, c, a, u)),
            description=instruction_text('private-conversations-read-related-records-for-visual-thread-context'))
        self.app.private_conversations = self
        return self

    def refs_field(self):
        if self.references is None:
            return {}
        return {'refs': {**note_refs_schema(self.references.service.ports.references.targets), 'description': (
            'Records this message is about (for example a signoff or a task), each {type, id}. The owner sees each as a '
            'link that opens the record. Each must be readable by you in this conversation’s scope.')}}

    def linked(self, ctx, source, refs, uow, *, strict=True):
        if not refs or self.references is None:
            return []
        selected = self.select(self.app.current_context(ctx, uow), source['project_id'], uow)
        return self.references.references(selected, list(refs), uow, strict=strict)

    def participants(self, uow, ctx=None, args=None):
        owner, coordinator = private_participants(uow)
        args = args or {}
        selected = args.get('agent_id')
        if (selected is not None and selected != coordinator) or args.get('peer_role', 'ordubashy') != 'ordubashy':
            raise DomainError('forbidden', 'The only private owner channel is with Ordubashy')
        return owner, coordinator

    def role(self, ctx, uow, args=None):
        owner, coordinator = self.participants(uow, ctx, args)
        if owner and ctx.principal_kind == 'human' and ctx.principal_id == owner:
            return 'owner'
        if coordinator and ctx.principal_kind == 'agent' and ctx.principal_id == coordinator:
            return 'coordinator'
        raise DomainError('forbidden', 'Private conversations belong to the owner and Ordubashy')

    def key(self, source):
        return source_key(source['type'], source['project_id'], source['id'])

    def _row(self, uow, source):
        return conversation_row(uow, self.key(source))

    def effective_project(self, ctx, source):
        kind, named = source['type'], source.get('project_id')
        if ctx.project_id is None:
            project = named
        else:
            if 'project_id' in source and named != ctx.project_id:
                raise DomainError('validation_error', 'Source project must match the selected project')
            project = ctx.project_id
        if kind == 'reference' and project is not None:
            raise DomainError('validation_error', 'Focus References are Global; do not name a project')
        if kind == 'project' and (named is None or named != source['id']):
            raise DomainError('validation_error', 'A project source must name the project as its own scope')
        return project

    def select(self, ctx, project_id, uow):
        selected = ctx.select_project(project_id) if project_id is not None else replace(ctx, project_id=None)
        selected = replace(selected, review_project_id=project_id)
        if project_id is not None and not self.project_participant(ctx, project_id, uow):
            raise DomainError('forbidden', 'Private conversation source is outside an active project')
        return self.app.current_context(selected, uow)

    @staticmethod
    def project_participant(ctx, project_id, uow):
        return active_project_participant(uow.connection, project_id, ctx.principal_id)

    def namespace(self, ctx):
        return 'project:' + ctx.project_id if ctx.project_id else 'global'

    def _authorize(self, scoped, operation, uow):
        self.app.authorize(scoped, self.app.registry.get(operation), (), uow, namespace=self.namespace(scoped))

    def source_check(self, selected, kind, identity, uow, memo=None):
        def scoped_for(narrow, operation):
            def scope():
                scoped = narrow()
                self._authorize(scoped, operation, uow)
                return scoped
            return _once(memo, ('source_scope', kind, selected), scope)

        if kind == 'task':
            from qorqut_operations.tasks.scope import task_context
            scoped = scoped_for(lambda: task_context(selected, _scope_args(selected), uow), 'tasks_get')
            if not uow.repository('tasks', project_id=scoped.project_id).get(identity):
                # A moved Task answers record_moved to a caller who may read it where it is now.
                raise self.domains.tasks.missing(scoped, uow, identity)
        elif kind == 'table':
            from qorqut_operations.tables.operations import table_context
            scoped = scoped_for(lambda: table_context(selected, _scope_args(selected), uow), 'tables_get')
            if not uow.repository('data_tables', project_id=scoped.project_id).get(identity):
                raise DomainError('not_found', 'Table does not exist in this scope')
        elif kind == 'project':
            if identity != selected.project_id:
                raise DomainError('validation_error', 'A project source must name the project as its own scope')
            from qorqut.domains.projects import access as project_access
            project_access.guard(selected, self.app, uow, project_id=identity, operation='project_record_get')
        elif kind == 'signoff':
            service = getattr(self.app, 'signoffs', None)
            if service is None:
                raise DomainError('operation_unavailable', 'Signoff review is not installed')
            scoped = scoped_for(lambda: service._context(selected, uow), 'signoffs_get')
            if service._row(scoped, identity, uow)['review_project_id'] != scoped.project_id:
                raise DomainError('not_found', 'Select this signoff’s owning review scope')
        elif kind == 'reference':
            if getattr(self.app, 'attention', None) is None:
                raise DomainError('operation_unavailable', 'Owner attention is not installed')
            _once(memo, ('source_scope', kind, selected),
                  lambda: self.app.authorize(selected, self.app.registry.get('focus_get'), (), uow, namespace='global'))
            row = uow.connection.execute('SELECT source_json,context_json FROM focus_cards WHERE id=?', (identity,)).fetchone()
            if row is None:
                raise DomainError('not_found', 'Focus card does not exist')
            if row['source_json'] is not None or row['context_json'] is not None:
                raise DomainError('validation_error', 'This card is bound to a source; discuss it under that source')
        else:
            raise DomainError('validation_error', 'This conversation source is no longer available')

    def resolve(self, ctx, args, uow, memo=None):
        """``(role, source)`` after the pair, scope and source checks. A ``memo`` must not outlive its read unit."""
        ctx, role = _once(memo, ('caller', ctx, args.get('agent_id'), args.get('peer_role')),
                          lambda: self.caller(ctx, uow, args))
        source = plain(args['source'])
        project = self.effective_project(ctx, source)
        selected = _once(memo, ('select', ctx, project), lambda: self.select(ctx, project, uow))
        self.source_check(selected, source['type'], source['id'], uow, memo)
        return role, {'type': source['type'], 'id': source['id'], 'project_id': project}

    def readable(self, ctx, conversation_id, uow):
        row = uow.connection.execute('SELECT * FROM owner_conversations WHERE id=? AND peer_agent_id IS NULL',
                                     (conversation_id,)).fetchone()
        if row is None:
            return False
        coordinator = private_participants(uow)[1]
        if not coordinator or ctx.principal_kind != 'agent' or ctx.principal_id != coordinator:
            return False
        try:
            selected = self.select(self.app.current_context(ctx, uow), row['project_id'], uow)
            self._authorize(selected, 'owner_conversation_get', uow)
            self.source_check(selected, row['source_type'], row['source_id'], uow)
            return True
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return False
            raise

    def view(self, row, source, uow):
        return {'id': row['id'] if row else None, 'source': source, 'audience': AUDIENCE, 'agent_id': None,
                'revision': row['revision'] if row else 0,
                'latest_sequence': row['latest_sequence'] if row else 0,
                'message_count': message_count(uow, row['id']) if row else 0}

    def caller(self, ctx, uow, args=None):
        ctx = self.app.current_context(ctx, uow)
        return ctx, self.role(ctx, uow, args)

    def channel_available(self, ctx, source, uow, memo=None):
        try:
            self.resolve(ctx, {'source': source}, uow, memo)
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return False
            raise
        return True

    def peers(self, ctx, args, uow):
        owner, coordinator = self.participants(uow, ctx, args)
        if ctx.principal_kind != 'human' or ctx.principal_id != owner:
            raise DomainError('forbidden', 'Only the owner can list the private channel')
        source = dict(args['source'])
        project = source['project_id'] = self.effective_project(ctx, source)
        self.source_check(self.select(ctx, project, uow), source['type'], source['id'], uow)
        if not coordinator or not self.channel_available(ctx, source, uow):
            return {'peers': []}
        row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=? AND status='active'",
                                     (coordinator,)).fetchone()
        if row is None:
            return {'peers': []}
        profile = json.loads(row['profile_json'])
        stored = self._row(uow, source)
        return {'peers': [{'agent_id': coordinator, 'name': profile.get('display_name') or profile.get('name') or coordinator,
                           'role': profile['role'], 'channel': 'private',
                           'unread': bool(stored and has_unread(uow, stored['id'], read_cursor(uow, stored['id'], owner)))}]}

    def read(self, ctx, args, uow):
        role, source = self.resolve(ctx, args, uow)
        row = self._row(uow, source)
        limit, messages, more = args.get('limit', 20), [], False
        if row is not None:
            page = [dict(item) for item in uow.connection.execute(
                'SELECT * FROM owner_conversation_messages WHERE conversation_id=? AND sequence<? '
                'ORDER BY sequence DESC LIMIT ?', (row['id'], args.get('before', MAX_SEQUENCE), limit + 1))]
            more = len(page) > limit
            messages = page[:limit][::-1]
            for message in messages:
                message.pop('conversation_id', None)
                refs = json.loads(message.pop('refs_json', None) or '[]')
                message['refs'] = self.linked(ctx, source, refs, uow, strict=False)
                message.update(read_attribution(uow, 'owner_conversation', message['id'], message['created_by']))
                author(message, uow)
        owner, coordinator = self.participants(uow, ctx, args)
        state = None
        if role == 'owner':
            cursor = read_cursor(uow, row['id'], owner) if row is not None else 0
            state = {'last_read_sequence': cursor,
                     'unread': has_unread(uow, row['id'], cursor) if row is not None else False}
        return {'conversation': self.view(row, source, uow), 'messages': messages,
                'next_before': messages[0]['sequence'] if more and messages else None,
                'participants': participants(uow, {owner, coordinator}), 'read_state': state}

    def plan(self, ctx, operation, args, title, peer=None):
        scope = {'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id else {'kind': 'global'}
        return PlanBuilder(ctx, operation, args, title, namespace=self.namespace(ctx),
                           affected_scope={**scope, 'conversation_peer_id': peer}).build()

    def prepare(self, ctx, args, options, uow):
        source = self.resolve(ctx, args, uow)[1]
        if not isinstance(args['text'], str) or not args['text'].strip():
            raise DomainError('validation_error', 'A private message must contain 1–20000 characters and cannot be blank')
        normalize_summary(args.get('summary'))
        self.linked(ctx, source, args.get('refs', ()), uow)
        attribution(ctx, uow, args.get('relay'))
        coordinator = self.participants(uow, ctx, args)[1]
        return self.plan(ctx, 'owner_conversation_send', args, 'Private message', coordinator)

    def validate_peer(self, ctx, args, plan, uow):
        if self.participants(uow, ctx, args)[1] != plan.affected_scope.get('conversation_peer_id'):
            raise DomainError('revision_conflict', 'Conversation peer changed; read the channel again')

    def validate_replay(self, ctx, args, saved, uow):
        source = self.resolve(ctx, args, uow)[1]
        binding = (saved.data or {}).get('conversation')
        if binding is None:
            return  # legacy receipts have no binding
        row = self._row(uow, source)
        if binding.get('agent_id') is not None or (binding.get('id') is not None and (row is None or row['id'] != binding['id'])):
            raise DomainError('revision_conflict', 'Conversation peer changed; read the channel again')

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        role, source = self.resolve(ctx, args, uow)
        self.validate_peer(ctx, args, plan, uow)
        now = timestamp(self.clock)
        # Concurrent first sends converge on the one row of this key.
        uow.connection.execute(
            'INSERT OR IGNORE INTO owner_conversations'
            '(id,source_key,project_id,source_type,source_id,audience,revision,latest_sequence,created_at,updated_at,peer_agent_id)'
            ' VALUES(?,?,?,?,?,?,1,0,?,?,NULL)',
            (new_id(), self.key(source), source['project_id'], source['type'], source['id'], AUDIENCE, now, now))
        row = self._row(uow, source)
        if row is None:
            raise DomainError('revision_conflict', 'Private conversation is bound to another channel; read it again')
        expected = args.get('expected_conversation_revision')
        if expected is not None and expected != row['revision']:
            raise DomainError('revision_conflict', 'Private conversation changed; read it again',
                              current_revision=row['revision'])
        message = {'id': new_id(), 'conversation_id': row['id'], 'created_by': ctx.principal_id, 'author_role': role,
                   'body': args['text'], 'summary': normalize_summary(args.get('summary')), 'created_at': now}
        refs = self.linked(ctx, source, args.get('refs', ()), uow)
        sequence = uow.connection.execute(
            'INSERT INTO owner_conversation_messages(' + ','.join(message) + ',refs_json) VALUES('
            + '?,' * len(message) + '?)', (*message.values(), json.dumps(refs))).lastrowid
        message['refs'] = refs
        save_attribution(ctx, uow, 'owner_conversation', message['id'], args.get('relay'))
        message.update(read_attribution(uow, 'owner_conversation', message['id'], ctx.principal_id))
        uow.connection.execute('UPDATE owner_conversations SET revision=revision+1,latest_sequence=?,updated_at=? '
                               'WHERE id=?', (sequence, now, row['id']))
        coordinator = private_participants(uow)[1]
        if coordinator:
            from qorqut.agents.attention_delivery import record_attention_activity
            record_attention_activity(uow, coordinator, 'owner_message' if role == 'owner' else 'agent_activity',
                                      now, 'owner-conversation:' + message['id'], attention=self.app.ordubashy_attention)
        if role == 'owner':
            if source['type'] == 'signoff' and message['attribution']['kind'] == 'self':
                self.app.authority.hold_private_comment(ctx, source, message['id'], uow)
            self.deliver(ctx, row, source, message['id'], sequence, now, uow)
        del message['conversation_id']
        return {'message': author({**message, 'sequence': sequence}, uow),
                'conversation': {'id': row['id'], 'agent_id': None, 'revision': row['revision'] + 1,
                                 'latest_sequence': sequence, 'message_count': message_count(uow, row['id'])}}

    def _address(self, uow, agent, event):
        uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (agent, event))

    def deliver(self, ctx, row, source, message_id, sequence, now, uow):
        """One inbox event without body or title; a Signoff comment keeps it even with no recipient yet."""
        coordinator = private_participants(uow)[1]
        recoverable = source['type'] == 'signoff'
        if not coordinator and not recoverable:
            return
        visibility = {'source': source}
        if recoverable:
            visibility[SIGNOFF_MESSAGE] = {'id': message_id, 'sequence': sequence}
        event = uow.connection.execute(
            'INSERT INTO inbox_events'
            '(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,visibility_json,created_at)'
            ' VALUES(?,?,?,?,?,?,?,?,?)',
            (source['project_id'], EVENT_SOURCE, row['id'], row['revision'] + 1, ctx.principal_id,
             'private_message', EVENT_SUMMARY, json.dumps(visibility), now)).lastrowid
        if coordinator:
            self._address(uow, coordinator, event)

    def reconcile_signoff_deliveries(self, uow, context_for):
        owner, coordinator = private_participants(uow)
        if not owner or not coordinator:
            return 0
        pending = uow.connection.execute('''SELECT e.id,e.source_id FROM inbox_events e
            JOIN owner_conversations c ON c.id=e.source_id AND c.project_id IS e.project_id
            JOIN owner_conversation_messages m ON m.conversation_id=c.id AND m.created_by=e.actor_id
              AND m.author_role='owner' AND m.id=CASE WHEN json_valid(e.visibility_json)
                THEN json_extract(e.visibility_json,?) END
            WHERE e.source_type=? AND e.event_type='private_message' AND e.actor_id=?
              AND c.source_type='signoff' AND c.peer_agent_id IS NULL
              AND NOT EXISTS (SELECT 1 FROM inbox_deliveries d WHERE d.agent_id=? AND d.event_id=e.id)
              AND e.id NOT IN (SELECT event_id FROM inbox_deliveries WHERE acknowledged_at IS NOT NULL)
            ORDER BY e.id''', ('$.' + SIGNOFF_MESSAGE + '.id', EVENT_SOURCE, owner, coordinator))
        ctx, delivered = None, 0
        for event in pending:
            if ctx is None:
                ctx = context_for(Principal(coordinator, 'agent'))
            if not self.readable(ctx, event['source_id'], uow):
                continue
            self._address(uow, coordinator, event['id'])
            # Drop stale unsettled addressing so switching back cannot resurrect a handled event.
            uow.connection.execute('DELETE FROM inbox_deliveries WHERE event_id=? AND agent_id<>? '
                                   'AND acknowledged_at IS NULL', (event['id'], coordinator))
            delivered += 1
            if delivered == DELIVERY_BATCH:
                break
        return delivered

    def _owner_only(self, role):
        if role != 'owner':
            raise DomainError('forbidden', 'Only the installation owner records the private read position')

    def prepare_mark(self, ctx, args, options, uow):
        self._owner_only(self.resolve(ctx, args, uow)[0])
        coordinator = self.participants(uow, ctx, args)[1]
        return self.plan(ctx, 'owner_conversation_mark_read', args, 'Private read position', coordinator)

    def apply_mark(self, ctx, plan, uow):
        args = plain(plan.arguments)
        role, source = self.resolve(ctx, args, uow)
        self.validate_peer(ctx, args, plan, uow)
        self._owner_only(role)
        row = self._row(uow, source)

        def receipt(last_read, unread):
            # The receipt names the channel it marked, for the replay check.
            return {'read_state': {'last_read_sequence': last_read, 'unread': unread,
                                   'any_unread': private_state(ctx, source, uow)['private_unread']},
                    'conversation': {'id': row['id'] if row else None, 'agent_id': None}}

        if row is None:
            return receipt(0, False)
        if args['sequence'] > row['latest_sequence']:
            raise DomainError('validation_error', 'Acknowledge only a sequence this conversation has reached')
        existing = _cursor_row(uow, row['id'], ctx.principal_id)
        value = max(existing['last_read_sequence'] if existing else 0, args['sequence'])
        if existing is None:
            if value > 0:
                uow.connection.execute('INSERT INTO owner_conversation_reads'
                                       '(conversation_id,principal_id,last_read_sequence,updated_at) VALUES(?,?,?,?)',
                                       (row['id'], ctx.principal_id, value, timestamp(self.clock)))
        elif value != existing['last_read_sequence']:
            uow.connection.execute('UPDATE owner_conversation_reads SET last_read_sequence=?,updated_at=? '
                                   'WHERE conversation_id=? AND principal_id=?',
                                   (value, timestamp(self.clock), row['id'], ctx.principal_id))
        return receipt(value, has_unread(uow, row['id'], value))
