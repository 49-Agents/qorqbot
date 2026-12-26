from dataclasses import replace
from datetime import datetime
import json
import uuid

from qorqut.agents.global_scope import active_project_participant, reaches_project
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (
    UUID, PlanBuilder, ref, require_revision, schema, timestamp, utc_clock)
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.conversations import SUMMARY, normalize_summary
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.tasks.scope import task_namespace

from .identity import configured_ordubashy, installation_owner, ordubashy_profile, owner_messages, require_coordinator

SCOPE = {'scope': {'enum': ['project', 'global']}}

# Pending questions that management may answer; a routing row alone cannot expose a protected approval.
MANAGED_INPUT_SQL = """s.category='input_request' AND s.state='pending'
 AND json_extract(s.preview_json,'$.input.kind')='question'
 AND coalesce(json_extract(s.preview_json,'$.input.response_policy'),'owner_only')='management_allowed'
 AND EXISTS (SELECT 1 FROM management_routing r WHERE r.source_type='signoffs'
 AND r.source_id=s.id AND r.attention_destination='management' AND r.management_allowed=1)"""

# Added to Ordubashy's startup and prompts until the owner has written to him twice.
FIRST_CONVERSATION = ("FIRST CONVERSATION: the owner has just installed Qorqbot and has never written to you. Unless you "
                      "have already welcomed them in this conversation, make your next reply the welcome that the get-set-up "
                      "skill describes, not a status report.")
FIRST_MESSAGE = ("FIRST MESSAGE: the owner has now sent you their first message. If you have not answered it yet, first "
                 "write them one or two short sentences, before any tool call: greet them, by name if they gave it, and say "
                 "what happens now. Then, unless you already have, start the get-set-up workflow as the get-set-up skill "
                 "describes, without asking whether they want it, and do not greet them again.")

_HUMAN_ONLY = 'Human-only input requests must remain owner attention'
_OWNER_ONLY = 'Only the installation owner can configure the global coordinator'


def _text(maximum, **extra):
    return {'type': 'string', 'maxLength': maximum, **extra}


def _find(uow, table, column, value):
    return uow.connection.execute(f'SELECT * FROM {table} WHERE {column}=?', (value,)).fetchone()


def _route_of(uow, args):
    return uow.connection.execute('SELECT * FROM management_routing WHERE source_type=? AND source_id=?',
                                  (args['source_type'], args['source_id'])).fetchone()


def _insert(uow, table, values):
    return uow.connection.execute(
        f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})", tuple(values.values()))


def _project_scope(project_id):
    return {'kind': 'project', 'project_id': project_id}


def _may_resolve(ctx, row, uow):
    return (row['source_type'] == 'agent_messages'
            and ctx.principal_id in {row['coordinator_id'], configured_ordubashy(uow), installation_owner(uow)})


class ManagementService:
    def __init__(self, application, inbox=None, *, clock=None):
        self.app = application
        self.inbox = inbox
        self.clock = clock or (inbox.clock if inbox else utc_clock)

    def register(self, registry=None):
        registry = registry or self.app.registry
        common = {'scope_kinds': frozenset({'project', 'global'}), 'global_capability': 'read_global_context',
                  'resolve_namespace': task_namespace}
        read = {**common, 'effect_kind': 'read'}
        advice = {'escalation_reason': _text(4000), 'recommendation': _text(8000)}
        route_id = {**SCOPE, 'routing_id': UUID}
        destinations = {'enum': ['management', 'owner']}

        def add(name, properties, required, description, **options):
            registry.register(OperationDescriptor(
                name, schema(properties, required), supports_signoff=False,
                description=instruction_text(description), **options))

        add('management_list', {
            **SCOPE, 'all_items': {'type': 'boolean'}, 'attention_destination': destinations,
            'disposition': {'enum': ['pending', 'resolved', 'dismissed']},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'cursor': _text(200)},
            (), 'service-list-authorized-management-intake-with-source-links-and', **read, read=self.list)
        add('management_get', route_id, ('routing_id',), 'service-read-one-authorized-management-intake-item',
            **read, read=self.get)
        add('management_route', {
            **SCOPE, 'source_type': {'enum': ['signoffs', 'agent_messages']},
            'source_id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
            'attention_destination': destinations, **advice,
            'deadline': {'type': ['string', 'null'], 'format': 'date-time'}, 'management_allowed': {'type': 'boolean'},
            'expected_routing_revision': {'type': 'integer', 'minimum': 1}},
            ('source_type', 'source_id', 'attention_destination'),
            'service-route-one-canonical-message-or-input-request-to',
            **common, prepare=self.prepare_route, apply=self.apply_route)
        add('management_message_send', {
            **SCOPE, 'summary': SUMMARY, 'message': {'type': 'string', 'minLength': 1, 'maxLength': 16000}, **advice},
            ('message',), 'service-send-a-durable-management-message-to-the-exact',
            **common, prepare=self.prepare_message, apply=self.apply_message)
        add('management_coordinator_set', {'coordinator_id': UUID}, ('coordinator_id',),
            'service-set-the-one-installation-management-coordinator-the-target',
            scope_kinds=frozenset({'global'}), exposure=frozenset({'dashboard', 'worker'}), owner_only=True,
            global_capability='read_global_context', prepare=self.prepare_coordinator, apply=self.apply_coordinator)
        add('management_resolve', {**route_id, 'disposition': {'enum': ['resolved', 'dismissed']}},
            ('routing_id', 'disposition'), 'service-resolve-or-dismiss-a-management-route-while-retaining',
            **common, prepare=self.prepare_resolve, apply=self.apply_resolve)
        self.app.management = self
        return self

    @staticmethod
    def _coordinator(uow):
        return require_coordinator(uow)

    def _scope(self, ctx, project_id, uow):
        if project_id is None:
            if ctx.project_id is not None:
                raise DomainError('forbidden', 'Global management items require Global scope')
            if 'read_global_context' not in ctx.global_capabilities and ctx.principal_id != installation_owner(uow):
                raise DomainError('forbidden', 'Global management scope is unavailable')
            return
        if project_id not in ctx.allowed_project_ids:
            raise DomainError('forbidden', 'Management item is outside the selected scope')
        # An agent reaches a project only as a current supported global.
        reach = (ctx.project_id in (None, project_id) and (
            reaches_project(uow.connection, ctx.principal_id, project_id) if ctx.principal_kind == 'agent'
            else active_project_participant(uow.connection, project_id, ctx.principal_id)))
        if not reach:
            raise DomainError('forbidden', 'Management source project is unavailable')

    def coordinator_dto(self, uow):
        installation = uow.repository('installation').get('service')
        identity = installation and installation['management_coordinator_id']
        profile = observed = None
        if identity:
            profile = uow.connection.execute(
                'SELECT p.display_name,p.active,a.status,a.profile_json FROM principals p '
                'LEFT JOIN agent_profiles a ON a.agent_id=p.id WHERE p.id=?', (identity,)).fetchone()
        data = json.loads(profile['profile_json'] or '{}') if profile else {}
        valid = ordubashy_profile(uow, identity)
        if identity:
            observed = uow.connection.execute(
                'SELECT state,last_seen_at,runtime FROM agent_activity WHERE agent_id=? '
                'ORDER BY last_seen_at DESC LIMIT 1', (identity,)).fetchone()
        now = self.clock()
        if isinstance(now, str):
            now = datetime.fromisoformat(now.replace('Z', '+00:00'))
        fresh = False
        if observed and observed['last_seen_at']:
            try:
                seen = datetime.fromisoformat(observed['last_seen_at'].replace('Z', '+00:00'))
                fresh = 0 <= (now - seen).total_seconds() <= 180
            except (ValueError, TypeError):
                pass
        live = bool(fresh and observed['runtime'] in {'codex', 'claude-code'}
                    and observed['state'] in {'running', 'idle'})
        if valid:
            status = 'available' if live else 'configured_unobserved'
        else:
            status = 'unavailable' if identity else 'unconfigured'
        return {
            'principal_id': identity, 'display_name': profile['display_name'] if profile else None,
            'role_id': data.get('role', {}).get('id') if profile else None,
            'runtime': data.get('runtime') if profile else None,
            'active': bool(profile and profile['active'] and profile['status'] == 'active'),
            'available': valid and live, 'configured': valid,
            'observed_state': (observed['state'] if observed and (fresh or observed['state'] == 'offline')
                               else 'unobserved'),
            'last_seen_at': observed['last_seen_at'] if observed else None, 'fresh': fresh, 'status': status}

    def _source(self, source_type, source_id, ctx, uow):
        signoff = source_type == 'signoffs'
        row = _find(uow, 'signoffs' if signoff else 'agent_messages', 'id', source_id)
        if not row:
            raise DomainError('not_found', 'Management source does not exist')
        project_id = row['review_project_id' if signoff else 'project_id']
        self._scope(ctx, project_id, uow)
        if signoff and (row['category'] != 'input_request' or row['state'] != 'pending' or row['superseded_by_id']):
            raise DomainError('invalid_transition', 'Only pending input requests can enter management intake')
        return decode_row(row), project_id

    def prepare_route(self, ctx, args, options, uow):
        source, project_id = self._source(args['source_type'], args['source_id'], ctx, uow)
        coordinator = self._coordinator(uow)
        existing = _route_of(uow, args)
        signoff = args['source_type'] == 'signoffs'
        requester = source['proposer_principal_id' if signoff else 'current_sender_id']
        # The configured coordinator may always route, so intake never stays with an idle requester or gone coordinator.
        if ctx.principal_id not in {requester, installation_owner(uow), coordinator}:
            raise DomainError('forbidden', 'Only the requester or configured coordinator can route this source')
        if existing and args.get('expected_routing_revision') != existing['revision']:
            raise DomainError('revision_conflict',
                              'Read the current management routing revision before changing attention')
        if args['attention_destination'] == 'owner' and not args.get('escalation_reason', '').strip():
            raise DomainError('validation_error', 'Owner escalation needs a concrete reason')
        if signoff:
            form = source['preview_json']['input']
            if (form and args['attention_destination'] == 'management'
                    and (form.get('kind') == 'request' or form.get('response_policy', 'owner_only') == 'owner_only')):
                raise DomainError('forbidden', _HUMAN_ONLY)
        builder = PlanBuilder(ctx, 'management_route', args, 'Route canonical management intake',
                              namespace=task_namespace(ctx, args), affected_scope=_project_scope(project_id))
        builder.expect(ref(args['source_type'], args['source_id'], project_id), source)
        if existing:
            builder.expect(ref('management_routing', existing['id'], None), dict(existing))
        return builder.build()

    def apply_route(self, ctx, plan, uow):
        args = plain(plan.arguments)
        self.prepare_route(ctx, args, None, uow)  # rechecks actor, response policy and routing revision
        source, project_id = self._source(args['source_type'], args['source_id'], ctx, uow)
        expected = next((item for item in plan.expected_targets
                         if item.resource.resource_type == args['source_type']), None)
        if args['source_type'] == 'signoffs' and expected and source['status_revision'] != expected.revision:
            raise DomainError('revision_conflict', 'Input request changed; route it again from the current record')
        coordinator = self._coordinator(uow)
        existing = _route_of(uow, args)
        now = timestamp(self.clock)
        identity = existing['id'] if existing else new_id()
        values = {
            'coordinator_id': coordinator, 'attention_destination': args['attention_destination'],
            'escalation_reason': args.get('escalation_reason', ''), 'recommendation': args.get('recommendation', ''),
            'deadline': args.get('deadline'),
            'management_allowed': int(args.get('management_allowed', args['attention_destination'] == 'management'))}
        if existing:
            values.update(updated_at=now, updated_by=ctx.principal_id)
            uow.connection.execute(
                f"UPDATE management_routing SET {','.join(f'{key}=?' for key in values)},revision=revision+1 WHERE id=?",
                (*values.values(), identity))
        else:
            _insert(uow, 'management_routing', {
                'id': identity, 'source_type': args['source_type'], 'source_id': args['source_id'],
                'project_id': project_id, **values, 'created_by': ctx.principal_id, 'created_at': now,
                'updated_at': now})
        return {'routing': self._view(_find(uow, 'management_routing', 'id', identity), uow)}

    def prepare_message(self, ctx, args, options, uow):
        normalize_summary(args.get('summary'))
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'Management intake is for agents')
        coordinator = self._coordinator(uow)
        if coordinator == ctx.principal_id:
            raise DomainError('validation_error', 'Coordinator cannot send management messages to itself')
        if self.inbox is None:
            raise DomainError('operation_unavailable', 'Inbox message service is not installed')
        self.inbox.messages.peer(ctx, coordinator, uow)
        return PlanBuilder(ctx, 'management_message_send', args, 'Send management message',
                           namespace=task_namespace(ctx, args),
                           affected_scope=_project_scope(ctx.project_id)).build()

    def apply_message(self, ctx, plan, uow):
        args = plain(plan.arguments)
        coordinator = self._coordinator(uow)
        peer = self.inbox.messages.peer(ctx, coordinator, uow)
        now, identity = timestamp(self.clock), new_id()
        event = _insert(uow, 'inbox_events', {
            'project_id': ctx.project_id, 'source_type': 'agent_messages', 'source_id': identity,
            'actor_id': ctx.principal_id, 'event_type': 'direct_message', 'summary': args['message'][:160],
            'created_at': now}).lastrowid
        _insert(uow, 'agent_messages', {
            'id': identity, 'event_id': event, 'project_id': ctx.project_id, 'sender_id': ctx.principal_id,
            'recipient_id': peer.principal_id, 'reply_to': None, 'thread_id': identity, 'body': args['message'],
            'created_at': now, 'summary': normalize_summary(args.get('summary')),
            'current_sender_id': ctx.principal_id, 'current_recipient_id': peer.principal_id})
        _insert(uow, 'inbox_deliveries', {'agent_id': coordinator, 'event_id': event})
        _insert(uow, 'management_routing', {
            'id': new_id(), 'source_type': 'agent_messages', 'source_id': identity, 'project_id': ctx.project_id,
            'coordinator_id': coordinator, 'attention_destination': 'management',
            'escalation_reason': args.get('escalation_reason', ''), 'recommendation': args.get('recommendation', ''),
            'management_allowed': 1, 'created_by': ctx.principal_id, 'created_at': now, 'updated_at': now})
        return {'message_id': identity, 'thread_id': identity,
                'routing': self._view(_find(uow, 'management_routing', 'source_id', identity), uow)}

    def _validate_coordinator(self, identity, uow):
        if not ordubashy_profile(uow, identity):
            raise DomainError('validation_error', 'Coordinator must be an active Ordubashy profile')

    def prepare_coordinator(self, ctx, args, options, uow):
        if ctx.principal_kind != 'human' or installation_owner(uow) != ctx.principal_id or ctx.project_id is not None:
            raise DomainError('forbidden', _OWNER_ONLY)
        self._validate_coordinator(args['coordinator_id'], uow)
        return PlanBuilder(ctx, 'management_coordinator_set', args, 'Configure management coordinator',
                           namespace='global', affected_scope={'kind': 'global'}).build()

    def apply_coordinator(self, ctx, plan, uow):
        if ctx.principal_kind != 'human' or installation_owner(uow) != ctx.principal_id:
            raise DomainError('forbidden', _OWNER_ONLY)
        identity = plain(plan.arguments)['coordinator_id']
        self._validate_coordinator(identity, uow)
        uow.connection.execute(
            "UPDATE installation SET management_coordinator_id=?, revision=revision+1, updated_at=? WHERE id='service'",
            (identity, timestamp(self.clock)))
        return {'coordinator_id': identity}

    def prepare_resolve(self, ctx, args, options, uow):
        row = _find(uow, 'management_routing', 'id', args['routing_id'])
        if not row or not self._authorized(self.app.current_context(ctx, uow), row, args, uow):
            raise DomainError('not_found', 'Management intake is unavailable')
        if not _may_resolve(ctx, row, uow):
            raise DomainError('forbidden',
                              'Only management or the owner can resolve a message; Signoffs retain their own lifecycle')
        require_revision(dict(row), options.expected_revision)
        builder = PlanBuilder(ctx, 'management_resolve', args, 'Resolve management intake',
                              namespace=task_namespace(ctx, args), affected_scope=_project_scope(row['project_id']))
        builder.record('management_routing', row['id'], decode_row(row), {
            'disposition': args['disposition'], 'updated_by': ctx.principal_id,
            'updated_at': timestamp(self.clock)}, action='update')
        return builder.build()

    def apply_resolve(self, ctx, plan, uow):
        args = plain(plan.arguments)
        row = _find(uow, 'management_routing', 'id', args['routing_id'])
        expected = next(target.revision for target in plan.expected_targets
                        if target.resource.resource_type == 'management_routing')
        if not row or row['revision'] != expected or not self._authorized(ctx, row, args, uow):
            raise DomainError('revision_conflict', 'Management intake changed; read its current state')
        if not _may_resolve(ctx, row, uow):
            raise DomainError('forbidden', 'Only management or the owner can resolve a message')
        uow.connection.execute(
            'UPDATE management_routing SET disposition=?,updated_at=?,updated_by=?,revision=revision+1 '
            'WHERE id=? AND revision=?',
            (args['disposition'], timestamp(self.clock), ctx.principal_id, row['id'], expected))
        return {'routing': self._view(_find(uow, 'management_routing', 'id', row['id']), uow)}

    def _view(self, row, uow):
        if row is None:
            raise DomainError('not_found', 'Management intake does not exist')
        result = dict(row)
        project = uow.repository('projects').get(row['project_id']) if row['project_id'] else None
        result.update(project_slug=project['slug'] if project else None,
                      project_name=project['name'] if project else 'Global')
        for key in ('created_by', 'coordinator_id', 'updated_by'):
            principal = uow.repository('principals').get(row[key])
            result[key + '_display_name'] = principal['display_name'] if principal else None
        result['source'] = {'type': row['source_type'], 'id': row['source_id'], 'project_id': row['project_id'],
                            'project_slug': result['project_slug']}
        if row['source_type'] == 'signoffs':
            source = decode_row(_find(uow, 'signoffs', 'id', row['source_id']))
            if source:
                pending = source['state'] == 'pending' and not source['superseded_by_id']
                result.update(
                    source_state=source['state'], source_title=source['preview_json'].get('title'),
                    decision=source['decision_json'], source_status_revision=source['status_revision'],
                    disposition='pending' if pending else 'resolved',
                    resolved_by=(source['decision_json'] or {}).get('by'))
        else:
            source = uow.connection.execute(
                'SELECT body,thread_id,created_at,summary FROM agent_messages WHERE id=?',
                (row['source_id'],)).fetchone()
            if source:
                result.update(
                    source_state='message', source_title=source['body'][:160], thread_id=source['thread_id'],
                    body=source['body'], message_summary=source['summary'],
                    resolved_by=row['updated_by'] if row['disposition'] != 'pending' else None)
        return result

    def _authorized(self, ctx, row, args, uow):
        project_id = row['project_id']
        self._scope(ctx, project_id, uow)
        signoff = row['source_type'] == 'signoffs'
        if signoff:
            self.app.authorize(
                replace(ctx, project_id=project_id, review_project_id=project_id),
                self.app.registry.get('signoffs_get'), (), uow,
                namespace='project:' + project_id if project_id else 'global')
        # The configured coordinator reads what an earlier one routed.
        if ctx.principal_id in {row['coordinator_id'], configured_ordubashy(uow)}:
            return True
        if ctx.principal_kind == 'human' and ctx.principal_id == installation_owner(uow):
            return True
        column, table = (('proposer_principal_id', 'signoffs') if signoff
                         else ('current_sender_id', 'agent_messages'))
        source = uow.connection.execute(f'SELECT {column} FROM {table} WHERE id=?', (row['source_id'],)).fetchone()
        return bool(source and source[0] == ctx.principal_id)

    def list(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        clauses, parameters = [], []

        def where(clause, *values):
            clauses.append(clause)
            parameters.extend(values)

        if ctx.project_id:
            where('r.project_id=?', ctx.project_id)
        else:
            scopes = list(ctx.allowed_project_ids)
            inside = f"r.project_id IN ({','.join('?' * len(scopes))})" if scopes else '0'
            where(f'(r.project_id IS NULL OR {inside})', *scopes)
        if ctx.principal_kind == 'agent' and ctx.principal_id != configured_ordubashy(uow):
            where('(r.coordinator_id=? OR s.proposer_principal_id=? OR m.current_sender_id=?)', *[ctx.principal_id] * 3)
        destination = args.get('attention_destination')
        if not destination and ctx.principal_kind == 'human' and not args.get('all_items'):
            destination = 'owner'
        if destination:
            where('r.attention_destination=?', destination)
        where("CASE WHEN r.source_type='signoffs' THEN CASE WHEN s.state='pending' AND s.superseded_by_id IS NULL "
              "THEN 'pending' ELSE 'resolved' END ELSE r.disposition END=?", args.get('disposition', 'pending'))
        if args.get('cursor'):
            try:
                at, identity = args['cursor'].split('|')
                datetime.fromisoformat(at)
                uuid.UUID(identity)
            except (ValueError, TypeError, AttributeError) as exc:
                raise DomainError('validation_error', 'Invalid management cursor') from exc
            where('(r.updated_at,r.id)<(?,?)', at, identity)
        limit = args.get('limit', 50)
        candidates = uow.connection.execute(
            'SELECT r.* FROM management_routing r LEFT JOIN signoffs s '
            "ON r.source_type='signoffs' AND s.id=r.source_id LEFT JOIN agent_messages m "
            "ON r.source_type='agent_messages' AND m.id=r.source_id WHERE " + ' AND '.join(clauses)
            + ' ORDER BY r.updated_at DESC,r.id DESC LIMIT ?', [*parameters, limit + 1]).fetchall()
        items = []
        for row in candidates[:limit]:
            try:
                authorized = self._authorized(ctx, row, args, uow)
            except DomainError:
                authorized = False
            if authorized:
                items.append(self._view(row, uow))
                items[-1].pop('body', None)
        # The cursor follows the candidates, so a page may hold fewer than ``limit`` authorized items.
        next_cursor = None
        if len(candidates) > limit:
            next_cursor = f"{candidates[limit - 1]['updated_at']}|{candidates[limit - 1]['id']}"
        return {'items': items, 'next_cursor': next_cursor, 'coordinator': self.coordinator_dto(uow)}

    def get(self, ctx, args, options, uow):
        ctx = self.app.current_context(ctx, uow)
        row = _find(uow, 'management_routing', 'id', args['routing_id'])
        if not row or not self._authorized(ctx, row, args, uow):
            raise DomainError('not_found', 'Management intake is unavailable')
        return {'routing': self._view(row, uow), 'coordinator': self.coordinator_dto(uow)}

    def startup(self, principal, config, *, include_material=False):
        ctx = self.app.policy.agent_resolver.invocation_context(principal, project_id=config.get('project_id'))
        text, material = '', None
        try:
            with self.app.database.read() as uow:
                ctx = self.app.current_context(ctx, uow)
                descriptor = self.app.registry.get('management_list')
                args = {'limit': 10, **({} if ctx.project_id else {'scope': 'global'})}
                self.app.authorize(ctx, descriptor, (), uow, namespace=task_namespace(ctx, args))
                result = self.list(ctx, args, None, uow)
                health = result['coordinator']
                lines = [f"MANAGEMENT INTAKE: {health['status']}; "
                         f"coordinator {health['principal_id'] or 'not configured'}."]
                for item in result['items']:
                    lines.append(f"{item['id']}: {item.get('source_title', 'Request')[:150]}; "
                                 f"{item['attention_destination']}; source {item['source_type']}/{item['source_id']}; "
                                 f"deadline {item['deadline'] or 'none'}")
                if result['next_cursor']:
                    lines.append('More requests: use management_list and follow next_cursor.')
                text, material = '\n'.join(lines), {'coordinator': health, 'items': result['items']}
        except DomainError:
            pass
        return (text, material) if include_material else text

    def first_conversation(self, principal):
        try:
            with self.app.database.read() as uow:
                if configured_ordubashy(uow) != principal.id:
                    return ''
                written = owner_messages(uow, principal.id)
        except DomainError:
            return ''
        return (FIRST_CONVERSATION, FIRST_MESSAGE, '')[written]
