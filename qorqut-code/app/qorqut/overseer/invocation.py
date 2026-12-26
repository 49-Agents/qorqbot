import json

from qorqut.native_chat import store
from qorqut_operations.contracts import DomainError

from . import due
from .authority import current_overseer
from .common import MANAGE, is_rationale, one, refuse, writing
from .provenance import canonical
from .workflow_requests import admitted_answer

SCHEDULED_ONLY = 'owner_input_required', 'A scheduled due reference authorizes extraction only'


def _requested(runtime, context, kind, ref, interpretation, response):
    """The checked owner request behind ref, the row that holds its interpretation, and that row's JSON."""
    if ref['kind'] == 'signoff_response':
        view, text, digest = admitted_answer(runtime, context, ref, kind, interpretation['arguments'], response)
        request = {'owner_principal_id': view['response']['owner_principal_id'],
                   'conversation_id': view['request']['conversation_id'], 'source_text': text, 'source_hash': digest}
        return (request, ('overseer_workflow_interpretations', 'request_id=? AND response_revision=?',
                          (view['request']['id'], ref['revision'])),
                canonical({'interpretation': interpretation, 'response_interpretation': response}))
    found = runtime.overseer_retention.owner_request(context, ref.get('id'))
    refuse(not found['eligible'] or found['reference'] != ref,
           'owner_input_required', 'The owner request is unavailable or not submitted')
    request = {**{key: found['source'][key] for key in ('owner_principal_id', 'conversation_id')},
               'source_text': found['source_text'], 'source_hash': found['source_hash']}
    return request, ('overseer_invocations', 'input_id=? AND kind=?', (ref['id'], kind)), canonical(interpretation)


def _recorded(uow, place):
    table, where, key = place
    return one(uow, f'SELECT interpretation_json FROM {table} WHERE {where}', *key)


class InvocationGateway:
    def __init__(self, runtime, context, interpretation, response_interpretation=None):
        self.runtime, self.context, self.interpretation = runtime, context, interpretation
        self.response_interpretation = response_interpretation

    def resolve_invocation(self, kind, reference):
        runtime, native = self.runtime, self.runtime.native_chat
        source = reference.get('kind') if reference.get('provider') == 'qorqut' else None
        if source == due.REFERENCE_KIND:
            refuse(kind != 'extraction' or self.interpretation.get('kind') != 'extraction', *SCHEDULED_ONLY)
            return due.DueInvocationGateway(runtime, self.context, reference['id']).resolve_invocation(kind, reference)
        refuse(kind != self.interpretation['kind'] or source not in ('owner_message', 'signoff_response'),
               'owner_input_required', 'This invocation is not an admitted owner request')
        request, place, encoded = _requested(runtime, self.context, kind, reference, self.interpretation,
                                             self.response_interpretation)
        with runtime.database.read() as uow:
            agent = current_overseer(runtime, self.context, uow, capability=MANAGE)[0].principal_id
            session = store.live_session(uow.connection, agent)
            profile = store.active_profile(uow.connection, agent, runtime.paths)
            owner = one(uow, 'SELECT desired_state FROM native_session_owners WHERE agent_id=?', agent)
            saved = _recorded(uow, place)
        refuse(saved is None or json.loads(saved[0]) != json.loads(encoded),
               'owner_input_required', 'The exact interpretation has not been recorded')
        refuse(session is None or profile is None or native is None
               or owner is not None and owner['desired_state'] in ('paused', 'stopped'),
               'owner_input_required', 'The continuing Overseer conversation is offline')
        status = native.session_view(profile, session)
        refuse(not status['can_send'] or status['conversation_id'] != request['conversation_id']
               or status['binding']['binding_id'] != session['id'],
               'owner_input_required', 'The continuing Overseer conversation is offline or changed')
        key = (f'signoff-response:{reference["id"]}:{reference["revision"]}:{kind}' if source == 'signoff_response'
               else f'owner-message:{reference["id"]}:{kind}')
        return {'invocation_key': key, 'reference': reference, 'allowed_kinds': [kind], 'origin': 'owner',
                'executor': {'actor_id': agent, 'actor_kind': 'agent'}, 'arguments': self.interpretation['arguments'],
                **request}


def start_from_owner(runtime, context, kind, invocation, interpretation, operation_id, response_interpretation=None):
    refuse(not isinstance(interpretation, dict) or set(interpretation) != {'kind', 'arguments', 'rationale'}
           or interpretation['kind'] != kind or kind not in ('extraction', 'review', 'application')
           or not isinstance(interpretation['arguments'], dict) or not is_rationale(interpretation['rationale']),
           'validation_error', 'A bounded interpretation of the requested workflow is required')
    refuse(not isinstance(invocation, dict) or set(invocation) != {'reference'}
           or not isinstance(invocation['reference'], dict),
           'validation_error', 'A canonical invocation reference is required')
    ref = invocation['reference']
    refuse(set(ref) != {'provider', 'kind', 'id', 'revision'} or ref['provider'] != 'qorqut'
           or ref['kind'] not in ('owner_message', 'signoff_response', due.REFERENCE_KIND),
           'validation_error', 'A canonical owner request reference is required')
    if ref['kind'] == due.REFERENCE_KIND:
        refuse(kind != 'extraction' or response_interpretation is not None, *SCHEDULED_ONLY)
        return due.admit_due_extraction(runtime, context, invocation, interpretation, operation_id)
    answered = ref['kind'] == 'signoff_response'
    refuse(not answered and response_interpretation is not None,
           'validation_error', 'Response interpretation applies only to a Signoff answer')
    _, place, encoded = _requested(runtime, context, kind, ref, interpretation, response_interpretation)
    with writing(runtime, 'overseer.workflow-interpretation' if answered else 'overseer.invocation') as uow:
        current_overseer(runtime, context, uow, capability=MANAGE)
        saved = _recorded(uow, place)
        if saved is None:
            uow.connection.execute(f'INSERT INTO {place[0]} VALUES (?, ?, ?)', (*place[2], encoded))
        elif saved[0] != encoded:
            raise DomainError('operation_conflict', f'The {"answer" if answered else "owner request"} '
                                                    'already has a different interpretation')
    gateway = InvocationGateway(runtime, context, interpretation, response_interpretation)
    return runtime.agentic_layer.overseer.start_run(kind, invocation, operation_id=operation_id, gateway=gateway,
                                                    arguments=interpretation['arguments'])
