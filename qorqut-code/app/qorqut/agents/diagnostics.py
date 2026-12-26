"""Small scoped diagnostics, independent of mandatory document availability."""

from qorqut_agentic.behavior.tool_help import text as instruction_text
from dataclasses import replace
import json

from qorqut import owner_sessions
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.storage.structured import parse_yaml
from qorqut_operations.application.plans import schema
from .models import REFERENCE_SCHEMA

DIAGNOSTIC_OPERATIONS = frozenset({'agent_runtime_get', 'operations_describe'})


class AgentDiagnostics:
    def __init__(self, runtime):
        self.runtime = runtime

    def nudge_status(self, agent_id):
        """The state of this agent's inbox notice: idle, pending, deferred, submitted, uncertain, stale, unavailable or offline.
        Submitted means a notice was sent to the native session; it never means the agent read or handled anything."""
        backend = getattr(self.runtime, 'inbox_nudges', None)
        if backend is None:
            return {'state': 'unknown', 'reason': 'nudge_backend_not_running'}
        return backend.status(agent_id)

    def register(self):
        for name, arguments, description, handler in (
            ('agent_runtime_get', schema(),
             instruction_text('diagnostics-diagnose-your-own-preparation-inbox-notice-state-and'), self.runtime_get),
            ('operations_describe', schema({
                'names': {'type': 'array', 'minItems': 1, 'maxItems': 10, 'uniqueItems': True,
                    'items': {'type': 'string', 'pattern': '^[a-z][a-z0-9_]*$', 'maxLength': 100}},
                'plugins': {'type': 'array', 'maxItems': 5, 'items': REFERENCE_SCHEMA}}, ('names',)),
             instruction_text('diagnostics-read-exact-live-mcp-schemas-for-1-10'), self.describe)):
            self.runtime.registry.register(OperationDescriptor(name, arguments, effect_kind='read', supports_signoff=False,
                scope_kinds=(frozenset({'agent_workspace', 'project'}) if name == 'operations_describe'
                             else frozenset({'agent_workspace'})),
                resolve_namespace=(lambda ctx, args: ('project:' + ctx.project_id if ctx.project_id
                                  else 'agent:' + ctx.agent_id)) if name == 'operations_describe' else None,
                description=description, read=handler))
        return self

    def describe(self, ctx, args, options, uow):
        from qorqut.transport.mcp import shows_cards, tool_schema
        instructions = self.runtime.resolver.require_agentic_view().tool_instructions()
        owner_route = ctx.owner_session_project_id is not None
        cards = shows_cards(self.runtime.application, ctx, uow)
        tools = []
        for name in args['names']:
            try:
                descriptor = self.runtime.registry.get(name)
                owner_tool_route = owner_route and descriptor.name in owner_sessions.CATALOG
                owner_tool_route = owner_tool_route and (
                    getattr(descriptor, "owner_session", False)
                    or (not descriptor.owner_only and "mcp" in descriptor.exposure))
                if owner_route and not owner_tool_route:
                    raise DomainError('forbidden', 'Not exposed in the owner-session catalog')
                if not owner_route and (descriptor.owner_only or 'mcp' not in descriptor.exposure):
                    raise DomainError('forbidden', 'Not exposed to agents')
                in_project = False
                try:
                    decision = self.runtime.application.authorize(ctx,
                        descriptor.project_policy if ctx.project_id else descriptor, (), uow)
                except DomainError:
                    # An agent names its project on each call. What it may not do outside one is answered as such a call
                    # is: every active project has the same rules for an agent, so any of them gives that answer.
                    if (owner_route or ctx.project_id or not ctx.allowed_project_ids
                            or 'project' not in descriptor.scope_kinds):
                        raise
                    decision = self.runtime.application.authorize(replace(ctx, project_id=min(ctx.allowed_project_ids)),
                        descriptor.project_policy, (), uow)
                    in_project = True
                required = self.runtime.registry.required_plugin_for(name)
                if required and required not in {r.id for r in ctx.enabled_plugin_refs}:
                    raise DomainError('plugin_unavailable', 'Plugin is not granted')
                tools.append({'name': name, 'available': True, 'mode': decision.mode,
                    **({'only_with': 'project_id'} if in_project else {}),
                    'description': instructions.description(descriptor.description),
                    'input_schema': instructions.metadata(tool_schema(self.runtime.registry, name,
                                                                      asks_owner=decision.mode == 'signoff',
                                                                      shows_cards=cards))})
            except DomainError as error:
                tools.append({'name': name, 'available': False, 'reason': error.code})
        plugins = []
        if args.get('plugins'):
            if owner_route:
                raise DomainError('forbidden', 'Plugin descriptions are not exposed in the owner-session catalog')
            descriptor = self.runtime.registry.get('plugins_list')
            self.runtime.application.authorize(ctx, descriptor.project_policy if ctx.project_id else descriptor, (), uow)
            for pin in args['plugins']:
                package = self.runtime.catalog.get('plugin', pin, connection=uow.connection)
                plugins.append({'plugin': package.ref,
                    'config_schema': parse_yaml(package.files[package.manifest['config_schema']].decode())})
        return {'tools': tools, 'plugins': plugins}

    def runtime_get(self, ctx, args, options, uow):
        if ctx.principal_kind != 'agent':
            raise DomainError('forbidden', 'Runtime diagnostics describe the authenticated agent only')
        try:
            config = self.runtime.resolver.resolve_agent_config(ctx.principal, project_id=ctx.project_id,
                session_registration={'registration_id': ctx.session_registration_id,
                    'session_id':ctx.inbox_session_id} if ctx.session_registration_id else None)
            preparation = plain(config.data.get('preparation', {}))
            preparation = {k: preparation[k] for k in ('ready', 'reason', 'error') if k in preparation}
            preparation['mandatory_context_available'] = True
            delivery = plain(config.data.get('delivery')) if ctx.inbox_session_id else None
        except DomainError as error:
            preparation = {'ready': False, 'mandatory_context_available': False,
                'error': {'code': error.code, 'retryable': error.retryable}}
            delivery = None
        scopes = ['agent:' + ctx.principal_id, *['project:' + identity for identity in ctx.allowed_project_ids]]
        if 'read_global_context' in ctx.global_capabilities:
            scopes.append('global')
        receipts = uow.connection.execute('SELECT id,operation_name,state,error_json,updated_at, '
            '(SELECT count(*) FROM resource_claims c WHERE c.apply_id=a.id) AS retained_claims '
            "FROM apply_receipts a WHERE principal_id=? AND state!='applied' AND target_namespace IN ("
            + ','.join('?' for _ in scopes) + ') ORDER BY updated_at DESC,id LIMIT 21', (ctx.principal_id, *scopes)).fetchall()
        recovery = []
        for row in receipts[:20]:
            try:
                error = json.loads(row['error_json'] or '{}')
            except (TypeError, ValueError):
                error = {'code': 'invalid_receipt_metadata'}
            if not isinstance(error, dict):
                error = {'code': 'invalid_receipt_metadata'}
            retryable = error.get('retryable') is True
            automatic = row['state'] in {'prepared', 'applying'} or (retryable and row['retained_claims'] > 0)
            recovery.append({'receipt_id': row['id'], 'operation': row['operation_name'], 'state': row['state'],
                'error_code': error.get('code'), 'retryable': retryable, 'retained_claims': row['retained_claims'],
                'updated_at': row['updated_at'], 'next_action': 'runtime_recovery' if automatic else
                    'retry_same_request' if retryable else 'maintainer_review'})
        return {'agent_id': ctx.principal_id, 'preparation': preparation,
            'connection': {'available':True},
            'context_delivery': {'session_id':ctx.inbox_session_id,'receipt':delivery,
                'state': 'unknown' if not ctx.inbox_session_id else 'not_observed' if not delivery else
                    'stale' if delivery['current_vs_emitted'] else 'emitted'},
            'inbox': self.nudge_status(ctx.principal_id),
            'applications': recovery, 'more_applications': len(receipts) > 20,
            'guidance': self.runtime.resolver.require_agentic_view().runtime_instructions().render('runtime-diagnostic-guidance')}
