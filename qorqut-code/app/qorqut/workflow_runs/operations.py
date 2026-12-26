"""The tools of workflow runs.

The owner and Ordubashy ask for a run of a saved workflow by an agent (``workflow_run_request``), list runs, cancel one, and
keep schedules that make runs. The agent that was given a run reads it (``workflow_run_get``) and finishes it
(``workflow_run_finish``). Every tool is at Global. Which role may call which is the host's policy
(``composition.policy._workflow_runs``); each handler proves the exact identity again (``access.py``).

A request starts the engine run at once, under the host's own actor. The engine takes the instruction store's lock, which must
never be waited for inside the database's write transaction, so the call is made in the operation's ``external`` stage: after
authorization, outside any transaction, before the short write transaction that saves the record. The run id is made from the
caller and the idempotency key, so a request that is repeated finds the engine run it already started instead of starting another.

``workflow_run_get`` answers with the record and a part read from the engine: the workflow's own text, its steps as the step
operations answer them, the step in hand with its context and notes, and the arguments the run asks for now (``steps.py``). The
agent works the steps with ``workflow_step_done`` and ``workflow_run_supply``, and Ordubashy and the owner decide with
``workflow_step_confirm`` and ``workflow_step_skip``: all four go through the host's step runner (``agents/step_runner.py``). The
request runs the first step's context and ``started`` hooks right after the engine run is started.
"""
from __future__ import annotations

import threading
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, plain

from qorqut.schedules.operations import register as register_schedules
from qorqut.sessions import folder, left, store

from . import access, inbox
from .engine import needs, unfinished
from .runs import WorkflowRuns
from .schema import RUN_STATES, RUNS, SESSIONS
from .steps import DESCRIPTIONS as STEP_DESCRIPTIONS, WorkflowRunSteps

GLOBAL = {'scope': {'const': 'global'}}
IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
WORKFLOW = {'type': 'string', 'minLength': 3, 'maxLength': 200, 'pattern': '/',
            'description': 'The saved workflow as package-id/entry-id.'}
ARGUMENTS = {'type': 'object', 'maxProperties': 50,
             'description': 'The values the workflow takes, by argument name. Each is the value itself, or a record {value, note?, '
                            'confirmed?}: confirmed true is the confirmation an argument the workflow only proposes a default '
                            'for needs, and the note says how a derived value was derived.'}
LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 200}
CURSOR = {'type': 'string', 'pattern': '^[0-9]{1,7}$'}
OUTCOME_LIMIT = 256

DESCRIPTIONS = {
    'workflow_run_request': (
        'Ask for a run of a saved workflow by the Learning Applier (agent_id): workflow (package-id/entry-id), arguments the '
        'workflow takes before it starts, and session, current (in its conversation) or fresh (in a conversation opened for this '
        'run alone), which the workflow\'s own run block decides when left out. The run waits until the Learning Applier has no '
        'running workflow run. Every other run is a session: start one with sessions_start (workflow, arguments). A workflow that '
        'still needs arguments before it can start is refused, naming them.'),
    'workflow_run_get': (
        'Read a workflow run: the record, the workflow\'s description and added text, its steps with their states (the step in '
        'hand carries its context, the sources handed over with it, and its notes, the texts its hooks handed to you), the '
        'output the run must give, and the arguments the run asks for now with their prompts. The agent that was given the run '
        'calls it without run_id to read its running run (else its oldest waiting one); the owner and Ordubashy name a run. '
        'A workflow session\'s id is its run id. Changes nothing.'),
    'workflow_runs_list': (
        'List workflow runs, newest first, by state, agent_id, workflow or research folder, title or brief query; a workflow '
        'session\'s id is its run id.'),
    'workflow_run_cancel': (
        'Cancel a queued or running workflow run, with an optional reason. Its engine run is cancelled too, and the agent is '
        'told when the run was running. For the owner and Ordubashy.'),
    'workflow_run_finish': (
        'End your running workflow run: run_id, a summary of what was done in a few plain lines, and the output the '
        'workflow\'s output schema asks for. Every step must be finished first; the answer names the ones that are not. An '
        'output that does not match the schema is refused with the reason. Ordubashy is told the run is finished. Call it '
        'once, as the last step.'),
    **STEP_DESCRIPTIONS,
}


def run_view(run: dict) -> dict:
    return {'id': run['id'], 'workflow': run['workflow_ref'], 'description': run['description'], 'agent_id': run['agent_id'],
            'session': run['session'], 'state': run['state'], 'requested_by': run['requested_by'],
            'requested_kind': run['requested_kind'], 'schedule_id': run['schedule_id'], 'arguments': run['arguments_json'],
            'engine_run_id': run['engine_run_id'], 'conversation_id': run['conversation_id'], 'attempts': run['attempts'],
            'queued_at': run['queued_at'], 'started_at': run['started_at'], 'finished_at': run['finished_at'],
            'closed_at': run['closed_at'], 'result': run['result_json']}


def request_run_id(ctx, options) -> str:
    """The id of the run a request makes, and the key of its engine run: one per caller and idempotency key."""
    return str(uuid5(NAMESPACE_URL, f'workflow-run:{ctx.principal_id}:{options.idempotency_key}'))


class WorkflowRunOperations:
    def __init__(self, runtime, *, clock=utc_clock, runs=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or WorkflowRuns(runtime, clock=clock)
        self.engine = self.runs.engine
        self.outcomes, self.lock = {}, threading.Lock()
        # The steps of a run: the step runner's home for it, the step operations and the read. The queue starts a scheduled
        # run's engine run through it too.
        self.steps = self.runs.steps = WorkflowRunSteps(self)

    def register(self):
        # Which role may call which tool is the host's policy (``composition.policy._workflow_runs``); each handler below
        # proves the exact identity again.
        base = dict(scope_kinds=frozenset({'global'}), global_capability='read_global_context', supports_signoff=False,
                    resolve_namespace=lambda ctx, args: 'global')
        agent, shared = frozenset({'mcp'}), frozenset({'mcp', 'dashboard'})
        registry = self.runtime.registry

        def read(name, properties, required, handler):
            registry.register(OperationDescriptor(
                name, schema({**GLOBAL, **properties}, required), description=DESCRIPTIONS[name], effect_kind='read',
                read=handler, exposure=shared, **base))

        def write(name, properties, required, prepare, apply, exposure=shared, external=None, replay_validator=None):
            registry.register(OperationDescriptor(
                name, schema({**GLOBAL, **properties}, required), description=DESCRIPTIONS[name], effect_kind='records',
                prepare=prepare, apply=apply, external=external, exposure=exposure, replay_validator=replay_validator, **base))

        write('workflow_run_request', {'workflow': WORKFLOW, 'agent_id': IDENTITY, 'arguments': ARGUMENTS,
                                       'session': {'enum': list(SESSIONS)}}, ('workflow', 'agent_id'),
              self.request_prepare, self.request_apply, external=self.request_external)
        read('workflow_run_get', {'run_id': IDENTITY}, (), self.run_get)
        read('workflow_runs_list', {'state': {'enum': list(RUN_STATES)}, 'agent_id': IDENTITY, 'workflow': WORKFLOW,
                                    'query': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                                    'limit': LIMIT, 'cursor': CURSOR},
             (), self.runs_list)
        write('workflow_run_cancel', {'run_id': IDENTITY, 'reason': {'type': 'string', 'minLength': 1, 'maxLength': 1000}},
              ('run_id',), self.cancel_prepare, self.cancel_apply, external=self.cancel_external)
        write('workflow_run_finish', {'run_id': IDENTITY, 'summary': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
                                      'output': {'description': 'The result, as the workflow\'s output schema asks for it.'}},
              ('run_id', 'summary'), self.finish_prepare, self.finish_apply, exposure=agent, external=self.finish_external)
        self.steps.register(write)
        self.runtime.workflow_runs = self.runs
        register_schedules(self.runtime, clock=self.clock, runs=self.runs)
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global', affected_scope={'kind': 'global'})

    def now(self) -> str:
        return timestamp(self.clock)

    # ----- what an external stage hands to its apply ------------------------------------------------------------------

    def keep(self, plan, outcome) -> None:
        """Two requests that say the same thing share ``plan.payload_hash``; each is handed its own outcome, by the thread that
        runs its ``external`` and then its ``apply``."""
        with self.lock:
            while len(self.outcomes) >= OUTCOME_LIMIT:
                self.outcomes.pop(next(iter(self.outcomes)))
            self.outcomes[threading.get_ident(), plan.payload_hash] = outcome

    def take(self, plan):
        with self.lock:
            outcome = self.outcomes.pop((threading.get_ident(), plan.payload_hash), None)
        if outcome is None:
            raise DomainError('operation_unavailable', 'The workflow run change was not carried out; call the tool again')
        return outcome

    # ----- rows ---------------------------------------------------------------------------------------------------------

    @staticmethod
    def run(uow, identity) -> dict:
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No workflow run has this id; workflow_runs_list shows them')
        return found

    # ----- asking for a run ---------------------------------------------------------------------------------------------

    def request_prepare(self, ctx, args, options, uow):
        ctx, kind = access.requester(self.app, ctx, uow)
        refused = access.applier_refusal(uow.connection, args['agent_id'])
        if refused:
            raise DomainError('validation_error', refused)
        builder = self.builder(ctx, 'workflow_run_request', args, 'Ask for a workflow run')
        identity = request_run_id(ctx, options)
        # The record is carried by the plan, so ``request_external`` and ``request_apply`` find the run's id and what it was
        # asked for. What the engine run decides (its id, the session when none was named, the description) is added at apply.
        builder.record(RUNS, identity, None, {
            'id': identity, 'workflow_ref': args['workflow'], 'description': '', 'agent_id': args['agent_id'],
            'session': args.get('session'), 'state': 'queued', 'requested_by': ctx.principal_id, 'requested_kind': kind,
            'schedule_id': None, 'arguments_json': args.get('arguments') or {}, 'engine_run_id': None, 'engine_settled_at': None,
            'conversation_id': None, 'attempts': 0, 'queued_at': builder.at, 'started_at': None, 'seen_at': None,
            'finished_at': None, 'closed_at': None, 'result_json': None}, label='Workflow run')
        return builder.build()

    def request_external(self, ctx, plan):
        values, identity = plain(plan.changes[0].values), plan.changes[0].resource.resource_id
        with self.app.database.read() as uow:
            access.requester(self.app, ctx, uow)
            refused = access.applier_refusal(uow.connection, values['agent_id'])
        if refused:
            raise DomainError('validation_error', refused)
        selection = self.engine.selection(values['agent_id'])
        definition = self.engine.definition(values['workflow_ref'], selection)
        view = self.engine.start(values['workflow_ref'], values['arguments_json'], selection, identity)
        if view['state'] == 'waiting_arguments':
            self.engine.cancel(view['run_id'])
            raise DomainError('validation_error', needs([
                {'name': request['name'], 'prompt': request['prompt']} for request in view['argument_requests']
                if request['step'] is None or request['acquisition'] == 'ask_before_start']))
        outcome = {'engine_run_id': view['run_id'], 'session': values['session'] or view['run']['session'],
                   'description': definition.get('description') or ''}
        # The first step's context and ``started`` hooks are run now, so they are there when the agent first reads the run.
        self.keep(plan, {**outcome, 'fired': self.steps.start({**values, **outcome})})

    def request_apply(self, ctx, plan, uow):
        access.requester(self.app, ctx, uow)
        outcome = self.take(plan)
        fired = outcome.pop('fired', [])
        row = uow.repository(RUNS).insert({**plain(plan.changes[0].values), **outcome})
        self.steps.tell(uow, ctx, row, fired)
        return {'run': run_view(row)}

    # ----- reading ------------------------------------------------------------------------------------------------------

    def reader(self, ctx, uow):
        """``(context, whether it is a requester)``: the owner and Ordubashy read any run, an agent only its own."""
        try:
            return access.requester(self.app, ctx, uow)[0], True
        except DomainError:
            return access.worker(self.app, ctx, uow), False

    def run_get(self, ctx, args, options, uow):
        ctx, asking = self.reader(ctx, uow)
        if args.get('run_id'):
            run = self.run(uow, args['run_id'])
            if not asking and run['agent_id'] != ctx.principal_id:
                raise DomainError('forbidden', 'This workflow run was given to another agent')
        elif asking:
            raise DomainError('validation_error', 'Name the run with run_id; workflow_runs_list shows them')
        else:
            found = uow.connection.execute(
                f"SELECT id FROM {RUNS} WHERE agent_id=? AND state IN ('running','queued') "
                "ORDER BY state='running' DESC, queued_at, rowid LIMIT 1", (ctx.principal_id,)).fetchone()
            if found is None:
                return {'run': None}
            run = self.run(uow, found['id'])
        return {'run': run_view(run), **self.steps.read(run, lead=asking)}

    def runs_list(self, ctx, args, options, uow):
        access.requester(self.app, ctx, uow)
        limit = args.get('limit', 5 if args.get('workflow') or args.get('query') else 50)
        offset = int(args.get('cursor') or 0)
        where, params = [], []
        for field, column in (('state', 'state'), ('agent_id', 'agent_id'), ('workflow', 'workflow_ref')):
            if args.get(field):
                where.append(f'{column}=?')
                params.append(args[field])
        clause = ('WHERE ' + ' AND '.join(where)) if where else ''
        query = (args.get('query') or '').casefold()
        if query:
            rows = uow.connection.execute(
                f'SELECT id FROM {RUNS} {clause} ORDER BY queued_at DESC, rowid DESC LIMIT 500', params).fetchall()
        else:
            rows = uow.connection.execute(
                f'SELECT id FROM {RUNS} {clause} ORDER BY queued_at DESC, rowid DESC LIMIT ? OFFSET ?',
                [*params, limit + 1, offset]).fetchall()
        repository = uow.repository(RUNS)
        runs = []
        for row in rows:
            run = repository.get(row['id'])
            arguments = run['arguments_json'] or {}
            research = arguments.get('research_folder')
            if isinstance(research, dict):
                research = research.get('value')
            if query:
                session = store.get(uow.connection, run['id'])
                brief = folder.read_brief(self.runtime.paths, session) if session else None
                searchable = [research, arguments.get('brief'), session['title'] if session else None, brief]
                if not any(query in value.casefold() for value in searchable if isinstance(value, str)):
                    continue
            item = run_view(run)
            if research is not None:
                item['research_folder'] = research
            if isinstance(run['result_json'], dict) and run['result_json'].get('output') is not None:
                item['output'] = run['result_json']['output']
            runs.append(item)
        counts = {state: 0 for state in RUN_STATES}
        counts.update({row['state']: row['n'] for row in uow.connection.execute(
            f'SELECT state, COUNT(*) AS n FROM {RUNS} GROUP BY state')})
        start = offset if query else 0
        return {'runs': runs[start:start + limit], 'counts': counts,
                **({'next_cursor': str(offset + limit)} if len(runs) > start + limit else {}),
                **({'search_capped': True} if query and len(rows) == 500 else {})}

    # ----- cancelling ---------------------------------------------------------------------------------------------------

    def open_run(self, uow, identity) -> dict:
        run = self.run(uow, identity)
        if run['state'] not in ('queued', 'running'):
            raise DomainError('invalid_transition', f'This run is {run["state"]}; only a queued or running run can be cancelled')
        return run

    def cancel_prepare(self, ctx, args, options, uow):
        ctx, _ = access.requester(self.app, ctx, uow)
        run = self.open_run(uow, args['run_id'])
        builder = self.builder(ctx, 'workflow_run_cancel', args, 'Cancel the workflow run')
        builder.expect(ref(RUNS, run['id'], None), run)
        builder.effects.append('Cancels the run and its engine run. The agent is told when the run was running.')
        return builder.build()

    def cancel_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            access.requester(self.app, ctx, uow)
            run = self.open_run(uow, args['run_id'])
        settled = run['engine_run_id'] is None
        if not settled:
            try:
                self.engine.cancel(run['engine_run_id'])
                settled = True
            except DomainError:
                pass          # the workflow store is busy: the cancellation is recorded and the outside pass cancels the engine run
        if run['state'] == 'running' and getattr(self.runtime, 'sessions', None) is not None:
            with self.app.database.read() as uow:
                session = store.get(uow.connection, run['agent_id'])
            if session is not None and session['state'] in store.LIVE_STATES:
                self.runtime.sessions.close_host(run['agent_id'])      # a cancelled run ends its session
        self.keep(plan, settled)

    def cancel_apply(self, ctx, plan, uow):
        access.requester(self.app, ctx, uow)
        settled, args = self.take(plan), plain(plan.arguments)
        run = self.open_run(uow, args['run_id'])
        now = self.now()
        uow.repository(RUNS).update(run['id'], {
            'state': 'cancelled', 'finished_at': now, **({'engine_settled_at': now} if settled else {}),
            'result_json': {'reason': args.get('reason') or 'The run was cancelled', 'code': 'cancelled'}})
        # A step handed in for confirmation no longer waits: what told the coordinator of it is settled.
        inbox.settle_submissions(uow, run['id'], at=now)
        session = store.get(uow.connection, run['agent_id'])
        over = {}
        if session is not None:
            if session['state'] in store.OPEN_STATES:
                store.change(uow.connection, session['id'], state='ended', ended_at=now, end_reason='cancelled')
                over = left.unattended(self.app, uow, session['manager_id'], session['id'])
                if over and ctx.principal_id != session['manager_id']:
                    # Its manager did not cancel this: he is told what the session leaves behind.
                    inbox.tell(uow, inbox.CANCELLED, run['id'], f'Session "{session["title"]}" ({session["id"]}) ended with its '
                               'cancelled workflow run and left "working" Tasks that nobody else is on.', session['manager_id'],
                               actor_id=ctx.principal_id, visibility=over)
                    over = {}
        elif run['state'] == 'running':
            inbox.tell(uow, inbox.CANCELLED, run['id'], f'Workflow run {run["id"]} ({run["workflow_ref"]}) was cancelled: '
                       f'{args.get("reason") or "no reason was given"}. Stop working on it.', run['agent_id'],
                       actor_id=ctx.principal_id)
        return {'run': run_view(uow.repository(RUNS).get(run['id'])), **over}

    # ----- finishing ----------------------------------------------------------------------------------------------------

    def finisher(self, ctx, uow):
        """The context of the agent that finishes a run. The tool is allowed to Ordubashy by the host's policy, so that no worker he
        creates holds more than he does, and he and the owner, who ask for runs, are told here that finishing is not theirs."""
        try:
            access.requester(self.app, ctx, uow)
        except DomainError:
            return access.worker(self.app, ctx, uow)
        raise DomainError('forbidden', 'Only the agent a workflow run was given to finishes it. Read the run with workflow_run_get, '
                                       'or stop it with workflow_run_cancel')

    def own_run(self, ctx, uow, identity) -> dict:
        """The caller's own running run."""
        run = self.run(uow, identity)
        if run['agent_id'] != ctx.principal_id:
            raise DomainError('forbidden', 'This workflow run was given to another agent')
        if run['state'] != 'running':
            raise DomainError('invalid_transition', f'This run is {run["state"]}, not running: nothing more is finished in it')
        return run

    def finish_prepare(self, ctx, args, options, uow):
        ctx = self.finisher(ctx, uow)
        run = self.own_run(ctx, uow, args['run_id'])
        builder = self.builder(ctx, 'workflow_run_finish', args, 'Finish the workflow run')
        builder.expect(ref(RUNS, run['id'], None), run)
        builder.effects.append('Records the output on the engine run and ends the run. The coordinator is told.')
        return builder.build()

    def finish_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            ctx = self.finisher(ctx, uow)
            run = self.own_run(ctx, uow, args['run_id'])
        view = self.engine.view(run['engine_run_id']) if run['engine_run_id'] else None
        if view is None:
            raise DomainError('operation_unavailable', 'The workflow engine does not know the run of this workflow run')
        left = unfinished(view)
        if left:
            raise DomainError('validation_error', f'These steps are not finished: {", ".join(left)}. Mark each with '
                                                  'workflow_step_done (or ask Ordubashy to skip it), then finish the run')
        self.engine.record_output(run['engine_run_id'], args.get('output'), args['summary'])
        self.keep(plan, True)

    def finish_apply(self, ctx, plan, uow):
        ctx = self.finisher(ctx, uow)
        self.take(plan)
        args = plain(plan.arguments)
        run = self.own_run(ctx, uow, args['run_id'])
        now = self.now()
        uow.repository(RUNS).update(run['id'], {'state': 'done', 'finished_at': now, 'engine_settled_at': now,
                                                'result_json': {'summary': args['summary'], 'output': args.get('output')}})
        name = (uow.repository('principals').get(run['agent_id']) or {}).get('display_name') or 'An agent'
        session = store.get(uow.connection, run['agent_id'])
        if session is not None:
            if session['state'] in store.LIVE_STATES and session['end_reason'] != 'done':
                # The run of a session is the session's work: finishing it reports done and ends the session after this turn.
                # That update is the coordinator's one notice (with the result): no second one.
                self.runtime.sessions.report_in_uow(uow, session, 'done', args['summary'], args.get('output'))
            return {'run': run_view(uow.repository(RUNS).get(run['id']))}
        # The acting principal is never told, so a coordinator who finishes the run himself hears nothing.
        inbox.tell_coordinator(uow, inbox.FINISHED, run['id'], f'Workflow run finished: {run["workflow_ref"]} by {name}. '
                               f'{args["summary"]}', actor_id=ctx.principal_id)
        return {'run': run_view(uow.repository(RUNS).get(run['id']))}


def register(runtime, *, clock=utc_clock, runs=None) -> WorkflowRunOperations:
    """Register the tools of workflow runs on the runtime's registry and attach the service as ``runtime.workflow_runs``."""
    return WorkflowRunOperations(runtime, clock=clock, runs=runs).register()


__all__ = ['DESCRIPTIONS', 'WorkflowRunOperations', 'register', 'run_view']
