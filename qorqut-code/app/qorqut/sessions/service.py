"""Ordubashy's on-demand sessions: their tools, and the paced pass (``Sessions.step``) that alone opens, watches and
retires them.

Every turn the manager starts ends in one update. ``turn_seen_at`` is the time up to which everything has been told;
nothing that was cut or crashed is started again by itself.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.application.plans import PlanBuilder, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import (DomainError, ExpectedTarget, FieldChange, PreparedChange, PreviewResource,
                                         Principal, StructuredPreview, new_id, plain)

from qorqut.agents.models import AgentProfile
from qorqut.agents.operations import published_role_pin
from qorqut.agents.roles import SESSION_ROLE
from qorqut.experience.access import at_global, declare, keep_outcome, take_outcome
from qorqut.managed_runtime import account_errors, session_models
from qorqut.management.identity import configured_ordubashy, installation_owner

from . import folder, grants, left, public_acts, store, task_context, turns, types, view as shown
from .schema import SESSIONS

LOG = logging.getLogger(__name__)

CAP = 8                         # sessions in a conversation at once; the rest wait as ``queued``
STEP_SECONDS = 3.0
# Characters one ``sessions_wait`` answers with: below the result size limit, so no update is cut after being marked read.
WAIT_CHARS = 32_000
NOTHING_NEW = 'Nothing new. The next report comes as a notice.'
OPEN_ATTEMPTS = 3
OPEN_BATCH = 4                  # the host manager runs at most this many starts at once
BUSY_CODES = ('open_busy', 'session_opening')   # the host manager is full: not a failure of this session
BUSY_SECONDS = 5.0
ENDED_BATCH = 20
RETRY_SECONDS = 20.0
CAPTURE_GRACE_SECONDS = 300.0   # an ended session's agent is deactivated after its capture, or this long after it ended
PENDING = ''                    # the model of a scheduled session the pass has not settled yet
SETTLE_SECONDS = 15.0           # how long the text of a turn may take to reach the captured conversation
REPLACE_SECONDS = 30.0          # how long the replacement of a full conversation may take to begin
MESSAGE_LIMIT = 8000
RUNTIMES = {'claude': 'claude-code', 'codex': 'codex'}
CRASH_LINE = 'File a to-read Signoff for the owner saying that this session crashed and what you did about it.'
NO_TEXT = 'The turn ended without a report and without a closing text.'
FAILED = 'The turn failed and its work stopped there: {error}'
CUT = ('This session was stopped in the middle of its work. Nothing goes on by itself. Check what it had already done '
       'or sent, then tell it with sessions_send what is left.')
TOO_LONG = ('This session cannot continue: its conversation is too long for its model. Start a new session for what '
            'is left.')
PICTURE = ('This session cannot continue: its model refuses a picture in the conversation ({error}). Change its model '
           'with sessions_model_set and send again, or start a new session for what is left.')
REFUSED_PICTURE = re.compile(r'\b400\b.*(\bimage|\bpicture|\bvision\b|\bonly text\b)', re.I | re.S)
BROWSER_NOTE = 'This session used the browser. Close every browser tab that is no longer needed.'
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}


def _text(limit, minimum=1):
    return {'type': 'string', 'minLength': minimum, 'maxLength': limit}


DESCRIPTIONS = {
    'sessions_start': (
        'Start a session: an on-demand agent for one piece of work. title, brief (what to do, what done looks like), '
        'type (sessions_types_list; default general), task_ids it works for, toolkits (plugin or extension ids; you '
        'can only give what you hold yourself and what allows sessions, else the start is refused; fixed for the '
        'session), model (a name of the model list in sessions_types_list, which says what a model cannot do) or '
        'client (claude or codex), effort. Or a workflow (package-id/entry-id) with its arguments: the session is one '
        'run of it, its kickoff is the brief (a brief you add is a note to it) and the workflow\'s package is added to '
        'its toolkits; missing_tools in the answer names tools its text uses that the session was not given. The '
        'session starts right away and opens when there is room (at most %d at once, the rest wait). Its updates reach '
        'you as messages; do not wait for them.' % CAP),
    'sessions_wait': (
        'Read the unread updates of your sessions (or of session_id), oldest first, and mark them read. It does not '
        'wait: the next report comes as a notice.'),
    'sessions_send': (
        'Send a message to a session (it is steered if it is working, woken if not). A cut, ended or crashed session '
        'goes on in the same conversation. One that cannot continue refuses it and says why.'),
    'sessions_model_set': (
        'Change the model and/or effort of a session. model is a name of the model list in sessions_types_list (same '
        'client as the session). takes_effect in the answer says when: a running session goes on with a model of the '
        'same provider at once; for any other its process closes after the current turn and your next sessions_send '
        'continues the same conversation on the new model.'),
    'sessions_stop': (
        'Stop a session: its conversation is closed and the session ends. One that has already ended just answers its '
        'state.'),
    'sessions_list': (
        'List sessions by state (active or all), task_id or title or brief query; task_id defaults state to all. Each '
        'shows its state now: queued, starting, running (also its background work), question, blocked, turn_ended '
        '(without a report), failed, cut (stopped in the middle of its work), cannot_continue, done, ended (stopped) '
        'or crashed; the reason; and last_activity_at.'),
    'sessions_get': (
        'Read one session: its state now (as in sessions_list), record, brief, folder and latest updates.'),
    'sessions_type_save': (
        'Save an agent type (id, title, description, instructions, toolkits, client, model, effort). It '
        'takes effect at once, with no Signoff.'),
    'sessions_types_list': 'List the agent types a session can start from, and the models with what each cannot do.',
    'session_report': (
        'Report to your manager: kind done (the work is finished; text says what was done, output is optional), '
        'question (you need an answer to go on) or blocked (you cannot go on). Then end your turn. done ends this '
        'session and its hold on its browser tabs: while a tab must stay open for a later step, report question.'),
    'public_act_check': public_acts.CHECK_DESCRIPTION,
}


def _invalid(message):
    return DomainError('validation_error', message)


def _opening():
    return DomainError('busy', 'This session is being opened; change its model once it runs', retryable=True)


def _moment(at: str) -> datetime:
    return datetime.fromisoformat(at.replace('Z', '+00:00'))


def _age(then: str | None, now: datetime) -> float:
    """Seconds since ``then``; very old when it cannot be read."""
    try:
        return (now - _moment(then)).total_seconds()
    except (AttributeError, ValueError):
        return 1e9


def _require_work(start) -> None:
    workflow = start.get('workflow')
    if not workflow and not start.get('brief'):
        raise _invalid('Give a brief, or a workflow to run')
    if start.get('arguments') and not workflow:
        raise _invalid('arguments belong to a workflow; give the workflow, or put the values in the brief')


def _task_label(connection, task_id) -> str:
    found = connection.execute('SELECT title FROM tasks WHERE id=?', (task_id,)).fetchone()
    if found is None:
        raise _invalid(f'No Task {task_id}')
    title = found['title'] if hasattr(found, 'keys') else found[0]
    return f'{task_id} · {title}' if title else task_id


def _profile(identity, title, brief, workflow, client, role, capabilities, plugins, at) -> dict:
    return {'schema_version': 2, 'agent_id': identity, 'profile_revision': 1, 'name': f'session-{identity[:8]}',
            'display_name': title[:60], 'status': 'active', 'runtime': RUNTIMES[client], 'role': role,
            'scope': {'kind': 'ecosystem', 'global_capabilities': capabilities},
            'assignment_brief': (brief or f'Workflow run: {workflow}')[:600], 'plugins': plugins,
            'tool_policy': {'overrides': {}}, 'presentation': {'icon': 'bot'}, 'created_at': at}


def _principal(identity, title, at) -> dict:
    return {'id': identity, 'kind': 'agent', 'display_name': title[:60], 'active': True, 'created_at': at}


def _row(**values) -> dict:
    unset = dict.fromkeys(('started_at', 'ended_at', 'end_reason', 'turn_seen_at', 'resume_text'))
    return {'state': 'queued', 'uses_browser': 0, **unset, **values}


def _preview(builder, kind, identity, title, fields) -> None:
    resource = PreviewResource(kind, identity, title)
    builder.resources.append(resource)
    builder.previews.append(StructuredPreview(resource, tuple(FieldChange(*field) for field in fields)))


def run_kickoff(run: dict, add: str | None, brief: str, holds: str = '') -> str:
    """The first message of a workflow session; ``brief`` is the stored BRIEF.md, ``holds`` what stands on its Tasks."""
    from qorqut.experience.runs import tagged
    from qorqut.workflow_runs.runs import heading

    lines = heading(run, add)
    lines.append('This session was started for this run alone. Call workflow_run_get to read the run and its first '
                 'step. Work the steps in order and mark each with workflow_step_done. A step handed in for review '
                 'waits for Ordubashy: end your turn and wait for his message. When every step is finished, call '
                 'workflow_run_finish with a summary and the output; that reports done and ends this session, so do '
                 'not also call session_report done. Use session_report question or blocked when you cannot go on. '
                 'Nobody but Ordubashy reads this conversation.')
    # The stored brief is the type's instructions, then "Workflow run of ...", then the note after a blank line.
    at = brief.find('Workflow run of ')
    instructions, rest = (brief[:at].strip(), brief[at:]) if at >= 0 else ('', brief)
    note = rest.partition('\n\n')[2].strip()
    if instructions:
        lines.append(f'Instructions of this kind of session:\n{instructions}')
    if note:
        lines.append(f'Note from Ordubashy:\n{note}')
    if holds:
        lines.append(holds)
    return tagged(lines)


class Sessions:
    def __init__(self, runtime, *, clock=utc_clock, monotonic=time.monotonic, cap=CAP, spawn=None,
                 step_seconds=STEP_SECONDS):
        self.runtime, self.app = runtime, runtime.application
        self.clock, self.monotonic, self.cap = clock, monotonic, cap
        self.spawn, self.step_seconds = spawn or self._thread, step_seconds
        self.lock, self.outcomes = threading.Lock(), {}
        self.opening = set()
        self.absent, self.attempts, self.paused = {}, {}, {}
        self._next, self.booted = 0.0, False
        self.acts = public_acts.PublicActs(runtime)

    def register(self):
        registry, sid = self.runtime.registry, {'session_id': IDENTITY}
        effort = {'enum': list(types.EFFORTS)}

        def tool(name, properties, required=(), **options):
            options.setdefault('exposure', frozenset({'mcp', 'dashboard'}))
            declare(registry, name, schema({'scope': {'const': 'global'}, **properties}, required),
                    description=DESCRIPTIONS[name], **options)

        def write(name, properties, required, stem, **options):
            external = getattr(self, f'{stem}_external', None)
            tool(name, properties, required, prepare=getattr(self, f'{stem}_prepare'),
                 apply=getattr(self, f'{stem}_apply'), external=external, **options)

        write('sessions_start', {
            'title': _text(120), 'brief': _text(20000), 'type': _text(40, 2),
            'task_ids': {'type': 'array', 'maxItems': 20, 'items': IDENTITY},
            'toolkits': {'type': 'array', 'maxItems': 30, 'items': IDENTITY},
            'model': {'type': 'string', 'maxLength': 100}, 'client': {'enum': list(types.CLIENTS)}, 'effort': effort,
            'arguments': {'type': 'object', 'maxProperties': 50},
            'workflow': {**_text(200, 3), 'pattern': '/',
                         'description': 'A saved workflow, package-id/entry-id: the session works its steps.'},
            'public_act': public_acts.FIELD}, ('title',), 'start')
        write('sessions_wait', sid, (), 'wait')
        write('sessions_send', {**sid, 'text': _text(20000), 'public_act': public_acts.SEND_FIELD},
              ('session_id', 'text'), 'send')
        write('sessions_model_set', {**sid, 'model': _text(100), 'effort': effort}, ('session_id',), 'model')
        write('sessions_stop', {**sid, 'reason': {'type': 'string', 'maxLength': 500}}, ('session_id',), 'stop')
        tool('sessions_list', {'state': {'enum': ['active', 'all']}, 'task_id': IDENTITY, 'query': _text(200)},
             read=self.list_read)
        tool('sessions_get', sid, ('session_id',), read=self.get_read)
        write('sessions_type_save', {'type': {'type': 'object'}}, ('type',), 'type', supports_signoff=True)
        tool('sessions_types_list', {}, read=self.types_read)
        agent = frozenset({'mcp'})
        write('session_report', {'kind': {'enum': ['done', 'question', 'blocked']}, 'text': _text(MESSAGE_LIMIT),
                                 'output': {'type': 'object'}}, ('kind', 'text'), 'report', exposure=agent)
        write('public_act_check', {}, (), 'check', exposure=agent)
        self.runtime.sessions = self
        return self

    # ----- helpers ------------------------------------------------------------------------------------------------------

    def now(self) -> str:
        return timestamp(self.clock)

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global',
                           affected_scope={'kind': 'global'})

    def manager(self, ctx, uow):
        ctx = at_global(self.app, ctx, uow)
        if ctx.principal_kind != 'agent' or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError('forbidden', 'Sessions are managed by Ordubashy')
        return ctx

    def session_of(self, ctx, uow):
        """``(context, row)`` of a session calling in person."""
        ctx = at_global(self.app, ctx, uow)
        row = store.get(uow.connection, ctx.principal_id) if ctx.principal_kind == 'agent' else None
        if row is None:
            raise DomainError('forbidden', 'This tool belongs to a session')
        return ctx, row

    def own(self, uow, ctx, session_id) -> dict:
        row = store.get(uow.connection, session_id)
        if row is None or row['manager_id'] != ctx.principal_id:
            raise DomainError('not_found', 'No session of yours has this id; sessions_list shows them')
        return row

    def keep(self, plan, outcome, slot='') -> None:
        keep_outcome(self, (plan.payload_hash, slot), outcome)

    def take(self, plan, slot=''):
        return take_outcome(self, plan.payload_hash, slot)

    def marker(self, builder, uow, key, text):
        """For a plan that changes no row of its own: it still expects a target, the session row or the caller's."""
        row = store.get(uow.connection, key)
        if row is not None:
            resource = builder.expect(ref(SESSIONS, key, None, 'global'), row)
        else:
            # By existence only: the call must not fail because the manager's row changed meanwhile.
            resource = ref('principals', builder.ctx.principal_id, None, 'global')
            builder.targets[resource] = ExpectedTarget(resource, exists=True)
        builder.policy_effect(resource, builder.operation, text)

    @property
    def paths(self):
        return self.runtime.paths

    def extension_registry(self):
        resolver = getattr(self.runtime, 'resolver', None)
        return getattr(self.runtime, 'extension_registry', None) or getattr(resolver, 'extensions', None)

    def _write(self, step):
        return self.app.database.transaction(operation=f'sessions.{step}')

    def _model(self, model=None, client=None) -> dict:
        """``model`` in the answer is the id the client is given: the entry's own name for a wrapper."""
        entry = session_models.resolve(self.paths, model, client)
        return {'name': entry['name'], 'client': entry['client'], 'model': entry.get('model') or entry['name']}

    def _write_options(self, session_id, warning, launch) -> None:
        try:
            from qorqut.managed_runtime import options
            given = {key: value for key, value in launch().items() if value is not None}
            options.write(self.paths, session_id, **given)
        except Exception:  # noqa: BLE001 - they are written again when the session opens
            LOG.warning(warning, session_id)

    def _require_room(self, connection) -> None:
        if store.count_live(connection) >= self.cap:
            raise DomainError('busy', '%d sessions are working; stop one, then send again' % self.cap)

    # ----- start --------------------------------------------------------------------------------------------------------

    def start_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        identity = str(uuid5(NAMESPACE_URL, f'session:{ctx.principal_id}:{options.idempotency_key}'))
        if store.get(uow.connection, identity) is not None:
            raise DomainError('conflict', 'This session was already started')
        selection = self.manager_selection(uow.connection, ctx.principal_id)
        made = self.compose(uow.connection, ctx.principal_id, args, identity, workflow_selection=selection)
        act = args.get('public_act')
        if act:
            made['record']['public_act'] = self.acts.named(ctx, act, uow)
            made['effects'].append('May do in the owner\'s name: ' + made['record']['public_act']['what'])
        builder = self.builder(ctx, 'sessions_start', args, f'Start a session: {args["title"]}')
        for table, operation, part in (('principals', 'insert_principal', 'principal'),
                                       ('agent_profiles', 'create_profile', 'profile'),
                                       (SESSIONS, 'insert_session', 'record')):
            target = builder.expect(ref(table, identity, None, 'global'), None)
            builder.changes.append(PreparedChange('record', target, operation, made[part]))
        row, tasks = made['row'], made['tasks']
        fields = [('task', tasks[0]) if len(tasks) == 1 else ('tasks', tasks), ('workflow', row['workflow_ref']),
                  ('type', row['type']), ('toolkits', row['toolkits_json']), ('client', row['client']),
                  ('model', row['model']), ('effort', row['effort']), ('arguments', row['arguments_json']),
                  ('public_act', (act or {}).get('what')), ('brief', args.get('brief') or '')]
        _preview(builder, 'session', 'new', 'Session', [(name, None, value) for name, value in fields if value])
        builder.effects.extend(made['effects'])
        builder.effects.append('The session opens when there is room (at most %d at once).' % self.cap)
        return builder.build()

    def manager_selection(self, connection, manager_id):
        """What the manager himself may choose from: a workflow he cannot see is refused at start."""
        view, resolver = getattr(self.runtime, 'agentic_view', None), getattr(self.runtime, 'resolver', None)
        if view is None or resolver is None:
            return None
        try:
            profile, _ = resolver.profile(Principal(manager_id, 'agent'), connection=connection)
        except TypeError:
            return None
        return view.selection(profile)

    def _grant(self, connection, manager_id, requested, required):
        grant = grants.toolkits(self.runtime, connection, manager_id, requested)
        # ``required`` may be a shared package, which every session sees.
        refused = {item: 'you do not hold it' for item in grant.dropped if item != required}
        extensions = self.extension_registry()
        for extension in grant.extensions:
            try:
                allowed = SESSION_ROLE in extensions._usable(extension).manifest.agents_allowed
            except (DomainError, AttributeError):
                allowed = False
            if allowed:
                continue
            if extension == required:
                raise _invalid(f'The workflow\'s package {required} does not allow sessions (its extension.yaml lists '
                               'the roles that may use it); a session cannot run it')
            refused[extension] = 'its extension does not allow sessions'
        if refused:
            listed = '; '.join(f'{item} ({why})' for item, why in refused.items())
            raise _invalid(f'A session cannot be given {listed}. Do that part yourself, or name toolkits without it')
        return grant

    def compose(self, connection, manager_id, args, identity, *, schedule_id=None, workflow_selection=False) -> dict:
        """Everything a start creates, as plain values; reads only. The workflow and its arguments are checked, against
        the workflow store, only when ``workflow_selection`` is given (None = no instruction view): a schedule's start
        must not touch that store inside the engine's write unit."""
        _require_work(args)
        workflow, arguments = args.get('workflow'), args.get('arguments') or {}
        kind = types.get(self.paths, args.get('type') or types.GENERAL)
        if kind is None:
            raise _invalid(f'No agent type {args.get("type")!r}; sessions_types_list shows them')
        model, client = args.get('model'), args.get('client')
        picked = self._model(model or (None if client else kind.get('model')),
                             client or (None if model else kind.get('client')))
        effort = args.get('effort') or kind.get('effort')
        task_ids = list(dict.fromkeys(args.get('task_ids') or ()))
        tasks = [_task_label(connection, task_id) for task_id in task_ids]
        toolkits = args.get('toolkits')
        requested = list(toolkits if toolkits is not None else kind.get('toolkits') or ())
        required, workflow_text = None, ''
        if workflow:
            if workflow_selection is not False:
                from qorqut.workflow_runs.engine import Engine, check_arguments
                engine = Engine(self.runtime)
                check_arguments(engine.definition(workflow, workflow_selection), arguments)
                workflow_text = engine.text(workflow, workflow_selection)
            required = workflow.split('/', 1)[0]
            if required not in requested:
                requested.append(required)
        grant = self._grant(connection, manager_id, requested, required)
        extensions = self.extension_registry()
        given = set(grant.toolkits)
        if extensions is not None:
            given.update(extensions.on_for(identity, connection=connection, role=SESSION_ROLE))
        missing = []
        lacking = grants.missing_tools(self.app.registry, extensions, workflow_text, given)
        for toolkit, names in lacking.items():
            having = ', '.join(item['id'] for item in types.listing(self.paths)
                               if toolkit in (item.get('toolkits') or ()))
            missing.append(f'{toolkit}: {", ".join(names)}' + (f' (type {having} has it)' if having else ''))
        at = self.now()
        role = published_role_pin(connection, SESSION_ROLE)
        if role is None:
            if getattr(self.runtime, 'resolver', None) is not None:
                raise DomainError('role_unavailable', 'No session role package is published')
            role = {'id': SESSION_ROLE}
        note = args.get('brief') or ''
        profile = _profile(identity, args['title'], note, workflow, picked['client'], role, grant.capabilities,
                           grant.plugins, at)
        profile['tool_policy']['overrides'] = grants.clamp(self.runtime, connection, manager_id, profile)
        resolver = getattr(self.runtime, 'resolver', None)
        if resolver is not None:
            profile = AgentProfile.from_dict(profile, resolver.registry).to_dict()
        opening = note
        if workflow:
            opening = f'Workflow run of {workflow}.' + (f'\n\n{note}' if note else '')
        if kind.get('instructions'):
            opening = kind['instructions'].rstrip() + '\n\n' + opening
        entry = folder.name_of(at, args['title'], identity)
        row = _row(id=identity, type=kind['id'], title=args['title'], manager_id=manager_id, task_ids_json=task_ids,
                   workflow_ref=workflow, arguments_json=arguments, toolkits_json=grant.toolkits,
                   client=picked['client'], model=picked['name'], effort=effort, schedule_id=schedule_id,
                   folder=folder.relative(kind['id'], entry), created_at=at)
        run = None
        if workflow:
            # The session is the run: same id, its agent; the engine run is started by the workflow runs' outside pass.
            from qorqut.workflow_runs.schema import new_run
            run = new_run(identity, workflow, identity, at, arguments, session='fresh', schedule_id=schedule_id,
                          requested_by=None if schedule_id else manager_id,
                          requested_kind='schedule' if schedule_id else 'coordinator')
        effects = [f'Type {kind["id"]}; model {picked["name"]} on {picked["client"]}; folder operations/{row["folder"]}.',
                   'Toolkits granted: ' + (', '.join(grant.toolkits) or 'none') + '.']
        if missing:
            effects.append('The workflow uses tools this session is not given: ' + '; '.join(missing) + '.')
        if workflow:
            inputs = json.dumps(arguments, sort_keys=True) if arguments else 'none'
            effects.append(f'Workflow: {workflow}; inputs: {inputs}.')
        label = 'Note to the run: ' if workflow else 'Brief: '
        effects.append(label + opening[:300] + ('…' if len(opening) > 300 else ''))
        return {'principal': _principal(identity, args['title'], at),
                'profile': {'profile': profile, 'workspace': str(folder.real(self.paths, row)), 'created_at': at},
                'record': {'row': row, 'brief': opening, 'extensions': grant.extensions, 'model': picked['model'],
                           'client': picked['client'], 'effort': effort, 'run': run, 'missing_tools': missing},
                'effects': effects, 'missing_tools': missing, 'toolkits': list(grant.toolkits), 'row': row,
                'tasks': tasks, 'model': picked['name'], 'client': picked['client'], 'effort': effort,
                'type': kind['id']}

    def start_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        principal, profile, record = (plain(change.values) for change in plan.changes[:3])
        session = self.create(uow, principal, profile, record)
        answer = {'session': session}
        if record.get('run'):
            answer['run_id'] = session['id']
        if record['missing_tools']:
            answer['missing_tools'] = record['missing_tools']
        return answer

    def _insert(self, uow, principal, agent, workspace, row) -> None:
        uow.repository('principals').insert(principal)
        uow.repository('agent_profiles').insert({
            'agent_id': row['id'], 'principal_id': row['id'], 'name': agent['name'], 'workspace': workspace,
            'status': 'active', 'profile_json': agent, 'revision': 1, 'created_at': principal['created_at']})
        uow.repository(SESSIONS).insert(
            {key: json.dumps(value) if key.endswith('_json') else value for key, value in row.items()})

    def create(self, uow, principal, profile, record) -> dict:
        row = record['row']
        identity = row['id']
        self._insert(uow, principal, profile['profile'], profile['workspace'], row)
        if record.get('public_act'):
            public_acts.save(uow.connection, identity, record['public_act'], row['created_at'])
        if record.get('run'):
            from qorqut.workflow_runs.schema import RUNS
            uow.repository(RUNS).insert(record['run'])
        registry = self.extension_registry()
        for extension in record['extensions']:
            registry.switch(extension, identity, True, uow=uow)
        folder.create(self.paths, store.get(uow.connection, identity), record['brief'])
        self._write_options(identity, 'session %s: launch options not written yet',
                            lambda: {key: record[key] for key in ('client', 'model', 'effort')})
        return self.view(store.get(uow.connection, identity), uow.connection)

    def check_scheduled(self, uow, ref: dict) -> None:
        """Only what the database can say: the schedule engine calls this inside its one write unit."""
        if not configured_ordubashy(uow):
            raise _invalid('There is no Ordubashy to manage the sessions of this schedule')
        _require_work(ref)
        for task_id in dict.fromkeys(ref.get('task_ids') or ()):
            if uow.connection.execute('SELECT 1 FROM tasks WHERE id=?', (task_id,)).fetchone() is None:
                raise _invalid(f'No Task {task_id}')

    def start_scheduled(self, uow, schedule: dict) -> str:
        """Queue a scheduled start with the bare session role, database only; type, toolkits, model and folder are
        settled when the pass opens it (``compose_pending``)."""
        saved = schedule['action_ref_json']
        self.check_scheduled(uow, saved)
        manager = configured_ordubashy(uow)
        identity, at = new_id(), self.now()
        kind = saved.get('type') or types.GENERAL
        title = saved.get('title') or 'Scheduled session'
        role = published_role_pin(uow.connection, SESSION_ROLE) or {'id': SESSION_ROLE}
        workflow, arguments = saved.get('workflow'), saved.get('arguments') or {}
        client = saved.get('client') or 'claude'
        profile = _profile(identity, title, saved.get('brief'), workflow, client, role,
                           list(grants.DEFAULT_CAPABILITIES), [], at)
        row = _row(id=identity, type=kind, title=title, manager_id=manager,
                   task_ids_json=list(dict.fromkeys(saved.get('task_ids') or ())), workflow_ref=workflow,
                   arguments_json=arguments, toolkits_json=[], client=client, model=PENDING,
                   effort=saved.get('effort'), schedule_id=schedule['id'],
                   folder=folder.relative(kind, folder.name_of(at, title, identity)), created_at=at)
        self._insert(uow, _principal(identity, title, at), profile, str(folder.real(self.paths, row)), row)
        if workflow:
            from qorqut.workflow_runs.schema import RUNS, new_run
            uow.repository(RUNS).insert(new_run(
                identity, workflow, identity, at, arguments, session='fresh', schedule_id=schedule['id'],
                requested_by=None, requested_kind='schedule'))
        self.acts.start_run(uow.connection, identity, schedule, at)
        self.switch_scheduled(uow, manager, identity, saved)
        return identity

    def switch_scheduled(self, uow, manager, identity, ref) -> None:
        """Switch the extensions of a saved start on before its engine run starts, which would not see the workflow of
        a package that is off. What cannot be switched is left for ``compose_pending`` to refuse."""
        requested = list(ref.get('toolkits') or ())
        if ref.get('workflow'):
            requested.append(ref['workflow'].split('/', 1)[0])
        registry = self.extension_registry()
        for extension in grants.toolkits(self.runtime, uow.connection, manager, requested).extensions:
            try:
                registry.check_switch(extension, identity, True, connection=uow.connection)
            except DomainError:
                continue
            registry.switch(extension, identity, True, uow=uow)

    def compose_pending(self, row) -> bool:
        """Settle a scheduled session from its saved start as the pass opens it. True when it can open; else it is
        refused and its schedule paused."""
        identity = row['id']
        try:
            with self.app.database.read() as uow:
                found = None
                if row['schedule_id']:
                    found = uow.repository('schedules', project_id=None).get(row['schedule_id'])
                if found is None:
                    raise _invalid('The schedule of this session no longer exists')
                made = self.compose(uow.connection, row['manager_id'], found['action_ref_json'], identity,
                                    schedule_id=row['schedule_id'])
        except DomainError as error:
            self.refuse_open(row, error.message)
            return False
        record = made['record']
        values = record['row']
        with self._write('compose') as uow:
            current = store.get(uow.connection, identity)
            if current is None or current['state'] != 'starting' or current['model'] != PENDING:
                return False
            profiles = uow.repository('agent_profiles')
            revision = profiles.get(identity)['revision']
            # The resolver refuses a row whose revision and its profile's disagree.
            profile = dict(made['profile']['profile'], profile_revision=revision + 1)
            profiles.update(identity, {'profile_json': profile, 'workspace': made['profile']['workspace']},
                            expected_revision=revision)
            store.change(uow.connection, identity, type=values['type'], client=values['client'], model=values['model'],
                         effort=values['effort'], toolkits_json=json.dumps(values['toolkits_json']),
                         folder=values['folder'])
            registry = self.extension_registry()
            for extension in record['extensions']:
                registry.switch(extension, identity, True, uow=uow)
            folder.create(self.paths, store.get(uow.connection, identity), record['brief'])
        return True

    def refuse_open(self, row, reason) -> None:
        """A scheduled session that cannot open ends as refused, and its schedule is paused so it does not fire into the
        same refusal again."""
        with self._write('refuse') as uow:
            current = store.get(uow.connection, row['id'])
            if current is None or not store.change_if(uow.connection, row['id'], ('starting',), state='crashed',
                                                      ended_at=self.now(), end_reason='refused'):
                return
            self.abandon_run(uow.connection, row['id'], reason)
            self.deliver(uow, current, 'crashed', f'The session "{current["title"]}" was not started: {reason}. '
                                                  'Its schedule was paused; fix the cause and resume it.')
            schedules = uow.repository('schedules', project_id=None)
            found = schedules.get(current['schedule_id']) if current['schedule_id'] else None
            if found is not None and found['status'] == 'active':
                paused = {'status': 'paused', 'paused_reason': reason, 'paused_by': None, 'next_at': None}
                schedules.update(found['id'], paused, expected_revision=found['revision'])

    # ----- reads and types ----------------------------------------------------------------------------------------------

    def view(self, row, connection, *, detail=False):
        identity = row['id']
        out = shown.row_view(row, store.last_update(connection, identity), shown.look(self.runtime, row))
        out['folder'] = 'operations/' + row['folder']
        if detail:
            out['brief'] = folder.read_brief(self.paths, row)
            out['toolkits'] = store.decoded(row)['toolkits_json']
            out['updates'] = list(map(store.update_view, store.updates_of(connection, identity, limit=10)))
        return out

    def list_read(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        task_id, query = args.get('task_id'), args.get('query')
        state = args.get('state', 'all' if task_id else 'active')
        rows = store.listing(uow.connection, states=store.OPEN_STATES if state == 'active' else None,
                             manager_id=ctx.principal_id)
        if task_id:
            rows = [row for row in rows if task_id in store.decoded(row)['task_ids_json']]
        if query:
            wanted = query.casefold()
            rows = [row for row in rows if wanted in row['title'].casefold()
                    or wanted in (folder.read_brief(self.paths, row) or '').casefold()]
        return {'sessions': [self.view(row, uow.connection) for row in rows]}

    def get_read(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        return {'session': self.view(self.own(uow, ctx, args['session_id']), uow.connection, detail=True)}

    def types_read(self, ctx, args, options, uow):
        self.manager(ctx, uow)
        return {'types': types.listing(self.paths), 'models': session_models.listing(self.paths)}

    def type_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        value = types.validate(args['type'])
        name = value['id']
        if types.conflicts(self.paths, name):
            raise _invalid(f'{name} is the folder of an agent that exists; choose another type id')
        builder = self.builder(ctx, 'sessions_type_save', args, f'Save the agent type {name}')
        target = builder.expect(ref('principals', ctx.principal_id, None, 'global'),
                                uow.repository('principals').get(ctx.principal_id))
        builder.changes.append(PreparedChange('record', target, 'save_type', value))
        existing = types.get(self.paths, name)
        before = existing or {}
        order = ('id', 'title', 'description', 'toolkits', 'client', 'model', 'effort', 'workflow', 'instructions')
        fields = [(key, before.get(key), value.get(key)) for key in order
                  if (value.get(key) if existing is None else before.get(key) != value.get(key))]
        if existing is None:
            _preview(builder, 'agent_type', 'new', 'Agent type', fields)
        else:
            _preview(builder, 'agent_type', name, f'Agent type: {name}', fields)
        builder.effects.append(f'Writes operations/agents/{name}/type.yaml. Toolkits: '
                               f'{", ".join(value["toolkits"]) or "none"}.')
        return builder.build()

    def type_apply(self, ctx, plan, uow):
        self.manager(ctx, uow)
        return {'type': types.save(self.paths, plain(plan.changes[0].values))}

    # ----- reports ------------------------------------------------------------------------------------------------------

    def report_prepare(self, ctx, args, options, uow):
        ctx, row = self.session_of(ctx, uow)
        if row['state'] not in store.LIVE_STATES:
            raise DomainError('invalid_transition', f'This session is {row["state"]}: nothing more is reported')
        if row['end_reason'] == 'done':
            raise DomainError('invalid_transition', 'You already reported done; end your turn')
        builder = self.builder(ctx, 'session_report', args, f'Report {args["kind"]}')
        self.marker(builder, uow, row['id'], 'Records the report and delivers it to the manager.')
        return builder.build()

    def report_apply(self, ctx, plan, uow):
        ctx, row = self.session_of(ctx, uow)
        args = plain(plan.arguments)
        if row['state'] not in store.LIVE_STATES or row['end_reason'] == 'done':
            raise DomainError('invalid_transition', 'This session cannot report now')
        update = self.report_in_uow(uow, row, args['kind'], args['text'], args.get('output'))
        return {'reported': args['kind'], 'update_id': update}

    def report_in_uow(self, uow, row, kind, text, output=None) -> str:
        """``done`` ends the session after its turn (``end_reason`` marks it until then); finishing a session's workflow
        run reports through here too."""
        if kind != 'done':
            store.change(uow.connection, row['id'], state='waiting')
        else:
            used = uow.connection.execute('SELECT 1 FROM browser_turns WHERE parent_principal_id=? LIMIT 1',
                                          (row['id'],)).fetchone()
            if used or row['uses_browser']:
                text = f'{text}\n\n{BROWSER_NOTE}'
                store.change(uow.connection, row['id'], uses_browser=1)
            store.change(uow.connection, row['id'], end_reason='done')
        return self.deliver(uow, row, kind, text, output)

    def deliver(self, uow, row, kind, text, output=None) -> str:
        update_id, at = new_id(), self.now()
        over = {}
        if kind in ('done', 'crashed'):     # the report of its end also names what the session leaves behind
            over = left.unattended(self.app, uow, row['manager_id'], row['id'])
        tail = left.lines(over)
        body = f'Session "{row["title"]}" ({row["id"]}): {kind}\n\n{text}'[:MESSAGE_LIMIT + 400] + tail
        event_id, recipient = None, row['manager_id']
        if uow.repository('principals').get(recipient) is not None:
            event_id = store.direct_message(uow.connection, update_id, row['id'], recipient, body, at,
                                            json.dumps(over, sort_keys=True))
        store.add_update(uow.connection, update_id=update_id, session_id=row['id'], kind=kind, text=text + tail,
                         output=output, event_id=event_id, at=at)
        return update_id

    # ----- unread updates -----------------------------------------------------------------------------------------------

    def wait_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        if args.get('session_id'):
            self.own(uow, ctx, args['session_id'])
        builder = self.builder(ctx, 'sessions_wait', args, 'Read session updates')
        self.marker(builder, uow, '', 'Marks the updates it returns as read.')
        return builder.build()

    def wait_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        unread = store.unread(uow.connection, manager_id=ctx.principal_id,
                              session_id=plain(plan.arguments).get('session_id'))
        if not unread:
            return {'note': NOTHING_NEW}
        at, sent, size = self.now(), [], 0
        for update in unread:
            item = {'title': update['title'], **store.update_view(update)}
            del item['read_at']
            size += len(json.dumps(item))
            if sent and size > WAIT_CHARS:
                break
            store.mark_read(uow.connection, update, at)
            sent.append(item)
        answer = {'updates': sent}
        if len(unread) > len(sent):
            answer.update(not_shown=len(unread) - len(sent), next='Call sessions_wait again for the rest.')
        return answer

    # ----- send ---------------------------------------------------------------------------------------------------------

    def send_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, args['session_id'])
        state = row['state']
        if state in ('queued', 'starting'):
            raise DomainError('invalid_transition',
                              f'This session has not started yet ({state}); wait for its first update')
        last = store.last_update(uow.connection, row['id'])
        if store.cannot_continue(row, last):
            raise DomainError('invalid_transition', last['text'])
        if state in store.LIVE_STATES and row['end_reason'] == 'done':
            raise DomainError('invalid_transition',
                              'This session reported done and is ending; send again in a few seconds to reopen it')
        if state in ('ended', 'crashed'):
            self._require_room(uow.connection)
        builder = self.builder(ctx, 'sessions_send', args, 'Send a message to a session')
        if args.get('public_act'):
            what = self.acts.named(ctx, args['public_act'], uow)['what']
            builder.effects.append('May do in the owner\'s name: ' + what)
        self.marker(builder, uow, row['id'], 'Delivers the message; an ended session is reopened.')
        return builder.build()

    @staticmethod
    def wording(text: str) -> str:
        return 'Message from your manager:\n\n' + text

    def send_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            ctx = self.manager(ctx, uow)
            row = self.own(uow, ctx, args['session_id'])
            act = self.acts.named(ctx, args['public_act'], uow) if args.get('public_act') else None
            message = self.wording(args['text']) + '\n\n' + public_acts.on_send(uow.connection, row['id'], act)
        self.keep(plan, (message, act), 'message')
        if row['state'] not in ('running', 'waiting'):
            return
        if self.gone(row['id']) is True:        # its host closed (idle, or a restart): the message reopens it
            self.keep(plan, 'reopen')
            return
        from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_WAITING, TYPE_DIRECT
        chat = self.runtime.native_chat
        chat.opener.turn_on(row['id'])
        self.keep(plan, self.now())             # before the message: a turn it starts can fail at once
        request = InputRequest(row['id'], TYPE_DIRECT, 'session-send:' + plan.payload_hash[:32], message, wait=True,
                               steer=True, principal_id=row['manager_id'])
        if getattr(chat.arbiter.submit(request), 'state', None) not in (STATE_SUBMITTED, STATE_WAITING):
            raise DomainError('operation_unavailable', 'The message was not delivered; send it again', retryable=True)

    def send_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        args = plain(plan.arguments)
        sent = self.take(plan)
        message, act = self.take(plan, 'message')
        row = self.own(uow, ctx, args['session_id'])
        identity, state = row['id'], row['state']

        def answer(state, reopened):
            return {'session_id': identity, 'state': state, 'reopened': reopened}

        if act:
            public_acts.save(uow.connection, identity, act, self.now())
        if state in ('ended', 'crashed'):
            self._require_room(uow.connection)
            self.activate(uow, identity, True)
            if not store.change_if(uow.connection, identity, ('ended', 'crashed'), state='queued', ended_at=None,
                                   end_reason=None, resume_text=message):
                raise DomainError('conflict', 'The session changed meanwhile; send again')
            return answer('queued', True)
        if sent == 'reopen' and state in ('running', 'waiting') and row['end_reason'] != 'done':
            if store.change_if(uow.connection, identity, ('running', 'waiting'), state='queued', resume_text=message):
                self.paused.pop(identity, None)
                return answer('queued', True)
        if sent not in (None, 'reopen') and store.change_if(uow.connection, identity, ('waiting',), state='running',
                                                            turn_seen_at=sent):
            return answer('running', False)
        return answer(state, False)

    # ----- public acts --------------------------------------------------------------------------------------------------

    def check_prepare(self, ctx, args, options, uow):
        ctx, row = self.session_of(ctx, uow)
        builder = self.builder(ctx, 'public_act_check', args, 'Check an approval before a public act')
        self.marker(builder, uow, row['id'], 'Records that the act is being done, when its approval still holds.')
        return builder.build()

    def check_external(self, ctx, plan):
        """Read the approval again outside the write unit: a message and a preference are read from files."""
        with self.app.database.read() as uow:
            _, row = self.session_of(ctx, uow)
            act = public_acts.load(uow.connection, row['id'])
            if act is None:
                result = {'holds': False, 'reason': public_acts.NONE}
            else:
                try:
                    self.acts.still(act, row['manager_id'], uow)
                    result = {'holds': True, 'what': act['what'],
                              'approval': public_acts.approval_words(uow.connection, act['approval'])}
                    result.update((key, act[key]) for key in ('approved_text', 'approved_at') if act[key])
                except DomainError as error:
                    if error.retryable or error.code == 'operation_unavailable':
                        raise
                    result = {'holds': False, 'what': act['what'], 'reason': error.message}
        self.keep(plan, (act, result))

    def check_apply(self, ctx, plan, uow):
        _, row = self.session_of(ctx, uow)
        act, result = self.take(plan)
        if result['holds']:
            if public_acts.load(uow.connection, row['id']) != act:
                raise DomainError('conflict', 'Your public act changed meanwhile; call public_act_check again')
            public_acts.mark_checked(uow.connection, row['id'], self.now())
        return result

    # ----- model --------------------------------------------------------------------------------------------------------

    def model_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, args['session_id'])
        if not args.get('model') and not args.get('effort'):
            raise _invalid('Give a model, an effort, or both')
        if row['state'] == 'starting' or row['model'] == PENDING:
            raise _opening()
        if args.get('model'):
            self.check_model(uow.connection, row, *self.model_entries(row, args['model']))
        builder = self.builder(ctx, 'sessions_model_set', args, 'Change the model of a session')
        self.marker(builder, uow, row['id'], 'Changes the model and/or effort; the answer says when it takes effect.')
        return builder.build()

    def model_entries(self, row, name):
        """``(the entry the session is on, or None when the list lost it; the entry asked for)``."""
        new = session_models.resolve(self.paths, name, row['client'])
        try:
            return session_models.entry_for_row(self.paths, row), new
        except DomainError:
            return None, new

    @staticmethod
    def check_model(connection, row, old, new) -> None:
        if old is None or not row['started_at']:
            return
        if old.get('home') != new.get('home'):
            raise _invalid(f'{new["name"]} keeps its conversations in another folder and cannot continue this one; '
                           'start a new session on it')
        if new.get('pictures') is not False or old.get('pictures') is False:
            return
        from qorqut.native_chat import store as chat_store
        captures = chat_store.agent_captures(connection, row['id'])
        if captures and session_models.holds_pictures(captures[-1]['transcript_path']):
            raise _invalid(f'{new["name"]} takes no pictures and this conversation holds some, so it would refuse '
                           'every message; start a new session on it')

    def model_external(self, ctx, plan):
        """Tell the running process; the row, which every later start follows, is written in apply."""
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            row = self.own(uow, self.manager(ctx, uow), args['session_id'])
        if row['state'] not in ('running', 'waiting'):
            return
        old, new = self.model_entries(row, args['model']) if args.get('model') else (None, None)
        try:
            host = self.runtime.native_chat.opener.managed.handle(row['id'])
            if host is not None:
                live = session_models.change(host.client, old, new, args.get('effort'))
                self.keep(plan, 'live' if live else 'after_turn')
        except Exception:  # noqa: BLE001 - whatever the host could not be asked, nothing was changed
            LOG.warning('session %s: model change not taken', row['id'], exc_info=True)
            raise DomainError('operation_unavailable',
                              'The running session could not be reached, so nothing was changed; try again',
                              retryable=True) from None

    def model_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        args, taken = plain(plan.arguments), self.take(plan)
        row = self.own(uow, ctx, args['session_id'])
        if row['state'] == 'starting' and taken is None:
            raise _opening()
        changes = {}
        if args.get('model'):
            changes['model'] = self._model(args['model'], row['client'])['name']
        if args.get('effort'):
            changes['effort'] = args['effort']
        store.change(uow.connection, row['id'], **changes)
        if taken == 'live':
            when = 'Now: the running session confirmed it and goes on with it.'
        elif taken == 'after_turn':
            when = ('After the current turn (at once if none runs): its process closes then, and your next '
                    'sessions_send continues the same conversation with the change. Until then it works as before.')
        elif row['state'] == 'queued':
            when = 'When the session starts.'
        else:
            when = 'Your next sessions_send opens the same conversation with it; no process runs now.'
        return {'session_id': row['id'], **changes, 'applied_live': taken == 'live', 'takes_effect': when}

    # ----- stop ---------------------------------------------------------------------------------------------------------

    def stop_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, args['session_id'])
        builder = self.builder(ctx, 'sessions_stop', args, 'Stop a session')
        self.marker(builder, uow, row['id'], 'Closes its conversation and ends the session.')
        return builder.build()

    def stop_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            row = self.own(uow, self.manager(ctx, uow), args['session_id'])
        if row['state'] in store.LIVE_STATES:
            self.close_host(row['id'])

    def stop_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, plain(plan.arguments)['session_id'])
        identity = row['id']
        if not store.change_if(uow.connection, identity, store.OPEN_STATES, state='ended', ended_at=self.now(),
                               end_reason='stopped'):
            return {'session_id': identity, 'state': shown.state_of(row, None, None), 'already_ended': True}
        self.paused.pop(identity, None)
        self.abandon_run(uow.connection, identity, 'The session was stopped')
        return {'session_id': identity, 'state': 'ended',
                **left.unattended(self.app, uow, ctx.principal_id, identity)}

    # ----- hosts and memory ---------------------------------------------------------------------------------------------

    def close_host(self, agent_id) -> None:
        chat = self.runtime.native_chat
        try:
            chat.opener.turn_off(agent_id)
            chat.opener.managed.close(agent_id, 'graceful')
        except Exception:  # noqa: BLE001 - an unreachable host ends on its own; the pass confirms it is gone
            LOG.warning('session %s: close not confirmed', agent_id)

    def forget(self, agent_id) -> None:
        chat = self.runtime.native_chat
        opener = getattr(chat, 'opener', None)
        owners = (opener, getattr(opener, 'managed', None), getattr(chat, 'locks', None), getattr(chat, 'backend', None))
        for owner in owners:
            drop = getattr(owner, 'forget', None)
            if drop is None:
                continue
            try:
                drop(agent_id)
            except Exception:  # noqa: BLE001
                LOG.warning('session %s: memory not dropped from %r', agent_id, owner)
        for table in (self.absent, self.attempts, self.paused):
            table.pop(agent_id, None)

    @staticmethod
    def activate(uow, agent_id, on: bool) -> None:
        status = 'active' if on else 'inactive'
        profiles = uow.repository('agent_profiles')
        row = profiles.get(agent_id)
        if row is None or row['status'] == status:
            return
        stored = row['profile_json']
        profile = json.loads(stored) if isinstance(stored, str) else dict(stored)
        # In step with the row, whatever it held before: this heals old rows.
        profile.update(status=status, profile_revision=row['revision'] + 1)
        profiles.update(agent_id, {'status': status, 'profile_json': profile}, expected_revision=row['revision'])
        principals = uow.repository('principals')
        principals.update(agent_id, {'active': on}, expected_revision=principals.get(agent_id)['revision'])

    # ----- the pass -----------------------------------------------------------------------------------------------------

    def step(self) -> None:
        """One paced pass. Never waits for a conversation and never raises."""
        now = self.monotonic()
        if now < self._next:
            return
        self._next = now + self.step_seconds
        try:
            self._pass()
        except Exception:  # noqa: BLE001 - the Chat loop goes on; the next pass tries again
            LOG.exception('sessions pass failed')

    def _pass(self) -> None:
        database = self.app.database
        with database.read() as uow:
            acknowledged = store.has_acknowledged(uow.connection)
        if acknowledged:                         # a writer is taken only when there is something to settle
            with self._write('settle') as uow:
                store.settle_acknowledged(uow.connection, self.now())
        with database.read() as uow:
            live = store.live(uow.connection)
            room = self.cap - len(live)          # a ``starting`` row is live: counted once
            queued = store.queued(uow.connection, min(room, OPEN_BATCH)) if room > 0 else []
            ended = store.ended_active(uow.connection, ENDED_BATCH)
            everything = () if self.booted else store.listing(uow.connection)
        if not self.booted:
            self.boot(live, everything)
            return
        for row in live:
            if row['id'] not in self.opening:
                self.watch(row)
        for row in queued:
            if self.paused.get(row['id'], 0) <= self.monotonic():
                self.begin(row)
        for row in ended:
            self.retire(row)

    def boot(self, live, everything) -> None:
        """The first pass of this process. A host that is gone now went with the last process, which is no crash."""
        try:
            folder.ensure_links(self.paths, everything)
        except Exception:  # noqa: BLE001
            LOG.exception('session links not ensured')
        for row in live:
            try:
                if self.gone(row['id']) is not True:
                    continue
                if row['state'] == 'starting':
                    self.back_to_queue(row['id'], pause=0)
                elif not shown.replacing(self.runtime, row['id']):
                    self.host_gone(row)
            except Exception:  # noqa: BLE001 - ``watch`` looks at it again
                LOG.exception('session %s: not recovered at start', row['id'])
        self.booted = True

    def begin(self, row) -> None:
        identity = row['id']
        with self._write('begin') as uow:
            current = store.get(uow.connection, identity)
            if current is None or not store.change_if(uow.connection, identity, ('queued',), state='starting',
                                                      started_at=current['started_at'] or self.now()):
                return
        self.opening.add(identity)
        try:
            self.spawn(self.open_session, identity)
        except Exception:  # noqa: BLE001 - the pass asks again
            self.opening.discard(identity)
            self.back_to_queue(identity)

    def _thread(self, target, *args):
        spawner = getattr(getattr(self.runtime.native_chat, 'session_work', None), 'spawner', None)
        if spawner is not None:
            return spawner('session-open')(target, *args)
        threading.Thread(target=target, args=args, name='session-open', daemon=True).start()

    def back_to_queue(self, session_id, *, pause=RETRY_SECONDS) -> None:
        """Only while it still is ``starting``: a stop or a report that came first stays."""
        self.paused[session_id] = self.monotonic() + pause
        with self._write('requeue') as uow:
            store.change_if(uow.connection, session_id, ('starting',), state='queued')

    def open_session(self, session_id) -> None:
        try:
            self._open(session_id)
        except DomainError as error:
            LOG.warning('session %s: open refused: %s (%s)', session_id,
                        getattr(error, 'original_code', None) or error.code,
                        getattr(error, 'original_message', None) or error.message)
            busy = error.code in BUSY_CODES
            if not busy:
                self.attempts[session_id] = self.attempts.get(session_id, 0) + 1
            if getattr(error, 'retryable', False) and (busy or self.attempts[session_id] < OPEN_ATTEMPTS):
                self.back_to_queue(session_id, pause=BUSY_SECONDS if busy else RETRY_SECONDS)
            else:
                self.crash(session_id, f'it could not be opened ({error.code})')
        except Exception as error:  # noqa: BLE001
            LOG.exception('session %s: open failed', session_id)
            self.crash(session_id, f'it could not be opened ({type(error).__name__})')
        finally:
            self.opening.discard(session_id)

    def _open(self, session_id) -> None:
        with self.app.database.read() as uow:
            row = store.get(uow.connection, session_id)
        if row is None or row['state'] != 'starting':
            return
        if row['model'] == PENDING and not self.compose_pending(row):
            return
        from qorqut.native_chat import store as chat_store
        with self.app.database.read() as uow:
            row = store.get(uow.connection, session_id)
            profile = chat_store.active_profile(uow.connection, session_id, self.paths)
        if row is None or row['state'] != 'starting':
            return
        if profile is None:
            raise DomainError('not_found', 'The session agent is not active')
        resume = row['resume_text']
        told = task_context.read(self, row, reopened=resume is not None)
        if resume:
            text = task_context.added(resume, told.text)
        else:
            text = public_acts.with_opening(self.app, row['id'], self.first_message(row, told))
        self._write_options(session_id, 'session %s: launch options not written', lambda: {
            'client': row['client'], 'model': self._model(row['model'])['model'], 'effort': row['effort'] or None})
        since = self.now()
        key = f'session-open:{session_id}:{row["started_at"]}'
        if resume:
            key += ':' + hashlib.sha1(resume.encode()).hexdigest()[:8]
        self.runtime.native_chat.opener.open(profile, text, key, new_conversation=resume is None)
        task_context.remember(self.paths, row, told)
        settled = {'resume_text': None, 'turn_seen_at': since}
        with self._write('opened') as uow:
            opened = store.change_if(uow.connection, session_id, ('starting',), state='running', **settled)
            if not opened:      # stopped, ended or reported while it opened: that stays, the new host does not
                store.change_if(uow.connection, session_id, store.LIVE_STATES, **settled)
            self.run_started(uow.connection, row)
            fresh = store.get(uow.connection, session_id)
        self.attempts.pop(session_id, None)
        if not opened and fresh is not None and fresh['state'] in ('ended', 'crashed'):
            self.close_host(session_id)
        folder.write_record(self.paths, fresh)

    def first_message(self, row, told=None) -> str:
        """The brief, or for a workflow the kickoff of its run; then what holds on its Tasks as it opens."""
        told = told or task_context.read(self, row)
        brief = folder.read_brief(self.paths, row) or row['title']
        if not row['workflow_ref']:
            return task_context.added(brief, told.text)
        from qorqut.workflow_runs.engine import Engine
        from qorqut.workflow_runs.schema import RUNS
        with self.app.database.read() as uow:
            run = uow.repository(RUNS).get(row['id'])
        view = Engine(self.runtime).view(run['engine_run_id']) if run and run['engine_run_id'] else None
        if run is None or view is None:
            raise DomainError('operation_unavailable', 'The workflow engine does not know the run of this session',
                              retryable=True)
        return run_kickoff(run, (view.get('run') or {}).get('add'), brief, told.text)

    @staticmethod
    def run_started(connection, row) -> None:
        if row['workflow_ref']:
            at = timestamp(utc_clock)
            connection.execute(
                "UPDATE workflow_runs SET state='running',attempts=attempts+1,started_at=COALESCE(started_at,?),"
                "seen_at=? WHERE id=? AND state='queued'", (at, at, row['id']))

    def view_of(self, agent_id):
        try:
            return self.runtime.native_chat.opener.managed.snapshot(agent_id)
        except Exception:  # noqa: BLE001
            return None

    def gone(self, agent_id) -> bool | None:
        """True when the host is confirmed absent, False when it runs, None when it cannot be told."""
        managed = self.runtime.native_chat.opener.managed
        try:
            return managed.handle(agent_id) is None
        except Exception:  # noqa: BLE001 - an unverifiable host is not an absent one
            return None

    def watch(self, row) -> None:
        identity, done = row['id'], row['end_reason'] == 'done'
        if row['state'] == 'starting':          # nothing is opening it: the process that began it is gone
            self.back_to_queue(identity, pause=0)
            return
        if not done and shown.replacing(self.runtime, identity):
            self.absent.pop(identity, None)
            return
        view = self.view_of(identity)
        if view is None:
            return
        if not view.get('open') or view.get('phase') in (None, 'closed'):
            self._closed(row, view)
            return
        self.absent.pop(identity, None)
        finished = view.get('turn_finished_at')
        if view.get('phase') != 'idle' or not finished or finished <= (row['turn_seen_at'] or ''):
            return
        if done:
            self.finish(row)
            return
        failed = view.get('last_turn_status') == 'error'
        self.turn_ended(row, finished, view.get('turn_error') if failed else None, view.get('turn_error_kind'),
                        failed=failed)

    def _closed(self, row, view) -> None:
        identity = row['id']
        absent = self.gone(identity)
        if not absent:
            if absent is False:
                self.absent.pop(identity, None)
            return
        seen = self.absent[identity] = self.absent.get(identity, 0) + 1
        if seen < 2:
            return
        if row['end_reason'] == 'done':
            self.finish(row)
        elif row['state'] == 'running' and view.get('closed_reason'):
            # Only an abnormal end while this service runs is a crash; idle, requested and signal ends never are.
            self.crash(identity, 'its process ended while it was working')
        elif row['state'] == 'running' or seen == 2:
            self.host_gone(row)

    def host_gone(self, row) -> None:
        """Settle a session whose process was closed: its last turn ended by itself, or was cut. A ``waiting`` one that
        asked nothing is cut only when work began after the last end that was told."""
        if row['end_reason'] == 'done':
            return
        began, turn = turns.left(self.paths, row['id'])
        # The log dates an end some milliseconds after the time the host gave, which ``turn_seen_at`` holds.
        if began is None and turn is not None and _age(row['turn_seen_at'], _moment(turn['ts'])) > 1:
            self.turn_ended(row, turn['ts'], turn.get('error'), turn.get('error_kind'),
                            failed=turn.get('status') == 'error')
            return
        if row['state'] == 'waiting':
            if began is None or began < (row['turn_seen_at'] or ''):
                return
            with self.app.database.read() as uow:
                last = store.last_update(uow.connection, row['id'])
            if last is not None and last['kind'] in store.ASKED:
                return
        with self._write('cut') as uow:
            unchanged = {key: row[key] for key in ('turn_seen_at', 'end_reason')}
            if store.change_if(uow.connection, row['id'], (row['state'],), same=unchanged, state='waiting',
                               turn_seen_at=self.now()):
                self.deliver(uow, row, store.CUT, CUT)

    def turn_ended(self, row, finished, error, error_kind, *, failed) -> None:
        """Reads first (the reply may ask the host), then one short conditional write."""
        with self.app.database.read() as uow:
            current = store.get(uow.connection, row['id'])
            last = store.last_update(uow.connection, row['id'])
        if current is None or current['state'] not in ('running', 'waiting') or current['end_reason'] == 'done':
            return
        since, age = current['turn_seen_at'] or '', _age(finished, self.clock())
        # ``waiting``: the turn reported, or the program started it. Only a turn its manager started leaves ``running``.
        asked = current['state'] == 'waiting' and last is not None and last['kind'] in store.ASKED
        kind = text = None
        if failed and not (asked and last['created_at'] >= since):
            full = error_kind == account_errors.CONTEXT_FULL
            replaced = full and self.replaced_when_full(row['id'])
            if replaced and age < REPLACE_SECONDS:
                return                          # the program is about to go on in a fresh conversation
            if full and not replaced:
                kind, text = store.CANNOT_CONTINUE, TOO_LONG
            elif REFUSED_PICTURE.search(error or ''):
                kind, text = store.CANNOT_CONTINUE, PICTURE.format(error=error)
            else:
                kind, text = store.FAILED, FAILED.format(error=error or 'no reason was given')
            if (kind == store.CANNOT_CONTINUE and current['state'] == 'waiting'
                    and store.cannot_continue(current, last)):
                kind = None                     # told already, and the program tried it once more by itself
        elif not failed and not asked:
            kind, text = 'reply', self.last_reply(row['id'], since)
            if text is None and age < SETTLE_SECONDS:
                return                          # its text may still be on the way: the next pass looks again
        with self._write('turn_ended') as uow:
            unchanged = {key: current[key] for key in ('turn_seen_at', 'end_reason')}
            moved = store.change_if(uow.connection, row['id'], (current['state'],), same=unchanged,
                                    turn_seen_at=finished, state='waiting')
            if moved and kind is not None:      # not moved: a report, a stop or another turn came first
                self.deliver(uow, current, kind, text or NO_TEXT)

    def replaced_when_full(self, agent_id) -> bool:
        compaction = getattr(self.runtime, 'compaction', None)
        return compaction is not None and compaction.enabled and not compaction.blocked(agent_id)

    def last_reply(self, agent_id, since) -> str | None:
        """The last words the session wrote after ``since``: older ones belong to an earlier turn."""
        try:
            with self.app.database.read() as uow:
                owner = installation_owner(uow)
            entries = self.runtime.native_chat.state(owner, agent_id, limit=10)['entries']
            texts = [entry['text'] for entry in entries if entry.get('speaker') == 'agent' and entry.get('text')
                     and (entry.get('timestamp') or '') > since]
            if texts:
                return texts[-1][:MESSAGE_LIMIT]
        except Exception:  # noqa: BLE001 - the turn still gets its update
            LOG.warning('session %s: last reply not read', agent_id)
        return None

    def finish(self, row) -> None:
        identity = row['id']
        self.close_host(identity)
        with self._write('finish') as uow:
            if not store.change_if(uow.connection, identity, store.LIVE_STATES, state='ended', ended_at=self.now()):
                return
            self.abandon_run(uow.connection, identity, 'The session ended before the run was finished')
            fresh = store.get(uow.connection, identity)
        folder.write_record(self.paths, fresh)
        self.forget(identity)

    def crash(self, session_id, reason) -> None:
        with self._write('crash') as uow:
            current = store.get(uow.connection, session_id)
            if current is None or not store.change_if(uow.connection, session_id, store.OPEN_STATES, state='crashed',
                                                      ended_at=self.now(), end_reason='crashed'):
                return
            self.abandon_run(uow.connection, session_id, f'The session crashed: {reason}')
            self.deliver(uow, current, 'crashed', f'The session "{current["title"]}" crashed: {reason}. It was not '
                                                  f'restarted. {CRASH_LINE}')
            fresh = store.get(uow.connection, session_id)
        folder.write_record(self.paths, fresh)
        self.forget(session_id)

    def abandon_run(self, connection, session_id, reason) -> None:
        """The outside pass of the workflow runs then cancels its engine run."""
        connection.execute(
            "UPDATE workflow_runs SET state='abandoned',finished_at=?,result_json=? "
            "WHERE id=? AND state IN ('queued','running')",
            (self.now(), json.dumps({'reason': reason, 'code': 'session_ended'}), session_id))

    def refuse_in_uow(self, uow, session_id, reason) -> None:
        """The engine refused the run of a session that has not opened: it never starts, and its manager is told."""
        current = store.get(uow.connection, session_id)
        if current is None or current['state'] != 'queued':
            return
        store.change(uow.connection, session_id, state='crashed', ended_at=self.now(), end_reason='refused')
        self.deliver(uow, current, 'crashed', f'The session "{current["title"]}" was not started: the workflow run was '
                                              f'refused ({reason}).')

    def retire(self, row) -> None:
        identity = row['id']
        if self.gone(identity) is not True:
            return
        try:
            with self.app.database.read() as uow:
                from qorqut.native_chat import store as chat_store
                pending = [item for item in chat_store.agent_captures(uow.connection, identity)
                           if not item['finalized']]
        except Exception:  # noqa: BLE001 - captured is not known: the grace period decides
            pending = [None]
        if pending and _age(row['ended_at'], self.clock()) < CAPTURE_GRACE_SECONDS:
            return
        with self._write('retire') as uow:
            self.activate(uow, identity, False)
            fresh = store.get(uow.connection, identity)
        if fresh is not None:
            try:      # a cancelled run or a stop wrote no record: the folder gets the final state now
                folder.write_record(self.paths, fresh)
            except Exception:  # noqa: BLE001
                LOG.warning('session %s: record not written', identity)
        self.forget(identity)


def register(runtime, **kwargs) -> Sessions:
    return Sessions(runtime, **kwargs).register()
