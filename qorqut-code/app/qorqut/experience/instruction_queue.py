"""Translate a committed owner Signoff into an accepted Overseer change, without starting a run."""
from qorqut_operations.contracts import DomainError
from qorqut.overseer.inputs import canonical_response
from .instructions import key


class ApprovedReview:
    """Only the exact, unconditional decision on this recorded review can enter the queue."""

    def __init__(self, uow, signoff, binding):
        self.uow, self.signoff, self.binding = uow, signoff, binding

    def resolve_response(self, binding, reference):
        if binding != self.binding or self.signoff['decision_json'].get('message_id'):
            raise DomainError('stale_revision', 'Expected the original unconditional approval')
        return canonical_response(self.uow, self.signoff, binding, reference, None)


def enqueue(uow, layer, signoff, subject):
    # Stable identities and operation IDs also cover a retry after only the portable store committed.
    overseer = layer.overseer
    sid = signoff['id']
    proposal, delta = key(sid, 'proposal'), key(sid, 'delta')
    namespace = {'kind': 'global', 'project_id': None}
    request = {'provider': 'qorqut_signoff', 'signoff_id': sid, 'proposal_revision': signoff['proposal_revision'],
               'payload_hash': signoff['payload_hash']}
    binding = {'schema_version': 1, 'id': key(sid, 'review'), 'run_id': key(sid, 'intake'),
               'purpose': 'review', 'owner_scope': namespace, 'request_key': signoff['request_key'],
               'request_ref': request, 'choice_actions': {'approve': 'accept', 'reject': 'reject'},
               'targets': {'delta_id': delta, 'delta_revision': 1, 'application_id': None, 'plan_revision': None}}
    gateway = ApprovedReview(uow, signoff, binding)
    reference = {**request, 'status_revision': signoff['status_revision']}
    answer = gateway.resolve_response(binding, reference)
    if answer['selected_choice_ids'] != ['approve']:
        raise DomainError('invalid_transition', 'Only an approved change may enter the application queue')
    form = signoff['preview_json']['input']
    direct = 'scope_hint' in subject
    location = subject['scope_hint'] if direct else subject['target_name']
    scope = {'description': location, 'project_ids': [], 'work_types': [], 'workflow_refs': [],
             'conditions': [], 'exceptions': []}
    source = {'provider': 'operations', 'kind': 'signoff_response', 'record_id': sid, 'revision': str(reference['status_revision']),
              'content_hash': request['payload_hash'], 'origin_event_id': sid, 'episode_id': None,
              'actor_id': answer['owner_principal_id'], 'actor_kind': 'human', 'occurred_at': answer['answered_at'],
              'locator': {'signoff_id': sid}, 'scope': scope, 'namespace': namespace, 'availability': 'available',
              'provenance': {'producer_id': answer['owner_principal_id'], 'original_refs': [], 'overseer_origin': False}}
    change = form['explanation'] if direct else subject['change']
    common = {'schema_version': 1, 'summary': form['title'], 'change_direction': change, 'scope': scope,
              'target_refs': [] if direct else [location],
              'created_at': answer['answered_at'], 'created_by': signoff['proposer_principal_id']}
    overseer.proposals.record({**common, 'id': proposal, 'extraction_run_id': binding['run_id'],
        'observed_fact': 'Owner approved this change in Signoff ' + sid, 'interpretation': change,
        'origin_type': 'direct_instruction' if direct else 'decision',
        'sources': [{'ref': source, 'role': 'supporting'}]}, key(sid, 'record'))
    overseer.deltas.create({**common, 'delta_id': delta, 'revision': 1, 'proposal_ids': [proposal],
        'uncertainties': [], 'ranking_reason': 'Owner approval',
        'support_summary': {'proposal_count': 1, 'event_count': 1, 'episode_count': 0,
                            'event_refs': [sid], 'episode_refs': []}}, key(sid, 'create'))
    overseer.inputs.bind(binding, key(sid, 'bind'))
    result = overseer.apply_owner_response(binding['id'], {'reference': reference, 'interpretation': None},
                                           operation_id=key(sid, 'accept'), gateway=gateway)
    if result['status'] != 'applied' or result['action'] != 'accept':
        raise DomainError('invalid_transition', 'The owner response did not accept this change')
    return {'instance_id': layer.instance_id, 'application_id': result['application_id'],
            'delta_id': delta, 'accepted_revision': 1}
