"""Direct, scoped communication; messages never assign work or grant authority.

The generic message flow lives here: validation order, the durable ``inbox_events``/``agent_messages``/``inbox_deliveries``
writes, history pagination and the message view. Everything that depends on the host (owner-directed contacts, delegated
worker bindings and their attribution, forwarding to the owner) is a
named call on a required host adapter, made at the point the flow always made it. There is no default adapter."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

import json
from dataclasses import replace
from typing import Protocol

from qorqut_operations.conversations import SUMMARY, normalize_summary
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.application.plans import PlanBuilder, UUID, schema, timestamp
from qorqut_operations.discussion.threads import RELAY, attribution, read_attribution, save_attribution
from qorqut_operations.records.locate import named_record_scope
from qorqut_operations.records.references import _bound

PAGE = {'after': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}
# A reply names the message by its own id or by the inbox event that delivered it: the event id is the number an
# inbox read shows, and an agent that read the message there has that number to hand. It is accepted as a number or as
# the same digits typed as a string, since a tool schema asks for a string in every other id argument.
EVENT_ID = {'type': 'string', 'pattern': r'^[1-9][0-9]{0,17}$'}
REPLY = {'anyOf': [UUID, {'type': 'integer', 'minimum': 1}, EVENT_ID]}


class MessageHost(Protocol):
    """What the host supplies to ``Messages``; each method runs inside the caller's unit of work."""

    def owner_directed_target(self, ctx, identity, uow) -> bool:
        """Whether ``identity`` is directed to the owner and so unavailable as a message peer."""

    def binding(self, ctx, uow):
        """The caller's current delegated assignment (an opaque row), or None when it has none; refuses a stale binding."""

    def validate_recipient(self, ctx, recipient, parent, binding, uow) -> None:
        """Refuse a recipient or reply thread outside ``binding``; a no-op when ``binding`` is None."""

    def attribution(self, ctx, parent, uow):
        """``(assignment_id, generation, binding_id, plan_revision)`` stored on the new message."""

    def history_scope(self, ctx, thread_id, uow):
        """``(extra_clauses, parameters)`` that narrow the caller's history; empty when nothing narrows it."""

    def forward_owner_message(self, uow, *, kind, source_id, sender_id, worker_id, body, accepted_at) -> None:
        """Forward an accepted message to its owner conversation in the same unit of work."""


HOST_METHODS = ('owner_directed_target', 'binding', 'validate_recipient', 'attribution', 'history_scope', 'forward_owner_message')


class Messages:
    def __init__(self, inbox, *, host):
        missing = [name for name in HOST_METHODS if not callable(getattr(host, name, None))]
        if missing:
            raise TypeError('Messages need a host adapter with: ' + ', '.join(missing))
        self.inbox, self.app, self.host = inbox, inbox.app, host

    def register(self, common):
        self.app.registry.register(OperationDescriptor('agents_message_send', schema({
            'scope': {'enum': ['project', 'global']}, 'to_agent_id': UUID, 'reply_to': REPLY, 'summary': SUMMARY,
            'message': {'type': 'string', 'minLength': 1, 'maxLength': 16000}, 'relay': RELAY}, ('message',)),
            **common, description=instruction_text('messages-send-a-durable-internal-message-to-a-scoped'),
            locate_scope=self.locate_reply, prepare=self.prepare, apply=self.apply))
        self.app.registry.register(OperationDescriptor('agents_messages_list', schema({
            'scope': {'enum': ['project', 'global']}, 'thread_id': UUID, 'counterpart_id': UUID, **PAGE}),
            **common, effect_kind='read', description=instruction_text('messages-read-your-sent-and-received-message-history-in'), read=self.history))
        self.app.registry.register(OperationDescriptor('agents_message_recipients', schema({
            'scope': {'enum': ['project', 'global']},
            'role_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}}), **common, effect_kind='read',
            description=instruction_text('messages-find-active-agents-in-the-selected-scope-or'), read=self.recipients))

    @staticmethod
    def scope_visible(ctx, project):
        return project in ctx.allowed_project_ids if project else 'read_global_context' in ctx.global_capabilities

    def visible(self, ctx, row):
        return ctx.principal_id in (row['current_sender_id'], row['current_recipient_id']) and self.scope_visible(ctx, row['project_id'])

    def reply_target(self, ctx, identity, uow):
        """The message ``reply_to`` names: a message id, or the inbox event that delivered it to this caller."""
        if isinstance(identity, bool):
            return None
        if isinstance(identity, int):
            event_id = identity
        elif isinstance(identity, str) and identity.isdigit():
            event_id = int(identity)
        else:
            event_id = None
        if event_id is not None:
            row = uow.connection.execute(
                'SELECT m.* FROM agent_messages m JOIN inbox_events e ON e.id=m.event_id '
                'JOIN inbox_deliveries d ON d.event_id=e.id AND d.agent_id=? '
                "WHERE e.id=? AND e.source_type='agent_messages'", (ctx.principal_id, event_id)).fetchone()
            if row is not None or isinstance(identity, int):
                return row
        return uow.connection.execute('SELECT * FROM agent_messages WHERE id=?', (identity,)).fetchone()

    def locate_reply(self, ctx, args, uow):
        identity = args.get('reply_to')
        if not identity:
            return args, None
        row = self.reply_target(ctx, identity, uow)
        if row is None or not self.visible(ctx, row):
            return args, None
        project_id = row['project_id']
        bound, only = _bound(self.app, ctx, uow)
        if bound and project_id != only:
            return args, None
        project = uow.repository('projects').get(project_id) if project_id else None
        if project_id and (project is None or project['archived_at'] is not None):
            return args, None
        if ctx.project_id is not None and ctx.project_id != project_id:
            # A reply to a message in another scope is sent as a new message in the caller's selected scope instead of
            # being refused; the operation says why in reply_to_ignored.
            return args, None
        return named_record_scope(ctx, args, project_id, 'Message', row['id'],
                                  (project['name'] or project['slug']) if project else 'Global')

    def reply_parent(self, ctx, args, uow):
        """``(parent, ignored, resolved)``: the message the reply uses, and why an unusable target is sent as a new
        message instead. ``resolved`` is the message the target named, if any, so the new message can still go to the
        agent being replied to."""
        identity = args.get('reply_to')
        if not identity:
            return None, None, None
        row = self.reply_target(ctx, identity, uow)
        if row is None:
            return None, 'the reply target was not found', None
        if not self.visible(ctx, row):
            # Nothing about the message is used, the sender included: the new message needs a named recipient.
            return None, 'the message you replied to is not visible to you', None
        if row['project_id'] != ctx.project_id:
            project = uow.repository('projects').get(row['project_id']) if row['project_id'] else None
            where = 'Global' if row['project_id'] is None else 'project ' + (
                (project['name'] or project['slug']) if project else row['project_id'])
            return None, 'the message you replied to is in ' + where, row
        return row, None, row

    def reply_sender(self, ctx, row):
        """The agent a reply addresses when the message cannot be replied to: the other current participant, else the
        message's own sender. Nothing is inferred from a message the caller cannot see."""
        if row is None:
            return None
        return self.counterpart(row, ctx.principal_id) or (
            row['sender_id'] if row['sender_id'] != ctx.principal_id else None)

    @staticmethod
    def collapsed(row):
        """Two original participants now one principal: read-only history, never a reply or delivery.
        Self-reminders (one original participant) stay ordinary messages."""
        return row['current_sender_id'] == row['current_recipient_id'] and row['sender_id'] != row['recipient_id']

    @staticmethod
    def counterpart(row, principal_id):
        pair = (row['current_sender_id'], row['current_recipient_id'])
        if pair[0] == pair[1] or principal_id not in pair:
            return None
        return pair[1] if pair[0] == principal_id else pair[0]

    def peer(self, ctx, identity, uow, *, allow_owner=False):
        if self.host.owner_directed_target(ctx, identity, uow):
            raise DomainError('not_found', 'Recipient is owner-directed and unavailable for agent messages, including replies')
        try:
            peer = self.app.policy.context_for(identity, project_id=ctx.project_id, review_project_id=None, uow=uow)
            if not self.scope_visible(peer, ctx.project_id):
                raise DomainError('not_found', 'Recipient is unavailable in this scope')
            if peer.principal_kind == 'agent':
                return peer
            if allow_owner and peer.principal_kind == 'human':
                installation = uow.repository('installation').get('service')
                if installation and installation['owner_principal_id'] == identity:
                    return peer
        except DomainError:
            pass
        raise DomainError('not_found', 'Recipient is unavailable in this scope')

    def validate(self, ctx, args, uow):
        ctx = self.app.current_context(ctx, uow)
        if ctx.principal_kind not in {'agent', 'human'}:
            raise DomainError('forbidden', 'Messages require an agent or owner identity')
        normalize_summary(args.get('summary'))
        if not args['message'].strip():
            raise DomainError('validation_error', 'Message cannot be blank')
        binding = self.host.binding(ctx, uow)
        parent, ignored, resolved = self.reply_parent(ctx, args, uow)
        if parent is not None:
            if self.collapsed(parent):
                raise DomainError('invalid_transition', 'This message is read-only history; send a new message instead')
            recipient = self.counterpart(parent, ctx.principal_id)
            if args.get('to_agent_id', recipient) != recipient:
                raise DomainError('validation_error', 'A reply must keep the current participants')
        else:
            # An unusable reply target is sent as a new message instead of failing; the caller's named recipient
            # wins, and otherwise the agent being replied to is used when the target resolved to a message.
            recipient = args.get('to_agent_id') or self.reply_sender(ctx, resolved)
        if not recipient or recipient == ctx.principal_id:
            raise DomainError('validation_error', 'Choose another agent or provide a reply target')
        self.host.validate_recipient(ctx, recipient, parent, binding, uow)
        # An optional host rule: the most characters this sender may send this recipient. Nothing is cut: a longer
        # message is refused whole, so the sender shortens it and the recipient never reads half of one.
        limit = getattr(self.host, 'message_limit', None)
        limit = limit(ctx, recipient, uow) if callable(limit) else None
        if limit and len(args['message']) > limit:
            raise DomainError('validation_error', f'A message to this recipient is at most {limit} characters; this one has '
                              f"{len(args['message'])}. Lead with the question, blocker or result and put the details on "
                              'the Task (its result or a thread note) or in a linked file')
        peer = self.peer(ctx, recipient, uow, allow_owner=bool(parent))
        return ctx, peer, parent, ignored

    def prepare(self, ctx, args, options, uow):
        ctx, peer, parent, ignored = self.validate(ctx, args, uow)
        attribution(ctx, uow, args.get('relay'))
        return PlanBuilder(ctx, 'agents_message_send', args, 'Send internal message', clock=self.inbox.clock,
            namespace='project:' + ctx.project_id if ctx.project_id else 'global',
            affected_scope={'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id else {'kind': 'global'}).build()

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, peer, parent, ignored = self.validate(ctx, args, uow)
        identity, now = new_id(), timestamp(self.inbox.clock)
        save_attribution(ctx, uow, 'agent_message', identity, args.get('relay'))
        event_id = uow.connection.execute(
            'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,created_at) VALUES(?,?,?,?,?,?,?)',
            (ctx.project_id, 'agent_messages', identity, ctx.principal_id, 'direct_message', args['message'][:160], now)).lastrowid
        assignment_id, generation, binding_id, plan_revision = self.host.attribution(ctx, parent, uow)
        uow.connection.execute('INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,summary,delegation_assignment_id,delegation_generation,delegation_binding_id,delegation_plan_revision,current_sender_id,current_recipient_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, event_id, ctx.project_id, ctx.principal_id, peer.principal_id, parent['id'] if parent else None,
             parent['thread_id'] if parent else identity, args['message'], now, normalize_summary(args.get('summary')), assignment_id, generation, binding_id, plan_revision, ctx.principal_id, peer.principal_id))
        if peer.principal_kind == 'agent':
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (peer.principal_id, event_id))
            self.host.forward_owner_message(uow, kind='agent_message', source_id=identity, sender_id=ctx.principal_id,
                                            worker_id=peer.principal_id, body=args['message'], accepted_at=now)
        row = uow.connection.execute('SELECT * FROM agent_messages WHERE id=?', (identity,)).fetchone()
        result = {'message': self.view(row, uow, ctx.principal_id)}
        if ignored:
            result['reply_to_ignored'] = ignored
        return result

    def view(self, row, uow, viewer=None):
        """Original names attribute authorship; current participants route replies and delivery."""
        result = dict(row)
        result.update(read_attribution(uow, 'agent_message', row['id'], row['sender_id']))
        from qorqut_operations.conversations import author
        result.update(author({'created_by': row['sender_id'], 'author_id': result['author_id'],
                              'recorder_id': row['sender_id']}, uow))
        for field in ('delegation_assignment_id', 'delegation_generation',
                      'delegation_binding_id', 'delegation_plan_revision'):
            result.pop(field, None)
        if row['delegation_assignment_id'] is not None:
            result['delegation_attribution'] = {
                'assignment_id': row['delegation_assignment_id'],
                'generation': row['delegation_generation'],
                'binding_id': row['delegation_binding_id'],
                'plan_revision': row['delegation_plan_revision'],
                'worker_authored': row['delegation_binding_id'] is not None,
            }
        for side in ('sender', 'recipient'):
            principal = uow.repository('principals').get(row[side + '_id'])
            result[side + '_name'] = principal['display_name'] if principal else 'Unavailable'
            result[side + '_kind'] = principal['kind'] if principal else None
            current = row['current_' + side + '_id']
            principal = principal if current == row[side + '_id'] else uow.repository('principals').get(current)
            result['current_' + side + '_name'] = principal['display_name'] if principal else 'Unavailable'
        result['counterpart_id'] = self.counterpart(row, viewer)
        delivery = uow.connection.execute('SELECT acknowledged_at,outcome FROM inbox_deliveries WHERE agent_id=? AND event_id=?',
            (row['current_recipient_id'], row['event_id'])).fetchone()
        result.update(acknowledged_at=delivery['acknowledged_at'] if delivery else None, outcome=delivery['outcome'] if delivery else None)
        return result

    def history(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        limit, me, thread_id = args.get('limit', 20), ctx.principal_id, args.get('thread_id')
        clauses = ['project_id IS ?', '(current_sender_id=? OR current_recipient_id=?)', 'event_id>?']
        params = [ctx.project_id, me, me, args.get('after', 0)]
        extra_clauses, extra_params = self.host.history_scope(ctx, thread_id, uow)
        clauses += extra_clauses
        params += extra_params
        if thread_id:
            clauses.append('thread_id=?'); params.append(thread_id)
        if args.get('counterpart_id'):
            clauses.append('((current_sender_id=? AND current_recipient_id=?) OR (current_recipient_id=? AND current_sender_id=?))')
            params += [me, args['counterpart_id']] * 2
        rows = uow.connection.execute('SELECT * FROM agent_messages WHERE ' + ' AND '.join(clauses) + ' ORDER BY event_id LIMIT ?',
            (*params, limit + 1)).fetchall()
        return {'items': [self.view(row, uow, me) for row in rows[:limit]], 'next_cursor': rows[limit - 1]['event_id'] if len(rows) > limit else None}

    def recipients(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        result = []
        projects = []
        project_id = ctx.project_id
        project = uow.repository('projects').get(project_id) if project_id else None
        if project and project['archived_at'] is not None:
            return {'items': result, 'projects': projects}
        slug = project['slug'] if project else None
        projects.append({'project_id': project_id, 'project_slug': slug})
        for row in uow.connection.execute("SELECT agent_id,name,profile_json FROM agent_profiles WHERE status='active' AND agent_id!=? ORDER BY name,agent_id", (ctx.principal_id,)):
            role = json.loads(row['profile_json']).get('role', {}).get('id')
            if args.get('role_id') and role != args['role_id']:
                continue
            try:
                peer = self.peer(ctx, row['agent_id'], uow)
            except DomainError:
                continue
            result.append({'agent_id': peer.principal_id, 'name': row['name'], 'display_name': peer.principal.display_name,
                'role_id': role, 'project_id': project_id, 'project_slug': slug})
        return {'items': result, 'projects': projects}
