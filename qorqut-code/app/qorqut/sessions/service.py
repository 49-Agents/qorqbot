"""Sessions: on-demand agent sessions that Ordubashy starts, talks to, and hears from.

Tools (all at Global):

* Ordubashy: ``sessions_start`` (apply writes a ``queued`` row, the agent and the folder), ``sessions_wait``,
  ``sessions_send``, ``sessions_stop``, ``sessions_list``, ``sessions_get``, ``sessions_type_save`` (Signoff),
  ``sessions_types_list``.
* The session: ``session_report`` (``done``, ``question`` or ``blocked``).

Which role may call which is the host's policy (``composition.policy._sessions``); each handler proves the identity again.

The pass (``Sessions.step``, called from the Chat backend's loop, paced, never raising) is the one place that opens a
conversation: it opens ``queued`` sessions up to the cap (so it is also the queue), watches the live ones, ends a session whose
``done`` turn has finished, and deactivates the agent of an ended session once its transcript is captured.

Every turn the manager starts ends in one update: the session's own report, else ``reply`` (the turn's own closing text),
``failed`` (its error), ``cannot_continue`` (its conversation takes no further message), ``cut`` (its process was stopped in the
middle of its work: a release, a restart of the computer) or ``crashed`` (its process died). Nothing that was cut or crashed is
started again. A session that asked is left as it is until its manager answers, unless a turn the program started fails.
``turn_seen_at`` is the time until which everything is told. What a session is shown as: ``view.py``.

Every update is recorded in ``session_updates`` and delivered to Ordubashy the way an agent's direct message is (an
``agent_messages`` row and its inbox event, ``inbox/messages.py``), so the full text reaches his conversation. ``sessions_wait``
does not wait: it returns the updates still unread and marks them and their inbox events read; acknowledging the inbox event
marks the update read too.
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

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import (DomainError, ExpectedTarget, FieldChange, PreparedChange, PreviewResource,
                                        StructuredPreview, new_id, plain)

from qorqut.agents.models import AgentProfile
from qorqut.agents.operations import published_role_pin
from qorqut.experience.access import at_global
from qorqut.management.identity import configured_ordubashy, installation_owner

from qorqut.managed_runtime import account_errors, session_models

from . import choice, folder, grants, left, public_acts, store, task_context, turns, types, view as shown
from .schema import SESSIONS

LOG = logging.getLogger(__name__)

CAP = 8                         # sessions in a conversation at once; the rest wait as ``queued``
STEP_SECONDS = 3.0
# The updates one ``sessions_wait`` answers with, counted as they are sent: below the result size limit, so the answer is never
# cut after an update was marked read. What does not fit stays unread, for the next call.
WAIT_CHARS = 32_000
NOTHING_NEW = 'Nothing new. The next report comes as a notice.'
OPEN_ATTEMPTS = 3
OPEN_BATCH = 4                  # sessions begun in one pass: the host manager runs at most this many starts at once
BUSY_CODES = ('open_busy', 'session_opening')   # the host manager is full: not a failure of this session
BUSY_SECONDS = 5.0
ENDED_BATCH = 20
RETRY_SECONDS = 20.0
CAPTURE_GRACE_SECONDS = 300.0   # an ended session's agent is deactivated after its capture, or this long after it ended
SESSION_ROLE = 'session'
PENDING = ''                    # the model of a scheduled session the pass has not settled yet
CRASH_LINE = 'File a to-read Signoff for the owner saying that this session crashed and what you did about it.'
NO_TEXT = 'The turn ended without a report and without a closing text.'
FAILED = 'The turn failed and its work stopped there: {error}'
CUT = ('This session was stopped in the middle of its work. Nothing goes on by itself. Check what it had already done or sent, '
       'then tell it with sessions_send what is left.')
TOO_LONG = 'This session cannot continue: its conversation is too long for its model. Start a new session for what is left.'
PICTURE = ('This session cannot continue: its model refuses a picture in the conversation ({error}). Change its model with '
           'sessions_model_set and send again, or start a new session for what is left.')
REFUSED_PICTURE = re.compile(r'\b400\b.*(\bimage|\bpicture|\bvision\b|\bonly text\b)', re.I | re.S)
SETTLE_SECONDS = 15.0           # how long the text of a turn may take to reach the captured conversation
REPLACE_SECONDS = 30.0          # how long the replacement of a full conversation may take to begin
BROWSER_NOTE = 'This session used the browser. Close every browser tab that is no longer needed.'
MESSAGE_LIMIT = 8000
REPORT_KINDS = ('done', 'question', 'blocked')
GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
TASK_IDS = {'type': 'array', 'maxItems': 20, 'items': IDENTITY}
WORKFLOW = {'type': 'string', 'minLength': 3, 'maxLength': 200, 'pattern': '/',
            'description': 'A saved workflow, package-id/entry-id: the session works its steps.'}

DESCRIPTIONS = {
    'sessions_start': (
        'Start a session: an on-demand agent for one piece of work. title, brief (what to do, what done looks like), type '
        '(sessions_types_list; default general), task_ids it works for, toolkits (plugin or extension ids; you can only give '
        'what you hold yourself and what allows sessions, else the start is refused; fixed for the session), model (a name of '
        'the model list in sessions_types_list, which says what a model cannot do) or client (claude or codex), effort. '
        'Or a workflow (package-id/entry-id) with its arguments: the session is one run of it, its kickoff is the brief (a brief '
        'you add is a note to it) and the workflow\'s package is added to its toolkits; missing_tools in the answer names tools '
        'its text uses that the session was not given. The session starts right away and opens when there is room (at most %d at once, '
        'the rest wait). Its updates reach you as messages; do not wait for them.' % CAP),
    'sessions_wait': ('Read the unread updates of your sessions (or of session_id), oldest first, and mark them read. It does not '
                      'wait: the next report comes as a notice.'),
    'sessions_send': ('Send a message to a session (it is steered if it is working, woken if not). A cut, ended or crashed session goes on '
                      'in the same conversation. One that cannot continue refuses it and says why.'),
    'sessions_model_set': ('Change the model and/or effort of a session. model is a name of the model list in sessions_types_list '
                           '(same client as the session). takes_effect in the answer says when: a running session goes on with a '
                           'model of the same provider at once; for any other its process closes after the current turn and your '
                           'next sessions_send continues the same conversation on the new model.'),
    'sessions_stop': 'Stop a session: its conversation is closed and the session ends. One that has already ended just answers its state.',
    'sessions_list': ('List sessions by state (active or all), task_id or title or brief query; task_id defaults state to all. Each shows '
                      'its state now: queued, starting, running (also its background work), question, blocked, turn_ended (without a report), '
                      'failed, cut (stopped in the middle of its work), cannot_continue, done, ended (stopped) or crashed; the reason; '
                      'and last_activity_at.'),
    'sessions_get': 'Read one session: its state now (as in sessions_list), record, brief, folder and latest updates.',
    'sessions_type_save': 'Save an agent type (id, title, description, instructions, toolkits, client, model, effort). The owner approves it in Signoff.',
    'sessions_types_list': 'List the agent types a session can start from, and the models with what each cannot do.',
    'session_report': ('Report to your manager: kind done (the work is finished; text says what was done, output is optional), '
                       'question (you need an answer to go on) or blocked (you cannot go on). Then end your turn. done ends this '
                       'session and its hold on its browser tabs: while a tab must stay open for a later step, report question.'),
    'public_act_check': public_acts.CHECK_DESCRIPTION,
}


def start_id(ctx, options) -> str:
    return str(uuid5(NAMESPACE_URL, f'session:{ctx.principal_id}:{options.idempotency_key}'))


def run_kickoff(run: dict, add: str | None, brief: str, holds: str = '') -> str:
    """The first message of a workflow session: the run to read, the note Ordubashy added to it, and what holds on its Tasks.
    Tagged as a workflow message, so Chat never shows or indexes it as something the owner wrote."""
    from qorqut.experience.runs import TAG
    from qorqut.workflow_runs.runs import REQUESTED_BY
    lines = [f'Workflow run: {" ".join((run["description"] or run["workflow_ref"]).split())}', f'Run: {run["id"]}',
             f'Workflow: {run["workflow_ref"]}', f'Requested by: {REQUESTED_BY[run["requested_kind"]]}']
    if add:
        lines.append(add)
    lines.append('This session was started for this run alone. Call workflow_run_get to read the run and its first step. Work the '
                 'steps in order and mark each with workflow_step_done. A step handed in for review waits for Ordubashy: end '
                 'your turn and wait for his message. When every step is finished, call workflow_run_finish with a summary and '
                 'the output; that reports done and ends this session, so do not also call session_report done. Use '
                 'session_report question or blocked when you cannot go on. Nobody but Ordubashy reads this conversation.')
    at = brief.find('Workflow run of ')
    prefix, rest = (brief[:at].strip(), brief[at:]) if at >= 0 else ('', brief)
    note = rest.split('\n\n', 1)[1].strip() if '\n\n' in rest else ''
    for title, text in (('Instructions of this kind of session', prefix), ('Note from Ordubashy', note)):
        if text:
            lines.append(f'{title}:\n{text}')
    if holds:
        lines.append(holds)
    return f'<{TAG}>\n' + '\n'.join(lines) + f'\n</{TAG}>'


def _moment(at: str) -> datetime:
    return datetime.fromisoformat(at.replace('Z', '+00:00'))


def _age(then: str | None, now: datetime) -> float:
    try:
        return (now - _moment(then)).total_seconds()
    except (AttributeError, ValueError):
        return 1e9


class Sessions:
    def __init__(self, runtime, *, clock=utc_clock, monotonic=time.monotonic, cap=CAP, spawn=None, step_seconds=STEP_SECONDS):
        self.runtime, self.app, self.clock, self.monotonic, self.cap = runtime, runtime.application, clock, monotonic, cap
        self.spawn, self.step_seconds = spawn or self._thread, step_seconds
        self.lock, self.outcomes = threading.Lock(), {}
        self.opening, self.absent, self.attempts, self.paused, self._next = set(), {}, {}, {}, 0.0
        self.booted = False
        self.acts = public_acts.PublicActs(runtime)

    # ----- registration -------------------------------------------------------------------------------------------------

    def register(self):
        registry = self.runtime.registry
        base = dict(scope_kinds=frozenset({'global'}), global_capability='read_global_context',
                    resolve_namespace=lambda ctx, args: 'global')
        shared, agent = frozenset({'mcp', 'dashboard'}), frozenset({'mcp'})
        sid = {'session_id': IDENTITY}

        def read(name, properties, required, handler):
            registry.register(OperationDescriptor(name, schema({**GLOBAL, **properties}, required), description=DESCRIPTIONS[name],
                                                  effect_kind='read', read=handler, exposure=shared, supports_signoff=False, **base))

        def write(name, properties, required, prepare, apply, *, external=None, signoff=False, exposure=shared):
            registry.register(OperationDescriptor(name, schema({**GLOBAL, **properties}, required), description=DESCRIPTIONS[name],
                                                  effect_kind='records', prepare=prepare, apply=apply, external=external,
                                                  supports_signoff=signoff, exposure=exposure, **base))

        write('sessions_start', {
            'title': {'type': 'string', 'minLength': 1, 'maxLength': 120},
            'brief': {'type': 'string', 'minLength': 1, 'maxLength': 20000},
            'type': {'type': 'string', 'minLength': 2, 'maxLength': 40}, 'task_ids': TASK_IDS,
            'toolkits': {'type': 'array', 'maxItems': 30, 'items': IDENTITY}, 'model': {'type': 'string', 'maxLength': 100},
            'client': {'enum': list(types.CLIENTS)}, 'effort': {'enum': list(types.EFFORTS)},
            'arguments': {'type': 'object', 'maxProperties': 50}, 'workflow': WORKFLOW, 'public_act': public_acts.FIELD}, ('title',),
            self.start_prepare, self.start_apply)
        write('sessions_wait', sid, (), self.wait_prepare, self.wait_apply)
        write('sessions_send', {**sid, 'text': {'type': 'string', 'minLength': 1, 'maxLength': 20000},
                                'public_act': public_acts.SEND_FIELD}, ('session_id', 'text'),
              self.send_prepare, self.send_apply, external=self.send_external)
        write('sessions_model_set', {**sid, 'model': {'type': 'string', 'minLength': 1, 'maxLength': 100}, 'effort': {'enum': list(types.EFFORTS)}},
              ('session_id',), self.model_prepare, self.model_apply, external=self.model_external)
        write('sessions_stop', {**sid, 'reason': {'type': 'string', 'maxLength': 500}}, ('session_id',),
              self.stop_prepare, self.stop_apply, external=self.stop_external)
        read('sessions_list', {'state': {'enum': ['active', 'all']}, 'task_id': IDENTITY,
                               'query': {'type': 'string', 'minLength': 1, 'maxLength': 200}}, (), self.list_read)
        read('sessions_get', sid, ('session_id',), self.get_read)
        write('sessions_type_save', {'type': {'type': 'object'}}, ('type',), self.type_prepare, self.type_apply, signoff=True)
        read('sessions_types_list', {}, (), self.types_read)
        write('session_report', {'kind': {'enum': list(REPORT_KINDS)}, 'text': {'type': 'string', 'minLength': 1, 'maxLength': MESSAGE_LIMIT},
                                 'output': {'type': 'object'}}, ('kind', 'text'), self.report_prepare, self.report_apply, exposure=agent)
        write('public_act_check', {}, (), self.check_prepare, self.check_apply, external=self.check_external, exposure=agent)
        self.runtime.sessions = self
        return self

    # ----- helpers ------------------------------------------------------------------------------------------------------

    def now(self) -> str:
        return timestamp(self.clock)

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global', affected_scope={'kind': 'global'})

    def manager(self, ctx, uow):
        """Ordubashy in person, at Global."""
        ctx = at_global(self.app, ctx, uow)
        if ctx.principal_kind != 'agent' or ctx.principal_id != configured_ordubashy(uow):
            raise DomainError('forbidden', 'Sessions are managed by Ordubashy')
        return ctx

    def session_of(self, ctx, uow):
        """A session in person, at Global; returns the context and its row."""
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
        with self.lock:
            while len(self.outcomes) >= 256:
                self.outcomes.pop(next(iter(self.outcomes)))
            self.outcomes[threading.get_ident(), plan.payload_hash, slot] = outcome

    def take(self, plan, slot=''):
        with self.lock:
            return self.outcomes.pop((threading.get_ident(), plan.payload_hash, slot), None)

    def marker(self, builder, uow, key, text):
        """A plan that changes no row of its own: it still names a target it expects, the session row or the manager's own."""
        row = store.get(uow.connection, key)
        if row is not None:
            resource = builder.expect(ref(SESSIONS, key, None, 'global'), row)
        else:
            # The manager's own row, by existence only: the call must not fail because a row changed meanwhile.
            resource = ref('principals', builder.ctx.principal_id, None, 'global')
            builder.targets[resource] = ExpectedTarget(resource, exists=True)
        builder.policy_effect(resource, builder.operation, text)

    @property
    def paths(self):
        return self.runtime.paths

    def extension_registry(self):
        return getattr(self.runtime, 'extension_registry', None) or getattr(getattr(self.runtime, 'resolver', None), 'extensions', None)

    # ----- start --------------------------------------------------------------------------------------------------------

    def start_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        identity = start_id(ctx, options)
        if store.get(uow.connection, identity) is not None:
            raise DomainError('conflict', 'This session was already started')
        composed = self.compose(uow.connection, ctx.principal_id, args, identity, workflow_selection=self.manager_selection(uow.connection, ctx.principal_id))
        if args.get('public_act'):
            composed['record']['public_act'] = self.acts.named(ctx, args['public_act'], uow)
            composed['effects'].append('May do in the owner\'s name: ' + composed['record']['public_act']['what'])
        builder = self.builder(ctx, 'sessions_start', args, f'Start a session: {args["title"]}')
        principal = builder.expect(ref('principals', identity, None, 'global'), None)
        profile_ref = builder.expect(ref('agent_profiles', identity, None, 'global'), None)
        session_ref = builder.expect(ref(SESSIONS, identity, None, 'global'), None)
        builder.changes += [PreparedChange('record', principal, 'insert_principal', composed['principal']),
                            PreparedChange('record', profile_ref, 'create_profile', composed['profile']),
                            PreparedChange('record', session_ref, 'insert_session', composed['record'])]
        row = composed['row']
        tasks = composed['tasks']
        raw_fields = (
            ('task', tasks[0]) if len(tasks) == 1 else ('tasks', tasks),
            ('workflow', row['workflow_ref']),
            ('type', row['type']),
            ('toolkits', row['toolkits_json']),
            ('client', row['client']),
            ('model', row['model']),
            ('effort', row['effort']),
            ('arguments', row['arguments_json']),
            ('public_act', (args.get('public_act') or {}).get('what')),
            ('brief', args.get('brief') or ''),
        )
        resource = PreviewResource('session', 'new', 'Session')
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(
            resource, tuple(FieldChange(path, None, value) for path, value in raw_fields if value)))
        builder.effects += composed['effects']
        builder.effects.append('The session opens when there is room (at most %d at once).' % self.cap)
        return builder.build()

    def manager_selection(self, connection, manager_id):
        """What the manager himself may choose from: a workflow he cannot see is refused at start."""
        view, resolver = getattr(self.runtime, 'agentic_view', None), getattr(self.runtime, 'resolver', None)
        if view is None or resolver is None:
            return None
        from qorqut_operations.contracts import Principal
        try:
            profile, _ = resolver.profile(Principal(manager_id, 'agent'), connection=connection)
        except TypeError:
            return None
        return view.selection(profile)

    def compose(self, connection, manager_id, args, identity, *, schedule_id=None, workflow_selection=False) -> dict:
        """Everything a start creates, as plain values: the principal, the profile, the session row with its folder text, and
        for a workflow the run it is. Reads only, and never the workflow store (a start made by a schedule calls this inside
        the engine's write unit). ``workflow_selection`` other than ``False`` also checks the workflow and its arguments against
        that selection (``None`` = no instruction view): that is the start a person asked for, checked at start."""
        workflow, arguments = args.get('workflow'), args.get('arguments') or {}
        if not workflow and not args.get('brief'):
            raise DomainError('validation_error', 'Give a brief, or a workflow to run')
        if arguments and not workflow:
            raise DomainError('validation_error', 'arguments belong to a workflow; give the workflow, or put the values in the brief')
        kind = types.get(self.paths, args.get('type') or types.GENERAL)
        if kind is None:
            raise DomainError('validation_error', f'No agent type {args.get("type")!r}; sessions_types_list shows them')
        picked = choice.resolve(args.get('model') or (None if args.get('client') else kind.get('model')),
                                args.get('client') or (None if args.get('model') else kind.get('client')),
                                self.paths)
        effort = args.get('effort') or kind.get('effort')
        task_ids = list(dict.fromkeys(args.get('task_ids') or ()))
        tasks = []
        for task_id in task_ids:
            task_row = connection.execute('SELECT title FROM tasks WHERE id=?', (task_id,)).fetchone()
            if task_row is None:
                raise DomainError('validation_error', f'No Task {task_id}')
            title = task_row['title'] if hasattr(task_row, 'keys') else task_row[0]
            tasks.append(f'{task_id} · {title}' if title else task_id)
        requested = list(args.get('toolkits') if args.get('toolkits') is not None else kind.get('toolkits') or ())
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
        grant = grants.toolkits(self.runtime, connection, manager_id, requested)
        # ``required`` may be a shared package, which every session sees.
        refused = {item: 'you do not hold it' for item in grant.dropped if item != required}
        extensions = self.extension_registry()
        for extension in list(grant.extensions):
            try:
                allowed = extensions._usable(extension).manifest.agents_allowed
                if SESSION_ROLE not in allowed:
                    raise DomainError('forbidden', 'The extension does not allow sessions')
            except (DomainError, AttributeError):
                refused[extension] = 'its extension does not allow sessions'
                if extension == required:
                    raise DomainError('validation_error', f'The workflow\'s package {required} does not allow sessions (its '
                                                          'extension.yaml lists the roles that may use it); a session cannot run it') from None
        if refused:
            raise DomainError('validation_error', 'A session cannot be given ' + '; '.join(
                f'{item} ({why})' for item, why in refused.items()) + '. Do that part yourself, or name toolkits without it')
        given = {*grant.toolkits, *(extensions.on_for(identity, connection=connection, role=SESSION_ROLE) if extensions is not None else ())}
        missing = []
        for toolkit, names in grants.missing_tools(self.app.registry, extensions, workflow_text, given).items():
            having = [item['id'] for item in types.listing(self.paths) if toolkit in (item.get('toolkits') or ())]
            missing.append(f'{toolkit}: {", ".join(names)}' + (f' (type {", ".join(having)} has it)' if having else ''))
        name = f'session-{identity[:8]}'
        at = self.now()
        role = published_role_pin(connection, SESSION_ROLE)
        if role is None:
            if getattr(self.runtime, 'resolver', None) is not None:
                raise DomainError('role_unavailable', 'No session role package is published')
            role = {'id': SESSION_ROLE}
        note = args.get('brief') or ''
        profile = {'schema_version': 2, 'agent_id': identity, 'profile_revision': 1, 'name': name, 'display_name': args['title'][:60],
                   'status': 'active', 'runtime': choice.RUNTIMES[picked['client']], 'role': role,
                   'scope': {'kind': 'ecosystem', 'global_capabilities': grant.capabilities},
                   'assignment_brief': (note or f'Workflow run: {workflow}')[:600], 'plugins': grant.plugins,
                   'tool_policy': {'overrides': {}}, 'presentation': {'icon': 'bot'}, 'created_at': at}
        profile['tool_policy']['overrides'] = grants.clamp(self.runtime, connection, manager_id, profile)
        resolver = getattr(self.runtime, 'resolver', None)
        if resolver is not None:
            profile = AgentProfile.from_dict(profile, resolver.registry).to_dict()
        entry = folder.name_of(at, args['title'], identity)
        what = (f'Workflow run of {workflow}.' + (f'\n\n{note}' if note else '')) if workflow else note
        text = what if not kind.get('instructions') else kind['instructions'].rstrip() + '\n\n' + what
        row = {'id': identity, 'type': kind['id'], 'title': args['title'], 'manager_id': manager_id, 'state': 'queued',
               'task_ids_json': task_ids, 'workflow_ref': workflow, 'arguments_json': arguments,
               'toolkits_json': grant.toolkits, 'client': picked['client'], 'model': picked['name'], 'effort': effort,
               'schedule_id': schedule_id, 'folder': folder.relative(kind['id'], entry), 'uses_browser': 0, 'created_at': at,
               'started_at': None, 'ended_at': None, 'end_reason': None, 'turn_seen_at': None, 'resume_text': None}
        run = None
        if workflow:
            # The session is one run of the workflow: the run is the session's own, its agent is the session. The engine run is
            # started on the workflow runs' outside pass; the session opens once it exists.
            run = {'id': identity, 'workflow_ref': workflow, 'description': '', 'agent_id': identity, 'session': 'fresh',
                   'state': 'queued', 'requested_by': None if schedule_id else manager_id,
                   'requested_kind': 'schedule' if schedule_id else 'coordinator', 'schedule_id': schedule_id,
                   'arguments_json': arguments, 'engine_run_id': None, 'engine_settled_at': None, 'conversation_id': None,
                   'attempts': 0, 'queued_at': at, 'started_at': None, 'seen_at': None, 'finished_at': None, 'closed_at': None,
                   'result_json': None}
        effects = [f'Type {kind["id"]}; model {picked["name"]} on {picked["client"]}; folder operations/{row["folder"]}.',
                   'Toolkits granted: ' + (', '.join(grant.toolkits) or 'none')
                   + '.']
        if missing:
            effects.append('The workflow uses tools this session is not given: ' + '; '.join(missing) + '.')
        if workflow:
            effects.append(f'Workflow: {workflow}; inputs: ' + (json.dumps(arguments, sort_keys=True) if arguments else 'none') + '.')
        effects.append(('Note to the run: ' if workflow else 'Brief: ') + (text[:300] + ('…' if len(text) > 300 else '')))
        return {'principal': {'id': identity, 'kind': 'agent', 'display_name': args['title'][:60], 'active': True, 'created_at': at},
                'profile': {'profile': profile, 'workspace': str(folder.real(self.paths, row)), 'created_at': at},
                'record': {'row': row, 'brief': text, 'extensions': grant.extensions, 'model': picked['model'],
                           'client': picked['client'], 'effort': effort, 'run': run, 'missing_tools': missing},
                'effects': effects, 'missing_tools': missing, 'toolkits': list(grant.toolkits), 'row': row,
                'tasks': tasks, 'model': picked['name'], 'client': picked['client'], 'effort': effort, 'type': kind['id']}

    def start_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        principal, profile, record = (plain(change.values) for change in plan.changes[:3])
        session = self.create(uow, principal, profile, record)
        return {'session': session, **({'run_id': session['id']} if record.get('run') else {}),
                **({'missing_tools': record['missing_tools']} if record['missing_tools'] else {})}

    def create(self, uow, principal, profile, record) -> dict:
        """Write what ``compose`` made: the principal, the agent, the session row (``queued``), the run of a workflow, the
        extension switches, and the folder. The pass opens the session when there is room."""
        row = record['row']
        uow.repository('principals').insert(principal)
        data = profile['profile']
        uow.repository('agent_profiles').insert({'agent_id': row['id'], 'principal_id': row['id'], 'name': data['name'],
                                                 'workspace': profile['workspace'], 'status': 'active', 'profile_json': data,
                                                 'revision': 1, 'created_at': profile['created_at']})
        uow.repository(SESSIONS).insert({key: (json.dumps(value) if key.endswith('_json') else value) for key, value in row.items()})
        if record.get('public_act'):
            public_acts.save(uow.connection, row['id'], record['public_act'], row['created_at'])
        if record.get('run'):
            from qorqut.workflow_runs.schema import RUNS
            uow.repository(RUNS).insert(record['run'])
        registry = self.extension_registry()
        for extension in record['extensions']:
            registry.switch(extension, row['id'], True, uow=uow)
        # The folder, the brief and the owner's link: files, written once, safe to repeat.
        folder.create(self.paths, store.get(uow.connection, row['id']), record['brief'])
        launch = {key: value for key, value in (('client', record['client']), ('model', record['model']), ('effort', record['effort']))
                  if value is not None}
        try:
            from qorqut.managed_runtime import options
            options.write(self.paths, row['id'], **launch)
        except Exception:  # noqa: BLE001 - the options are written again when the session opens
            LOG.warning('session %s: launch options not written yet', row['id'])
        return self.view(store.get(uow.connection, row['id']), uow.connection)

    def check_scheduled(self, uow, ref: dict) -> None:
        """What a saved start needs that only the database can say: a manager, a brief or a workflow, the Tasks. Nothing is read
        from a file, because the schedule engine calls this inside its one write unit."""
        if not configured_ordubashy(uow):
            raise DomainError('validation_error', 'There is no Ordubashy to manage the sessions of this schedule')
        if not ref.get('workflow') and not ref.get('brief'):
            raise DomainError('validation_error', 'Give a brief, or a workflow to run')
        if ref.get('arguments') and not ref.get('workflow'):
            raise DomainError('validation_error', 'arguments belong to a workflow; give the workflow, or put the values in the brief')
        for task_id in dict.fromkeys(ref.get('task_ids') or ()):
            if uow.connection.execute('SELECT 1 FROM tasks WHERE id=?', (task_id,)).fetchone() is None:
                raise DomainError('validation_error', f'No Task {task_id}')

    def start_scheduled(self, uow, schedule: dict) -> str:
        """A run of a session schedule: the saved start, queued now, with no Signoff (the card that made the schedule was the
        approval). Inside the schedule engine's write unit, so it touches only the database: the row, its agent with the bare
        session role and the run of a workflow. The type, the toolkits, the model and the folder are settled when the sessions
        pass opens it (``compose_pending``); a type or workflow that is gone is found there and refuses the session."""
        ref = schedule['action_ref_json']
        self.check_scheduled(uow, ref)
        manager = configured_ordubashy(uow)
        identity, at = new_id(), self.now()
        kind = ref.get('type') or types.GENERAL
        title = ref.get('title') or 'Scheduled session'
        role = published_role_pin(uow.connection, SESSION_ROLE) or {'id': SESSION_ROLE}
        workflow, arguments = ref.get('workflow'), ref.get('arguments') or {}
        profile = {'schema_version': 2, 'agent_id': identity, 'profile_revision': 1, 'name': f'session-{identity[:8]}',
                   'display_name': title[:60], 'status': 'active', 'runtime': choice.RUNTIMES[ref.get('client') or 'claude'],
                   'role': role, 'scope': {'kind': 'ecosystem', 'global_capabilities': list(grants.DEFAULT_CAPABILITIES)},
                   'assignment_brief': (ref.get('brief') or f'Workflow run: {workflow}')[:600], 'plugins': [],
                   'tool_policy': {'overrides': {}}, 'presentation': {'icon': 'bot'}, 'created_at': at}
        row = {'id': identity, 'type': kind, 'title': title, 'manager_id': manager, 'state': 'queued',
               'task_ids_json': list(dict.fromkeys(ref.get('task_ids') or ())), 'workflow_ref': workflow, 'arguments_json': arguments,
               'toolkits_json': [], 'client': ref.get('client') or 'claude', 'model': PENDING, 'effort': ref.get('effort'),
               'schedule_id': schedule['id'], 'folder': folder.relative(kind, folder.name_of(at, title, identity)), 'uses_browser': 0,
               'created_at': at, 'started_at': None, 'ended_at': None, 'end_reason': None, 'turn_seen_at': None, 'resume_text': None}
        uow.repository('principals').insert({'id': identity, 'kind': 'agent', 'display_name': title[:60], 'active': True,
                                             'created_at': at})
        uow.repository('agent_profiles').insert({'agent_id': identity, 'principal_id': identity, 'name': profile['name'],
                                                 'workspace': str(folder.real(self.paths, row)), 'status': 'active',
                                                 'profile_json': profile, 'revision': 1, 'created_at': at})
        uow.repository(SESSIONS).insert({key: (json.dumps(value) if key.endswith('_json') else value) for key, value in row.items()})
        if workflow:
            from qorqut.workflow_runs.schema import RUNS
            uow.repository(RUNS).insert({
                'id': identity, 'workflow_ref': workflow, 'description': '', 'agent_id': identity, 'session': 'fresh',
                'state': 'queued', 'requested_by': None, 'requested_kind': 'schedule', 'schedule_id': schedule['id'],
                'arguments_json': arguments, 'engine_run_id': None, 'engine_settled_at': None, 'conversation_id': None,
                'attempts': 0, 'queued_at': at, 'started_at': None, 'seen_at': None, 'finished_at': None, 'closed_at': None,
                'result_json': None})
        self.acts.start_run(uow.connection, identity, schedule, at)
        self.switch_scheduled(uow, manager, identity, ref)
        return identity

    def switch_scheduled(self, uow, manager, identity, ref) -> None:
        """Switch on, for the new session, the extensions its saved start names (toolkits and the workflow's package), before its
        engine run starts: the run reads the workflow through the agent's selection, which hides a package whose extension is
        not in effect for it. Database and in-memory registry only (no file); what cannot be switched is left for
        ``compose_pending``, which refuses the session with the reason."""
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
        """Settle a scheduled session as the pass opens it: the type, the toolkits, the model, the profile and the folder, made
        from the saved start of its schedule, outside any schedule write unit. True when the session can open. A saved start
        that no longer holds (the type or workflow is gone, a toolkit is no longer allowed, the schedule is gone) refuses the
        session and pauses its schedule, with the reason Ordubashy is told."""
        try:
            with self.app.database.read() as uow:
                found = uow.repository('schedules', project_id=None).get(row['schedule_id']) if row['schedule_id'] else None
                if found is None:
                    raise DomainError('validation_error', 'The schedule of this session no longer exists')
                composed = self.compose(uow.connection, row['manager_id'], found['action_ref_json'], row['id'],
                                        schedule_id=row['schedule_id'])
        except DomainError as error:
            self.refuse_open(row, error.message)
            return False
        record = composed['record']
        values = record['row']
        with self.app.database.transaction(operation='sessions.compose') as uow:
            current = store.get(uow.connection, row['id'])
            if current is None or current['state'] != 'starting' or current['model'] != PENDING:
                return False
            agent = uow.repository('agent_profiles').get(row['id'])
            # The stored profile names its own revision, and the resolver refuses a row whose two disagree.
            profile = dict(composed['profile']['profile'], profile_revision=agent['revision'] + 1)
            uow.repository('agent_profiles').update(
                row['id'], {'profile_json': profile, 'workspace': composed['profile']['workspace']},
                expected_revision=agent['revision'])
            store.change(uow.connection, row['id'], type=values['type'], client=values['client'], model=values['model'],
                         effort=values['effort'], toolkits_json=json.dumps(values['toolkits_json']), folder=values['folder'])
            registry = self.extension_registry()
            for extension in record['extensions']:
                registry.switch(extension, row['id'], True, uow=uow)
            folder.create(self.paths, store.get(uow.connection, row['id']), record['brief'])
        return True

    def refuse_open(self, row, reason) -> None:
        """A scheduled session that cannot open: it ends as refused, its run is abandoned, and its schedule is paused (the
        engine's own pause, with the reason) so it does not fire into the same refusal again."""
        with self.app.database.transaction(operation='sessions.refuse') as uow:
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
                schedules.update(found['id'], {'status': 'paused', 'paused_reason': reason, 'paused_by': None, 'next_at': None},
                                 expected_revision=found['revision'])

    # ----- views --------------------------------------------------------------------------------------------------------

    def view(self, row, connection, *, detail=False):
        out = shown.row_view(row, store.last_update(connection, row['id']), shown.look(self.runtime, row))
        out['folder'] = 'operations/' + row['folder']
        if detail:
            out['brief'] = folder.read_brief(self.paths, row)
            out['toolkits'] = store.decoded(row)['toolkits_json']
            out['updates'] = [store.update_view(item) for item in store.updates_of(connection, row['id'], limit=10)]
        return out

    def list_read(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        state = args.get('state', 'all' if args.get('task_id') else 'active')
        rows = store.listing(uow.connection, states=store.OPEN_STATES if state == 'active' else None,
                             manager_id=ctx.principal_id)
        if args.get('task_id'):
            rows = [row for row in rows if args['task_id'] in store.decoded(row)['task_ids_json']]
        if args.get('query'):
            query = args['query'].casefold()
            rows = [row for row in rows if query in row['title'].casefold()
                    or query in (folder.read_brief(self.paths, row) or '').casefold()]
        return {'sessions': [self.view(row, uow.connection) for row in rows]}

    def get_read(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        return {'session': self.view(self.own(uow, ctx, args['session_id']), uow.connection, detail=True)}

    def types_read(self, ctx, args, options, uow):
        self.manager(ctx, uow)
        return {'types': types.listing(self.paths), 'models': session_models.listing(self.paths)}

    # ----- types --------------------------------------------------------------------------------------------------------

    def type_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        value = types.validate(args['type'])
        if types.conflicts(self.paths, value['id']):
            raise DomainError('validation_error', f'{value["id"]} is the folder of an agent that exists; choose another type id')
        builder = self.builder(ctx, 'sessions_type_save', args, f'Save the agent type {value["id"]}')
        target = builder.expect(ref('principals', ctx.principal_id, None, 'global'), uow.repository('principals').get(ctx.principal_id))
        builder.changes.append(PreparedChange('record', target, 'save_type', value))
        existing = types.get(self.paths, value['id'])
        field_order = ('id', 'title', 'description', 'toolkits', 'client', 'model', 'effort', 'workflow', 'instructions')
        if existing is None:
            resource = PreviewResource('agent_type', 'new', 'Agent type')
            fields = tuple(FieldChange(key, None, value.get(key)) for key in field_order if value.get(key))
        else:
            resource = PreviewResource('agent_type', value['id'], f'Agent type: {value["id"]}')
            fields = tuple(FieldChange(key, existing.get(key), value.get(key)) for key in field_order
                           if existing.get(key) != value.get(key))
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(resource, fields))
        builder.effects.append(f'Writes operations/agents/{value["id"]}/type.yaml. Toolkits: {", ".join(value["toolkits"]) or "none"}.')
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
        """A report of the session to its manager: ``done`` ends the session after its turn. The workflow run that finishes a
        session's run reports ``done`` through here too."""
        if kind == 'done':
            used = uow.connection.execute('SELECT 1 FROM browser_turns WHERE parent_principal_id=? LIMIT 1', (row['id'],)).fetchone()
            if used or row['uses_browser']:
                text = text + '\n\n' + BROWSER_NOTE
                store.change(uow.connection, row['id'], uses_browser=1)
            # The session ends when this turn does; until then ``end_reason`` marks that it reported.
            store.change(uow.connection, row['id'], end_reason='done')
        else:
            store.change(uow.connection, row['id'], state='waiting')
        return self.deliver(uow, row, kind, text, output)

    def deliver(self, uow, row, kind, text, output=None) -> str:
        """Record an update and deliver it to the manager as a direct message, as ``agents_message_send`` writes one."""
        update_id, at = new_id(), self.now()
        # The report of its end also names what the session leaves behind, in the text and beside it in the notice.
        over = left.unattended(self.app, uow, row['manager_id'], row['id']) if kind in ('done', 'crashed') else {}
        body = f'Session "{row["title"]}" ({row["id"]}): {kind}\n\n{text}'[:MESSAGE_LIMIT + 400] + left.lines(over)
        text += left.lines(over)
        event_id = None
        recipient = row['manager_id']
        if uow.repository('principals').get(recipient) is not None:
            event_id = uow.connection.execute(
                'INSERT INTO inbox_events(project_id,source_type,source_id,actor_id,event_type,summary,visibility_json,created_at) '
                "VALUES(NULL,'agent_messages',?,?,'direct_message',?,?,?)",
                (update_id, row['id'], body[:160], json.dumps(over, sort_keys=True), at)).lastrowid
            uow.connection.execute(
                'INSERT INTO agent_messages(id,event_id,project_id,sender_id,recipient_id,reply_to,thread_id,body,created_at,'
                'current_sender_id,current_recipient_id) VALUES(?,?,NULL,?,?,NULL,?,?,?,?,?)',
                (update_id, event_id, row['id'], recipient, update_id, body, at, row['id'], recipient))
            uow.connection.execute('INSERT INTO inbox_deliveries(agent_id,event_id) VALUES(?,?)', (recipient, event_id))
        store.add_update(uow.connection, update_id=update_id, session_id=row['id'], kind=kind, text=text, output=output,
                         event_id=event_id, at=at)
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
        """One write reads and marks: a second call finds the update read, and a notice not yet typed finds its event handled."""
        ctx = self.manager(ctx, uow)
        unread = store.unread(uow.connection, manager_id=ctx.principal_id, session_id=plain(plan.arguments).get('session_id'))
        if not unread:
            return {'note': NOTHING_NEW}
        at, shown, size = self.now(), [], 0
        for update in unread:
            view = store.update_view(update)
            del view['read_at']
            view = {'title': update['title'], **view}
            size += len(json.dumps(view))
            if shown and size > WAIT_CHARS:
                break
            store.mark_read(uow.connection, update, at)
            shown.append(view)
        left = len(unread) - len(shown)
        return {'updates': shown, **({'not_shown': left, 'next': 'Call sessions_wait again for the rest.'} if left else {})}

    # ----- send and stop ------------------------------------------------------------------------------------------------

    def send_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, args['session_id'])
        if row['state'] in ('queued', 'starting'):
            raise DomainError('invalid_transition', f'This session has not started yet ({row["state"]}); wait for its first update')
        last = store.last_update(uow.connection, row['id'])
        if store.cannot_continue(row, last):
            raise DomainError('invalid_transition', last['text'])
        if row['state'] in store.LIVE_STATES and row['end_reason'] == 'done':
            raise DomainError('invalid_transition', 'This session reported done and is ending; send again in a few seconds to reopen it')
        if row['state'] in ('ended', 'crashed') and store.count_live(uow.connection) >= self.cap:
            raise DomainError('busy', f'%d sessions are working; stop one, then send again' % self.cap)
        builder = self.builder(ctx, 'sessions_send', args, 'Send a message to a session')
        if args.get('public_act'):
            builder.effects.append('May do in the owner\'s name: ' + self.acts.named(ctx, args['public_act'], uow)['what'])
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
        if self.gone(row['id']) is True:        # its host closed (idle, or a restart): the message reopens the conversation
            self.keep(plan, 'reopen')
            return
        from qorqut.native_chat.contracts import InputRequest, STATE_SUBMITTED, STATE_WAITING, TYPE_DIRECT
        chat = self.runtime.native_chat
        chat.opener.turn_on(row['id'])
        self.keep(plan, self.now())             # before the message: a turn it starts can fail at once
        result = chat.arbiter.submit(InputRequest(row['id'], TYPE_DIRECT, 'session-send:' + plan.payload_hash[:32],
                                                  message, wait=True, steer=True, principal_id=row['manager_id']))
        if getattr(result, 'state', None) not in (STATE_SUBMITTED, STATE_WAITING):
            raise DomainError('operation_unavailable', 'The message was not delivered; send it again', retryable=True)

    def send_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        args = plain(plan.arguments)
        sent = self.take(plan)
        message, act = self.take(plan, 'message')
        row = self.own(uow, ctx, args['session_id'])
        if act:
            public_acts.save(uow.connection, row['id'], act, self.now())
        if row['state'] in ('ended', 'crashed'):
            if store.count_live(uow.connection) >= self.cap:
                raise DomainError('busy', '%d sessions are working; stop one, then send again' % self.cap)
            self.activate(uow, row['id'], True)
            if not store.change_if(uow.connection, row['id'], ('ended', 'crashed'), state='queued', ended_at=None, end_reason=None,
                                   resume_text=message):
                raise DomainError('conflict', 'The session changed meanwhile; send again')
            return {'session_id': row['id'], 'state': 'queued', 'reopened': True}
        if sent == 'reopen' and row['state'] in ('running', 'waiting') and row['end_reason'] != 'done':
            if store.change_if(uow.connection, row['id'], ('running', 'waiting'), state='queued', resume_text=message):
                self.paused.pop(row['id'], None)
                return {'session_id': row['id'], 'state': 'queued', 'reopened': True}
        if sent not in (None, 'reopen') and store.change_if(uow.connection, row['id'], ('waiting',), state='running', turn_seen_at=sent):
            return {'session_id': row['id'], 'state': 'running', 'reopened': False}
        return {'session_id': row['id'], 'state': row['state'], 'reopened': False}

    # ----- public acts --------------------------------------------------------------------------------------------------

    def check_prepare(self, ctx, args, options, uow):
        ctx, row = self.session_of(ctx, uow)
        builder = self.builder(ctx, 'public_act_check', args, 'Check an approval before a public act')
        self.marker(builder, uow, row['id'], 'Records that the act is being done, when its approval still holds.')
        return builder.build()

    def check_external(self, ctx, plan):
        """Read the approval again, outside the write unit (a message and a preference are read from files)."""
        with self.app.database.read() as uow:
            _, row = self.session_of(ctx, uow)
            act = public_acts.load(uow.connection, row['id'])
            if act is None:
                result = {'holds': False, 'reason': public_acts.NONE}
            else:
                try:
                    self.acts.still(act, row['manager_id'], uow)
                    result = {'holds': True, 'what': act['what'],
                              'approval': public_acts.approval_words(uow.connection, act['approval']),
                              **{key: act[key] for key in ('approved_text', 'approved_at') if act[key]}}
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

    def model_prepare(self, ctx, args, options, uow):
        ctx = self.manager(ctx, uow)
        row = self.own(uow, ctx, args['session_id'])
        if not args.get('model') and not args.get('effort'):
            raise DomainError('validation_error', 'Give a model, an effort, or both')
        if row['state'] == 'starting' or row['model'] == PENDING:
            raise DomainError('busy', 'This session is being opened; change its model once it runs', retryable=True)
        if args.get('model'):
            self.check_model(uow.connection, row, *self.model_entries(row, args['model']))
        builder = self.builder(ctx, 'sessions_model_set', args, 'Change the model of a session')
        self.marker(builder, uow, row['id'], 'Changes the model and/or effort; the answer says when it takes effect.')
        return builder.build()

    def model_entries(self, row, name):
        """The model-list entries a session goes from (None when the list no longer has it) and to. An unknown name, or one of
        another client, is a ``validation_error``."""
        new = session_models.resolve(self.paths, name, row['client'])
        try:
            return session_models.entry_for_row(self.paths, row), new
        except DomainError:
            return None, new

    @staticmethod
    def check_model(connection, row, old, new) -> None:
        """Refuse a model that could not go on with the conversation this session already has."""
        if old is None or not row['started_at']:
            return
        if old.get('home') != new.get('home'):
            raise DomainError('validation_error', f'{new["name"]} keeps its conversations in another folder and cannot continue this '
                                                  'one; start a new session on it')
        if new.get('pictures') is False and old.get('pictures') is not False:
            from qorqut.native_chat import store as chat_store
            captures = chat_store.agent_captures(connection, row['id'])
            if captures and session_models.holds_pictures(captures[-1]['transcript_path']):
                raise DomainError('validation_error', f'{new["name"]} takes no pictures and this conversation holds some, so it would '
                                                      'refuse every message; start a new session on it')

    def model_external(self, ctx, plan):
        """What the running process does with the change; the row, which every later start follows, is written in apply."""
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            row = self.own(uow, self.manager(ctx, uow), args['session_id'])
        if row['state'] not in ('running', 'waiting'):
            return
        old, new = self.model_entries(row, args['model']) if args.get('model') else (None, None)
        try:
            host = self.runtime.native_chat.opener.managed.handle(row['id'])
            if host is not None:
                self.keep(plan, 'live' if session_models.change(host.client, old, new, args.get('effort')) else 'after_turn')
        except Exception:  # noqa: BLE001 - whatever the host could not be asked, nothing was changed
            LOG.warning('session %s: model change not taken', row['id'], exc_info=True)
            raise DomainError('operation_unavailable', 'The running session could not be reached, so nothing was changed; try again',
                              retryable=True) from None

    def model_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        args, taken = plain(plan.arguments), self.take(plan)
        row = self.own(uow, ctx, args['session_id'])
        if row['state'] == 'starting' and taken is None:
            raise DomainError('busy', 'This session is being opened; change its model once it runs', retryable=True)
        changes = {}
        if args.get('model'):
            changes['model'] = choice.resolve(args['model'], row['client'], self.paths)['name']
        if args.get('effort'):
            changes['effort'] = args['effort']
        store.change(uow.connection, row['id'], **changes)
        when = {'live': 'Now: the running session confirmed it and goes on with it.',
                'after_turn': 'After the current turn (at once if none runs): its process closes then, and your next sessions_send '
                              'continues the same conversation with the change. Until then it works as before.',
                }.get(taken, 'When the session starts.' if row['state'] == 'queued' else
                             'Your next sessions_send opens the same conversation with it; no process runs now.')
        return {'session_id': row['id'], **changes, 'applied_live': taken == 'live', 'takes_effect': when}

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
        if row['state'] in ('starting', 'running', 'waiting'):
            self.close_host(row['id'])

    def stop_apply(self, ctx, plan, uow):
        ctx = self.manager(ctx, uow)
        args = plain(plan.arguments)
        row = self.own(uow, ctx, args['session_id'])
        if not store.change_if(uow.connection, row['id'], store.OPEN_STATES, state='ended', ended_at=self.now(), end_reason='stopped'):
            return {'session_id': row['id'], 'state': shown.state_of(row, None, None), 'already_ended': True}
        self.paused.pop(row['id'], None)
        self.abandon_run(uow.connection, row['id'], 'The session was stopped')
        return {'session_id': row['id'], 'state': 'ended', **left.unattended(self.app, uow, ctx.principal_id, row['id'])}

    # ----- hosts and memory ---------------------------------------------------------------------------------------------

    def close_host(self, agent_id) -> None:
        chat = self.runtime.native_chat
        try:
            chat.opener.turn_off(agent_id)
            chat.opener.managed.close(agent_id, 'graceful')
        except Exception:  # noqa: BLE001 - an unreachable host ends on its own; the pass confirms it is gone
            LOG.warning('session %s: close not confirmed', agent_id)

    def forget(self, agent_id) -> None:
        """Drop every in-memory entry kept for an agent that has ended."""
        chat = self.runtime.native_chat
        for owner in (getattr(chat, 'opener', None), getattr(getattr(chat, 'opener', None), 'managed', None),
                      getattr(chat, 'locks', None), getattr(chat, 'backend', None)):
            forget = getattr(owner, 'forget', None)
            if forget is not None:
                try:
                    forget(agent_id)
                except Exception:  # noqa: BLE001
                    LOG.warning('session %s: memory not dropped from %r', agent_id, owner)
        for table in (self.absent, self.attempts, self.paused):
            table.pop(agent_id, None)

    @staticmethod
    def activate(uow, agent_id, on: bool) -> None:
        status = 'active' if on else 'inactive'
        row = uow.repository('agent_profiles').get(agent_id)
        if row is None or row['status'] == status:
            return
        profile = row['profile_json']
        profile = json.loads(profile) if isinstance(profile, str) else dict(profile)
        profile['status'] = status
        profile['profile_revision'] = row['revision'] + 1    # in step with the row, whatever it held before (heals old rows)
        uow.repository('agent_profiles').update(agent_id, {'status': status, 'profile_json': profile}, expected_revision=row['revision'])
        principal = uow.repository('principals').get(agent_id)
        uow.repository('principals').update(agent_id, {'active': on}, expected_revision=principal['revision'])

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
        with self.app.database.read() as uow:
            acknowledged = store.has_acknowledged(uow.connection)
        if acknowledged:                         # a writer is taken only when there is something to settle
            with self.app.database.transaction(operation='sessions.settle') as uow:
                store.settle_acknowledged(uow.connection, self.now())
        with self.app.database.read() as uow:
            live = store.live(uow.connection)
            room = self.cap - len(live)          # a ``starting`` row is live: counted once
            queued = store.queued(uow.connection, min(room, OPEN_BATCH)) if room > 0 else []
            ended = store.ended_active(uow.connection, ENDED_BATCH)
            everything = store.listing(uow.connection) if not self.booted else ()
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
        """The first pass of this process. A host that is gone now went with the last process (a restart or a deploy closes them
        all): that is no crash. A ``starting`` row is queued again; the others are settled by what their process left behind
        (``host_gone``). The owner's links are made again where a restore left them out."""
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
            except Exception:  # noqa: BLE001 - the next pass looks at it again through ``watch``
                LOG.exception('session %s: not recovered at start', row['id'])
        self.booted = True

    def begin(self, row) -> None:
        with self.app.database.transaction(operation='sessions.begin') as uow:
            current = store.get(uow.connection, row['id'])
            if current is None or not store.change_if(uow.connection, row['id'], ('queued',), state='starting',
                                                      started_at=current['started_at'] or self.now()):
                return
        self.opening.add(row['id'])
        try:
            self.spawn(self.open_session, row['id'])
        except Exception:  # noqa: BLE001 - the pass asks again
            self.opening.discard(row['id'])
            self.back_to_queue(row['id'])

    def _thread(self, target, *args):
        spawn = getattr(getattr(self.runtime.native_chat, 'session_work', None), 'spawner', None)
        if spawn is not None:
            return spawn('session-open')(target, *args)
        threading.Thread(target=target, args=args, name='session-open', daemon=True).start()

    def back_to_queue(self, session_id, *, pause=RETRY_SECONDS) -> None:
        """``starting`` to ``queued``, only while it still is ``starting``: a stop or a report that came first stays."""
        self.paused[session_id] = self.monotonic() + pause
        with self.app.database.transaction(operation='sessions.requeue') as uow:
            store.change_if(uow.connection, session_id, ('starting',), state='queued')

    def open_session(self, session_id) -> None:
        try:
            with self.app.database.read() as uow:
                row = store.get(uow.connection, session_id)
            if row is None or row['state'] != 'starting':
                return
            if row['model'] == PENDING and not self.compose_pending(row):
                return
            with self.app.database.read() as uow:
                row = store.get(uow.connection, session_id)
                from qorqut.native_chat import store as chat_store
                profile = chat_store.active_profile(uow.connection, session_id, self.paths)
            if row is None or row['state'] != 'starting':
                return
            if profile is None:
                raise DomainError('not_found', 'The session agent is not active')
            resume = row['resume_text']
            told = task_context.read(self, row, reopened=resume is not None)
            text = (task_context.added(resume, told.text) if resume
                    else public_acts.with_opening(self.app, row['id'], self.first_message(row, told)))
            try:
                from qorqut.managed_runtime import options
                options.write(self.paths, session_id, client=row['client'], model=choice.resolve(row['model'], None, self.paths)['model'],
                              **({'effort': row['effort']} if row['effort'] else {}))
            except Exception:  # noqa: BLE001
                LOG.warning('session %s: launch options not written', session_id)
            since = self.now()
            key = f'session-open:{session_id}:{row["started_at"]}' + (':' + hashlib.sha1(resume.encode()).hexdigest()[:8] if resume else '')
            self.runtime.native_chat.opener.open(profile, text, key, new_conversation=resume is None)
            task_context.remember(self.paths, row, told)
            with self.app.database.transaction(operation='sessions.opened') as uow:
                opened = store.change_if(uow.connection, session_id, ('starting',), state='running', resume_text=None, turn_seen_at=since)
                if not opened:      # stopped, ended or reported while it opened: that stays, the new host does not
                    store.change_if(uow.connection, session_id, store.LIVE_STATES, resume_text=None, turn_seen_at=since)
                self.run_started(uow.connection, row)
                fresh = store.get(uow.connection, session_id)
            self.attempts.pop(session_id, None)
            if not opened and fresh is not None and fresh['state'] in ('ended', 'crashed'):
                self.close_host(session_id)
            folder.write_record(self.paths, fresh)
        except DomainError as error:
            LOG.warning('session %s: open refused: %s (%s)', session_id, getattr(error, 'original_code', None) or error.code,
                        getattr(error, 'original_message', None) or error.message)
            busy = error.code in BUSY_CODES
            if not busy:
                self.attempts[session_id] = self.attempts.get(session_id, 0) + 1
            if getattr(error, 'retryable', False) and (busy or self.attempts[session_id] < OPEN_ATTEMPTS):
                self.back_to_queue(session_id, pause=BUSY_SECONDS if busy else RETRY_SECONDS)   # a full host manager is not a crash
            else:
                self.crash(session_id, f'it could not be opened ({error.code})')
        except Exception as error:  # noqa: BLE001
            LOG.exception('session %s: open failed', session_id)
            self.crash(session_id, f'it could not be opened ({type(error).__name__})')
        finally:
            self.opening.discard(session_id)

    def first_message(self, row, told=None) -> str:
        """The first message of a session: its brief, or for a workflow the kickoff of its run (the brief is a note to it),
        and what holds on its Tasks as it opens (``task_context``)."""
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
            raise DomainError('operation_unavailable', 'The workflow engine does not know the run of this session', retryable=True)
        return run_kickoff(run, (view.get('run') or {}).get('add'), brief, told.text)

    @staticmethod
    def run_started(connection, row) -> None:
        """The run of a workflow session is running once its conversation is open."""
        if row['workflow_ref']:
            at = timestamp(utc_clock)
            connection.execute("UPDATE workflow_runs SET state='running',attempts=attempts+1,started_at=COALESCE(started_at,?),"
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
        if row['state'] == 'starting':          # nothing is opening it: the process that began it is gone
            self.back_to_queue(row['id'], pause=0)
            return
        if row['end_reason'] != 'done' and shown.replacing(self.runtime, row['id']):
            self.absent.pop(row['id'], None)
            return
        view = self.view_of(row['id'])
        if view is None:
            return
        if not view.get('open') or view.get('phase') in (None, 'closed'):
            absent = self.gone(row['id'])
            if absent is None:
                return
            if not absent:
                self.absent.pop(row['id'], None)
                return
            count = self.absent[row['id']] = self.absent.get(row['id'], 0) + 1
            if count < 2:
                return
            if row['end_reason'] == 'done':
                self.finish(row)
            elif row['state'] == 'running' and view.get('closed_reason'):
                # Only a host that ended abnormally while this service runs is a crash. Idle, requested and signal ends
                # (a restart closes every host) never are.
                self.crash(row['id'], 'its process ended while it was working')
            elif row['state'] == 'running' or count == 2:
                self.host_gone(row)
            return
        self.absent.pop(row['id'], None)
        finished = view.get('turn_finished_at')
        if view.get('phase') != 'idle' or not finished or finished <= (row['turn_seen_at'] or ''):
            return
        if row['end_reason'] == 'done':
            self.finish(row)
            return
        self.turn_ended(row, finished, view.get('turn_error') if view.get('last_turn_status') == 'error' else None,
                        view.get('turn_error_kind'), failed=view.get('last_turn_status') == 'error')

    def host_gone(self, row) -> None:
        """Settle a session whose process was closed and is not opened again: its last turn ended by itself, or was cut. A
        ``running`` one owes the end of the turn its manager started. A ``waiting`` one was cut only when the program had started
        a turn, or its background work still ran, after the last end that was told; one that asked is left waiting."""
        if row['end_reason'] == 'done':
            return
        began, turn = turns.left(self.paths, row['id'])
        # The log dates an end some milliseconds after the time the host gave for it, which is what ``turn_seen_at`` holds.
        if began is None and turn is not None and _age(row['turn_seen_at'], _moment(turn['ts'])) > 1:
            self.turn_ended(row, turn['ts'], turn.get('error'), turn.get('error_kind'), failed=turn.get('status') == 'error')
            return
        if row['state'] == 'waiting':
            if began is None or began < (row['turn_seen_at'] or ''):
                return
            with self.app.database.read() as uow:
                last = store.last_update(uow.connection, row['id'])
            if last is not None and last['kind'] in store.ASKED:
                return
        with self.app.database.transaction(operation='sessions.cut') as uow:
            if store.change_if(uow.connection, row['id'], (row['state'],), same={key: row[key] for key in ('turn_seen_at', 'end_reason')},
                               state='waiting', turn_seen_at=self.now()):
                self.deliver(uow, row, store.CUT, CUT)

    def turn_ended(self, row, finished, error, error_kind, *, failed) -> None:
        """The turn ended by itself. Reads first (the reply text may ask the host), then one short conditional write."""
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
            if kind == store.CANNOT_CONTINUE and current['state'] == 'waiting' and store.cannot_continue(current, last):
                kind = None                     # told already, and the program tried it once more by itself
        elif not failed and not asked:
            kind, text = 'reply', self.last_reply(row['id'], since)
            if text is None and age < SETTLE_SECONDS:
                return                          # its text may still be on the way: the next pass looks again
        with self.app.database.transaction(operation='sessions.turn_ended') as uow:
            if not store.change_if(uow.connection, row['id'], (current['state'],), same={'turn_seen_at': current['turn_seen_at'], 'end_reason': current['end_reason']},
                                   turn_seen_at=finished, state='waiting'):
                return                          # a report, a stop or another turn came first
            if kind is not None:
                self.deliver(uow, current, kind, text or NO_TEXT)

    def replaced_when_full(self, agent_id) -> bool:
        """Whether a conversation of this session that is full is replaced by a fresh one (``native_chat/compaction.py``); not
        when the fresh one was full at once too."""
        compaction = getattr(self.runtime, 'compaction', None)
        return compaction is not None and compaction.enabled and not compaction.blocked(agent_id)

    def last_reply(self, agent_id, since) -> str | None:
        """The last words the session wrote after ``since``, or None: older words belong to an earlier turn."""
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
        self.close_host(row['id'])
        with self.app.database.transaction(operation='sessions.finish') as uow:
            if not store.change_if(uow.connection, row['id'], store.LIVE_STATES, state='ended', ended_at=self.now()):
                return
            self.abandon_run(uow.connection, row['id'], 'The session ended before the run was finished')
            fresh = store.get(uow.connection, row['id'])
        folder.write_record(self.paths, fresh)
        self.forget(row['id'])

    def crash(self, session_id, reason) -> None:
        with self.app.database.transaction(operation='sessions.crash') as uow:
            current = store.get(uow.connection, session_id)
            if current is None or not store.change_if(uow.connection, session_id, ('starting', 'running', 'waiting', 'queued'),
                                                      state='crashed', ended_at=self.now(), end_reason='crashed'):
                return
            self.abandon_run(uow.connection, session_id, f'The session crashed: {reason}')
            self.deliver(uow, current, 'crashed', f'The session "{current["title"]}" crashed: {reason}. It was not restarted. {CRASH_LINE}')
            fresh = store.get(uow.connection, session_id)
        folder.write_record(self.paths, fresh)
        self.forget(session_id)

    def abandon_run(self, connection, session_id, reason) -> None:
        """The workflow run of a session that ends before finishing it is abandoned; the outside pass of the workflow runs
        cancels its engine run."""
        at = self.now()
        connection.execute(
            "UPDATE workflow_runs SET state='abandoned',finished_at=?,result_json=? WHERE id=? AND state IN ('queued','running')",
            (at, json.dumps({'reason': reason, 'code': 'session_ended'}), session_id))

    def refuse_in_uow(self, uow, session_id, reason) -> None:
        """The workflow engine refused the run of a session that has not opened: the session never starts, and its manager is
        told (the update of a session that crashed, without the line about filing a Signoff: nothing ran)."""
        current = store.get(uow.connection, session_id)
        if current is None or current['state'] != 'queued':
            return
        store.change(uow.connection, session_id, state='crashed', ended_at=self.now(), end_reason='refused')
        self.deliver(uow, current, 'crashed', f'The session "{current["title"]}" was not started: the workflow run was refused ({reason}).')

    def retire(self, row) -> None:
        """Deactivate the agent of an ended session once its host is gone and its transcript is captured."""
        if self.gone(row['id']) is not True:
            return
        try:
            with self.app.database.read() as uow:
                from qorqut.native_chat import store as chat_store
                open_captures = [capture for capture in chat_store.agent_captures(uow.connection, row['id']) if not capture['finalized']]
        except Exception:  # noqa: BLE001 - captured is not known: the grace period decides
            open_captures = [None]
        if open_captures and _age(row['ended_at'], self.clock()) < CAPTURE_GRACE_SECONDS:
            return
        with self.app.database.transaction(operation='sessions.retire') as uow:
            self.activate(uow, row['id'], False)
            fresh = store.get(uow.connection, row['id'])
        if fresh is not None:
            try:      # a session ended by a cancelled run or a stop never wrote its record: the folder gets the final state now
                folder.write_record(self.paths, fresh)
            except Exception:  # noqa: BLE001
                LOG.warning('session %s: record not written', row['id'])
        self.forget(row['id'])


def register(runtime, **kwargs) -> Sessions:
    return Sessions(runtime, **kwargs).register()
