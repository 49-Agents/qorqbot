from threading import Lock

from qorqut.errors import domain_error_from_agentic
from qorqut.native_chat import store
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_agentic.errors import AgenticError, NotFoundError
from qorqut_agentic.overseer.outside import validate
from qorqut_agentic.overseer.views import Views
from qorqut_operations.application.plans import UUID
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, plain

from . import continuation, due, executor, workflow_requests
from .access import EvidenceAccess
from .authority import current_overseer
from .common import MANAGE, iso_now, listing, one, read_cursor, refuse, run_reference, write_cursor
from .evidence import host_provider
from .inputs import OwnerInputGateway, create_input_request
from .invocation import start_from_owner
from .provenance import content_hash

EXPERIENCE = 'read_agent_experience'
EVIDENCE_READS = 'overseer_evidence_list', 'overseer_episode_get'
STARTS = {'overseer_extract_request': 'extraction', 'overseer_review_start': 'review',
          'overseer_application_start': 'application'}
NO_EXECUTOR = 'The application executor is not installed'


def _text(longest):
    return {'type': 'string', 'minLength': 1, 'maxLength': longest}


def _closed(properties):
    return {'type': 'object', 'additionalProperties': False, 'required': list(properties), 'properties': properties}


def _fields(leading=None, /, **properties):
    """(properties, required names): that many leading properties are required, or all of them."""
    return properties, tuple(properties)[:leading]


_OBJ = {'type': 'object'}
_OPTIONAL_OBJ = {'type': ['object', 'null']}
_REFS = {'type': 'array', 'items': _OBJ, 'maxItems': 100}
_STR = _text(200)
_COUNT = {'type': 'integer', 'minimum': 1}
_CURSOR = {'type': 'string', 'maxLength': 4096}
_PAGE = {'limit': {**_COUNT, 'maximum': 100}, 'cursor': _CURSOR}
_GUARD = {'expected_revision': _COUNT, 'operation_id': _STR}
# A Task id may be a short code, a UUID or a slug.
_TASK_REF = _closed({
    'provider': {'const': 'operations'}, 'kind': {'const': 'task'}, 'id': _STR, 'revision': _STR,
    'namespace': _closed({'kind': {'enum': ['global', 'project']}, 'project_id': {'type': ['string', 'null']}})})
_START = _fields(3, invocation=_OBJ, interpretation=_OBJ, operation_id=_STR, response_interpretation=_OPTIONAL_OBJ)

# Both tables are in the order of registration.
READS = {
    'overseer_evidence_list': _fields(2, run_id=_STR, selection=_OBJ, **_PAGE),
    'overseer_episode_get': _fields(3, run_id=_STR, episode_ref=_OBJ, frontier=_OBJ, cursor=_CURSOR, max_chars=_COUNT),
    'overseer_proposals_list': _fields(0, **_PAGE),
    'overseer_outside_delta_get': _fields(id=UUID),
    'overseer_outside_deltas_list': _fields(0, **_PAGE),
    'overseer_delta_get': _fields(1, id=UUID, revision=_COUNT),
    'overseer_deltas_list': _fields(0, **_PAGE, decision={'enum': ['undecided', 'accepted', 'rejected']}),
    'overseer_application_get': _fields(1, id=UUID, plan_revision=_COUNT),
    'overseer_application_recovery_status': _fields(application_id=UUID),
    'overseer_owner_request_get': _fields(reference=_OBJ),
    'overseer_owner_requests_list': _fields(0, **_PAGE),
    'overseer_due_list': _fields(0, **_PAGE),
    'overseer_due_get': _fields(reference=_OBJ),
}
WRITE = {
    'overseer_outside_delta_record': ({
        'id': UUID, 'summary': _text(8000), 'sources': {'type': 'array', 'minItems': 1, 'maxItems': 100, 'items': _OBJ},
        'suggested_improvement': {**_text(8000), 'type': ['string', 'null']}, 'operation_id': _STR},
        ('id', 'summary', 'sources', 'operation_id')),
    **dict.fromkeys(STARTS, _START),
    'overseer_input_request': _fields(binding=_OBJ, form=_OBJ, operation_id=_STR),
    'overseer_invocation_request': _fields(
        5, request_key=_STR, kind={'enum': ['extraction', 'review', 'application']}, arguments=_OBJ,
        question=_text(8000), operation_id=_STR, source_ref=_OPTIONAL_OBJ),
    'overseer_input_reconcile': _fields(binding_id=UUID, response=_OBJ, operation_id=_STR),
    # The schema of task is that of tasks_create, known when registering.
    'overseer_development_task_create': _fields(application_id=UUID, requirement_id=_STR, task=_OBJ, **_GUARD),
    'overseer_development_task_link': _fields(application_id=UUID, requirement_id=_STR, task_ref=_TASK_REF, **_GUARD),
    'overseer_development_tasks_reconcile': _fields(application_id=UUID, **_GUARD),
}
for _phase, _more in {'prepare': {}, 'prepare_merge': {}, 'publish': {}, 'recover': {},
                      'record_checks': {'phase': {'enum': ['pre_merge', 'post_merge']}},
                      'replan': {'reason': _text(2000)}}.items():
    _properties = {'application_id': UUID, **_GUARD, **_more}
    WRITE['overseer_application_' + _phase] = _properties, list(_properties)
WRITE['overseer_application_inspect_satisfaction'] = ({
    'application_id': UUID, 'resource_paths': {'type': 'array', 'items': _STR, 'maxItems': 100, 'uniqueItems': True},
    'source_refs': _REFS, 'check_receipt_refs': _REFS, 'explanation': _text(8000), **_GUARD},
    ('application_id', 'explanation', 'expected_revision', 'operation_id'))


class OverseerOperations:
    def __init__(self, runtime):
        self.runtime = runtime
        self.executor_ready = False
        self._evidence_scan_lock = Lock()

    def register(self):
        registry = self.runtime.registry

        def add(name, schema, effect, text, *, exposure='mcp', capability=MANAGE, **more):
            registry.register(OperationDescriptor(
                name, schema, effect_kind=effect, supports_signoff=False, exposure=frozenset({exposure}),
                scope_kinds=frozenset({'global'}), global_capability=capability,
                description=instruction_text('operations-' + text), **more))

        def schema(properties, required):
            return {'type': 'object', 'additionalProperties': False, 'properties': properties, 'required': list(required)}

        def everywhere(context, args):
            return 'global'
        for name, fields in READS.items():
            add(name, schema(*fields), 'read', 'read-authorized-overseer-records-and-current-source-availability',
                capability=EXPERIENCE if name in EVIDENCE_READS else MANAGE, resolve_namespace=everywhere,
                read=lambda context, args, options, uow, name=name: self.safe_read(name, context, args, uow))
        record = due.DueRecord(self.runtime)
        add(due.OUTPUT, due.ARGUMENTS, 'records', 'worker-only-output-of-the-scheduled-extraction-program',
            exposure='worker', resolve_namespace=everywhere, prepare=record.prepare, apply=record.apply)
        for name, (properties, required) in WRITE.items():
            if name == 'overseer_development_task_create':
                task = plain(registry.get('tasks_create').input_schema)
                task['properties']['project_id'] = {'anyOf': [UUID, {'type': 'null'}]}
                properties = {**properties, 'task': task}
            add(name, schema(properties, required), 'compound', 'run-an-authorized-overseer-bridge-operation-with-its',
                transport_only=True, external_read=True)
        try:
            self._configure()
        except AgenticError:
            pass  # Executor folders that are not provisioned do not stop the host; the first use tries again.
        return self

    def _configure(self):
        if not self.executor_ready:
            self.executor_ready = executor.configure(self.runtime)

    def _current(self, context, uow, **capability):
        return current_overseer(self.runtime, context, uow, **capability)[0]

    def _provider(self, context, uow):
        ctx = self._current(context, uow, capability=EXPERIENCE)
        try:
            return host_provider(self.runtime, ctx, EvidenceAccess(self.runtime, ctx), ctx.principal_id)
        except DomainError as error:
            if error.code != 'invalid_configuration':
                raise
            raise DomainError('overseer_storage_unavailable',
                              'Private Overseer storage requires offline provisioning') from error

    def _check_delta(self, context, delta):
        EvidenceAccess(self.runtime, context).proposals(delta)
        return delta

    def _application(self, ctx, application_id, **options):
        overseer = self.runtime.agentic_layer.overseer
        application = overseer.applications.get(application_id, **options)
        self._check_delta(ctx, overseer.deltas.get(application['delta_id']))
        return application

    def _evidence(self, name, context, args, uow):
        ctx = self._current(context, uow, capability=EXPERIENCE)
        _, session = continuation.require_run(self.runtime, ctx, uow, args['run_id'], active=True)
        provider = self._provider(ctx, uow)
        listed = name == 'overseer_evidence_list'
        # The record names every setting that took effect, the defaults included.
        request = {'cursor': None, **({'limit': 50} if listed else {'max_chars': 160000}), **args}
        run_ref = run_reference(ctx.principal_id, session['conversation_id'], request.pop('run_id'))
        result = (provider.list_changes if listed else provider.get_episode)(**request)
        refs = result['items' if listed else 'source_refs']
        if not listed:
            request['frontier'] = result['frontier']
        records = [{'kind': 'evidence_delivery', 'operation': name, 'request': request, 'result': result,
                    'delivery_state': 'prepared_for_delivery'}]
        operation = 'presentation:' + content_hash({'run_ref': run_ref, 'records': records, 'source_refs': refs})
        return {**result, 'presentation_ref': provider.capture_presentation(run_ref, records, refs, operation)}

    def safe_read(self, name, context, args, uow):
        try:
            return self.read(name, context, args, uow)
        except AgenticError as error:
            raise domain_error_from_agentic(error) from error

    def read(self, name, context, args, uow):
        if name in EVIDENCE_READS:
            # A retry while the first request still reads would race its cursor and present a page twice.
            if not self._evidence_scan_lock.acquire(blocking=False):
                raise DomainError(
                    'evidence_busy',
                    'Evidence reading is still in progress; this request did not advance progress. '
                    'Automatically retry this exact request after waits of 5, 10, 20, 30 and 30 seconds, '
                    'with at most five retries and a 120-second total budget from the first busy response. '
                    'Keep the same run, selection, frontier, cursor and limits; do not restart the inventory. '
                    'Stop retrying on any different error. If still busy when the budget is exhausted, '
                    'save progress and report a service fault, not a request for owner permission to resume.',
                    retryable=True, details={'retry_delays_seconds': [5, 10, 20, 30, 30], 'max_retries': 5,
                                             'retry_budget_seconds': 120, 'request_dispatched': False})
            try:
                return self._evidence(name, context, args, uow)
            finally:
                self._evidence_scan_lock.release()
        runtime, ctx = self.runtime, self._current(context, uow)
        overseer = runtime.agentic_layer.overseer
        outside = name in ('overseer_outside_delta_get', 'overseer_outside_deltas_list')
        if outside:
            ctx = self._current(ctx, uow, capability=MANAGE)
        access = EvidenceAccess(runtime, ctx)
        paging = {'limit': args.get('limit', 50 if outside else 20), 'cursor': args.get('cursor')}
        match name:
            case 'overseer_outside_delta_get':
                return access.admitted(overseer.outside.get(args['id']))
            case 'overseer_outside_deltas_list' | 'overseer_proposals_list':
                page = (overseer.outside if outside else overseer.proposals).list(**paging)
                for item in page['items']:
                    access.admitted(item)
                return page
            case 'overseer_delta_get':
                return self._check_delta(ctx, overseer.deltas.get(args['id'], revision=args.get('revision')))
            case 'overseer_deltas_list':
                page = Views(runtime.agentic_layer).list_deltas(decision=args.get('decision'), **paging)
                for item in page['items']:
                    self._check_delta(ctx, item)
                return page
            case 'overseer_application_get':
                return self._application(ctx, args['id'], plan_revision=args.get('plan_revision'))
            case 'overseer_application_recovery_status':
                self._application(ctx, args['application_id'])
                return executor.installed(overseer.applications, 'recovery_status', NO_EXECUTOR)(args['application_id'])
            case 'overseer_owner_request_get':
                return self._owner_request(ctx, args['reference'])
            case 'overseer_owner_requests_list':
                return self.owner_requests(ctx, args, uow)
            case 'overseer_due_list':
                return due.list_requests(runtime, ctx, uow, **paging)
            case 'overseer_due_get':
                return due.get_request(runtime, ctx, uow, args['reference'])
        raise DomainError('operation_unavailable', 'Unknown Overseer read')

    def _owner_request(self, ctx, reference):
        answer = reference.get('kind') == 'signoff_response'
        if answer or reference.get('provider') == 'qorqut_signoff':
            result = workflow_requests.request_view(self.runtime, ctx, reference.get('id' if answer else 'signoff_id'))
            refuse((result['response_reference'] if answer else result['request']['request_ref']) != reference,
                   'stale_revision', 'Workflow response reference changed')
        else:
            result = self.runtime.overseer_retention.owner_request(ctx, reference.get('id'))
            refuse(result['reference'] != reference, 'stale_revision', 'Owner request reference changed')
        return result

    def owner_requests(self, ctx, args, uow):
        runtime, agent = self.runtime, ctx.principal_id
        session = store.latest_session(uow.connection, agent)
        if session is None:
            return {**listing([]), 'availability': 'unavailable', 'gaps': [{'code': 'conversation_unavailable'}]}
        provider, conversation = session['provider'], session['conversation_id']
        lineage = {'agent': agent, 'provider': provider, 'conversation': conversation}
        cursor, after = args.get('cursor'), ('', '', '')
        if cursor is not None:
            after = read_cursor(cursor, lambda value: (
                {**value, 'after': 0} == {**lineage, 'after': 0} and isinstance(value.get('after'), list)
                and [type(part) for part in value['after']] == [str] * 3), 'Invalid owner request cursor')['after']
        limit = args.get('limit', 20)
        # The predicates of the adapters name the tables i, s and x.
        owned = ' OR '.join(("(i.input_type='chat' AND i.principal_id=x.owner_principal_id)", *(
            adapter.owner_predicate() for adapter in runtime.selection.owner_input_sources.values())))
        rows = uow.connection.execute(f'''SELECT * FROM (
            SELECT i.created_at AS at,i.id AS id,'chat' AS kind FROM native_inputs i
            JOIN native_sessions s ON s.id=i.session_id JOIN installation x ON x.id='service'
            WHERE i.agent_id=? AND s.provider=? AND s.conversation_id=? AND i.origin='owner' AND ({owned})
            UNION ALL
            SELECT s.created_at,s.id,'workflow_signoff' FROM overseer_workflow_requests r
            JOIN signoffs s ON s.id=r.signoff_id WHERE r.agent_id=? AND r.conversation_id=?
            ) WHERE (at,id,kind)>(?,?,?) ORDER BY at,id,kind LIMIT ?''', (
            agent, provider, conversation, agent, conversation, *after, limit + 1)).fetchall()
        more, rows = len(rows) > limit, rows[:limit]
        items = [workflow_requests.request_view(runtime, ctx, row['id']) if row['kind'] == 'workflow_signoff'
                 else self._native_request(ctx, uow, session, row['id']) for row in rows]
        return listing(items, write_cursor({**lineage, 'after': list(rows[-1])}) if more else None)

    def _native_request(self, ctx, uow, session, identity):
        native = one(uow, '''SELECT i.*,o.input_id AS retained FROM native_inputs i
            LEFT JOIN overseer_owner_inputs o ON o.input_id=i.id WHERE i.id=?''', identity)
        if native['retained'] is not None:
            return self.runtime.overseer_retention.owner_request(ctx, identity)
        gap = 'sensitive_input_redacted' if native['sensitive'] else 'historical_input_unavailable'
        return {'reference': None, 'source_text': None, 'source_hash': None, 'source': {
            'native_input_id': identity, 'owner_principal_id': native['principal_id'], 'agent_id': ctx.principal_id,
            'provider': session['provider'], 'conversation_id': session['conversation_id'],
            'session_id': native['session_id'], 'source_kind': native['input_type'],
            'source_key': native['source_key'], 'accepted_at': native['created_at']},
            'sensitive': bool(native['sensitive']), 'material_ref': None,
            'delivery': {'state': native['state'], 'transport_reported_sent': native['state'] == 'submitted',
                         'processing_confirmed': False, 'native_entry_ref': None},
            'eligible': False, 'gaps': [{'code': gap}]}

    def _record_outside(self, context, args):
        layer = self.runtime.agentic_layer
        with self.runtime.database.read() as uow:
            ctx = self._current(context, uow, capability=MANAGE)
            provider = self._provider(ctx, uow)
        # Under the lock a retry finds the time of the first call and records the same value.
        with layer._ctx.store.lock(exclusive=True):
            try:
                previous = layer.overseer.outside.get(args['id'])
            except NotFoundError:
                previous = None
            value = {'schema_version': 1, 'id': args['id'], 'summary': args['summary'], 'sources': args['sources'],
                     'suggested_improvement': args.get('suggested_improvement'),
                     'created_at': previous['created_at'] if previous else iso_now(), 'created_by': ctx.principal_id}
            validate(value)
            for link in value['sources']:
                provider.get_source(link['ref'])
            return layer.overseer.outside.record(value, args['operation_id'])

    def _own_run(self, context, run_id, **kind):
        with self.runtime.database.read() as uow:
            ctx = self._current(context, uow, capability=MANAGE)
            continuation.require_run(self.runtime, ctx, uow, run_id, **kind)
        return ctx

    def mutate(self, name, context, args):
        runtime = self.runtime
        if name in STARTS:
            return start_from_owner(runtime, context, STARTS[name], args['invocation'], args['interpretation'],
                                    args['operation_id'], args.get('response_interpretation'))
        if name == 'overseer_outside_delta_record':
            return self._record_outside(context, args)
        if name == 'overseer_input_request':
            return create_input_request(runtime, context, args['binding'], args['form'], args['operation_id'])
        if name == 'overseer_invocation_request':
            return workflow_requests.create_request(runtime, context, **args)
        if name == 'overseer_input_reconcile':
            overseer, binding_id = runtime.agentic_layer.overseer, args['binding_id']
            self._own_run(context, overseer.inputs.get(binding_id)['run_id'])
            with executor.acting_as(context):
                return overseer.apply_owner_response(binding_id, args['response'], operation_id=args['operation_id'],
                                                     gateway=OwnerInputGateway(runtime, context))
        if name.startswith('overseer_development_task'):
            self._configure()
            return executor.development_task(runtime, context, name, args)
        phase = name.removeprefix('overseer_application_')
        refuse(phase == name, 'operation_unavailable', 'Unknown Overseer operation')
        applications, options = runtime.agentic_layer.overseer.applications, dict(args)
        application_id = options.pop('application_id')
        application = applications.get(application_id)
        ctx = self._own_run(context, application['run_id'], kind='application')
        method = executor.installed(applications, phase, NO_EXECUTOR)
        self._configure()
        with executor.acting_as(context):
            if phase == 'publish':
                runtime.experience.instructions.require_publishable(application)
            result = method(application_id, **options)
            if phase in ('publish', 'recover', 'record_checks'):
                runtime.experience.instructions.published(ctx.principal_id, result.get('application', {}))
            return executor.satisfy_input_need(runtime, context, result)
