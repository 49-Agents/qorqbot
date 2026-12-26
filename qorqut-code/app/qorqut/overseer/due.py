import base64
from functools import partial
import json

from qorqut.agents.global_scope import active_role_holder
from qorqut.agents.roles import LEARNING_APPLIER_ROLE
from qorqut.native_chat import store
from qorqut_operations.application.plans import UUID, PlanBuilder, apply_records, schema
from qorqut_operations.background.programs import Program, ProgramResult
from qorqut_operations.contracts import DomainError, canonical_bytes, canonical_hash, new_id, plain, utc_now
from qorqut_operations.storage.repositories import decode_row

from .authority import current_overseer
from .common import MANAGE, check_selection, is_rationale, is_uuid, one, refuse, writing

PROGRAM = 'overseer.extraction_due'
OUTPUT = 'overseer_due_record'
TABLES = ('overseer_due_occurrences', 'overseer_due_requests', 'overseer_due_request_occurrences')
REFERENCE_KIND = 'extraction_due'
EVENT = 'overseer_extraction_due'
MAX_RECONCILE = 100
MAX_OCCURRENCE_REFS = 100
ARGUMENTS = schema({'agent_id': UUID, 'conversation_id': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                    'selection': {'type': ['object', 'null']}}, ('agent_id', 'conversation_id'))
# Walks the occurrences by age and probes jobs by key; joining from the jobs side would visit every succeeded job.
UNASSIGNED_OCCURRENCES = (
    'SELECT o.* FROM overseer_due_occurrences o '
    'WHERE NOT EXISTS (SELECT 1 FROM overseer_due_request_occurrences m WHERE m.occurrence_id=o.id) '
    "AND EXISTS (SELECT 1 FROM jobs j WHERE j.id=o.job_id AND j.state='succeeded') "
    'ORDER BY o.created_at,o.id LIMIT ?')


def _canonical(value):
    return canonical_bytes(value).decode()


def reference(row):
    return {'provider': 'qorqut', 'kind': REFERENCE_KIND, 'id': row['id'], 'revision': row['source_hash']}


def _is_reference(value):
    return (isinstance(value, dict) and set(value) == {'provider', 'kind', 'id', 'revision'}
            and value['provider'] == 'qorqut' and value['kind'] == REFERENCE_KIND)


def _target(row):
    return {'agent_id': row['target_agent_id'], 'conversation_id': row['target_conversation_id']}


def validate_arguments(arguments):
    refuse(not isinstance(arguments, dict) or set(arguments) - set(ARGUMENTS['properties']), 'validation_error',
           'Scheduled extraction accepts agent_id, conversation_id and optional selection')
    agent_id, conversation = arguments.get('agent_id'), arguments.get('conversation_id')
    refuse(not is_uuid(agent_id), 'validation_error', 'Scheduled extraction requires the registered agent UUID')
    refuse(not isinstance(conversation, str) or not 1 <= len(conversation) <= 200,
           'validation_error', 'Scheduled extraction requires the saved conversation identity')
    selection = arguments.get('selection')
    if selection is not None:
        check_selection(selection, dict)
    return {'agent_id': agent_id, 'conversation_id': conversation, **_extraction_arguments(arguments)}


def _extraction_arguments(arguments):
    selection = arguments.get('selection')
    return {} if selection is None else {'selection': plain(selection)}


def _run(runtime, control, arguments):
    arguments = validate_arguments(arguments)
    with control.service.database.read() as uow:
        values = occurrence_values(runtime, control.job, arguments, uow)
    return ProgramResult(outputs=({'operation': OUTPUT, 'arguments': arguments},), data={
        key: values[key] for key in ('routine_run_id', 'job_id', 'scheduled_slot', 'missed_count')})


def register_program(runtime, programs):
    programs.register(Program(
        PROGRAM, 1, ARGUMENTS, partial(_run, runtime), permissions={OUTPUT: 'allow'}, outputs=(OUTPUT,),
        resource_types=TABLES, scope_kinds=('global',), global_capabilities=(MANAGE,), timeout_seconds=120))


def occurrence_values(runtime, job, arguments, uow):
    arguments = validate_arguments(arguments)
    digest = runtime.programs.require(PROGRAM, available=False).definition['digest']
    definition = job['definition_ref_json'] or {}
    refuse(definition.get('digest') != digest,
           'policy_denied', 'The scheduled program definition changed before recording its occurrence')
    refuse(job['project_id'] is not None or definition.get('scope') != 'global',
           'forbidden', 'Scheduled extraction is a Global/root program')
    refuse(definition.get('trigger') != 'schedule',
           'forbidden', 'Only a scheduled occurrence can record a due extraction request')
    run_id, routine_id = definition.get('routine_run_id'), definition.get('routine_id')
    refuse(not isinstance(run_id, str) or not isinstance(routine_id, str),
           'invalid_job', 'A scheduled occurrence requires its linked routine run')
    authority = getattr(runtime, 'authority', None)
    refuse(authority is None or authority.worker_id(PROGRAM, uow) != job['principal_id'],
           'policy_denied', 'Scheduled extraction requires its registered system worker')
    authority.require_worker(job['principal_id'], None, uow)
    run = uow.repository('routine_runs', project_id=None).get(run_id, required=True)
    refuse((run['namespace'], run['routine_id'], run['trigger'], run['project_id'])
           != ('global', routine_id, 'schedule', None),
           'invalid_job', 'The linked routine run is not this Global scheduled occurrence')
    routine = uow.repository('routines', project_id=None).get({'namespace': 'global', 'id': routine_id}, required=True)
    refuse((routine['job_kind'], routine['target'], routine['scope']) != (PROGRAM, 'root', 'global'),
           'forbidden', 'The routine no longer registers this Global program for the root target')
    refuse(routine['metadata_json'].get('retired'), 'forbidden', 'The routine is retired')
    refuse(plain(routine['arguments_json']) != arguments,
           'invalid_job', 'The scheduled job arguments differ from the current routine definition')
    slot = one(uow, "SELECT * FROM routine_slots WHERE namespace=? AND routine_id=? AND target_namespace='global'",
               'global', routine_id)
    refuse(slot is None, 'invalid_job', 'The scheduled occurrence has no durable slot evidence')
    state = json.loads(slot['state_json'])
    refuse(state.get('job_id') != job['id'], 'invalid_job', 'The durable slot does not belong to this scheduled job')
    missed = state.get('missed', 0)
    refuse(type(missed) is not int or missed < 0, 'invalid_job', 'The durable slot holds no bounded missed-slot report')
    refuse(slot['slot'] is None or run['slot'] is None,
           'invalid_job', 'A scheduled occurrence requires its scheduled slot')
    revision = definition.get('routine_revision')
    if not revision:
        schedule = one(uow, 'SELECT revision FROM schedules WHERE id=?', routine_id)
        revision = schedule[0] if schedule else 1
    return {'routine_run_id': run_id, 'job_id': job['id'], 'program': PROGRAM, 'program_digest': digest,
            'routine_namespace': 'global', 'routine_id': routine_id, 'routine_revision': revision,
            'scheduled_slot': run['slot'], 'missed_count': missed, 'missed_capped': int(bool(state.get('missed_capped'))),
            'target_agent_id': arguments['agent_id'], 'target_conversation_id': arguments['conversation_id'],
            'extraction_arguments_json': _extraction_arguments(arguments), 'created_at': utc_now(),
            'blocked_reason': None, 'blocked_at': None}


class DueRecord:
    def __init__(self, runtime):
        self.runtime = runtime

    def prepare(self, ctx, args, options, uow):
        refuse(ctx.job_id is None or ctx.principal_kind != 'system' or ctx.source != 'worker',
               'forbidden', 'A due record is derived only from its own internal scheduled job')
        job = uow.repository('jobs', project_id=ctx.project_id).get(ctx.job_id, required=True)
        values = occurrence_values(self.runtime, job, args, uow)
        builder = PlanBuilder(ctx, OUTPUT, args, 'Record a scheduled Overseer extraction due request')
        existing = one(uow, 'SELECT * FROM overseer_due_occurrences WHERE routine_run_id=? OR job_id=?',
                       values['routine_run_id'], values['job_id'])
        if existing is None:
            values['id'] = new_id()
            builder.record('overseer_due_occurrences', values['id'], None, values)
        else:
            frozen = decode_row(existing)
            refuse(any(frozen.get(key) != value for key, value in values.items() if key != 'created_at'),
                   'operation_conflict', 'The due occurrence was already recorded with different content')
        return builder.build()

    def apply(self, ctx, plan, uow):
        changed = apply_records(ctx, plan, uow)
        row = changed[0] if changed else one(uow, 'SELECT * FROM overseer_due_occurrences WHERE job_id=?', ctx.job_id)
        refuse(row is None, 'invalid_plan', 'The due occurrence was not recorded')
        return {'schema_version': 1, 'occurrence': {key: row[key] for key in (
            'id', 'routine_run_id', 'job_id', 'program', 'program_digest', 'routine_namespace', 'routine_id',
            'routine_revision', 'scheduled_slot', 'missed_count', 'missed_capped', 'target_agent_id',
            'target_conversation_id', 'extraction_arguments_json', 'created_at')}}


# The _*_block functions return the one reason code that applies now, or None.
def _routine_block(runtime, uow, occurrence):
    program = runtime.programs.get(PROGRAM)
    if program is None or program.get('unavailable_reason'):
        return 'program_unavailable'
    if occurrence['program_digest'] != program['digest']:
        return 'program_changed'
    job = one(uow, 'SELECT state FROM jobs WHERE id=?', occurrence['job_id'])
    if job is None or job['state'] != 'succeeded':
        return 'occurrence_job_incomplete'
    run = one(uow, 'SELECT namespace,routine_id FROM routine_runs WHERE id=?', occurrence['routine_run_id'])
    if run is None or tuple(run) != ('global', occurrence['routine_id']):
        return 'routine_run_unavailable'
    routine = one(uow, 'SELECT r.*, s.status AS schedule_status FROM routines r JOIN schedules s ON s.id = r.id '
                       "WHERE r.namespace='global' AND r.id=?", occurrence['routine_id'])
    if routine is None or routine['schedule_status'] == 'ended' or json.loads(routine['metadata_json']).get('retired'):
        return 'routine_unavailable'
    if routine['schedule_status'] != 'active':
        return 'routine_inactive'
    if (routine['job_kind'], routine['target'], routine['scope']) != (PROGRAM, 'root', 'global'):
        return 'routine_changed'
    arguments = json.loads(routine['arguments_json'])
    if (_extraction_arguments(arguments) != json.loads(occurrence['extraction_arguments_json'])
            or {key: arguments.get(key) for key in ('agent_id', 'conversation_id')} != _target(occurrence)):
        return 'routine_arguments_changed'


def _target_block(uow, agent_id, conversation_id, *paths):
    if active_role_holder(uow.connection, LEARNING_APPLIER_ROLE) != agent_id:
        return 'target_role_changed'
    profile = store.active_profile(uow.connection, agent_id, *paths)
    if profile is None:
        return 'target_profile_inactive'
    if MANAGE not in ((json.loads(profile['profile_json']).get('scope') or {}).get('global_capabilities') or ()):
        return 'target_capability_missing'
    session = store.latest_session(uow.connection, agent_id)
    if session is None or session['conversation_id'] != conversation_id:
        return 'target_conversation_changed'


def _is_paused(uow, agent_id):
    owner = one(uow, 'SELECT desired_state FROM native_session_owners WHERE agent_id=?', agent_id)
    return owner is not None and owner['desired_state'] in ('paused', 'stopped')


def _chat_status(runtime, native_chat, uow, agent_id, session):
    profile = store.active_profile(uow.connection, agent_id, runtime.paths)
    if native_chat is None or session is None or profile is None:
        return {}
    try:
        return native_chat.session_view(profile, session)
    except DomainError:
        return {}


def _live_block(runtime, uow, row):
    agent_id, conversation = row['target_agent_id'], row['target_conversation_id']
    reason = _target_block(uow, agent_id, conversation, runtime.paths)
    if reason is not None:
        return reason
    if _is_paused(uow, agent_id):
        return 'conversation_paused'
    session = store.live_session(uow.connection, agent_id)
    status = _chat_status(runtime, runtime.native_chat, uow, agent_id, session)
    if (not status.get('can_send') or status.get('conversation_id') != conversation
            or (status.get('binding') or {}).get('binding_id') != session['id']):
        return 'conversation_offline'


def _set_block(uow, occurrence_id, reason, at=None):
    uow.repository('overseer_due_occurrences').update(occurrence_id, {'blocked_reason': reason, 'blocked_at': at})


def _new_request(runtime, uow, occurrence, key, arguments, now):
    request_id = new_id()
    source = {
        'schema_version': 1, 'request_id': request_id,
        'occurrence': {
            **{name: occurrence[name] for name in (
                'id', 'job_id', 'routine_run_id', 'program', 'program_digest', 'missed_count')},
            'routine': {'namespace': 'global', 'id': occurrence['routine_id'], 'revision': occurrence['routine_revision']},
            'slot': occurrence['scheduled_slot'], 'missed_capped': bool(occurrence['missed_capped'])},
        'target': _target(occurrence), 'extraction_arguments': arguments}
    agent_id = occurrence['target_agent_id']
    row = {'id': request_id, 'source_hash': canonical_hash(source)}
    uow.connection.execute(
        'INSERT INTO overseer_due_requests(id,coalescing_key,source_json,source_hash,target_agent_id,'
        "target_conversation_id,state,first_occurrence_id,created_at,updated_at) VALUES(?,?,?,?,?,?,'pending',?,?,?)",
        (request_id, key, _canonical(source), row['source_hash'], agent_id, occurrence['target_conversation_id'],
         occurrence['id'], now, now))
    summary = runtime.resolver.require_agentic_view().runtime_instructions().render('overseer-extraction-due')
    event_id = uow.connection.execute(
        'INSERT INTO inbox_events(project_id,source_type,source_id,source_revision,actor_id,event_type,summary,'
        'visibility_json,created_at) VALUES(NULL,?,?,1,NULL,?,?,?,?)',
        (EVENT, request_id, EVENT, summary, _canonical({'reference': reference(row), 'target': _target(occurrence)}),
         now)).lastrowid
    uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id,required) VALUES(?,?,1)', (agent_id, event_id))
    return request_id


def reconcile(runtime, uow):
    """Runs in the caller's write unit, so a request and its inbox event commit together."""
    now = utc_now()
    summary = {'schema_version': 1, 'assigned': 0, 'blocked': 0, 'requests': 0, 'reasons': {}}
    for occurrence in uow.connection.execute(UNASSIGNED_OCCURRENCES, (MAX_RECONCILE,)).fetchall():
        reason = _routine_block(runtime, uow, occurrence) or _target_block(
            uow, occurrence['target_agent_id'], occurrence['target_conversation_id'], runtime.paths)
        if reason is not None:
            summary['blocked'] += 1
            summary['reasons'][reason] = summary['reasons'].get(reason, 0) + 1
            if occurrence['blocked_reason'] != reason:
                _set_block(uow, occurrence['id'], reason, now)
            continue
        arguments = json.loads(occurrence['extraction_arguments_json'])
        key = canonical_hash({
            'schema_version': 1, 'routine_namespace': 'global', 'routine_id': occurrence['routine_id'],
            'program_digest': occurrence['program_digest'], 'target': _target(occurrence),
            'extraction_arguments': arguments})
        pending = one(uow, "SELECT id FROM overseer_due_requests WHERE coalescing_key=? AND state='pending'", key)
        if pending is None:
            request_id = _new_request(runtime, uow, occurrence, key, arguments, now)
            summary['requests'] += 1
        else:
            request_id = pending['id']
        uow.connection.execute('INSERT INTO overseer_due_request_occurrences(request_id,occurrence_id,created_at) '
                               'VALUES(?,?,?)', (request_id, occurrence['id'], now))
        if occurrence['blocked_reason'] is not None:
            _set_block(uow, occurrence['id'], None)
        summary['assigned'] += 1
    return summary


_MEMBERS = ('FROM overseer_due_occurrences o JOIN overseer_due_request_occurrences m ON m.occurrence_id=o.id '
            'WHERE m.request_id=?')


def _eligibility(runtime, uow, row, source, session):
    def blocked(reason, listed=False):
        if not listed:
            return {'eligible': False, 'reason': reason}
        found = uow.connection.execute(f'SELECT o.id,o.blocked_reason AS reason {_MEMBERS} AND o.blocked_reason '
                                       'IS NOT NULL ORDER BY o.created_at,o.id LIMIT 20', (row['id'],))
        return {'eligible': False, 'reason': reason, 'blocked_occurrences': [dict(item) for item in found]}
    if row['state'] != 'pending':
        return blocked('linked' if row['state'] == 'linked' else 'admission_reserved')
    first = source['occurrence']
    reason = _routine_block(runtime, uow, {
        **first, 'routine_id': first['routine']['id'], 'target_agent_id': row['target_agent_id'],
        'target_conversation_id': row['target_conversation_id'],
        'extraction_arguments_json': json.dumps(source['extraction_arguments'])})
    if reason:
        return blocked(reason, True)
    if _is_paused(uow, row['target_agent_id']):
        return blocked('conversation_paused', True)
    if session is None or session['conversation_id'] != row['target_conversation_id']:
        return blocked('target_conversation_changed', True)
    # A read reports a host without native chat as offline; an admission fails on it.
    native_chat = getattr(runtime, 'native_chat', None)
    if not _chat_status(runtime, native_chat, uow, row['target_agent_id'], session).get('can_send'):
        return blocked('conversation_offline')
    return {'eligible': True, 'reason': None}


def _occurrence_view(row):
    return {'routine': {'namespace': row['routine_namespace'], 'id': row['routine_id'], 'revision': row['routine_revision']},
            'slot': row['scheduled_slot'], 'missed_capped': bool(row['missed_capped']),
            **{key: row[key] for key in ('id', 'job_id', 'routine_run_id', 'missed_count', 'created_at', 'blocked_reason')}}


def _view(runtime, uow, row, session, limit=20):
    found = uow.connection.execute(f'SELECT o.* {_MEMBERS} ORDER BY o.created_at,o.id LIMIT ?',
                                   (row['id'], limit + 1)).fetchall()
    count, missed, capped = one(uow, 'SELECT COUNT(*),COALESCE(SUM(o.missed_count),0),COALESCE(MAX(o.missed_capped),0) '
                                + _MEMBERS, row['id'])
    first = one(uow, 'SELECT * FROM overseer_due_occurrences WHERE id=?', row['first_occurrence_id'])
    source = json.loads(row['source_json'])
    return {'schema_version': 1, 'reference': reference(row), 'id': row['id'], 'state': row['state'],
            'target': _target(row), 'extraction_arguments': source['extraction_arguments'],
            'first_occurrence': _occurrence_view(first) if first is not None else None,
            'occurrences': [_occurrence_view(item) for item in found[:limit]], 'occurrence_count': count,
            'occurrences_truncated': len(found) > limit,
            'missed_slots': {'recorded': missed, 'capped': bool(capped),
                             'statement': 'The routine scheduler reported this many missed slots; occurrences are '
                                          'coalesced into one pending request, not one per slot.'},
            'linked_run_id': row['linked_run_id'], 'eligibility': _eligibility(runtime, uow, row, source, session),
            'created_at': row['created_at']}


def list_requests(runtime, ctx, uow, *, limit=20, cursor=None):
    session = store.latest_session(uow.connection, ctx.principal_id)
    if session is None:
        return {'schema_version': 1, 'items': [], 'next_cursor': None, 'complete': True,
                'availability': 'unavailable', 'gaps': [{'code': 'conversation_unavailable'}]}
    target = ctx.principal_id, session['conversation_id']
    binding = canonical_hash({'operation': 'overseer_due_list', 'agent_id': target[0], 'conversation_id': target[1]})
    after = ()
    if cursor:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(cursor.encode('ascii')))
            if decoded.get('binding') != binding or not isinstance(decoded.get('after'), list):
                raise ValueError
            after = decoded['after']
        except (ValueError, TypeError, AttributeError):
            raise DomainError('validation_error', 'Invalid or differently scoped due-request cursor') from None
    found = uow.connection.execute(
        "SELECT * FROM overseer_due_requests WHERE target_agent_id=? AND target_conversation_id=? "
        "AND state IN ('pending','reserved')" + (' AND (created_at,id)<(?,?)' if cursor else '')
        + ' ORDER BY created_at DESC,id DESC LIMIT ?', (*target, *after, limit + 1)).fetchall()
    more, found = len(found) > limit, found[:limit]
    following = _canonical({'binding': binding, 'after': [found[-1]['created_at'], found[-1]['id']]}) if more else None
    return {'schema_version': 1, 'items': [_view(runtime, uow, row, session) for row in found],
            'next_cursor': base64.urlsafe_b64encode(following.encode()).decode() if more else None,
            'complete': not more, 'availability': 'available', 'gaps': []}


def get_request(runtime, ctx, uow, reference_value):
    refuse(not _is_reference(reference_value),
           'validation_error', 'overseer_due_get requires an exact extraction_due reference')
    row = one(uow, 'SELECT * FROM overseer_due_requests WHERE id=?', reference_value['id'])
    refuse(row is None, 'not_found', 'The due request does not exist')
    session = store.latest_session(uow.connection, ctx.principal_id)
    refuse(row['target_agent_id'] != ctx.principal_id or session is None
           or row['target_conversation_id'] != session['conversation_id'],
           'forbidden', 'The due request targets another agent or conversation')
    refuse(reference(row) != reference_value, 'stale_revision', 'The due request reference changed')
    return _view(runtime, uow, row, session, MAX_OCCURRENCE_REFS)


def request_visible(app, ctx, request_id, uow):
    """For the inbox reader, which is no tool call: the full registration is checked only when the tool runs."""
    row = one(uow, 'SELECT * FROM overseer_due_requests WHERE id=?', request_id)
    if (row is None or ctx.principal_id != row['target_agent_id'] or ctx.project_id is not None
            or _target_block(uow, ctx.principal_id, row['target_conversation_id']) is not None):
        return False
    descriptor = app.registry.get('overseer_due_get')
    try:
        return descriptor is not None and app.policy.resolve(ctx, descriptor, (), uow).mode == 'allow'
    except DomainError:
        return False


def request_reference(app, ctx, request_id, uow):
    if request_visible(app, ctx, request_id, uow):
        return reference(one(uow, 'SELECT id,source_hash FROM overseer_due_requests WHERE id=?', request_id))


def _interpreted(interpretation, row):
    refuse(not isinstance(interpretation, dict) or set(interpretation) != {'kind', 'arguments', 'rationale'}
           or interpretation['kind'] != 'extraction',
           'validation_error', 'A scheduled extraction admits an extraction interpretation only')
    refuse(not isinstance(interpretation['arguments'], dict)
           or plain(interpretation['arguments']) != json.loads(row['source_json'])['extraction_arguments'],
           'owner_input_required', 'The admitted arguments differ from the saved due request')
    refuse(not is_rationale(interpretation['rationale']),
           'validation_error', 'A bounded 1-50 word rationale is required')
    return plain(interpretation)


def _request(uow, request_id):
    row = one(uow, 'SELECT * FROM overseer_due_requests WHERE id=?', request_id)
    refuse(row is None, 'owner_input_required', 'The due extraction request does not exist')
    return row


def _referenced(runtime, context, uow, ref):
    ctx, _ = current_overseer(runtime, context, uow, capability=MANAGE)
    row = _request(uow, ref['id'])
    refuse(row['target_agent_id'] != ctx.principal_id,
           'forbidden', 'The due request targets another Overseer identity')
    refuse(reference(row) != ref, 'stale_revision', 'The due request reference or source hash changed')
    return row


def _occurrences(uow, request_id):
    """In id order; a member whose occurrence is gone has only nulls."""
    return uow.connection.execute(
        'SELECT o.* FROM overseer_due_request_occurrences m LEFT JOIN overseer_due_occurrences o ON o.id=m.occurrence_id '
        'WHERE m.request_id=? ORDER BY m.occurrence_id', (request_id,)).fetchall()


def _traced(runtime, uow, row):
    found = _occurrences(uow, row['id'])
    refuse(not found, 'owner_input_required', 'The due request has no recorded occurrence')
    for occurrence in found:
        refuse(occurrence['id'] is None, 'owner_input_required', 'A recorded due occurrence is unavailable')
        reason = _routine_block(runtime, uow, occurrence)
        refuse(reason is not None, 'owner_input_required', f'The scheduled extraction authority changed: {reason}')
        refuse(_target(occurrence) != _target(row),
               'owner_input_required', 'The due occurrence targets another agent or conversation')
    return found


def _precheck(runtime, context, ref, interpretation):
    with runtime.database.read() as uow:
        row = _referenced(runtime, context, uow, ref)
        _interpreted(interpretation, row)
        blocked = [(occurrence['id'], reason) for occurrence in _occurrences(uow, row['id'])
                   if occurrence['id'] is not None and (reason := _routine_block(runtime, uow, occurrence)) is not None]
        offline = _live_block(runtime, uow, row) if row['state'] == 'pending' else None
    if blocked:
        with writing(runtime, 'overseer.due-blocked') as uow:
            for occurrence_id, reason in blocked:
                _set_block(uow, occurrence_id, reason, utc_now())
        raise DomainError('owner_input_required', 'The scheduled extraction authority changed: ' + blocked[0][1])
    refuse(offline is not None, 'owner_input_required', f'The scheduled extraction cannot start: {offline}')


def _reserve(runtime, context, ref, interpretation):
    with writing(runtime, 'overseer.due-admission') as uow:
        row = _referenced(runtime, context, uow, ref)
        interpretation = _interpreted(interpretation, row)
        occurrences = _traced(runtime, uow, row)
        fixed = {'reference': ref, 'interpretation': interpretation,
                 'occurrence_ids': [occurrence['id'] for occurrence in occurrences]}
        if row['state'] != 'pending':
            saved = json.loads(row['admission_json'])
            refuse(any(saved.get(key) != value for key, value in fixed.items()),
                   'operation_conflict', 'The due request already has a different admission')
            return row
        for occurrence in occurrences:
            if occurrence['blocked_reason'] is not None:
                _set_block(uow, occurrence['id'], None)
        admission = {'schema_version': 1, 'request_id': row['id'], **fixed, 'target': _target(row), 'frozen_at': utc_now()}
        uow.repository('overseer_due_requests').update(row['id'], {
            'state': 'reserved', 'admission_json': _canonical(admission), 'admission_hash': canonical_hash(admission)})
        return _request(uow, row['id'])


class DueInvocationGateway:
    def __init__(self, runtime, context, request_id):
        self.runtime, self.context, self.request_id = runtime, context, request_id

    def resolve_invocation(self, kind, reference_value):
        refuse(kind != 'extraction' or not isinstance(reference_value, dict) or reference_value.get('provider') != 'qorqut'
               or reference_value.get('kind') != REFERENCE_KIND,
               'owner_input_required', 'This invocation is not an admitted scheduled extraction')
        with self.runtime.database.read() as uow:
            ctx, _ = current_overseer(self.runtime, self.context, uow, capability=MANAGE)
            row = _request(uow, self.request_id)
            refuse(row['target_agent_id'] != ctx.principal_id or reference(row) != reference_value,
                   'owner_input_required', 'The due request reference is unavailable or changed')
            refuse(row['state'] not in ('reserved', 'linked') or row['admission_json'] is None,
                   'owner_input_required', 'The due request admission is not frozen')
            _traced(self.runtime, uow, row)
            _require_live(self.runtime, uow, row)
        return {'invocation_key': 'extraction-due:' + row['id'], 'reference': reference_value,
                'allowed_kinds': ['extraction'], 'origin': 'routine', 'owner_principal_id': None,
                'conversation_id': row['target_conversation_id'],
                'executor': {'actor_id': ctx.principal_id, 'actor_kind': 'agent'},
                'arguments': json.loads(row['admission_json'])['interpretation']['arguments'],
                'source_text': _canonical(json.loads(row['source_json'])), 'source_hash': row['source_hash']}


def _require_live(runtime, uow, row):
    reason = _live_block(runtime, uow, row)
    refuse(reason is not None, 'owner_input_required', f'The continuing Overseer conversation is unavailable: {reason}')


def admit_due_extraction(runtime, context, invocation, interpretation, operation_id):
    ref = invocation.get('reference') if isinstance(invocation, dict) else None
    refuse(not _is_reference(ref), 'validation_error', 'A canonical extraction_due reference is required')
    refuse(not is_uuid(ref['id']), 'validation_error', 'The due reference id must be a canonical UUID')
    _precheck(runtime, context, ref, interpretation)
    row = _reserve(runtime, context, ref, interpretation)
    linked = {'state': 'linked', 'kind': 'extraction', 'request_id': row['id'], 'reference': ref}
    if row['state'] == 'linked':
        with runtime.database.read() as uow:
            current_overseer(runtime, context, uow, capability=MANAGE)
            _require_live(runtime, uow, row)
        return {**linked, 'run_id': row['linked_run_id'], 'recovered': True}
    # A refusal from here on keeps the reservation: the run may exist already, and the same key finds it again.
    admission = json.loads(row['admission_json'])
    result = runtime.agentic_layer.overseer.start_run(
        'extraction', {'reference': ref}, operation_id=operation_id,
        gateway=DueInvocationGateway(runtime, context, row['id']), arguments=admission['interpretation']['arguments'])
    run_id = result.get('run_id')
    refuse(not isinstance(run_id, str) or not run_id, 'invalid_result', 'The extraction workflow did not link its run')
    with writing(runtime, 'overseer.due-link') as uow:
        ctx, _ = current_overseer(runtime, context, uow, capability=MANAGE)
        current = _request(uow, row['id'])
        refuse(current['target_agent_id'] != ctx.principal_id or reference(current) != ref,
               'stale_revision', 'The due request changed before its run was linked')
        if current['state'] == 'linked':
            refuse(current['linked_run_id'] != run_id, 'operation_conflict', 'The due request is linked to another run')
        else:
            refuse(current['state'] != 'reserved' or current['admission_hash'] != canonical_hash(admission),
                   'operation_conflict', 'The due request admission changed before linking')
            uow.repository('overseer_due_requests').update(current['id'], {'state': 'linked', 'linked_run_id': run_id})
    return {**linked, 'run_id': run_id, 'invocation': result.get('invocation')}
