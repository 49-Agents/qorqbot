"""Owner-approved messages from Ordubashy to an Expert class."""

from qorqut.expert_agents import classes
from qorqut.management.identity import configured_ordubashy
from qorqut.managed_runtime import state as layout
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, FieldChange, PreviewResource, StructuredPreview, new_id, plain
from qorqut_operations.conversations import SUMMARY, normalize_summary
from qorqut_system import locks

OPERATION = 'expert_message_send'


class ExpertMessages:
    def __init__(self, runtime):
        self.runtime = runtime
        self.root = runtime.paths.expert_agents

    def register(self):
        self.runtime.registry.register(OperationDescriptor(
            OPERATION, schema({
                'class_id': {'type': 'string', 'minLength': 1, 'maxLength': 63,
                             'description': 'The Expert class id; unknown ids return the loaded classes.'},
                'message': {'type': 'string', 'minLength': 1, 'maxLength': 16000},
                'summary': SUMMARY,
            }, ('class_id', 'message')), effect_kind='records', supports_signoff=True,
            scope_kinds=frozenset({'global'}), global_capability='read_global_context',
            resolve_namespace=lambda ctx, args: 'global', exposure=frozenset({'mcp'}),
            description=('Ordubashy only. Propose a message to an Expert class; the owner must approve it before delivery. '
                         'Unknown classes return the loaded ids.'),
            prepare=self.prepare, apply=self.apply, validate_targets=self.validate_targets))
        return self

    def _class(self, class_id):
        try:
            return classes.get(self.root, class_id)
        except DomainError:
            known = ', '.join(item.id for item in classes.load(self.root)[0]) or '(none)'
            raise DomainError('not_found', 'Unknown Expert class. Known classes: ' + known) from None

    @staticmethod
    def _caller(ctx, uow):
        if ctx.principal_kind != 'agent' or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError('forbidden', 'Only the configured Ordubashy may propose an Expert message')

    def prepare(self, ctx, args, options, uow):
        self._caller(ctx, uow)
        expert = self._class(args['class_id'])
        if not args['message'].strip():
            raise DomainError('validation_error', 'Message cannot be blank')
        normalize_summary(args.get('summary'))
        builder = PlanBuilder(ctx, OPERATION, args, 'Message to ' + expert.title, namespace='global',
                              affected_scope={'kind': 'global'})
        resource = PreviewResource('expert_message', new_id(), expert.title)
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(resource, (
            FieldChange('class_id', None, expert.id), FieldChange('class_title', None, expert.title),
            FieldChange('message', None, args['message']))))
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self._caller(ctx, uow)
        self._class(plan.arguments['class_id'])

    def apply(self, ctx, plan, uow):
        self.validate_targets(ctx, plan, uow)
        args = plain(plan.arguments)
        resources = [item for item in plain(plan.preview)['resources'] if item['resource_type'] == 'expert_message']
        if len(resources) != 1:
            raise DomainError('invalid_plan', 'Expert message is missing its frozen identity')
        identity = resources[0]['resource_id']
        folder = layout.private_directory(self.root / 'messages' / args['class_id'])
        delivered = layout.private_directory(folder / 'delivered')
        path = folder / (identity + '.json')
        with locks.lock(folder, 'delivery.lock'):
            if not path.exists() and not any(delivered.glob(identity + '.*.json')):
                layout.write_json_private(path, {'class_id': args['class_id'], 'message': args['message'],
                                                 'summary': normalize_summary(args.get('summary'))})
        return {'class_id': args['class_id'], 'message_id': identity}
