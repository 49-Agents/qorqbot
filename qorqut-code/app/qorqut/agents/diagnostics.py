from dataclasses import replace
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.storage.structured import parse_yaml

from qorqut import owner_sessions
from .models import REFERENCE_SCHEMA

DIAGNOSTIC_OPERATIONS = frozenset({'agent_runtime_get', 'operations_describe'})
_NAMES = {'type': 'array', 'minItems': 1, 'maxItems': 10, 'uniqueItems': True,
          'items': {'type': 'string', 'pattern': '^[a-z][a-z0-9_]*$', 'maxLength': 100}}


class AgentDiagnostics:
    def __init__(self, runtime):
        self.runtime = runtime

    def nudge_status(self, agent_id):
        """The state of the inbox notice; ``submitted`` never means that the agent read it."""
        backend = getattr(self.runtime, 'inbox_nudges', None)
        return backend.status(agent_id) if backend is not None else {
            'state': 'unknown', 'reason': 'nudge_backend_not_running'}

    def register(self):
        common = {'effect_kind': 'read', 'supports_signoff': False}
        self.runtime.registry.register(OperationDescriptor(
            'agent_runtime_get', schema(), **common, scope_kinds=frozenset({'agent_workspace'}), read=self.runtime_get,
            description=instruction_text('diagnostics-diagnose-your-own-preparation-inbox-notice-state-and')))
        self.runtime.registry.register(OperationDescriptor(
            'operations_describe',
            schema({'names': _NAMES, 'plugins': {'type': 'array', 'maxItems': 5, 'items': REFERENCE_SCHEMA}}, ('names',)),
            **common, scope_kinds=frozenset({'agent_workspace', 'project'}), read=self.describe,
            resolve_namespace=lambda ctx, args: ('project:' + ctx.project_id if ctx.project_id
                                                 else 'agent:' + ctx.agent_id),
            description=instruction_text('diagnostics-read-exact-live-mcp-schemas-for-1-10')))
        return self

    def _decide(self, ctx, descriptor, owner_route, uow):
        """The policy decision, and whether the tool only works with a project named on the call."""
        authorize = self.runtime.application.authorize
        try:
            return authorize(ctx, descriptor.project_policy if ctx.project_id else descriptor, (), uow), False
        except DomainError:
            if owner_route or ctx.project_id or not ctx.allowed_project_ids or 'project' not in descriptor.scope_kinds:
                raise
            # An agent has the same rules in every active project, so any of them answers for all.
            inside = replace(ctx, project_id=min(ctx.allowed_project_ids))
            return authorize(inside, descriptor.project_policy, (), uow), True

    def _describe_tool(self, ctx, name, owner_route, cards, instructions, uow):
        from qorqut.transport import mcp, mcp_presentation
        registry = self.runtime.registry
        descriptor = registry.get(name)
        agent_tool = not descriptor.owner_only and 'mcp' in descriptor.exposure
        if owner_route:
            if descriptor.name not in owner_sessions.CATALOG or not (
                    agent_tool or getattr(descriptor, 'owner_session', False)):
                raise DomainError('forbidden', 'Not exposed in the owner-session catalog')
        elif not agent_tool:
            raise DomainError('forbidden', 'Not exposed to agents')
        decision, in_project = self._decide(ctx, descriptor, owner_route, uow)
        required = registry.required_plugin_for(name)
        if required and required not in {ref.id for ref in ctx.enabled_plugin_refs}:
            raise DomainError('plugin_unavailable', 'Plugin is not granted')
        # The form the caller's own tool list gives: with the note on its answers, and relay for the coordinator only.
        form = mcp.tool_schema(registry, name, asks_owner=decision.mode == 'signoff', shows_cards=cards)
        if not owner_route and not is_coordinator(uow.connection, ctx.principal_id):
            form = mcp.without_relay(form)
        return {'name': name, 'available': True, 'mode': decision.mode,
                **({'only_with': 'project_id'} if in_project else {}),
                'description': instructions.description(
                    (descriptor.description or name.replace('_', ' ')) + mcp_presentation.description(descriptor.name)),
                'input_schema': instructions.metadata(form)}

    def describe(self, ctx, args, options, uow):
        from qorqut.transport.mcp import shows_cards
        instructions = self.runtime.resolver.require_agentic_view().tool_instructions()
        owner_route = ctx.owner_session_project_id is not None
        cards = shows_cards(self.runtime.application, ctx, uow)
        tools, plugins = [], []
        for name in args['names']:
            try:
                tools.append(self._describe_tool(ctx, name, owner_route, cards, instructions, uow))
            except DomainError as error:
                tools.append({'name': name, 'available': False, 'reason': error.code})
        if args.get('plugins'):
            if owner_route:
                raise DomainError('forbidden', 'Plugin descriptions are not exposed in the owner-session catalog')
            listing = self.runtime.registry.get('plugins_list')
            self.runtime.application.authorize(ctx, listing.project_policy if ctx.project_id else listing, (), uow)
            for pin in args['plugins']:
                package = self.runtime.catalog.get('plugin', pin, connection=uow.connection)
                config_schema = package.files[package.manifest['config_schema']].decode()
                plugins.append({'plugin': package.ref, 'config_schema': parse_yaml(config_schema)})
        return {'tools': tools, 'plugins': plugins}

    def runtime_get(self, ctx, args, options, uow):
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'Runtime diagnostics describe the authenticated agent only')
        resolver, session, delivery = self.runtime.resolver, ctx.inbox_session_id, None
        registration = ctx.session_registration_id
        try:
            data = resolver.resolve_agent_config(ctx.principal, project_id=ctx.project_id, session_registration={
                'registration_id': registration, 'session_id': session} if registration else None).data
            found = plain(data.get('preparation', {}))
            preparation = {**{key: found[key] for key in ('ready', 'reason', 'error') if key in found},
                           'mandatory_context_available': True}
            if session:
                delivery = plain(data.get('delivery'))
        except DomainError as error:
            preparation = {'ready': False, 'mandatory_context_available': False,
                           'error': {'code': error.code, 'retryable': error.retryable}}
        scopes = ['agent:' + ctx.principal_id, *('project:' + identity for identity in ctx.allowed_project_ids)]
        if 'read_global_context' in ctx.global_capabilities:
            scopes.append('global')
        receipts = uow.connection.execute(
            'SELECT id,operation_name,state,error_json,updated_at,(SELECT count(*) FROM resource_claims c '
            'WHERE c.apply_id=a.id) AS retained_claims FROM apply_receipts a WHERE principal_id=? '
            f"AND state!='applied' AND target_namespace IN ({','.join('?' * len(scopes))}) "
            'ORDER BY updated_at DESC,id LIMIT 21', (ctx.principal_id, *scopes)).fetchall()
        if not session:
            delivered = 'unknown'
        elif not delivery:
            delivered = 'not_observed'
        else:
            delivered = 'stale' if delivery['current_vs_emitted'] else 'emitted'
        return {'agent_id': ctx.principal_id, 'preparation': preparation, 'connection': {'available': True},
                'context_delivery': {'session_id': session, 'receipt': delivery, 'state': delivered},
                'inbox': self.nudge_status(ctx.principal_id), 'applications': [_recovery(row) for row in receipts[:20]],
                'more_applications': len(receipts) > 20,
                'guidance': resolver.require_agentic_view().runtime_instructions().render('runtime-diagnostic-guidance')}


def _recovery(row):
    try:
        error = json.loads(row['error_json'] or '{}')
    except (TypeError, ValueError):
        error = None
    if not isinstance(error, dict):
        error = {'code': 'invalid_receipt_metadata'}
    retryable, claims = error.get('retryable') is True, row['retained_claims']
    if row['state'] in ('prepared', 'applying') or retryable and claims > 0:
        action = 'runtime_recovery'
    else:
        action = 'retry_same_request' if retryable else 'maintainer_review'
    return {'receipt_id': row['id'], 'operation': row['operation_name'], 'state': row['state'],
            'error_code': error.get('code'), 'retryable': retryable, 'retained_claims': claims,
            'updated_at': row['updated_at'], 'next_action': action}
