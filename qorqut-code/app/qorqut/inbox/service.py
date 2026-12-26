from dataclasses import replace
import json
import uuid

from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError, Principal, new_id
from qorqut_operations.inbox import InboxService as OperationsInboxService
from qorqut_operations.inbox.events import source_summary

from qorqut.agents.roles import is_watcher
from qorqut.extensions import NO_SOURCES
from qorqut.management.identity import configured_ordubashy

from .events import ITEM_TYPES
from .messages import Messages

SOURCES = ('tasks', 'actions', 'signoffs', 'documents')


class HostInbox:
    """Operations calls these by name, inside its caller's unit of work. ``None`` leaves a decision to Operations."""

    def __init__(self, inbox):
        self.inbox = inbox

    def managed_subject(self, ctx, target, uow):
        raise DomainError('forbidden', 'An agent can consume only its own inbox')

    def reaches_project(self, ctx, project, uow):
        from qorqut.agents.global_scope import active_project_participant
        return active_project_participant(uow.connection, project, ctx.principal_id)

    def private_visible(self, ctx, source_type, identity, project, uow):
        if source_type != 'owner_conversations':
            return None
        from .private_conversations import visible_conversation
        return visible_conversation(self.inbox.app, ctx, identity, uow)

    def integration_visible(self, selected, source_type, identity, project, uow):
        return None

    def _agentic_reference(self, ctx, row, uow):
        bridge = getattr(self, 'agentic_inbox_bridge', None)
        return None if bridge is None else bridge.visible_reference(ctx, row, uow)

    def event_visible(self, ctx, row, uow):
        app = self.inbox.app
        if row['source_type'] == 'agentic_changes':
            return self._agentic_reference(ctx, row, uow) is not None
        if row['source_type'] == 'operational_assignments':
            return False  # delegation is gone; old notices stay stored but hidden
        if row['source_type'] == 'focus_cards':
            board = getattr(app, 'attention', None)
            if board is None:
                return False
            try:
                selected = board.context(ctx, uow)
                app.authorize(selected, app.registry.get('focus_get'), (), uow, namespace='global')
                return not board.projection(selected, board.row(row['source_id'], uow), uow).get('unavailable')
            except DomainError:
                return False
        if row['source_type'] == 'overseer_extraction_due':
            from qorqut.overseer.due import request_visible
            return request_visible(app, ctx, row['source_id'], uow)
        if row['source_type'] == 'context_inputs':
            installation = uow.repository('installation').get('service')
            return bool(installation and installation['management_coordinator_id'] == ctx.principal_id
                        and uow.connection.execute('SELECT 1 FROM context_inputs WHERE id=?', (row['source_id'],)).fetchone())
        if row['source_type'] == 'workflow_runs':
            from qorqut.workflow_runs.inbox import visible
            return visible(ctx, row, uow)
        if row['source_type'] == 'reminders':
            from qorqut.reminders.delivery import visible_payload
            return visible_payload(app, ctx, row, uow) is not None
        return None

    def decorate_before_extensions(self, ctx, row, item, uow):
        if row['source_type'] == 'agentic_changes':
            reference = self._agentic_reference(ctx, row, uow)
            if reference is not None:
                item['agentic_change'] = reference
        if row['source_type'] == 'owner_conversations':
            from .private_conversations import SIGNOFF_MESSAGE
            visibility = json.loads(row['visibility_json'] or '{}')
            item['source'] = visibility.get('source')
            if SIGNOFF_MESSAGE in visibility:
                item['owner_message'] = visibility[SIGNOFF_MESSAGE]
        if row['source_type'] == 'overseer_extraction_due':
            from qorqut.overseer.due import request_reference
            reference = request_reference(self.inbox.app, ctx, row['source_id'], uow)
            if reference is not None:
                item['overseer_extraction_due'] = reference
        if row['source_type'] == 'reminders':
            from qorqut.reminders.delivery import pointer, visible_payload
            payload = visible_payload(self.inbox.app, ctx, row, uow)
            if payload is not None:
                item['reminder'] = pointer(payload)

    def decorate_after_extensions(self, ctx, row, item, uow):
        # Only the coordinator sees where a decided card's Tasks stand; it is read now, never stored in the event.
        signoffs = self.inbox.app.signoffs
        if (row['source_type'] == 'signoffs' and signoffs is not None
                and {'response_submitted', 'action_outcome'} & set(row['event_type'].split(','))
                and ctx.principal_id == configured_ordubashy(uow)):
            found = signoffs.about.standing(ctx, row['source_id'], uow)
            if found:
                item['linked_tasks'] = found

    def owner_thread_message(self, row, uow):
        if row['event_type'] != 'private_message':
            return None
        # The event and its message were written together, under one time.
        message = uow.connection.execute(
            "SELECT m.id,m.body,c.source_type,c.source_id FROM owner_conversations c "
            "JOIN owner_conversation_messages m ON m.conversation_id=c.id "
            "WHERE c.id=? AND c.peer_agent_id IS NULL AND m.author_role='owner' AND m.created_by=? AND m.created_at=? "
            "ORDER BY m.sequence DESC LIMIT 1", (row['source_id'], row['actor_id'], row['created_at'])).fetchone()
        return None if message is None else {'id': 'thread:' + message['id'], 'text': message['body'],
                                             'record': {'type': message['source_type'], 'id': message['source_id']}}

    def augment_subscriptions(self, service, ctx, result, uow):
        from .owner_tasks import ordubashies, tasks
        if ctx.principal_id not in ordubashies(uow):
            return result
        known = {(item['project_id'], item['source_type'], item['source_id']): item for item in result}

        def follow(row, on_existing, on_new):
            if not service.visible(ctx, 'tasks', row['id'], row['project_id'], uow):
                return
            key = (row['project_id'], 'tasks', row['id'])
            if key in known:
                known[key].update(on_existing)
                return
            project = uow.repository('projects').get(row['project_id']) if row['project_id'] else None
            known[key] = {'id': None, 'agent_id': ctx.principal_id, 'project_id': row['project_id'],
                          'project_slug': project['slug'] if project else None, 'source_type': 'tasks',
                          'source_id': row['id'], 'include_related': False, **on_new,
                          'summary': source_summary(dict(row), 'tasks')}
            result.append(known[key])

        owned = {'automatic': True, 'managed_by': 'owner_task_assignment'}
        for row in tasks(uow):
            follow(row, owned, owned)
        for row in uow.connection.execute(
                "SELECT t.* FROM attention_memberships m JOIN tasks t ON t.project_id IS m.task_project_id "
                "AND t.id=m.task_id AND t.created_at=m.task_created_at WHERE m.agent_id=?", (ctx.principal_id,)):
            follow(row, {'attention_board': True},
                   {'automatic': True, 'managed_by': 'attention_board', 'attention_board': True})
        return result

    def named_tasks(self, ctx, refs, text, uow):
        from .named_tasks import named_tasks
        return named_tasks(self.inbox.app, ctx, uow, refs=refs, text=text)

    def status_counts(self, ctx, last_read, uow):
        from .status import counts
        return counts(self.inbox, ctx, uow, last_read)


class InboxService(OperationsInboxService):
    def __init__(self, application, domains, *, resolver=None, clock=utc_clock, sources=NO_SOURCES):
        self.domains, self.resolver = domains, resolver
        # A narrow composition may lack domains; a read that needs one then fails.
        super().__init__(application, items=getattr(domains, 'items', None), related=getattr(domains, 'related', None),
                         host=HostInbox(self), sources=sources, source_types=SOURCES, item_types=ITEM_TYPES,
                         message_factory=Messages, clock=clock)
        # ``agent_id -> notice status``; the host replaces it when it wires the nudge backend.
        self.delivery = lambda agent_id: {'state': 'unknown', 'reason': 'nudge_backend_not_running', 'last_attempt_at': None}

    def pending(self, ctx, uow, *, after=0, limit=20):
        if is_watcher(uow.connection, ctx.principal_id):
            return {'items': [], 'next_cursor': None}
        return super().pending(ctx, uow, after=after, limit=limit)

    def owner_agent_context(self, owner, agent_id):
        with self.app.database.read() as uow:
            owner = self.app.current_context(owner, uow)
            installation = uow.repository('installation').get('service')
            if not uow.connection.execute('SELECT * FROM agent_profiles WHERE agent_id=?', (agent_id,)).fetchone():
                raise DomainError('not_found', 'Agent is unavailable')
            if owner.principal_kind != 'human' or not (installation and installation['owner_principal_id'] == owner.principal_id):
                raise DomainError('forbidden', 'Only this agent’s owner may inspect its inbox')
        return self.resolver.invocation_context(Principal(agent_id, 'agent'))

    def owner_document(self, owner, agent_id, document_id):
        ctx = self.owner_agent_context(owner, agent_id)
        with self.app.database.read() as uow:
            ctx = self.context(ctx, uow)
            references = uow.connection.execute(
                "SELECT project_id FROM inbox_subscriptions WHERE agent_id=? AND source_type='documents' AND source_id=? "
                "UNION SELECT e.project_id FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
                "WHERE d.agent_id=? AND e.source_type='documents' AND e.source_id=?",
                (agent_id, document_id, agent_id, document_id)).fetchall()
            if len(references) != 1 or not self.visible(ctx, 'documents', document_id, references[0][0], uow):
                raise DomainError('not_found', 'Inbox document is unavailable')
            store = self.domains.documents.store
            row = store.get(ctx.select_project(references[0][0]), document_id, uow)
            return {'document': store.view(row, uow)}

    def owner_snapshot(self, owner, agent_id, *, after=0):
        ctx = self.owner_agent_context(owner, agent_id)
        with self.app.database.read() as uow:
            ctx = self.context(ctx, uow)
            batch = super().pending(ctx, uow, after=after)
            snapshot = {**batch, 'subscriptions': self.subscriptions(ctx, uow)}
        return {**snapshot, 'delivery': self.delivery(agent_id)}

    def startup_owned(self, agent_id, consumer, uow):
        return uow.connection.execute(
            "SELECT 1 FROM session_registrations WHERE principal_id=? AND session_id=? "
            "AND json_extract(metadata_json,'$.inbox_startup_claim')=1 LIMIT 1",
            (agent_id, consumer)).fetchone() is not None

    def _owner_row(self, ctx, uow):
        return uow.connection.execute('SELECT * FROM native_session_owners WHERE agent_id=?', (ctx.principal_id,)).fetchone()

    def current_owner(self, ctx, consumer, uow):
        row = self._owner_row(ctx, uow)
        if not row:
            if ctx.inbox_session_id is not None:
                raise DomainError('inbox_generation_stale', 'Caller native binding is stale')
        elif row['consumer_id'] != consumer:
            raise DomainError('inbox_session_superseded', 'Another verified session owns this inbox; retire the stale helper')
        elif (ctx.inbox_session_id != consumer or type(ctx.inbox_generation) is not int
                or ctx.inbox_generation != row['generation']):
            raise DomainError('inbox_generation_stale', 'Caller native binding is missing or stale')
        return row

    def session_owner(self, ctx, consumer, uow):
        row = self.current_owner(ctx, consumer, uow)
        if not row or row['consumer_id'] != consumer:
            raise DomainError('inbox_consumer_required', 'Start this session through the verified native binding first')
        return row

    def _may_list(self, ctx, uow):
        descriptor = self.app.registry.get('inbox_list')
        if ctx.project_id is not None:
            descriptor = replace(descriptor, global_capability=None)
        return self.app.policy.resolve(ctx, descriptor, (), uow).mode == 'allow'

    def session_context(self, ctx, uow):
        ctx = self.context(ctx, uow)
        self.app.ensure_writes_open(uow)
        if not self._may_list(ctx, uow):
            raise DomainError('forbidden', 'Inbox access is not granted')
        return ctx

    def start_session(self, ctx, registration_id, session_id, event, *, binding=None,
                      old_state='unknown', expected_generation=None, owner_selection=False):
        """Only ``owner_selection`` replaces the selected conversation; the same one takes a new process once the old is dead."""
        try:
            consumer = str(uuid.UUID(session_id))
        except (ValueError, TypeError, AttributeError):
            raise DomainError('validation_error', 'Inbox session_id must be a UUID')
        with self.app.database.transaction() as uow:
            ctx = self.session_context(ctx, uow)
            registration = uow.repository('machine_registrations').get(registration_id)
            if not registration or registration['principal_id'] != ctx.principal_id:
                raise DomainError('forbidden', 'Startup registration belongs to another agent')
            row = self._owner_row(ctx, uow)
            generation = row['generation'] if row else 0
            if expected_generation is not None and (type(expected_generation) is not int or expected_generation != generation):
                raise DomainError('inbox_generation_stale', 'Inbox ownership changed during verification')
            same = row and row['consumer_id'] == consumer
            if not same and not owner_selection and self.startup_owned(ctx.principal_id, consumer, uow):
                raise DomainError('inbox_session_superseded', 'This session was replaced; retire its helpers')
            if owner_selection and binding is None:
                raise DomainError('inbox_binding_required', 'An owner selection needs a verified native process')
            if binding is None:
                if not same:
                    raise DomainError('inbox_binding_required', 'Startup requires a verified native process and selection')
            else:
                if (binding.get('session_id') != consumer or binding.get('registration_id') != registration_id
                        or binding.get('agent_id') != ctx.principal_id or binding.get('workspace') != registration['workspace']):
                    raise DomainError('forbidden', 'Native binding differs from the scoped registration')
                if same and json.loads(row['binding_json']).get('owner') != binding.get('owner'):
                    if old_state != 'dead':
                        raise DomainError('inbox_binding_ambiguous',
                                          'Same session has a different live or unknown native process identity')
                    generation += 1
                if not same and row and not owner_selection:
                    raise DomainError('inbox_selection_required', "The agent's conversation is awaiting host verification")
            if same:
                uow.connection.execute(
                    'UPDATE native_session_owners SET binding_json=?,generation=? WHERE agent_id=? AND generation=?',
                    (json.dumps(binding or json.loads(row['binding_json'])), generation, ctx.principal_id, row['generation']))
            else:
                generation += 1
                sessions = uow.repository('session_registrations')
                existing = sessions.list(filters={'registration_id': registration_id, 'session_id': consumer}, limit=1)
                values = {'principal_id': ctx.principal_id, 'registration_id': registration_id,
                          'session_id': consumer, 'workspace': registration['workspace'],
                          'metadata_json': {**(existing[0]['metadata_json'] if existing else {}), 'inbox_startup_claim': True}}
                if existing:
                    sessions.update(existing[0]['id'], values, expected_revision=existing[0]['revision'])
                else:
                    sessions.insert({'id': new_id(), **values})
                uow.connection.execute(
                    'INSERT INTO native_session_owners(agent_id,consumer_id,binding_json,generation) '
                    'VALUES(?,?,?,?) ON CONFLICT(agent_id) DO UPDATE SET consumer_id=excluded.consumer_id,'
                    'binding_json=excluded.binding_json,generation=excluded.generation,'
                    'desired_state=CASE WHEN native_session_owners.desired_state IN (\'paused\',\'stopped\') '
                    'THEN native_session_owners.desired_state ELSE \'running\' END',
                    (ctx.principal_id, consumer, json.dumps(binding), generation))
            return {'inbox_consumer_id': consumer, 'inbox_generation': generation,
                    'inbox_desired_state': row['desired_state'] if row else 'running'}

    def pending_owner_conversations(self, ctx, session_id, uow):
        ctx = self.context(ctx, uow)
        private = getattr(self.app, 'private_conversations', None)
        if private is None or private.participants(uow)[1] != ctx.principal_id:
            return False
        try:
            self.session_owner(ctx, session_id, uow)
            if not self._may_list(ctx, uow):
                return False
        except DomainError as error:
            if error.code in {'forbidden', 'policy_denied', 'operation_unavailable', 'inbox_consumer_required',
                              'inbox_consumer_busy', 'inbox_session_superseded'}:
                return False
            raise
        pending = ("FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
                   "WHERE d.agent_id=? AND d.acknowledged_at IS NULL AND e.source_type='owner_conversations'")
        maximum = uow.connection.execute(f"SELECT MAX(e.id) {pending}", (ctx.principal_id,)).fetchone()[0] or 0
        cursor = 0
        while cursor < maximum:
            rows = uow.connection.execute(f"SELECT e.* {pending} AND e.id>? AND e.id<=? ORDER BY e.id ASC LIMIT 100",
                                          (ctx.principal_id, cursor, maximum)).fetchall()
            if not rows:
                break
            for row in rows:
                cursor = row['id']
                if self.event_visible(ctx, row, uow):
                    return True
        return False
