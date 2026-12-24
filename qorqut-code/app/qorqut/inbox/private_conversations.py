"""The private owner conversation with Ordubashy on one Task, Signoff, Table (general or CRM) or Focus Reference.

Each source has one private channel: the installation owner and the registered Ordubashy, resolved from the stored
identity (``private_participants``), never from a display name. The channel keeps the original owner/Ordubashy source key
(a null ``peer_agent_id``) and its history. The optional agent_id/peer_role fields are not selectors: they may restate
that same Ordubashy and every other value is refused, so no request chooses a worker, a default, or another channel.

A row bound to any other ``peer_agent_id`` belongs to a retired per-worker channel. It is never readable, countable,
deliverable, notified or replayed; every projection below reads the null-peer channel alone, so such a row can neither be
disclosed nor leave an unread marker nobody can clear. The separately invoked maintenance in
``qorqut.maintenance.private_peer_cleanup`` is the only thing that removes those rows. Team notes are unchanged.
"""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import json

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, Principal, new_id, plain
from qorqut_operations.application.plans import PlanBuilder, UUID, schema, timestamp, utc_clock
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
# `agent_id` and `peer_role` only restate the one Ordubashy channel; any other value is refused (see `participants`).
FIELDS = {'agent_id': UUID, 'peer_role': {'enum': ['ordubashy']}, 'scope': {'enum': ['project', 'global']}, 'source': SOURCE}
# Every refusal that means "this coordinator cannot read that source now".
# `context_refresh_required` belongs here: one stale card must not abort the
# whole inbox page that lists it. `record_moved` is a Task that left this scope: its old-scope channel is unavailable
# there (a direct read still answers it), so a directory, inbox page or notification skips it instead of failing.
UNAVAILABLE = {'forbidden', 'not_found', 'policy_denied', 'validation_error', 'operation_unavailable',
               'management_unavailable', 'busy', 'document_unavailable', 'context_refresh_required', 'record_moved'}


def source_key(kind, project_id, identity):
    """Stable per-object key of the one owner–Ordubashy channel. A Reference keeps its card key through edits."""
    return 'reference:' + identity if kind == 'reference' else 'source:' + (project_id or 'global') + ':' + kind + ':' + identity


def conversation_row(uow, key):
    """The Ordubashy channel of one source. A row bound to another peer is retired history and never returned."""
    return uow.connection.execute('SELECT * FROM owner_conversations WHERE source_key=? AND peer_agent_id IS NULL',
                                  (key,)).fetchone()


def message_count(uow, conversation_id):
    return uow.connection.execute('SELECT count(*) FROM owner_conversation_messages WHERE conversation_id=?',
                                  (conversation_id,)).fetchone()[0]


def read_cursor(uow, conversation_id, principal_id):
    row = uow.connection.execute('SELECT last_read_sequence FROM owner_conversation_reads '
        'WHERE conversation_id=? AND principal_id=?', (conversation_id, principal_id)).fetchone()
    return row['last_read_sequence'] if row else 0


def has_unread(uow, conversation_id, last_read_sequence):
    return bool(uow.connection.execute("SELECT 1 FROM owner_conversation_messages WHERE conversation_id=? "
        "AND author_role='coordinator' AND sequence>? LIMIT 1", (conversation_id, last_read_sequence)).fetchone())


EMPTY_STATE = {'private_unread': False, 'private_message_count': 0}


def private_index(ctx, bindings, uow):
    """Focus counters for many card bindings in one query. Writes nothing.

    Only the installation owner ever sees an unread marker, so the cursor join is bound to that one principal; the
    registered Ordubashy reads counts alone and every other caller reads nothing. Only the null-peer Ordubashy channel is
    counted: a retired per-worker row never contributes a count or an unread marker.
    """
    canonical = {source_key(b['type'], b.get('project_id'), b['id']) for b in bindings}
    if not canonical:
        return {}
    owner = installation_owner(uow)
    reader = owner if owner and ctx.principal_kind == 'human' and ctx.principal_id == owner else None
    coordinator = private_participants(uow)[1]
    if not reader and not (coordinator and ctx.principal_kind == 'agent' and ctx.principal_id == coordinator):
        return {}
    placeholders = ','.join('?' * len(canonical))
    rows = uow.connection.execute(
        'SELECT c.source_key AS key,'
        ' (SELECT count(*) FROM owner_conversation_messages m WHERE m.conversation_id=c.id) AS total,'
        " (SELECT count(*) FROM owner_conversation_messages m WHERE m.conversation_id=c.id"
        "    AND m.author_role='coordinator' AND m.sequence>COALESCE("
        '      (SELECT r.last_read_sequence FROM owner_conversation_reads r'
        '        WHERE r.conversation_id=c.id AND r.principal_id=?),0)) AS unread'
        ' FROM owner_conversations c WHERE c.peer_agent_id IS NULL AND c.source_key IN (' + placeholders + ')',
        (reader, *canonical)).fetchall()
    return {row['key']: {'private_unread': bool(reader) and bool(row['unread']), 'private_message_count': row['total']}
            for row in rows}


def private_state(ctx, binding, uow):
    """Focus counters for one card binding. Reading them writes nothing."""
    key = source_key(binding['type'], binding.get('project_id'), binding['id'])
    return private_index(ctx, [binding], uow).get(key, dict(EMPTY_STATE))


def visible_conversation(app, ctx, conversation_id, uow):
    """Inbox visibility for a private event; unavailable sources disclose nothing."""
    service = getattr(app, 'private_conversations', None)
    return bool(service and service.readable(ctx, conversation_id, uow))


def _once(memo, key, compute):
    """``compute()`` once per ``key`` in ``memo``, a refusal included; without a memo, every time."""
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


class PrivateConversations:
    def __init__(self, inbox, *, clock=None, references=None):
        # ``references`` is the Signoff conversation's own reference reader (``SignoffNotes``): a private message
        # links records exactly as a Signoff note does, with the same vocabulary, checks and display.
        self.references = references
        self.inbox = inbox
        self.app = inbox.app
        self.domains = inbox.domains
        self.clock = clock or getattr(inbox, 'clock', utc_clock)

    def register(self, registry=None):
        registry = registry or self.app.registry
        found = References(Ref(('source',), absent='keep'), kinds={**KINDS, 'signoff': reference_kind(self.app.signoffs)})
        # In Global the source names its record by type and id and its project is found from the id; with a selected
        # project a source without project_id is the selected project's, so nothing is looked up.
        complete = lambda app, ctx, arguments, uow: arguments if ctx.project_id is not None else found(app, ctx, arguments, uow)
        common = dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}), complete_references=complete,
            global_capability='read_global_context',
            resolve_namespace=lambda c, a: 'global' if a.get('scope') == 'global' else 'project:' + (c.project_id or ''))
        registry.register(OperationDescriptor('owner_conversation_peers', schema(FIELDS, ('source',)),
            **common, owner_only=True, exposure=frozenset({'dashboard', 'worker'}), effect_kind='read',
            read=lambda c, a, o, u: self.peers(c, a, u),
            description=instruction_text('private-conversations-show-the-owner-s-one-private-channel')))
        registry.register(OperationDescriptor('owner_conversation_get', schema({**FIELDS,
            'before': {'type': 'integer', 'minimum': 1}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, ('source',)),
            **common, effect_kind='read', read=lambda c, a, o, u: self.read(c, a, u),
            description=instruction_text('private-conversations-read-the-private-owner-ordubashy-conversation-on')))
        registry.register(OperationDescriptor('owner_conversation_send', schema({**FIELDS,
            'text': {'type': 'string', 'minLength': 1, 'maxLength': 20000}, 'summary': SUMMARY, 'relay': RELAY, **self.refs_field(),
            'expected_conversation_revision': {'type': 'integer', 'minimum': 1}}, ('source', 'text')),
            **common, prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay,
            description=instruction_text('private-conversations-send-one-private-message-to-the-owner')))
        registry.register(OperationDescriptor('owner_conversation_mark_read', schema({**FIELDS,
            'sequence': {'type': 'integer', 'minimum': 0}}, ('source', 'sequence')),
            supports_signoff=False, scope_kinds=frozenset({'project', 'global'}), complete_references=complete,
            global_capability='read_global_context', owner_only=True,
            exposure=frozenset({'dashboard', 'worker'}),
            resolve_namespace=common['resolve_namespace'], prepare=self.prepare_mark, apply=self.apply_mark,
            replay_validator=self.validate_replay,
            description=instruction_text('private-conversations-record-the-owner-s-private-read-position')))
        from .thread_views import directory, related
        registry.register(OperationDescriptor('owner_conversations_list', schema({
            'scope': {'const': 'global'}, 'before': {'type': 'integer', 'minimum': 1},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}),
            supports_signoff=False, scope_kinds=frozenset({'global'}), global_capability='read_global_context',
            resolve_namespace=lambda c, a: 'global', owner_only=True, exposure=frozenset({'dashboard', 'worker'}),
            effect_kind='read', read=lambda c, a, o, u: directory(self, c, a, u),
            description=instruction_text('private-conversations-list-readable-owner-ordubashy-threads-by-their')))
        registry.register(OperationDescriptor('owner_conversation_related', schema({**FIELDS,
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
            'notes_audience': {'enum': ['owner', 'all']}}, ('source',)),
            **common, owner_only=True, exposure=frozenset({'dashboard', 'worker'}), effect_kind='read',
            read=lambda c, a, o, u: related(self, c, a, u),
            description=instruction_text('private-conversations-read-related-records-for-visual-thread-context')))
        self.app.private_conversations = self
        return self

    def refs_field(self):
        """The optional ``refs`` argument: the Signoff note reference schema, when a reference reader is wired."""
        if self.references is None:
            return {}
        return {'refs': {**note_refs_schema(self.references.service.ports.references.targets), 'description': (
            'Records this message is about (for example a signoff or a task), each {type, id}. The owner sees each as a '
            'link that opens the record. Each must be readable by you in this conversation’s scope.')}}

    def linked(self, ctx, source, refs, uow, *, strict=True):
        """``refs`` checked (strict) or displayed for ``ctx`` in the source's scope, as a Signoff note's references."""
        if not refs or self.references is None:
            return []
        selected = self.select(self.app.current_context(ctx, uow), source['project_id'], uow)
        return self.references.references(selected, list(refs), uow, strict=strict)

    # ----- identity and canonical binding -------------------------------------

    def participants(self, uow, ctx=None, args=None):
        """The exact (owner, Ordubashy) pair. A request may restate Ordubashy and nothing else.

        Neither the caller nor a default chooses the peer: an explicit agent_id other than the registered Ordubashy is
        refused, and so is any other caller than the owner or Ordubashy (see `role`)."""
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

    def effective_project(self, ctx, source):
        """Project-scoped calls bind their own project; Global may name one."""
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
            # The canonical Project reference names the actual Project UUID as its own scope; a missing/null scope is
            # never inferred from the route.
            raise DomainError('validation_error', 'A project source must name the project as its own scope')
        return project

    def select(self, ctx, project_id, uow):
        from dataclasses import replace
        selected = ctx.select_project(project_id) if project_id is not None else replace(ctx, project_id=None)
        selected = replace(selected, review_project_id=project_id)
        if project_id is not None and not self.project_participant(ctx, project_id, uow):
            raise DomainError('forbidden', 'Private conversation source is outside an active project')
        return self.app.current_context(selected, uow)

    @staticmethod
    def project_participant(ctx, project_id, uow):
        """Read now, in this unit of work: an agent through the effective scope of an active supported global (an active project); the installation owner or a system worker through the active project.
        Reach alone never selects a peer channel."""
        return active_project_participant(uow.connection, project_id, ctx.principal_id)

    def namespace(self, ctx):
        return 'project:' + ctx.project_id if ctx.project_id else 'global'

    def source_check(self, selected, kind, identity, uow, memo=None):
        """Authorize the caller's canonical read of the bound object.

        With a ``memo`` (see ``resolve``) a kind's scoped context and the authorization of its read operation, which depend
        on the selected context alone, are decided once for the unit; the bound object itself is read for every source."""
        if kind == 'task':
            def scope():
                from qorqut_operations.tasks.scope import task_context
                scoped = task_context(selected, {'scope': 'global'} if selected.project_id is None else {}, uow)
                self.app.authorize(scoped, self.app.registry.get('tasks_get'), (), uow, namespace=self.namespace(scoped))
                return scoped
            scoped = _once(memo, ('source_scope', kind, selected), scope)
            if not uow.repository('tasks', project_id=scoped.project_id).get(identity):
                # Like every other Task read, a Task that moved answers record_moved for a caller who may read it where it is now.
                raise self.domains.tasks.missing(scoped, uow, identity)
            return
        if kind == 'table':
            # A general and a CRM Table are one source kind; the private channel never reads or posts to the team thread.
            def scope():
                from qorqut_operations.tables.operations import table_context
                scoped = table_context(selected, {'scope': 'global'} if selected.project_id is None else {}, uow)
                self.app.authorize(scoped, self.app.registry.get('tables_get'), (), uow, namespace=self.namespace(scoped))
                return scoped
            scoped = _once(memo, ('source_scope', kind, selected), scope)
            if not uow.repository('data_tables', project_id=scoped.project_id).get(identity):
                raise DomainError('not_found', 'Table does not exist in this scope')
            return
        if kind == 'project':
            if identity != selected.project_id:
                raise DomainError('validation_error', 'A project source must name the project as its own scope')
            from qorqut.domains.projects import access as project_access
            project_access.guard(selected, self.app, uow, project_id=identity, operation='project_record_get')
            return
        if kind == 'signoff':
            service = getattr(self.app, 'signoffs', None)
            if service is None:
                raise DomainError('operation_unavailable', 'Signoff review is not installed')
            def scope():
                scoped = service._context(selected, uow)
                self.app.authorize(scoped, self.app.registry.get('signoffs_get'), (), uow, namespace=self.namespace(scoped))
                return scoped
            scoped = _once(memo, ('source_scope', kind, selected), scope)
            row = service._row(scoped, identity, uow)
            if row['review_project_id'] != scoped.project_id:
                raise DomainError('not_found', 'Select this signoff’s owning review scope')
            return
        if kind != 'reference':
            raise DomainError('validation_error', 'This conversation source is no longer available')
        board = getattr(self.app, 'attention', None)
        if board is None:
            raise DomainError('operation_unavailable', 'Owner attention is not installed')
        _once(memo, ('source_scope', kind, selected),
              lambda: self.app.authorize(selected, self.app.registry.get('focus_get'), (), uow, namespace='global'))
        row = uow.connection.execute('SELECT source_json,context_json FROM focus_cards WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise DomainError('not_found', 'Focus card does not exist')
        if row['source_json'] is not None or row['context_json'] is not None:
            raise DomainError('validation_error', 'This card is bound to a source; discuss it under that source')

    def resolve(self, ctx, args, uow, memo=None):
        """One place for the pair ACL, the effective scope and the source read.

        ``memo`` is a dictionary a caller keeps for one read unit while it checks many sources for the same context (see
        ``channel_available``). The caller's refreshed context and pair role are then worked out once, each effective
        project is selected once and each kind's read is authorized once per selection (``source_check``); every source
        still runs its own scope check and reads its own bound object. A refusal is kept and raised again, as checking the
        same inputs against the unit's one snapshot again would."""
        ctx, role = _once(memo, ('caller', ctx, args.get('agent_id'), args.get('peer_role')),
                          lambda: self.caller(ctx, uow, args))
        source = plain(args['source'])
        project = self.effective_project(ctx, source)
        selected = _once(memo, ('select', ctx, project), lambda: self.select(ctx, project, uow))
        self.source_check(selected, source['type'], source['id'], uow, memo)
        return role, {'type': source['type'], 'id': source['id'], 'project_id': project}

    def readable(self, ctx, conversation_id, uow):
        """True when Ordubashy can still read this Ordubashy-channel conversation; a retired peer's is never readable."""
        row = uow.connection.execute('SELECT * FROM owner_conversations WHERE id=? AND peer_agent_id IS NULL',
                                     (conversation_id,)).fetchone()
        if row is None:
            return False
        _, coordinator = private_participants(uow)
        if not coordinator or ctx.principal_kind != 'agent' or ctx.principal_id != coordinator:
            return False
        try:
            selected = self.select(self.app.current_context(ctx, uow), row['project_id'], uow)
            # Inbox visibility must not promise a read that the effective
            # private-read policy denies. Keep the event's canonical source
            # authorization below as a separate requirement.
            self.app.authorize(selected, self.app.registry.get('owner_conversation_get'), (), uow,
                               namespace=self.namespace(selected))
            self.source_check(selected, row['source_type'], row['source_id'], uow)
            return True
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return False
            raise

    # ----- operations ---------------------------------------------------------

    def view(self, row, source, uow):
        return {'id': row['id'] if row else None, 'source': source, 'audience': AUDIENCE, 'agent_id': None,
                'revision': row['revision'] if row else 0,
                'latest_sequence': row['latest_sequence'] if row else 0,
                'message_count': message_count(uow, row['id']) if row else 0}

    def caller(self, ctx, uow, args=None):
        """The caller's context refreshed in this unit and its pair role."""
        ctx = self.app.current_context(ctx, uow)
        return ctx, self.role(ctx, uow, args)

    def channel_available(self, ctx, source, uow, memo=None):
        """True while this caller could read the Ordubashy channel for the source right now.

        A caller asking for many sources in one read unit passes the same ``memo`` dictionary to each call (see ``resolve``);
        it must not outlive that unit."""
        try:
            self.resolve(ctx, {'source': source}, uow, memo)
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return False
            raise
        return True

    def peers(self, ctx, args, uow):
        """The owner's one private channel for the source: Ordubashy's, while it can be read and the source is visible."""
        owner, coordinator = self.participants(uow, ctx, args)
        if ctx.principal_kind != 'human' or ctx.principal_id != owner:
            raise DomainError('forbidden', 'Only the owner can list the private channel')
        source = dict(args['source'])
        project = self.effective_project(ctx, source)
        source['project_id'] = project
        selected = self.select(ctx, project, uow)
        self.source_check(selected, source['type'], source['id'], uow)
        if not coordinator or not self.channel_available(ctx, source, uow):
            return {'peers': []}
        row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=? AND status='active'",
                                     (coordinator,)).fetchone()
        if row is None:
            return {'peers': []}
        profile = json.loads(row['profile_json'])
        stored = conversation_row(uow, source_key(source['type'], project, source['id']))
        return {'peers': [{'agent_id': coordinator, 'name': profile.get('display_name') or profile.get('name') or coordinator,
                           'role': profile['role'], 'channel': 'private',
                           'unread': bool(stored and has_unread(uow, stored['id'], read_cursor(uow, stored['id'], owner)))}]}

    def read(self, ctx, args, uow):
        role, source = self.resolve(ctx, args, uow)
        row = conversation_row(uow, self.key(source))
        limit, messages, more = args.get('limit', 20), [], False
        if row is not None:
            page = [dict(item) for item in uow.connection.execute(
                'SELECT * FROM owner_conversation_messages WHERE conversation_id=? AND sequence<? '
                'ORDER BY sequence DESC LIMIT ?',
                (row['id'], args.get('before', 9223372036854775807), limit + 1))]
            more = len(page) > limit
            messages = list(reversed(page[:limit]))
            for message in messages:
                message.pop('conversation_id', None)
                message['refs'] = self.linked(ctx, source, json.loads(message.pop('refs_json', None) or '[]'), uow, strict=False)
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
        return PlanBuilder(ctx, operation, args, title, namespace=self.namespace(ctx),
            affected_scope={**({'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id
                else {'kind': 'global'}), 'conversation_peer_id': peer}).build()

    def prepare(self, ctx, args, options, uow):
        _, source = self.resolve(ctx, args, uow)
        if not isinstance(args['text'], str) or not args['text'].strip():
            raise DomainError('validation_error', 'A private message must contain 1–20000 characters and cannot be blank')
        normalize_summary(args.get('summary'))
        self.linked(ctx, source, args.get('refs', ()), uow)
        attribution(ctx, uow, args.get('relay'))
        _, coordinator = self.participants(uow, ctx, args)
        return self.plan(ctx, 'owner_conversation_send', args, 'Private message', coordinator)

    def validate_peer(self, ctx, args, plan, uow):
        """The Ordubashy a request was prepared for must still be the registered one when it applies."""
        _, coordinator = self.participants(uow, ctx, args)
        if coordinator != plan.affected_scope.get('conversation_peer_id'):
            raise DomainError('revision_conflict', 'Conversation peer changed; read the channel again')

    def validate_replay(self, ctx, args, saved, uow):
        """Re-authorize a saved private receipt and confirm it still belongs to the Ordubashy channel.

        The same pair and canonical-source checks as a fresh read run first, so a revoked capability, a denied source or a
        request that selected any peer but Ordubashy (a retired per-worker channel included) never discloses the saved
        private message. A receipt bound to another peer or conversation is refused rather than retargeted.
        """
        _, source = self.resolve(ctx, args, uow)
        binding = (saved.data or {}).get('conversation')
        if binding is None:
            return                      # Only legacy owner–Ordubashy receipts predate the binding.
        row = conversation_row(uow, self.key(source))
        if binding.get('agent_id') is not None or (binding.get('id') is not None and (row is None or row['id'] != binding['id'])):
            raise DomainError('revision_conflict', 'Conversation peer changed; read the channel again')

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        role, source = self.resolve(ctx, args, uow)
        self.validate_peer(ctx, args, plan, uow)
        key = self.key(source)
        now = timestamp(self.clock)
        # Concurrent first sends converge on the one row this key already owns.
        uow.connection.execute('INSERT OR IGNORE INTO owner_conversations'
            '(id,source_key,project_id,source_type,source_id,audience,revision,latest_sequence,created_at,updated_at,peer_agent_id)'
            ' VALUES(?,?,?,?,?,?,1,0,?,?,NULL)',
            (new_id(), key, source['project_id'], source['type'], source['id'], AUDIENCE, now, now))
        row = conversation_row(uow, key)
        if row is None:
            raise DomainError('revision_conflict', 'Private conversation is bound to another channel; read it again')
        expected = args.get('expected_conversation_revision')
        if expected is not None and expected != row['revision']:
            raise DomainError('revision_conflict', 'Private conversation changed; read it again',
                              current_revision=row['revision'])
        message = {'id': new_id(), 'conversation_id': row['id'], 'created_by': ctx.principal_id,
                   'author_role': role, 'body': args['text'],
                   'summary': normalize_summary(args.get('summary')), 'created_at': now}
        refs = self.linked(ctx, source, args.get('refs', ()), uow)
        stored = {**message, 'refs_json': json.dumps(refs)}
        columns = ('id', 'conversation_id', 'created_by', 'author_role', 'body', 'summary', 'created_at', 'refs_json')
        cursor = uow.connection.execute('INSERT INTO owner_conversation_messages'
            '(' + ','.join(columns) + ') VALUES(' + ','.join('?' * len(columns)) + ')',
            tuple(stored[name] for name in columns))
        message['refs'] = refs
        sequence = cursor.lastrowid
        save_attribution(ctx, uow, 'owner_conversation', message['id'], args.get('relay'))
        message.update(read_attribution(uow, 'owner_conversation', message['id'], ctx.principal_id))
        uow.connection.execute('UPDATE owner_conversations SET revision=revision+1,latest_sequence=?,updated_at=? '
                               'WHERE id=?', (sequence, now, row['id']))
        _, coordinator = private_participants(uow)
        if coordinator:
            from qorqut.agents.attention_delivery import record_attention_activity
            record_attention_activity(uow, coordinator, 'owner_message' if role == 'owner' else 'agent_activity',
                                      now, 'owner-conversation:' + message['id'],
                                      attention=self.app.ordubashy_attention)
        if role == 'owner':
            if source['type'] == 'signoff' and message['attribution']['kind'] == 'self':
                self.app.authority.hold_private_comment(ctx, source, message['id'], uow)
            self.deliver(ctx, row, source, message['id'], sequence, now, uow)
        message.pop('conversation_id')
        return {'message': author({**message, 'sequence': sequence}, uow),
                'conversation': {'id': row['id'], 'agent_id': None, 'revision': row['revision'] + 1,
                                 'latest_sequence': sequence, 'message_count': message_count(uow, row['id'])}}

    def deliver(self, ctx, row, source, message_id, sequence, now, uow):
        """One private inbox event, with no body, summary or source title.

        New Signoff comments keep that event even when there is no eligible
        recipient. The immutable event and immutable message are committed
        together; only the per-agent delivery is recoverable/readdressable.
        """
        _, coordinator = private_participants(uow)
        recoverable = source['type'] == 'signoff'
        if not coordinator and not recoverable:
            return
        visibility = {'source': source}
        if recoverable:
            visibility[SIGNOFF_MESSAGE] = {'id': message_id, 'sequence': sequence}
        event = uow.connection.execute('INSERT INTO inbox_events'
            '(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,visibility_json,created_at)'
            ' VALUES(?,?,?,?,?,?,?,?,?)',
            (source['project_id'], EVENT_SOURCE, row['id'], row['revision'] + 1, ctx.principal_id,
             'private_message', EVENT_SUMMARY, json.dumps(visibility), now)).lastrowid
        if coordinator:
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (coordinator, event))

    def reconcile_signoff_deliveries(self, uow, context_for):
        """Readdress only unsettled new Signoff comments, through their same event.

        A previously acknowledged private notice is not reissued. A revoked or
        retired peer is never addressed, and source access is rechecked before
        transferring an outstanding delivery. No legacy history is backfilled.
        """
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
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)',
                                   (coordinator, event['id']))
            # Never clear an acknowledged receipt. Remove stale, unsettled
            # addressing so switching back cannot resurrect the handled event.
            uow.connection.execute('DELETE FROM inbox_deliveries WHERE event_id=? AND agent_id<>? '
                                   'AND acknowledged_at IS NULL', (event['id'], coordinator))
            delivered += 1
            if delivered == DELIVERY_BATCH:
                break
        return delivered

    def prepare_mark(self, ctx, args, options, uow):
        role, _ = self.resolve(ctx, args, uow)
        if role != 'owner':
            raise DomainError('forbidden', 'Only the installation owner records the private read position')
        _, coordinator = self.participants(uow, ctx, args)
        return self.plan(ctx, 'owner_conversation_mark_read', args, 'Private read position', coordinator)

    def apply_mark(self, ctx, plan, uow):
        args = plain(plan.arguments)
        role, source = self.resolve(ctx, args, uow)
        self.validate_peer(ctx, args, plan, uow)
        if role != 'owner':
            raise DomainError('forbidden', 'Only the installation owner records the private read position')
        row = conversation_row(uow, self.key(source))
        # The receipt binds the exact channel it marked, so a replay can be checked against the current selection.
        binding = {'id': row['id'] if row else None, 'agent_id': None}
        if row is None:
            return {'read_state': {'last_read_sequence': 0, 'unread': False,
                                   'any_unread': private_state(ctx, source, uow)['private_unread']}, 'conversation': binding}
        if args['sequence'] > row['latest_sequence']:
            raise DomainError('validation_error', 'Acknowledge only a sequence this conversation has reached')
        existing = uow.connection.execute('SELECT last_read_sequence FROM owner_conversation_reads '
            'WHERE conversation_id=? AND principal_id=?', (row['id'], ctx.principal_id)).fetchone()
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
        return {'read_state': {'last_read_sequence': value, 'unread': has_unread(uow, row['id'], value),
                               'any_unread': private_state(ctx, source, uow)['private_unread']}, 'conversation': binding}
