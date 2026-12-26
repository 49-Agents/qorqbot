import json

from qorqut.management.identity import installation_owner
from qorqut.native_chat import store
from qorqut_agentic.overseer.views import Views

from .common import one, refuse

WORKFLOWS = {'extraction': 'overseer/extract', 'review': 'overseer/review', 'application': 'overseer/apply'}
RUNTIMES = {'codex': 'codex', 'claude': 'claude-code'}


def owns_run(uow, admission, agent_id, *, kind=None):
    if not admission or admission.get('state') != 'linked' or admission.get('kind') not in WORKFLOWS:
        return False
    invocation = admission.get('invocation', {})
    return (kind in (None, admission['kind'])
            and invocation.get('executor') == {'actor_id': agent_id, 'actor_kind': 'agent'}
            and invocation.get('owner_principal_id') == installation_owner(uow))


def selected_session(runtime, ctx, uow):
    session = store.live_session(uow.connection, ctx.principal_id)
    refuse(session is None or ctx.inbox_session_id != session['conversation_id'], 'inbox_generation_stale',
           'The current Overseer conversation is required to continue this run')
    owner = runtime.inbox.session_owner(ctx, ctx.inbox_session_id, uow)
    registration = one(uow, 'SELECT workspace FROM machine_registrations WHERE id=?', ctx.session_registration_id)
    binding = json.loads(owner['binding_json'])
    expected = {'agent_id': ctx.principal_id, 'registration_id': ctx.session_registration_id,
                'session_id': session['conversation_id'], 'runtime': RUNTIMES.get(session['provider'])}
    refuse(owner['desired_state'] != 'running' or registration is None
           or binding.get('workspace') != registration['workspace']
           or any(binding.get(key) != value for key, value in expected.items()),
           'inbox_generation_stale', 'The selected Overseer native binding is unavailable')
    return session


def require_run(runtime, ctx, uow, run_id, *, kind=None, active=False):
    refuse(not isinstance(run_id, str) or not run_id, 'owner_input_required', 'An admitted Overseer run is required')
    admission = Views(runtime.agentic_layer).get_admitted_run(run_id)
    refuse(not owns_run(uow, admission, ctx.principal_id, kind=kind),
           'owner_input_required', 'The run is not admitted for this Overseer')
    session = selected_session(runtime, ctx, uow)
    run = runtime.agentic_layer.workflows.get(run_id)['run']
    refuse(run['workflow_ref'] != WORKFLOWS[admission['kind']]
           or active and run['state'] not in ('running', 'waiting_arguments'),
           'invalid_transition', 'The admitted Overseer workflow is unavailable or not running')
    return admission, session
