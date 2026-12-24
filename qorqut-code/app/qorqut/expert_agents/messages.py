"""Owner-approved direct messages from Ordubashy to one Expert session."""

from __future__ import annotations

from qorqut.expert_agents import classes
from qorqut.management.identity import configured_ordubashy
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, new_id, plain
from qorqut_operations.conversations import SUMMARY, normalize_summary

OPERATION = 'expert_message_send'


def send_expert_message(session_runtime, session_id: str, sender: str, text: str, message_uuid: str) -> dict:
    """Send one prefixed message to an Expert session using its stable message UUID."""
    if session_runtime is None:
        raise DomainError('operation_unavailable', 'Expert session runtime is not installed')
    label = str(sender or '').strip()
    if not label:
        raise DomainError('validation_error', 'Sender is required')
    if not isinstance(text, str) or not text.strip():
        raise DomainError('validation_error', 'Message cannot be blank')
    prefix = label if label.lower().startswith('from ') else f'From {label}'
    try:
        return session_runtime.send(session_id, f'{prefix}:\n\n{text}', message_uuid)
    except DomainError as exc:
        if exc.code == 'busy_elsewhere':
            msg = exc.message if 'retry' in exc.message.lower() else (
                f"{exc.message} Let the answer finish or close that client, then retry."
            )
            raise DomainError('busy_elsewhere', msg, retryable=True, details=exc.details) from None
        if exc.code == 'session_closed':
            raise DomainError(
                'session_closed',
                'The session closed before accepting the message. Retry to reopen and send.',
                retryable=True,
                details=exc.details,
            ) from None
        raise


def _session_class(row) -> str | None:
    """The Expert class shown on the screen: the session's folder class or its owner-assigned group."""
    value = row.get('class') or row.get('group')
    return value if isinstance(value, str) and value else None


def _session_name(row) -> str:
    """The session's display name without conversation content, falling back to its id when unnamed."""
    for field in ('name', 'title'):
        value = str(row.get(field) or '').strip()
        if value:
            return value
    return str(row['id'])


def _message_id(plan) -> str:
    resources = [item for item in plain(plan.preview).get('resources', ())
                 if item.get('resource_type') == 'expert_message']
    if len(resources) != 1 or not isinstance(resources[0].get('resource_id'), str):
        raise DomainError('invalid_plan', 'Expert message is missing its frozen identity')
    return resources[0]['resource_id']


def _session_id(plan) -> str:
    session_id = plan.arguments.get('session_id')
    if not isinstance(session_id, str) or not session_id.strip():
        raise DomainError('invalid_plan', 'This Expert message proposal has no target session_id and must be resubmitted')
    return session_id


class ExpertMessages:
    def __init__(self, runtime):
        self.runtime = runtime
        self.root = runtime.paths.expert_agents

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            OPERATION, schema({
                'session_id': {
                    'type': 'string', 'minLength': 1, 'maxLength': 100,
                    'description': ('The target Expert session id. Required to send a message; omit only with class_id '
                                    'to list matching active sessions.'),
                },
                'class_id': {
                    'type': 'string', 'minLength': 1, 'maxLength': 63,
                    'description': ('Optional Expert class id to list active sessions or narrow a session_id; unknown ids '
                                    'return the loaded classes.'),
                },
                'message': {'type': 'string', 'minLength': 1, 'maxLength': 16000},
                'summary': SUMMARY,
            }, ('message',)), effect_kind='records', supports_signoff=True,
            scope_kinds=frozenset({'global'}), global_capability='read_global_context',
            resolve_namespace=lambda ctx, args: 'global', exposure=frozenset({'mcp'}),
            description=('Ordubashy only. Propose a direct message to one Expert session using session_id and message; '
                         'the owner must approve it before delivery (check signoffs_get for the outcome). Pass class_id '
                         'without session_id to list matching active sessions by name and id, or with session_id to '
                         'narrow the target. Unknown classes return the loaded ids.'),
            prepare=self.prepare, deliver=self.deliver, apply=self.apply, validate_targets=self.validate_targets))
        return self

    def _store(self):
        surface = getattr(self.runtime, 'expert_agents', None)
        store = getattr(surface, 'store', None) if surface is not None else None
        if store is None:
            raise DomainError('operation_unavailable', 'Expert session store is not installed')
        return store

    def _session_runtime(self):
        surface = getattr(self.runtime, 'expert_agents', None)
        session_runtime = getattr(surface, 'runtime', None) if surface is not None else None
        if session_runtime is None:
            raise DomainError('operation_unavailable', 'Expert session runtime is not installed')
        return session_runtime

    def _known_classes(self) -> str:
        return ', '.join(item.id for item in classes.load(self.root)[0]) or '(none)'

    def _class(self, class_id):
        try:
            return classes.get(self.root, class_id)
        except DomainError:
            raise DomainError('not_found', 'Unknown Expert class. Known classes: ' + self._known_classes()) from None

    @staticmethod
    def _caller(ctx, uow):
        if ctx.principal_kind != 'agent' or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError('forbidden', 'Only the configured Ordubashy may propose an Expert message')

    def _lookup_class_sessions(self, class_id):
        if class_id is None:
            raise DomainError(
                'validation_error',
                'Provide session_id to message an Expert session, or class_id to list matching active sessions. '
                'Known classes: ' + self._known_classes(),
            )
        expert = self._class(class_id)
        matches = [
            {'session_id': row['id'], 'session_name': _session_name(row)}
            for row in self._store().list(include_archived=False)
            if _session_class(row) == expert.id
        ]
        if not matches:
            raise DomainError('not_found', f'No active Expert sessions found for class {expert.title} ({expert.id}).')
        listed = ', '.join(
            f"{item['session_name']} ({item['session_id']})"
            if item['session_name'] != item['session_id'] else item['session_id']
            for item in matches
        )
        raise DomainError(
            'validation_error',
            f'Choose a session_id to message an Expert {expert.title} ({expert.id}) session. Active sessions: {listed}',
            details={'class_id': expert.id, 'sessions': matches},
        )

    def _target(self, session_id: str, class_id: str | None = None):
        if not isinstance(session_id, str) or not session_id.strip():
            raise DomainError('validation_error', 'session_id cannot be blank')
        requested = self._class(class_id) if class_id is not None else None
        try:
            row = self._store().get(session_id)
        except DomainError:
            raise DomainError('not_found', f'Unknown Expert session: {session_id}') from None
        if not isinstance(row, dict) or row.get('archived'):
            raise DomainError('not_found', f'Expert session {session_id} is unavailable or archived')
        actual_class = _session_class(row)
        if requested is not None:
            if actual_class != requested.id:
                raise DomainError(
                    'validation_error',
                    f'Expert session {session_id} does not belong to class {requested.id}',
                )
            return row, requested.id, requested.title, _session_name(row)
        if actual_class:
            expert = self._class(actual_class)
            return row, expert.id, expert.title, _session_name(row)
        return row, 'ungrouped', 'Ungrouped', _session_name(row)

    def prepare(self, ctx, args, options, uow):
        self._caller(ctx, uow)
        if not args['message'].strip():
            raise DomainError('validation_error', 'Message cannot be blank')
        normalize_summary(args.get('summary'))
        session_id = args.get('session_id')
        if session_id is None:
            self._lookup_class_sessions(args.get('class_id'))
        row, class_id, class_title, session_name = self._target(session_id, args.get('class_id'))
        title = (f'Message to {session_name} ({class_title})'
                 if session_name != row['id'] else f'Message to {class_title} ({row["id"]})')
        builder = PlanBuilder(ctx, OPERATION, args, title, namespace='global',
                              affected_scope={'kind': 'global'})
        resource = PreviewResource('expert_message', new_id(), session_name)
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(resource, (
            FieldChange('class_id', None, class_id),
            FieldChange('class_title', None, class_title),
            FieldChange('session_id', None, row['id']),
            FieldChange('session_name', None, session_name),
            FieldChange('message', None, args['message']),
        )))
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self._caller(ctx, uow)
        self._target(_session_id(plan), plan.arguments.get('class_id'))

    def deliver(self, ctx, plan):
        session_id = _session_id(plan)
        self._target(session_id, plan.arguments.get('class_id'))
        return send_expert_message(
            self._session_runtime(),
            session_id,
            'Ordubashy',
            plan.arguments['message'],
            _message_id(plan),
        )

    def apply(self, ctx, plan, uow):
        fields = {
            item['path']: item.get('after')
            for change in plain(plan.preview).get('changes', ())
            for item in change.get('fields', ())
        }
        return {
            'class_id': fields.get('class_id'),
            'class_title': fields.get('class_title'),
            'session_id': plan.arguments['session_id'],
            'session_name': fields.get('session_name'),
            'message_id': _message_id(plan),
            'status': 'sent',
        }
