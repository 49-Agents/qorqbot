import json
from uuid import UUID, uuid5

from qorqut.management.identity import installation_owner
from qorqut.native_chat import store
from qorqut_agentic.overseer.views import Views
from qorqut_agentic.util import check_operation_id
from qorqut_operations.signoffs.inputs import validate_form, validate_response

from .archive import PrivateArchive
from .authority import current_overseer
from .common import (MANAGE, admit, is_rationale, is_uuid, locate, namespace_of, one, queue_event, refuse, run_reference,
                     scoped, writing)
from .inputs import answer_text, create_signoff, is_question, saved_signoff, signoff_reference
from .provenance import canonical, content_hash

ARGUMENTS = {'extraction': {'selection'}, 'review': set(), 'application': {'application_id'}}
NAMESPACE = UUID('ea46e22e-539d-41c4-a53d-a15a09d3fd14')


def _reader(runtime, context, uow):
    ctx = scoped(current_overseer(runtime, context, uow, capability=MANAGE)[0])
    admit(runtime, ctx, uow, 'signoffs_get')
    return ctx


def request_view(runtime, context, signoff_id):
    with runtime.database.read() as uow:
        ctx, _ = current_overseer(runtime, context, uow, capability=MANAGE)
        session = store.latest_session(uow.connection, ctx.principal_id)
        saved = one(uow, 'SELECT * FROM overseer_workflow_requests WHERE signoff_id=?', signoff_id)
        refuse(saved is None or session is None or saved['agent_id'] != ctx.principal_id
               or saved['conversation_id'] != session['conversation_id'],
               'not_found', 'The workflow request is unavailable')
        ctx = scoped(ctx)
        admit(runtime, ctx, uow, 'signoffs_get')
        row = runtime.signoffs._row(ctx, signoff_id, uow)
        form = row['preview_json'].get('input', {})
        refuse(not is_question(row, ctx.principal_id, None, saved['request_key'])
               or (row['proposal_revision'], row['payload_hash']) != (saved['proposal_revision'], saved['payload_hash'])
               or form.get('response_policy') != 'owner_only',
               'evidence_unavailable', 'The canonical workflow request is inconsistent')
        reference = response = None
        if row['state'] == 'answered' and row['superseded_by_id'] is None:
            decision, owner = row['decision_json'] or {}, installation_owner(uow)
            message_id, at = decision.get('message_id'), decision.get('at')
            principal = one(uow, 'SELECT kind,active FROM principals WHERE id=?', owner)
            refuse(decision.get('kind') != 'respond' or decision.get('by') != owner or principal is None
                   or principal['kind'] != 'human' or not principal['active'],
                   'forbidden', 'The workflow answer is not from the current owner')
            notes = '' if message_id is None else answer_text(runtime, ctx, uow, None, signoff_id, message_id, owner)
            notes, choices = validate_response(form, notes, decision.get('selected_choices') or [])
            refuse(not isinstance(at, str) or not at,
                   'evidence_unavailable', 'The canonical response timestamp is unavailable')
            version = {key: row[key] for key in ('proposal_revision', 'payload_hash', 'status_revision')}
            reference = {'provider': 'qorqut', 'kind': 'signoff_response', 'id': signoff_id,
                         'revision': content_hash({'signoff_id': row['id'], **version})}
            response = {'owner_principal_id': owner, 'selected_choice_ids': choices, 'notes': notes, 'answered_at': at,
                        'message_id': message_id, **version}
        return {'schema_version': 1, 'request': json.loads(saved['association_json']), 'status': row['state'],
                'superseded_by_id': row['superseded_by_id'], 'presentation': form, 'response_reference': reference,
                'response': response}


def admitted_answer(runtime, context, reference, kind, arguments, interpretation):
    """The view of an answer that starts this workflow, with the text and hash a run records as its source."""
    view = request_view(runtime, context, reference.get('id'))
    request, response = view['request'], view['response']
    refuse(view['response_reference'] != reference or response is None
           or (request['kind'], request['arguments']) != (kind, arguments),
           'owner_input_required', 'The exact workflow request and current answer are required')
    choices, notes = response['selected_choice_ids'], response['notes']
    refuse(choices not in ([], ['start']) or not choices and not notes.strip(),
           'owner_input_required', 'This answer does not start the workflow')
    if interpretation is None:
        refuse(notes != '' or choices != ['start'],
               'owner_input_required', 'The owner response requires an explicit interpretation')
    else:
        refuse(not isinstance(interpretation, dict) or set(interpretation) != {'clarity', 'action', 'rationale'}
               or (interpretation['clarity'], interpretation['action']) != ('explicit', 'start')
               or not is_rationale(interpretation['rationale']),
               'owner_input_required', 'An explicit start interpretation is required')
    selected = request.get('selected_application')
    if selected is not None:
        current = Views(runtime.agentic_layer).get_delta_application(selected['delta_id'])
        refuse(current is None or current['id'] != selected['application_id']
               or any(current[key] != selected[key] for key in ('accepted_revision', 'acceptance_ref')),
               'stale_revision', 'The selected application acceptance has changed')
    text = canonical({'presentation': {'request': request, 'form': view['presentation']}, 'response': response})
    return view, text, content_hash(text)


def _selected_application(runtime, request_key, asked):
    app_id = asked['arguments']['application_id']
    refuse(not is_uuid(app_id), 'validation_error', 'A canonical application ID is required')
    with runtime.database.read() as uow:
        prior = one(uow, 'SELECT association_json FROM overseer_workflow_requests WHERE request_key=?', request_key)
    if prior is not None:
        previous = json.loads(prior[0])
        _same_request(previous, asked)
        return previous['selected_application']
    app = runtime.agentic_layer.overseer.applications.get(app_id)
    current = Views(runtime.agentic_layer).get_delta_application(app['delta_id'])
    refuse(current is None or current['id'] != app_id or app['phase'] != 'queued',
           'invalid_transition', 'The selected application is unavailable')
    return {'application_id': app_id, **{key: current[key] for key in ('delta_id', 'accepted_revision', 'acceptance_ref')}}


def _same_request(saved, fixed):
    refuse(any(saved.get(key) != value for key, value in fixed.items()),
           'operation_conflict', 'The request key was used for another workflow request')


def create_request(runtime, context, request_key, kind, arguments, question, operation_id, source_ref=None):
    refuse(not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 200
           or kind not in list(ARGUMENTS) or not isinstance(arguments, dict)
           or not isinstance(question, str) or not question.strip() or len(question) > 8000,
           'validation_error', 'A bounded workflow request is required')
    check_operation_id(operation_id)
    refuse(set(arguments) - ARGUMENTS[kind], 'validation_error', 'Unexpected workflow arguments')
    asked = {'kind': kind, 'arguments': arguments, 'question': question, 'source_ref': source_ref}
    selected = None
    if arguments.get('application_id') is not None:
        selected = _selected_application(runtime, request_key, asked)
    if source_ref is not None:
        refuse(not isinstance(source_ref, dict) or source_ref.get('kind') != 'owner_message',
               'validation_error', 'A current-conversation owner request is required')
        origin = runtime.overseer_retention.owner_request(context, source_ref.get('id'))
        refuse(origin['reference'] != source_ref or origin['sensitive'],
               'evidence_unavailable', 'The provenance request is unavailable')
    with runtime.database.read() as uow:
        agent = current_overseer(runtime, context, uow, capability=MANAGE)[0].principal_id
        session = store.latest_session(uow.connection, agent)
        refuse(session is None, 'owner_input_required', 'The continuing conversation is unavailable')
        conversation = session['conversation_id']
    identity = str(uuid5(NAMESPACE, canonical([agent, conversation, request_key])))
    explanation = ('Start the requested workflow with these exact details: '
                   + canonical({'workflow': kind, 'arguments': arguments, 'selected_application': selected})
                   + '. Starting review does not approve deltas; starting application does not agree a plan.')
    refuse(len(explanation) > 8000,
           'validation_error', 'The exact workflow arguments exceed the Signoff presentation limit')
    form = validate_form({
        'title': f'Start {kind} workflow?', 'explanation': question, 'kind': 'question', 'selection_mode': 'single',
        'selection_required': True, 'response_policy': 'owner_only', 'choices': [
            {'id': 'start', 'label': 'Start workflow', 'explanation': explanation},
            {'id': 'later', 'label': 'Later', 'explanation': 'Do not start this workflow now.'}]})
    fixed = {'id': identity, 'request_key': request_key, 'agent_id': agent, 'conversation_id': conversation,
             'namespace': namespace_of(None), **asked, 'selected_application': selected}
    fingerprint = content_hash(fixed)
    with writing(runtime, 'overseer.workflow-request-reserve') as uow:
        current_overseer(runtime, context, uow, capability=MANAGE)
        prior = one(uow, 'SELECT request_id,fingerprint FROM overseer_workflow_request_ops WHERE operation_id=?', operation_id)
        refuse(prior is not None and tuple(prior) != (identity, fingerprint),
               'operation_conflict', 'The operation ID was used for another request')
        existing = one(uow, 'SELECT signoff_id,association_json FROM overseer_workflow_requests WHERE request_key=?', request_key)
        if existing is not None:
            association = json.loads(existing['association_json'])
            _same_request(association, fixed)
        if prior is None:
            uow.connection.execute('INSERT INTO overseer_workflow_request_ops VALUES (?, ?, ?)',
                                   (operation_id, identity, fingerprint))
    if existing is None:
        signoff_id, association = _ask(runtime, context, fixed, form)
    else:
        signoff_id = existing['signoff_id']
    return {'schema_version': 1, 'request': association,
            'response_reference': request_view(runtime, context, signoff_id)['response_reference']}


def _ask(runtime, context, fixed, form):
    identity, request_key, agent = fixed['id'], fixed['request_key'], fixed['agent_id']
    with runtime.database.read() as uow:
        ctx = _reader(runtime, context, uow)
        row = saved_signoff(runtime, ctx, uow, None, request_key, 'The request key has multiple canonical Signoffs')
        refuse(row is not None and (
            row['category'] != 'input_request' or row['preview_json'].get('input') != form
            or one(uow, 'SELECT 1 FROM overseer_signoffs WHERE signoff_id=?', row['id'])),
            'operation_conflict', 'The existing Signoff does not match this workflow request')
    signoff_id = row['id'] if row is not None else create_signoff(
        runtime, ctx, None, request_key, form, 'overseer-workflow:' + identity)
    with runtime.database.read() as uow:
        row = runtime.signoffs._row(_reader(runtime, context, uow), signoff_id, uow)
        refuse(not is_question(row, agent, None, request_key) or row['preview_json'].get('input') != form,
               'operation_conflict', 'The canonical Signoff does not match this request')
        request_ref = signoff_reference(row)
    source = locate(fixed['namespace'], 'signoff', signoff_id, signoff_id=signoff_id)

    def allow_source(ref):
        refuse(ref != source, 'forbidden', 'The Signoff is not the requested presentation')
        with runtime.database.read() as uow:
            exact = runtime.signoffs._row(_reader(runtime, context, uow), signoff_id, uow)
            refuse(signoff_reference(exact) != request_ref, 'stale_revision', 'The Signoff presentation changed')
    archive = PrivateArchive(runtime.paths.overseer_archive, allow_source, lambda ref, action:
                             runtime.overseer_retention.authorize_retention(context, ref, action=action))
    presentation = archive.capture_retention(
        run_reference(agent, fixed['conversation_id']),
        [{'kind': 'workflow_request_presentation', 'form': form, 'request_ref': request_ref}], [source],
        'workflow-presentation:' + identity)
    association = {**fixed, 'request_ref': request_ref, 'presentation_ref': presentation}
    encoded = canonical(association)
    with writing(runtime, 'overseer.workflow-request-association') as uow:
        exact = runtime.signoffs._row(_reader(runtime, context, uow), signoff_id, uow)
        latest = store.latest_session(uow.connection, agent)
        refuse(latest is None or latest['conversation_id'] != fixed['conversation_id']
               or signoff_reference(exact) != request_ref or exact['preview_json'].get('input') != form,
               'stale_revision', 'The continuing request changed before association')
        previous = one(uow, 'SELECT association_json FROM overseer_workflow_requests WHERE id=? OR request_key=?',
                       identity, request_key)
        if previous is None:
            uow.connection.execute('INSERT INTO overseer_workflow_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?)', (
                identity, request_key, agent, fixed['conversation_id'], encoded, signoff_id,
                request_ref['proposal_revision'], request_ref['payload_hash']))
        else:
            refuse(previous[0] != encoded, 'operation_conflict', 'The workflow request is already associated differently')
        queue_event(uow, 'workflow-signoff:' + identity, 'workflow_signoff',
                    {'request_id': identity, 'signoff_id': signoff_id})
    return signoff_id, association
