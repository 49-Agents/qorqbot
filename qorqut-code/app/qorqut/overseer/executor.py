from contextlib import contextmanager
from contextvars import ContextVar
import json
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.contracts import utc_now

from . import continuation, inputs
from .access import EvidenceAccess
from .authority import current_overseer
from .common import MANAGE, completed, iso_now, namespace_of, one, queue_event, refuse, writing
from .evidence import host_provider
from .provenance import content_hash

RECEIPT_REFERENCE = {'provider', 'kind', 'application_id', 'check_run_id', 'check_id'}
RECEIPT_RECORD = {'schema_version', 'application_id', 'check_run_id', 'phase', 'plan_revision', 'checked_commit',
                  'checked_tree', 'run_state', 'receipt'}
RECEIPT = {'check_id', 'kind', 'outcome', 'started_at', 'finished_at', 'exit_code', 'tool_receipt_ref', 'output_ref',
           'diagnostic'}
CHOICES = {'clarify': ('Clarify', 'Provide the requested direction.'),
           'retry_checks': ('Retry checks', 'Request a new check attempt.'),
           'repair': ('Repair', 'Discuss a repair.'),
           'leave': ('Leave', 'Leave the merged change as it is.'),
           'later': ('Later', 'Decide later.'),
           'revert': ('Revert', 'Discuss a reversion.')}

_caller = ContextVar('overseer_executor_context', default=None)


@contextmanager
def acting_as(context):
    token = _caller.set(context)
    try:
        yield
    finally:
        _caller.reset(token)


def installed(component, name, message):
    method = getattr(component, name, None)
    refuse(not callable(method), 'operation_unavailable', message)
    return method


def _current(runtime, context, capability=MANAGE):
    with runtime.database.read() as uow:
        return current_overseer(runtime, context, uow, capability=capability)[0]


@contextmanager
def _managing(runtime, context, operation):
    runtime.require_authority()
    with writing(runtime, operation) as uow:
        yield uow, current_overseer(runtime, context, uow, capability=MANAGE)[0]


def _check_scope(ctx, project):
    refuse(project and project not in ctx.allowed_project_ids, 'forbidden', 'Task scope is unavailable')


def _task_ref(task):
    return {'provider': 'operations', 'kind': 'task', 'id': task['id'], 'revision': str(task['revision']),
            'namespace': namespace_of(task['project_id'])}


def _ascii(value):
    """Unlike canonical(), escapes non-ASCII text: stored Task keys and references depend on it."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


class HostGateway:
    """Both gateways of the application executor; they act for the caller inside acting_as()."""

    def __init__(self, runtime):
        self.runtime = runtime

    def resolve_task(self, task_ref):
        context = _caller.get()
        refuse(context is None or not isinstance(task_ref, dict),
               'forbidden', 'An authenticated executor context is required')
        namespace = task_ref.get('namespace')
        refuse((task_ref.get('provider'), task_ref.get('kind')) != ('operations', 'task')
               or not isinstance(namespace, dict) or set(namespace) != {'kind', 'project_id'},
               'validation_error', 'A canonical Task reference is required')
        project = namespace['project_id']
        refuse(not (namespace['kind'] == 'global' and project is None
                    or namespace['kind'] == 'project' and isinstance(project, str)),
               'validation_error', 'Invalid Task namespace')
        ctx = _current(self.runtime, context)
        _check_scope(ctx, project)
        task = completed(self.runtime.application.invoke(
            ctx, 'tasks_get', {'task_id': task_ref.get('id'), **({'scope': 'global'} if project is None else {})},
            {'project_id': project} if project else {}), 'Task is unavailable')['task']
        refuse(task['id'] != task_ref.get('id') or task['project_id'] != project,
               'evidence_unavailable', 'Task identity does not match the reference')
        # Only a note whose references the caller can all read may stand for the outcome.
        note = next((note for note in reversed(task.get('notes', [])) if note.get('summary') and note.get('refs')
                     and all(isinstance(ref, dict) and not ref.get('unavailable') for ref in note['refs'])), None)
        return {'reference': _task_ref(task), 'state': task['status'],
                'result_refs': [] if note is None else [{
                    'provider': 'operations', 'kind': 'task_message', 'id': note['id'], 'revision': '1',
                    'namespace': namespace, 'task_id': task['id']}],
                'completion_summary': note and note['summary'], 'observed_at': iso_now()}

    def resolve_satisfaction_reference(self, reference, *, kind):
        context = _caller.get()
        refuse(context is None, 'forbidden', 'An authenticated executor context is required')
        if kind == 'source':
            return self._source(context, reference)
        refuse(kind != 'check_receipt', 'validation_error', 'Unsupported satisfaction reference kind')
        return self._check_receipt(context, reference)

    def _source(self, context, reference):
        ctx = _current(self.runtime, context, 'read_agent_experience')
        provider = host_provider(self.runtime, ctx, EvidenceAccess(self.runtime, ctx), ctx.principal_id)
        digest = content_hash(provider.get_source(reference)['content'])
        refuse(digest != reference.get('content_hash'),
               'evidence_unavailable', 'The exact source failed integrity verification')
        return {'reference': reference, 'content_hash': digest, 'outcome': None, 'checked_commit': None}

    def _check_receipt(self, context, reference):
        refuse(not isinstance(reference, dict) or set(reference) != RECEIPT_REFERENCE
               or (reference['provider'], reference['kind']) != ('qorqut_agentic', 'check_receipt'),
               'validation_error', 'A canonical check receipt reference is required')
        ctx, overseer = _current(self.runtime, context), self.runtime.agentic_layer.overseer
        application = overseer.applications.get(reference['application_id'])
        self.runtime.overseer._check_delta(ctx, overseer.deltas.get(application['delta_id']))
        found = installed(overseer.applications, 'get_check_receipt',
                          'Canonical check-receipt lookup is not installed')(reference)
        record = found.get('record') if isinstance(found, dict) else None
        refuse(not isinstance(record, dict) or found.get('reference') != reference or set(record) != RECEIPT_RECORD
               or record['schema_version'] != 1
               or any(record[key] != reference[key] for key in ('application_id', 'check_run_id'))
               or not isinstance(record['receipt'], dict) or set(record['receipt']) != RECEIPT
               or record['receipt']['check_id'] != reference['check_id'],
               'evidence_unavailable', 'The exact check receipt is unavailable')
        digest, receipt, commit = content_hash(record), record['receipt'], record['checked_commit']
        refuse(found.get('content_hash') != digest or record['run_state'] != 'passed' or receipt['outcome'] != 'passed'
               or not receipt['finished_at'] or not isinstance(commit, str) or not commit,
               'evidence_unavailable', 'The check receipt is not a finalized passed result')
        return {'reference': reference, 'content_hash': digest, 'outcome': 'passed', 'checked_commit': commit}


def configure(runtime):
    """False when the installed learning layer has no application executor."""
    install = getattr(runtime.agentic_layer.overseer.applications, 'configure_runtime', None)
    if callable(install):
        gateway = HostGateway(runtime)
        install(external_task_gateway=gateway, satisfaction_gateway=gateway,
                worktrees_root=runtime.paths.operations / '.agentic-worktrees',
                states_root=runtime.paths.runtime / 'agentic-worktrees')
    return callable(install)


def _check_failure(need, check_run):
    failure = need.get('failure_evidence')
    refuse(not isinstance(failure, dict) or set(failure) != {'check_run_id', 'phase', 'uncertain'}
           or failure['phase'] not in ('pre_merge', 'post_merge') or type(failure['uncertain']) is not bool
           or not isinstance(failure['check_run_id'], str) or not failure['check_run_id'],
           'invalid_transition', 'The executor did not provide canonical failure evidence')
    refuse(not isinstance(check_run, dict) or not isinstance(check_run.get('receipts'), list)
           or [check_run.get(key) for key in ('id', 'phase', 'plan_revision')] != [
               failure['check_run_id'], failure['phase'], need['plan_revision']],
           'evidence_unavailable', 'The exact failed check run must be available for presentation')
    return failure


def satisfy_input_need(runtime, context, result):
    """Puts the input an executor result asks for to the owner; any other result is returned as it is."""
    need = result.get('required_input') if isinstance(result, dict) else None
    if need is None:
        return result
    app, purpose = result['application'], need['purpose']
    refuse([need[key] for key in ('application_id', 'application_revision', 'plan_revision')] != [
        app['id'], app['revision'], app['plan_revision']] or purpose not in ('clarify', 'failure'),
        'invalid_transition', 'Executor input does not match the current application')
    applications = runtime.agentic_layer.overseer.applications
    plan = applications.get(app['id']).get('plan') or {}
    actions, evidence, warning = ['clarify', 'later'], {}, ''
    if purpose == 'failure':
        failure = _check_failure(need, result.get('check_run'))
        evidence = {'failure_evidence': failure, 'failure_check_run': result['check_run']}
        actions = ['retry_checks', 'repair', 'leave', 'later'] + ['revert'] * (failure['phase'] == 'post_merge')
        if failure['uncertain']:
            warning = (' The earlier process may have run without a known result; '
                       'a new attempt could repeat its effects.')
    binding_id = str(uuid5(NAMESPACE_URL, 'qorqut:overseer-input:' + need['request_key']))
    binding = {
        'schema_version': 1, 'id': binding_id, 'purpose': purpose, 'run_id': app['run_id'],
        'targets': {'delta_id': app['delta_id'],
                    'delta_revision': plan.get('delta_revision', app['accepted_revision']),
                    'application_id': app['id'], 'application_revision': app['revision'],
                    'plan_revision': app['plan_revision']},
        'owner_scope': namespace_of(None), 'request_key': need['request_key'], 'request_ref': None,
        'choice_actions': {action: action for action in actions}, 'evidence_refs': need.get('evidence_refs', []),
        **evidence}
    form = {'title': 'Application needs your input',
            'explanation': f'The application needs direction: {need["reason"]}{warning}',
            'kind': 'question', 'selection_mode': 'single', 'selection_required': False,
            'choices': [dict(zip(('id', 'label', 'explanation'), (action, *CHOICES[action]))) for action in actions]}
    inputs.create_input_request(runtime, context, binding, form, 'executor-input:' + binding_id)
    attach = installed(applications, 'attach_input', 'The application input attachment is not installed')
    attached = attach(app['id'], binding_id, expected_revision=app['revision'],
                      operation_id='executor-attach:' + binding_id)
    return {**result, 'application': attached['application']}


def _saved_link(uow, app, requirement_id):
    saved = one(uow, 'SELECT task_ref_json FROM overseer_development_tasks '
                     'WHERE application_id=? AND plan_revision=? AND requirement_id=?',
                app['id'], app['plan_revision'], requirement_id)
    return saved and json.loads(saved[0])


def _agreed_application(runtime, context, application_id, expected_revision, requirement_id):
    overseer = runtime.agentic_layer.overseer
    with runtime.database.read() as uow:
        ctx, _ = current_overseer(runtime, context, uow, capability=MANAGE)
        app = overseer.applications.get(application_id)
        # Linking raises the revision, so a repeated call is known by its saved link.
        refuse(app['revision'] != expected_revision and _saved_link(uow, app, requirement_id) is None,
               'stale_revision', 'Application revision changed')
        continuation.require_run(runtime, ctx, uow, app['run_id'], kind='application', active=True)
    refuse(app['phase'] not in ('planning', 'working', 'prepared') or app['merge'] is not None
           or not app['agreement_ref'] or app['plan'] is None,
           'owner_input_required', 'A currently admitted agreed application is required')
    delta = overseer.deltas.get(app['delta_id'])
    refuse(delta['decision'] != 'accepted' or delta['accepted_revision'] != app['accepted_revision'],
           'stale_revision', 'The accepted application revision changed')
    refuse(all(item['id'] != requirement_id for item in app['plan']['external_requirements']),
           'invalid_transition', 'The agreed plan has no such external requirement')
    return ctx, app


def _create_task(runtime, context, ctx, app, requirement_id, request_key, task):
    task_id = str(uuid5(NAMESPACE_URL, 'qorqut:' + request_key))
    refuse(task.get('id', task_id) != task_id, 'validation_error', 'Task identity is fixed by the requirement')
    task = {**task, 'id': task_id}
    project = task.pop('project_id', None)
    _check_scope(ctx, project)
    fingerprint = content_hash({'task': task, 'project_id': project})
    with _managing(runtime, context, 'overseer.task-create-reserve') as (uow, _):
        prior = one(uow, 'SELECT fingerprint FROM overseer_development_task_requests WHERE request_key=?', request_key)
        refuse(prior is not None and prior[0] != fingerprint,
               'operation_conflict', 'The requirement already has a different Task creation request')
        saved = _saved_link(uow, app, requirement_id)
        refuse(saved is not None and (saved['id'], saved['namespace']['project_id']) != (task_id, project),
               'operation_conflict', 'The requirement is already linked to a different Task')
        if prior is None:
            uow.connection.execute('INSERT INTO overseer_development_task_requests VALUES (?, ?)',
                                   (request_key, fingerprint))
    return completed(runtime.application.invoke(ctx, 'tasks_create', task, {
        'idempotency_key': request_key, **({'project_id': project} if project else {})}),
        'Task creation was not applied')['task']


def _associate(runtime, context, app, requirement_id, request_key, task_ref):
    with _managing(runtime, context, 'overseer.task-association') as (uow, ctx):
        project = task_ref['namespace']['project_id']
        _check_scope(ctx, project)
        EvidenceAccess(runtime, ctx)._read(ctx, 'tasks_get', {'task_id': task_ref['id']}, project, uow)
        saved = _saved_link(uow, app, requirement_id)
        refuse(saved not in (None, task_ref), 'operation_conflict', 'The requirement already names a different Task')
        if saved is None:
            uow.connection.execute('INSERT INTO overseer_development_tasks VALUES (?, ?, ?, ?, ?, ?)', (
                request_key, app['id'], app['plan_revision'], requirement_id, task_ref['id'], _ascii(task_ref)))


def development_task(runtime, context, name, args):
    applications = runtime.agentic_layer.overseer.applications
    reconcile = name.endswith('reconcile')
    method = installed(applications, 'reconcile_external_tasks' if reconcile else 'link_external_task',
                       'The external-task executor is not installed')
    guard = {key: args[key] for key in ('expected_revision', 'operation_id')}
    if reconcile:
        _current(runtime, context)
        with acting_as(context):
            return satisfy_input_need(runtime, context, method(args['application_id'], **guard))
    requirement_id = args['requirement_id']
    ctx, app = _agreed_application(runtime, context, args['application_id'], args['expected_revision'], requirement_id)
    request_key = 'overseer-task:' + content_hash(_ascii([app['id'], app['plan_revision'], requirement_id]))
    link, created = (app, requirement_id, request_key), None
    with acting_as(context):
        if name.endswith('create'):
            created = _create_task(runtime, context, ctx, *link, args['task'])
        task_ref = args['task_ref'] if created is None else _task_ref(created)
        observed = HostGateway(runtime).resolve_task(task_ref)
        with runtime.database.read() as uow:
            saved = _saved_link(uow, app, requirement_id)
        refuse(task_ref not in (observed['reference'], saved), 'stale_revision', 'The Task reference is not current')
        _associate(runtime, context, *link, task_ref)
        linked = method(app['id'], requirement_id, task_ref, **guard)
        confirmed = linked.get('application') if isinstance(linked, dict) else None
        links = confirmed.get('external_tasks', []) if isinstance(confirmed, dict) else []
        refuse(not any([link.get(key) for key in ('requirement_id', 'task_ref', 'linked_plan_revision')] == [
            requirement_id, task_ref, app['plan_revision']] for link in links),
            'evidence_unavailable', 'The application did not confirm the exact Task link')
        with _managing(runtime, context, 'overseer.task-link-observation') as (uow, _):
            uow.connection.execute('INSERT OR IGNORE INTO overseer_development_task_links VALUES (?, ?, ?)',
                                   (request_key, args['operation_id'], utc_now()))
            queue_event(uow, request_key.removeprefix('overseer-'), 'task', {'request_key': request_key})
        linked = satisfy_input_need(runtime, context, linked)
    return linked if created is None else {'task': created, 'application_result': linked}
