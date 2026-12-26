from __future__ import annotations

from qorqut.expert_agents import classes
from qorqut.management.identity import configured_ordubashy
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, new_id, plain
from qorqut_operations.conversations import SUMMARY, normalize_summary

from .common import invalid, label, words

OPERATION = 'expert_message_send'


def send_expert_message(session_runtime, session_id: str, text: str, message_uuid: str) -> dict:
    try:
        return session_runtime.send(session_id, f'From Ordubashy:\n\n{text}', message_uuid)
    except DomainError as error:
        message = {
            'busy_elsewhere': error.message if 'retry' in error.message.lower() else
            f'{error.message} Let the answer finish or close that client, then retry.',
            'session_closed': 'The session closed before accepting the message. Retry to reopen and send.',
        }.get(error.code)
        if message is None:
            raise
        raise DomainError(error.code, message, retryable=True, details=error.details) from None


def _class_of(row):
    return words(row.get('class') or row.get('group'))


def _name_of(row):
    return label(row, ('name', 'title'), str(row['id']))


def _message_id(plan):
    """The id frozen in the plan's preview: every delivery of one plan is the same message."""
    found = [item.get('resource_id') for item in plain(plan.preview).get('resources', ())
             if item.get('resource_type') == 'expert_message']
    if len(found) != 1 or not isinstance(found[0], str):
        raise DomainError('invalid_plan', 'Expert message is missing its frozen identity')
    return found[0]


class ExpertMessages:
    """Registered before ``runtime.expert_agents`` exists, which is therefore read only when it is needed."""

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

    def _part(self, name):
        found = getattr(getattr(self.runtime, 'expert_agents', None), name, None)
        if found is None:
            raise DomainError('operation_unavailable', f'Expert session {name} is not installed')
        return found

    def _known_classes(self):
        return 'Known classes: ' + (', '.join(item.id for item in classes.load(self.root)[0]) or '(none)')

    def _class(self, class_id):
        try:
            return classes.get(self.root, class_id)
        except DomainError:
            raise DomainError('not_found', 'Unknown Expert class. ' + self._known_classes()) from None

    @staticmethod
    def _caller(ctx, uow):
        if ctx.principal_kind != 'agent' or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError('forbidden', 'Only the configured Ordubashy may propose an Expert message')

    def _refuse_untargeted(self, class_id):
        """Without a session id the refusal itself lists the sessions of the class to choose from."""
        if class_id is None:
            raise invalid('Provide session_id to message an Expert session, or class_id to list matching active sessions. '
                          + self._known_classes())
        expert = self._class(class_id)
        sessions = [{'session_id': row['id'], 'session_name': _name_of(row)}
                    for row in self._part('store').list(include_archived=False) if _class_of(row) == expert.id]
        if not sessions:
            raise DomainError('not_found', f'No active Expert sessions found for class {expert.title} ({expert.id}).')
        listed = ', '.join(identity if name == identity else f'{name} ({identity})'
                           for identity, name in map(dict.values, sessions))
        raise invalid(f'Choose a session_id to message an Expert {expert.title} ({expert.id}) session. '
                      f'Active sessions: {listed}', details={'class_id': expert.id, 'sessions': sessions})

    def _target(self, session_id, class_id):
        """``(session id, its name, class id, class title)`` of the active session a message goes to."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise invalid('session_id cannot be blank')
        expert = None if class_id is None else self._class(class_id)
        try:
            row = self._part('store').get(session_id)
        except DomainError:
            raise DomainError('not_found', f'Unknown Expert session: {session_id}') from None
        if not isinstance(row, dict) or row.get('archived'):
            raise DomainError('not_found', f'Expert session {session_id} is unavailable or archived')
        actual = _class_of(row)
        if expert is None and actual:
            expert = self._class(actual)
        elif expert is not None and actual != expert.id:
            raise invalid(f'Expert session {session_id} does not belong to class {expert.id}')
        return row['id'], _name_of(row), *((expert.id, expert.title) if expert else ('ungrouped', 'Ungrouped'))

    def prepare(self, ctx, args, options, uow):
        self._caller(ctx, uow)
        if not args['message'].strip():
            raise invalid('Message cannot be blank')
        normalize_summary(args.get('summary'))
        if args.get('session_id') is None:
            self._refuse_untargeted(args.get('class_id'))
        session_id, name, class_id, title = self._target(args['session_id'], args.get('class_id'))
        builder = PlanBuilder(ctx, OPERATION, args,
                              f'Message to {title} ({session_id})' if name == session_id else f'Message to {name} ({title})',
                              namespace='global', affected_scope={'kind': 'global'})
        resource = PreviewResource('expert_message', new_id(), name)
        builder.resources.append(resource)
        shown = {'class_id': class_id, 'class_title': title, 'session_id': session_id, 'session_name': name,
                 'message': args['message']}
        builder.previews.append(StructuredPreview(resource, tuple(
            FieldChange(field, None, value) for field, value in shown.items())))
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self._caller(ctx, uow)
        self._planned(plan)

    def _planned(self, plan):
        session_id = plan.arguments.get('session_id')
        if not isinstance(session_id, str) or not session_id.strip():
            raise DomainError('invalid_plan', 'This Expert message proposal has no target session_id and must be resubmitted')
        self._target(session_id, plan.arguments.get('class_id'))
        return session_id

    def deliver(self, ctx, plan):
        session_id = self._planned(plan)
        return send_expert_message(self._part('runtime'), session_id, plan.arguments['message'],
                                   _message_id(plan))

    def apply(self, ctx, plan, uow):
        shown = {item['path']: item.get('after') for change in plain(plan.preview).get('changes', ())
                 for item in change.get('fields', ())}
        return {'class_id': shown.get('class_id'), 'class_title': shown.get('class_title'),
                'session_id': plan.arguments['session_id'], 'session_name': shown.get('session_name'),
                'message_id': _message_id(plan), 'status': 'sent'}
