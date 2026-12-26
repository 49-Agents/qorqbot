from copy import deepcopy

from qorqut_agentic.errors import AgenticError
from qorqut_operations.project_lifecycle import is_installation_owner, owner_may_act
from qorqut_operations.signoffs.inputs import validate_form, validate_response

from . import continuation
from .access import EvidenceAccess, linked_source_refs
from .authority import current_overseer
from .common import MANAGE, admit, completed, one, queue_event, refuse, scoped, writing
from .provenance import canonical, content_hash


def signoff_reference(row):
    return {'provider': 'qorqut_signoff', 'signoff_id': row['id'], 'proposal_revision': row['proposal_revision'],
            'payload_hash': row['payload_hash']}


def answer_text(runtime, ctx, uow, project, signoff_id, message_id, owner):
    admit(runtime, ctx, uow, 'signoffs_notes_list', project)
    runtime.signoffs.notes.context(ctx, {'signoff_id': signoff_id}, uow)
    note = one(uow, 'SELECT body,created_by FROM signoff_notes WHERE id=? AND signoff_id=?', message_id, signoff_id)
    refuse(note is None or note['created_by'] != owner,
           'evidence_unavailable', 'The canonical answer text is unavailable')
    return note['body']


def saved_signoff(runtime, ctx, uow, project, request_key, ambiguous):
    rows = uow.connection.execute(
        'SELECT id FROM signoffs WHERE proposer_principal_id=? AND review_project_id IS ? AND request_key=? LIMIT 2',
        (ctx.principal_id, project, request_key)).fetchall()
    refuse(len(rows) > 1, 'operation_conflict', ambiguous)
    return runtime.signoffs._row(ctx, rows[0]['id'], uow) if rows else None


def create_signoff(runtime, ctx, project, request_key, form, idempotency_key):
    result = runtime.application.invoke(
        ctx, 'signoffs_input_create',
        {'request_key': request_key, 'form': form, **({'scope': 'global'} if project is None else {})},
        {'idempotency_key': idempotency_key})
    return completed(result, 'Signoff was not created')['signoff']['id']


def is_question(row, agent_id, project, request_key):
    return (row['proposer_principal_id'] == agent_id and row['request_key'] == request_key
            and row['review_project_id'] == project and row['category'] == 'input_request')


class OwnerInputGateway:
    def __init__(self, runtime, context):
        self.runtime, self.context = runtime, context

    def resolve_response(self, binding, reference):
        runtime, project = self.runtime, binding['owner_scope']['project_id']
        with runtime.database.read() as uow:
            ctx, _ = current_overseer(runtime, self.context, uow)
            refuse(project and project not in ctx.allowed_project_ids,
                   'forbidden', 'The Signoff review scope is unavailable')
            ctx = scoped(ctx, project)
            admit(runtime, ctx, uow, 'signoffs_get', project)
            row = runtime.signoffs._row(ctx, reference['signoff_id'], uow)
            saved = one(uow, 'SELECT * FROM overseer_signoffs WHERE binding_id=?', binding['id'])
            refuse(saved is None or saved['request_key'] != binding['request_key'] or saved['review_project_id'] != project
                   or (saved['signoff_id'], saved['proposal_revision'], saved['payload_hash']) != (
                       row['id'], row['proposal_revision'], row['payload_hash']),
                   'stale_revision', 'The Signoff is not the saved binding request')
            return canonical_response(uow, row, binding, reference, lambda message_id, owner: answer_text(
                runtime, ctx, uow, project, row['id'], message_id, owner))


def canonical_response(uow, row, binding, reference, read_note):
    """read_note(message_id, owner) returns the answer's text or raises."""
    scope, project = binding['owner_scope'], binding['owner_scope']['project_id']
    refuse(scope['kind'] != ('project' if project else 'global') or row['category'] != 'input_request'
           or row['review_project_id'] != project or row['request_key'] != binding['request_key']
           or row['state'] != 'answered' or row['superseded_by_id'] is not None
           or reference != {**signoff_reference(row), 'status_revision': row['status_revision']},
           'stale_revision', 'The canonical Signoff answer is stale or unavailable')
    form = row['preview_json'].get('input', {})
    refuse(form.get('response_policy') != 'owner_only'
           or {choice['id'] for choice in form.get('choices', [])} != set(binding['choice_actions']),
           'invalid_transition', 'The Signoff question no longer matches its binding')
    decision = row['decision_json'] or {}
    owner, message_id, at = decision.get('by'), decision.get('message_id'), decision.get('at')
    principal = one(uow, 'SELECT kind,active FROM principals WHERE id=?', owner)
    refuse(decision.get('kind') != 'respond' or principal is None or principal['kind'] != 'human'
           or not principal['active'], 'forbidden', 'The answer was not made by an active owner')
    refuse(not is_installation_owner(uow.connection, owner),
           'forbidden', 'The responder is not the current installation owner')
    refuse(project and not owner_may_act(uow.connection, owner, project),
           'forbidden', 'The responder no longer has owner authority for this scope')
    notes, choices = validate_response(form, '' if message_id is None else read_note(message_id, owner),
                                       decision.get('selected_choices') or [])
    refuse(not isinstance(at, str) or not at, 'evidence_unavailable', 'The canonical answer timestamp is unavailable')
    return {'reference': reference, 'state': row['state'], 'superseded_by_id': None, 'owner_principal_id': owner,
            'response_key': content_hash([row['id'], row['proposal_revision'], row['payload_hash'], row['status_revision']]),
            'message_ref': {'provider': 'operations', 'kind': 'signoff_note', 'id': message_id} if message_id else None,
            'selected_choice_ids': choices, 'notes': notes, 'answered_at': at}


def _bound_material(runtime, context, binding):
    overseer, targets = runtime.agentic_layer.overseer, binding['targets']
    closing = binding['purpose'] == 'close_satisfied'
    inspection = binding.get('satisfaction_inspection_id')
    refuse(closing and (not callable(getattr(overseer.applications, 'inspect_satisfaction', None))
                        or not isinstance(inspection, str) or not inspection),
           'operation_unavailable', 'A saved satisfaction inspection is required')
    if binding.get('batch_id') is not None:
        batch = overseer.review.get_batch(binding['batch_id'])
        refuse(batch['run_id'] != binding['run_id'] or not any(
            (item['delta_id'], item['revision']) == (targets['delta_id'], targets['delta_revision'])
            for item in batch['items']), 'invalid_transition', 'The binding is not an item in this saved batch')
    shown = {'targets': targets}
    if binding.get('evidence_refs'):
        shown['evidence_refs'] = binding['evidence_refs']
    if binding.get('failure_evidence'):
        shown.update(failure_evidence=binding['failure_evidence'], failure_check_run=binding.get('failure_check_run'))
    if targets['delta_id'] is not None:
        delta = overseer.deltas.get(targets['delta_id'], revision=targets['delta_revision'])
        runtime.overseer._check_delta(context, delta)
        shown['delta'] = delta['revision']
    access = EvidenceAccess(runtime, context)
    for ref in linked_source_refs(binding):
        access.authorize_source(ref)
    if targets['application_id'] is not None and targets['plan_revision'] is not None:
        shown['plan'] = overseer.applications.get(targets['application_id'], plan_revision=targets['plan_revision'])['plan']
    if closing and binding.get('satisfaction_evidence') is not None:
        shown.update(satisfaction_evidence=binding['satisfaction_evidence'], satisfaction_inspection_id=inspection)
    return shown


def create_input_request(runtime, context, binding, form, operation_id):
    refuse(not isinstance(binding, dict) or not isinstance(form, dict),
           'validation_error', 'A binding and input form are required')
    binding = deepcopy(binding)
    expected_ref = binding.get('request_ref')
    binding['request_ref'] = None
    identity, request_key = binding['id'], binding['request_key']
    scope, project = binding['owner_scope'], binding['owner_scope']['project_id']
    refuse(scope['kind'] != ('project' if project else 'global'), 'validation_error', 'Invalid review scope')
    form = validate_form({**form, 'response_policy': 'owner_only'})
    refuse('schema_version' in form, 'validation_error', 'Overseer action bindings require a single question')
    refuse({choice['id'] for choice in form['choices']} != set(binding['choice_actions']),
           'validation_error', 'Every choice must match the saved binding')
    with runtime.database.read() as uow:
        current_overseer(runtime, context, uow, capability=MANAGE)
    targets = binding['targets']
    form['explanation'] += '\n\nBound material:\n' + canonical(_bound_material(runtime, context, binding))
    refuse(len(form['explanation']) > 8000,
           'validation_error', 'The exact bound material exceeds the Signoff explanation limit')
    with runtime.database.read() as uow:
        ctx, _ = current_overseer(runtime, context, uow, capability=MANAGE)
        refuse(project and project not in ctx.allowed_project_ids,
               'forbidden', 'The requested review scope is unavailable')
        ctx = scoped(ctx, project)
        continuation.require_run(runtime, ctx, uow, binding['run_id'], active=True)
        admit(runtime, ctx, uow, 'signoffs_get', project)
        existing = saved_signoff(runtime, ctx, uow, project, request_key,
                                 'More than one canonical Signoff uses this request key')
        refuse(existing is not None and (existing['category'] != 'input_request'
                                         or existing['preview_json'].get('input') != form),
               'operation_conflict', 'The saved Signoff question differs from this binding')
    inputs = runtime.agentic_layer.overseer.inputs
    try:
        inputs.bind(binding, operation_id)
    except AgenticError as error:
        if error.code != 'operation_conflict':
            raise
        # A finished earlier call has already stored this binding with its Signoff.
        saved = inputs.get(identity)
        if {**saved, 'request_ref': None} != binding or saved['request_ref'] is None:
            raise
        inputs.bind(saved, operation_id)
    signoff_id = existing['id'] if existing is not None else create_signoff(
        runtime, ctx, project, request_key, form, 'overseer-input:' + identity)
    with writing(runtime, 'overseer.input-association') as uow:
        ctx = scoped(current_overseer(runtime, context, uow, capability=MANAGE)[0], project)
        admit(runtime, ctx, uow, 'signoffs_get', project)
        row = runtime.signoffs._row(ctx, signoff_id, uow)
        refuse(not is_question(row, ctx.principal_id, project, request_key) or row['preview_json'].get('input') != form,
               'operation_conflict', 'Canonical Signoff does not match the requested binding')
        reference = signoff_reference(row)
        refuse(expected_ref is not None and expected_ref != reference,
               'stale_revision', 'The requested Signoff binding has changed')
        # In the column order of overseer_signoffs.
        values = (identity, request_key, row['id'], row['proposal_revision'], row['payload_hash'], project,
                  binding['purpose'], binding['run_id'], targets['delta_id'], targets['delta_revision'],
                  targets['application_id'], targets['plan_revision'], binding.get('batch_id'))
        prior = one(uow, 'SELECT * FROM overseer_signoffs WHERE binding_id=?', identity)
        if prior is None:
            uow.connection.execute(f'INSERT INTO overseer_signoffs VALUES ({",".join("?" * len(values))})', values)
        else:
            refuse(tuple(prior) != values, 'operation_conflict', 'The binding already names a different Signoff')
        queue_event(uow, 'signoff:' + identity, 'signoff', {'binding_id': identity, 'signoff_id': row['id']},
                    escaped=True)
    bound = {**binding, 'request_ref': reference}
    inputs.bind(bound, 'input-bind-request:' + identity)
    return {'binding': bound, 'signoff_id': signoff_id}
