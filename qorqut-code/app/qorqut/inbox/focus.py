from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit
import uuid

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, UUID, schema, timestamp
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain
from qorqut_operations.items import UNAVAILABLE
from qorqut_operations.records.references import KINDS, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import ORDUBASHY_ROLE

TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 2000}
BROWSER_PHASES = {'running', 'active', 'finished', 'failed'}


def item_schema(kinds):
    return schema({'type': {'enum': list(kinds)}, 'id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                   'project_id': {'anyOf': [UUID, {'type': 'null'}]}, 'reason': TEXT, 'needs_input': {'type': 'boolean'}},
                  ('type', 'id', 'reason'))


def valid_desktop_url(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 33 for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {'http', 'https'} and url.hostname and not url.username and not url.password:
            url.port  # raises ValueError when invalid
            return value
    except ValueError:
        pass
    return None


class FocusService:
    def __init__(self, inbox, signoffs):
        self.inbox, self.app, self.signoffs = inbox, inbox.app, signoffs
        self.items = inbox.domains.items
        self.desktop_url = lambda: None

    def register(self):
        from .attention import AttentionBoard
        shared = {'scope': {'const': 'global'}, 'consumer_id': UUID,
                  'expected_focus_revision': {'type': 'integer', 'minimum': 0}}
        operations = {
            'focus_show': ({'status': {'type': 'string', 'maxLength': 2000},
                            'items': {'type': 'array', 'maxItems': 20, 'items': item_schema(self.items.kinds)}},
                           ('status', 'items'), instruction_text('focus-replace-your-ordered-focus-cards-with-current-object')),
            'focus_clear': ({}, (), instruction_text('focus-clear-focus-and-explicitly-cancel-pending-browser-input')),
            'focus_browser_input': ({'prompt': TEXT, 'app': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                                     'tab': {'type': 'string', 'minLength': 1, 'maxLength': 500}}, ('prompt', 'app', 'tab'),
                                    instruction_text('focus-ask-the-owner-for-browser-input-on-the')),
        }
        cards = References(Ref(('items', '*')), kinds={**KINDS, 'signoff': reference_kind(self.signoffs)})
        for name, (fields, required, description) in operations.items():
            self.app.registry.register(OperationDescriptor(
                name, schema({**shared, **fields}, ('consumer_id', 'expected_focus_revision', *required)),
                supports_signoff=False, scope_kinds=frozenset({'global'}), exposure=frozenset({'dashboard'}),
                global_capability='read_global_context', resolve_namespace=lambda c, a: 'global',
                description='Ordubashy only: ' + description,
                complete_references=cards if name == 'focus_show' else None,
                prepare=lambda c, a, o, u, op=name: self.prepare(op, c, a, u), apply=self.apply))
        self.board = AttentionBoard(self).register()
        return self

    def context(self, ctx, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        profile = active_global(uow.connection, ctx.principal_id) if ctx.principal_kind == 'agent' else None
        if profile is None or profile['role']['id'] != ORDUBASHY_ROLE:
            raise DomainError('forbidden', 'Focus is available only to active ecosystem Ordubashy')
        return ctx

    def row(self, ctx, uow):
        return uow.repository('agent_focus').get(ctx.principal_id) or {
            'agent_id': ctx.principal_id, 'revision': 0, 'consumer_id': None, 'status': '',
            'items_json': [], 'browser_json': None, 'activity_json': None, 'updated_at': None}

    def session(self, ctx, consumer, uow):
        self.inbox.session_owner(ctx, consumer, uow)
        if not self.inbox.startup_owned(ctx.principal_id, consumer, uow):
            raise DomainError('inbox_consumer_required', 'Use the consumer_id supplied by this prepared session startup')

    def resolve(self, ctx, item, uow):
        project_id = item['project_id']
        if project_id is not None and (project_id not in ctx.allowed_project_ids
                                       or not self.inbox.reaches_project(ctx, project_id, uow)):
            raise DomainError('not_found', 'Focus item is unavailable')
        selected = replace(ctx, project_id=project_id, review_project_id=project_id)
        if (handler := self.inbox.sources.for_type(item['type'])) is not None and handler.reference is not None:
            resolved = handler.reference(self.inbox, ctx, item, project_id, uow)
        elif item['type'] == 'signoff':
            self.items.authorize(selected, 'signoffs_get', uow)
            row = self.signoffs._row(selected, item['id'], uow)
            if row['review_project_id'] != project_id:
                raise DomainError('not_found', 'Choose the signoff’s actual review scope')
            resolved = {'label': row['preview_json']['title'], 'state': row['state'], 'revision': row['status_revision'],
                        'category': row['category'], 'resource_type': 'signoffs', 'resource_id': item['id']}
        else:
            resolved = self.items.resolve(selected, {'type': item['type'], 'id': item['id']}, uow, allow_busy=True)
        project = uow.repository('projects').get(project_id) if project_id else None
        card = {**item, 'label': resolved.get('label', item['id']), 'state': resolved.get('state'),
                'revision': resolved['revision'], 'resource_type': resolved['resource_type'],
                'category': resolved.get('category'), 'summary': resolved.get('summary', ''),
                'project_slug': project['slug'] if project else None,
                'project_name': project['name'] if project else 'Global'}
        if item['type'] == 'task':
            card['task_type'] = resolved.get('task_type', 'task')
            if card['task_type'] == 'customer':
                card.update(customer_kind=resolved.get('customer_kind'), customer_state=resolved.get('customer_state', ''))
        if item['type'] == 'table':
            card['table_kind'] = uow.repository('data_tables', project_id=project_id).get(
                item['id'], required=True)['table_kind']
        if resolved.get('deep_link'):
            card['deep_link'] = resolved['deep_link']
        return card

    def validate(self, op, ctx, args, uow):
        self.board.context(ctx, uow)
        raise DomainError('upgrade_required', 'Use focus_present, focus_edit, focus_move and focus_set_archived; '
                                              'legacy browser Done remains available')

    def prepare(self, op, ctx, args, uow):
        ctx = self.validate(op, ctx, args, uow)[0]
        return PlanBuilder(ctx, op, args, 'Update Ordubashy Focus', namespace='global',
                           affected_scope={'kind': 'global'}).build()

    def write(self, ctx, row, changes, uow):
        repository = uow.repository('agent_focus')
        if not repository.get(ctx.principal_id):
            return repository.insert({'agent_id': ctx.principal_id, 'revision': 1, **changes})
        return repository.update(ctx.principal_id, changes, expected_revision=row['revision'])

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx, row = self.validate(plan.operation_name, ctx, args, uow)
        changes = {'consumer_id': args['consumer_id'], 'updated_at': timestamp(self.inbox.clock)}
        if plan.operation_name == 'focus_show':
            changes.update(status=args['status'].strip(), items_json=args['items'])
        elif plan.operation_name == 'focus_clear':
            changes.update(status='', items_json=[], browser_json=None)
        else:
            changes['browser_json'] = {'request_id': new_id(), 'state': 'pending',
                                       **{key: args[key].strip() for key in ('prompt', 'app', 'tab')},
                                       'created_at': changes['updated_at']}
        self.write(ctx, row, changes, uow)
        return self.snapshot(ctx, uow)

    def snapshot(self, ctx, uow, owner=None):
        row, cards = self.row(ctx, uow), []
        for item in row['items_json']:
            try:
                card = self.resolve(ctx, item, uow)
                if owner:
                    self.resolve(owner, item, uow)
                cards.append(card)
            except DomainError as error:
                if error.code not in UNAVAILABLE:
                    raise
                cards.append({'unavailable': True})  # no formerly visible label or reason
        session = uow.connection.execute('SELECT consumer_id FROM native_session_owners WHERE agent_id=?',
                                         (ctx.principal_id,)).fetchone()
        return {'revision': row['revision'], 'status': row['status'], 'items': cards,
                'browser': row['browser_json'], 'activity': row['activity_json'], 'browser_busy': self.busy(row),
                'updated_at': row['updated_at'],
                'stale': bool(row['updated_at'] and (not session or session['consumer_id'] != row['consumer_id']))}

    def owner_context(self, owner, agent_id, uow):
        owner = self.app.current_context(replace(owner, project_id=None, review_project_id=None), uow)
        installation = uow.repository('installation').get('service')
        if owner.principal_kind != 'human' or not installation or installation['owner_principal_id'] != owner.principal_id:
            raise DomainError('forbidden', 'Only the installation owner can read or respond to Focus')
        agent = self.app.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)
        return owner, self.context(agent, uow)

    def owner_snapshot(self, owner, agent_id):
        from .attention import AttentionBoard
        with self.app.database.read() as uow:
            owner = self.owner_context(owner, agent_id, uow)[0]
            return AttentionBoard(self).read(owner, {}, uow)

    def owner_done(self, owner, agent_id, request_id, note=''):
        if not isinstance(note, str) or len(note) > 4000 or not isinstance(request_id, str):
            raise DomainError('validation_error', 'Provide the browser request ID and a note of at most 4000 characters')
        with self.app.database.transaction() as uow:
            self.app.ensure_writes_open(uow)
            owner, ctx = self.owner_context(owner, agent_id, uow)
            row = self.row(ctx, uow)
            browser = row['browser_json']
            if not browser or browser['request_id'] != request_id:
                raise DomainError('revision_conflict', 'This browser input request was replaced or cancelled; refresh Focus')
            done = {'completed': True, 'request_id': request_id}
            if browser['state'] == 'done':
                return done
            args = {'scope': 'global', 'to_agent_id': agent_id, 'message':
                    f"Browser input completed by owner [Focus {request_id}].\nApp: {browser['app']}\nTab: {browser['tab']}\n"
                    f"Requested input: {browser['prompt']}\nOwner note: {note.strip() or '(none)'}\n"
                    'This is input completion, not approval for any protected action. Inspect the page before continuing.'}
            messages = self.inbox.messages
            messages.apply(owner, messages.prepare(owner, args, InvocationOptions(), uow), uow)
            self.write(ctx, row, {'browser_json': {**browser, 'state': 'done', 'note': note.strip(),
                                                   'completed_at': timestamp(self.inbox.clock)},
                                  'updated_at': timestamp(self.inbox.clock)}, uow)
            return done

    def owner_document(self, owner, agent_id, document_id):
        from .attention import decode
        with self.app.database.read() as uow:
            owner, ctx = self.owner_context(owner, agent_id, uow)
            items = list(self.row(ctx, uow)['items_json'])
            for stored in uow.connection.execute('SELECT * FROM focus_cards'):
                card = decode(stored)
                refs = [card['source'], card['context'], (card['reference'] or {}).get('target'), *card['references']]
                items.extend(ref for ref in refs if ref and 'id' in ref)
            for item in items:
                if item['id'] != document_id:
                    continue
                card = self.resolve(ctx, item, uow)
                self.resolve(owner, item, uow)
                if card['resource_type'] == 'documents':
                    store = self.inbox.domains.documents.store
                    selected = replace(owner, project_id=item['project_id'])
                    return {'document': store.view(store.get(selected, document_id, uow), uow)}
            raise DomainError('not_found', 'Document is not on the current Focus board')

    def busy(self, row):
        activity = row['activity_json']
        return bool(activity and activity['phase'] in {'running', 'active'}
                    and activity['until'] > timestamp(self.inbox.clock))

    def browser_activity(self, ctx, consumer_id, command, command_id, phase):
        from qorqut.bootstrap.browser import COMMANDS
        try:
            consumer_id, command_id = str(uuid.UUID(consumer_id)), str(uuid.UUID(command_id))
        except (ValueError, TypeError, AttributeError):
            raise DomainError('validation_error', 'Browser consumer and command IDs must be UUIDs')
        if not isinstance(command, str) or command not in COMMANDS or not isinstance(phase, str) or phase not in BROWSER_PHASES:
            raise DomainError('validation_error', 'Invalid browser activity')
        with self.app.database.transaction() as uow:
            self.app.ensure_writes_open(uow)
            ctx = self.context(ctx, uow)
            self.session(ctx, consumer_id, uow)
            descriptor = self.app.registry.get('focus_present')
            if self.app.policy.resolve(ctx, descriptor, (), uow).mode != 'allow':
                raise DomainError('forbidden', 'Focus browser access is not granted')
            row = self.row(ctx, uow)
            if phase == 'running':
                if row['browser_json'] and row['browser_json']['state'] == 'pending':
                    raise DomainError('input_pending', 'Browser is with the owner. Wait for Done; do not automate or detach')
                if self.busy(row) and row['activity_json'].get('consumer_id') != consumer_id:
                    raise DomainError('browser_busy', 'Another browser command is still running')
            elif not row['activity_json'] or row['activity_json']['command_id'] != command_id:
                raise DomainError('revision_conflict', 'Browser command activity was superseded')
            now = timestamp(self.inbox.clock)
            end = datetime.fromisoformat(now.replace('Z', '+00:00')) + timedelta(seconds=60)
            activity = {'command': command, 'command_id': command_id, 'consumer_id': consumer_id, 'phase': phase,
                        'at': now, 'until': end.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')}
            if not uow.repository('agent_focus').get(ctx.principal_id):
                uow.repository('agent_focus').insert({'agent_id': ctx.principal_id, 'revision': 1, 'updated_at': None})
            # Telemetry leaves the presentation revision alone.
            uow.connection.execute('UPDATE agent_focus SET activity_json=? WHERE agent_id=?',
                                   (json.dumps(activity), ctx.principal_id))
            return {'recorded': True}
