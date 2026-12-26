"""The tools of workflow runs. A request starts its engine run in the ``external`` stage, outside any transaction; the
run id comes from the caller and the idempotency key, so a repeated request finds the engine run it already started."""
from __future__ import annotations

import threading
from uuid import NAMESPACE_URL, uuid5

from qorqut_operations.application.plans import PlanBuilder, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, plain

from qorqut.experience.access import declare, keep_outcome, take_outcome
from qorqut.schedules.operations import register as register_schedules
from qorqut.sessions import folder, left, store

from . import access, inbox
from .engine import unfinished
from .runs import WorkflowRuns, start_engine_run
from .schema import RUN_STATES, RUNS, SESSIONS, new_run
from .steps import DESCRIPTIONS as STEP_DESCRIPTIONS, WorkflowRunSteps

IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 100}
WORKFLOW = {'type': 'string', 'minLength': 3, 'maxLength': 200, 'pattern': '/',
            'description': 'The saved workflow as package-id/entry-id.'}
ARGUMENTS = {'type': 'object', 'maxProperties': 50, 'description': (
    'The values the workflow takes, by argument name. Each is the value itself, or a record {value, note?, confirmed?}: '
    'confirmed true is the confirmation an argument the workflow only proposes a default for needs, and the note says '
    'how a derived value was derived.')}

DESCRIPTIONS = {
    'workflow_run_request': (
        'Ask for a run of a saved workflow by the Learning Applier (agent_id): workflow (package-id/entry-id), arguments '
        'the workflow takes before it starts, and session, current (in its conversation) or fresh (in a conversation '
        'opened for this run alone), which the workflow\'s own run block decides when left out. The run waits until the '
        'Learning Applier has no running workflow run. Every other run is a session: start one with sessions_start '
        '(workflow, arguments). A workflow that still needs arguments before it can start is refused, naming them.'),
    'workflow_run_get': (
        'Read a workflow run: the record, the workflow\'s description and added text, its steps with their states (the '
        'step in hand carries its context, the sources handed over with it, and its notes, the texts its hooks handed to '
        'you), the output the run must give, and the arguments the run asks for now with their prompts. The agent that '
        'was given the run calls it without run_id to read its running run (else its oldest waiting one); the owner and '
        'Ordubashy name a run. A workflow session\'s id is its run id. Changes nothing.'),
    'workflow_runs_list': (
        'List workflow runs, newest first, by state, agent_id, workflow or research folder, title or brief query; a '
        'workflow session\'s id is its run id.'),
    'workflow_run_cancel': (
        'Cancel a queued or running workflow run, with an optional reason. Its engine run is cancelled too, and the '
        'agent is told when the run was running. For the owner and Ordubashy.'),
    'workflow_run_finish': (
        'End your running workflow run: run_id, a summary of what was done in a few plain lines, and the output the '
        'workflow\'s output schema asks for. Every step must be finished first; the answer names the ones that are not. '
        'An output that does not match the schema is refused with the reason. Ordubashy is told the run is finished. '
        'Call it once, as the last step.'),
    **STEP_DESCRIPTIONS,
}
_UNKNOWN_ENGINE_RUN = 'The workflow engine does not know the run of this workflow run'


def run_view(run: dict) -> dict:
    view = {'id': run['id'], 'workflow': run['workflow_ref']}
    for name in ('description', 'agent_id', 'session', 'state', 'requested_by', 'requested_kind', 'schedule_id'):
        view[name] = run[name]
    view['arguments'] = run['arguments_json']
    for name in ('engine_run_id', 'conversation_id', 'attempts', 'queued_at', 'started_at', 'finished_at', 'closed_at'):
        view[name] = run[name]
    view['result'] = run['result_json']
    return view


class WorkflowRunOperations:
    def __init__(self, runtime, *, clock=utc_clock, runs=None):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock
        self.runs = runs or WorkflowRuns(runtime, clock=clock)
        self.engine = self.runs.engine
        self.outcomes, self.lock = {}, threading.Lock()
        # The queue begins a scheduled run's first step through the same object.
        self.steps = self.runs.steps = WorkflowRunSteps(self)

    def register(self):
        shared = frozenset({'mcp', 'dashboard'})

        def tool(name, properties, required=(), exposure=shared, **handlers):
            declare(self.runtime.registry, name, schema({'scope': {'const': 'global'}, **properties}, required),
                    description=DESCRIPTIONS[name], exposure=exposure, **handlers)

        def write(name, properties, required, prepare, apply, **handlers):
            tool(name, properties, required, prepare=prepare, apply=apply, **handlers)

        def text(limit):
            return {'type': 'string', 'minLength': 1, 'maxLength': limit}

        write('workflow_run_request', {'workflow': WORKFLOW, 'agent_id': IDENTITY, 'arguments': ARGUMENTS,
                                       'session': {'enum': list(SESSIONS)}}, ('workflow', 'agent_id'),
              self.request_prepare, self.request_apply, external=self.request_external)
        tool('workflow_run_get', {'run_id': IDENTITY}, read=self.run_get)
        tool('workflow_runs_list', {
            'state': {'enum': list(RUN_STATES)}, 'agent_id': IDENTITY, 'workflow': WORKFLOW, 'query': text(200),
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
            'cursor': {'type': 'string', 'pattern': '^[0-9]{1,7}$'}}, read=self.runs_list)
        write('workflow_run_cancel', {'run_id': IDENTITY, 'reason': text(1000)}, ('run_id',),
              self.cancel_prepare, self.cancel_apply, external=self.cancel_external)
        write('workflow_run_finish', {'run_id': IDENTITY, 'summary': text(4000),
                                      'output': {'description': 'The result, as the workflow\'s output schema asks for it.'}},
              ('run_id', 'summary'), self.finish_prepare, self.finish_apply, exposure=frozenset({'mcp'}),
              external=self.finish_external)
        self.steps.register(write)
        self.runtime.workflow_runs = self.runs
        register_schedules(self.runtime, clock=self.clock, runs=self.runs)
        return self

    def builder(self, ctx, name, args, title):
        return PlanBuilder(ctx, name, args, title, clock=self.clock, namespace='global',
                           affected_scope={'kind': 'global'})

    def now(self) -> str:
        return timestamp(self.clock)

    def keep(self, plan, outcome) -> None:
        keep_outcome(self, (plan.payload_hash,), outcome)

    def take(self, plan):
        outcome = take_outcome(self, plan.payload_hash)
        if outcome is None:
            raise DomainError('operation_unavailable', 'The workflow run change was not carried out; call the tool again')
        return outcome

    @staticmethod
    def run(uow, identity) -> dict:
        found = uow.repository(RUNS).get(identity)
        if found is None:
            raise DomainError('not_found', 'No workflow run has this id; workflow_runs_list shows them')
        return found

    def _shown(self, uow, identity) -> dict:
        return run_view(uow.repository(RUNS).get(identity))

    # ----- asking for a run ---------------------------------------------------------------------------------------------

    def _require_applier(self, uow, agent_id) -> None:
        refused = access.applier_refusal(uow.connection, agent_id)
        if refused:
            raise DomainError('validation_error', refused)

    def request_prepare(self, ctx, args, options, uow):
        ctx, kind = access.requester(self.app, ctx, uow)
        self._require_applier(uow, args['agent_id'])
        builder = self.builder(ctx, 'workflow_run_request', args, 'Ask for a workflow run')
        identity = str(uuid5(NAMESPACE_URL, f'workflow-run:{ctx.principal_id}:{options.idempotency_key}'))
        # What the engine run decides (its id, an unnamed session, the description) is added at apply.
        builder.record(RUNS, identity, None, new_run(
            identity, args['workflow'], args['agent_id'], builder.at, args.get('arguments') or {},
            session=args.get('session'), schedule_id=None, requested_by=ctx.principal_id, requested_kind=kind),
            label='Workflow run')
        return builder.build()

    def request_external(self, ctx, plan):
        values = {**plain(plan.changes[0].values), 'id': plan.changes[0].resource.resource_id}
        with self.app.database.read() as uow:
            access.requester(self.app, ctx, uow)
            self._require_applier(uow, values['agent_id'])
        outcome = start_engine_run(self.engine, values)
        outcome['session'] = values['session'] or outcome['session']
        # The first step's context and hooks run now, so they are there when the agent first reads the run.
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
        query = (args.get('query') or '').casefold()
        limit = args.get('limit', 5 if args.get('workflow') or args.get('query') else 50)
        offset = int(args.get('cursor') or 0)
        filters = [(column, args[name]) for name, column in
                   (('state', 'state'), ('agent_id', 'agent_id'), ('workflow', 'workflow_ref')) if args.get(name)]
        clause = 'WHERE ' + ' AND '.join(f'{column}=?' for column, _ in filters) if filters else ''
        params = [value for _, value in filters]
        # A query is matched here, over the newest 500; without one the database pages.
        paging = 'LIMIT 500' if query else 'LIMIT ? OFFSET ?'
        if not query:
            params += [limit + 1, offset]
        rows = uow.connection.execute(
            f'SELECT id FROM {RUNS} {clause} ORDER BY queued_at DESC, rowid DESC {paging}', params).fetchall()
        repository = uow.repository(RUNS)
        runs = [item for row in rows if (item := self._listed(uow, repository.get(row['id']), query))]
        counts = dict.fromkeys(RUN_STATES, 0)
        counts.update({row['state']: row['n'] for row in uow.connection.execute(
            f'SELECT state, COUNT(*) AS n FROM {RUNS} GROUP BY state')})
        start = offset if query else 0
        answer = {'runs': runs[start:start + limit], 'counts': counts}
        if len(runs) > start + limit:
            answer['next_cursor'] = str(offset + limit)
        if query and len(rows) == 500:
            answer['search_capped'] = True
        return answer

    def _listed(self, uow, run, query) -> dict | None:
        """One row of the list, or None when ``query`` (casefolded) is in none of its texts."""
        arguments = run['arguments_json'] or {}
        research = arguments.get('research_folder')
        if isinstance(research, dict):
            research = research.get('value')
        if query:
            session = store.get(uow.connection, run['id'])
            title = brief = None
            if session:
                title, brief = session['title'], folder.read_brief(self.runtime.paths, session)
            texts = (research, arguments.get('brief'), title, brief)
            if not any(query in value.casefold() for value in texts if isinstance(value, str)):
                return None
        item = run_view(run)
        if research is not None:
            item['research_folder'] = research
        result = run['result_json']
        if isinstance(result, dict) and result.get('output') is not None:
            item['output'] = result['output']
        return item

    # ----- cancelling ---------------------------------------------------------------------------------------------------

    def open_run(self, uow, identity) -> dict:
        run = self.run(uow, identity)
        if run['state'] not in ('queued', 'running'):
            raise DomainError('invalid_transition',
                              f'This run is {run["state"]}; only a queued or running run can be cancelled')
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
                pass          # the store is busy: the outside pass cancels the engine run later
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
        identity, now = run['id'], self.now()
        values = {'state': 'cancelled', 'finished_at': now,
                  'result_json': {'reason': args.get('reason') or 'The run was cancelled', 'code': 'cancelled'}}
        if settled:
            values['engine_settled_at'] = now
        uow.repository(RUNS).update(identity, values)
        inbox.settle_submissions(uow, identity, at=now)     # no step waits for confirmation any more
        session = store.get(uow.connection, run['agent_id'])
        over = {}
        if session is not None:
            if session['state'] in store.OPEN_STATES:
                over = self._end_session(ctx, uow, identity, session, now)
        elif run['state'] == 'running':
            inbox.tell(uow, inbox.CANCELLED, identity, f'Workflow run {identity} ({run["workflow_ref"]}) was cancelled: '
                       f'{args.get("reason") or "no reason was given"}. Stop working on it.', run['agent_id'],
                       actor_id=ctx.principal_id)
        return {'run': self._shown(uow, identity), **over}

    def _end_session(self, ctx, uow, run_id, session, now) -> dict:
        """What the session leaves behind, for the caller; its manager is told instead when someone else cancelled."""
        store.change(uow.connection, session['id'], state='ended', ended_at=now, end_reason='cancelled')
        manager = session['manager_id']
        over = left.unattended(self.app, uow, manager, session['id'])
        if not over or ctx.principal_id == manager:
            return over
        inbox.tell(uow, inbox.CANCELLED, run_id, f'Session "{session["title"]}" ({session["id"]}) ended with its '
                   'cancelled workflow run and left "working" Tasks that nobody else is on.', manager,
                   actor_id=ctx.principal_id, visibility=over)
        return {}

    # ----- finishing ----------------------------------------------------------------------------------------------------

    def finisher(self, ctx, uow):
        """The agent that finishes its run. Policy allows the tool to Ordubashy too (so no worker holds more than he
        does); he and the owner are told here that finishing is not theirs."""
        try:
            access.requester(self.app, ctx, uow)
        except DomainError:
            return access.worker(self.app, ctx, uow)
        raise DomainError('forbidden', 'Only the agent a workflow run was given to finishes it. Read the run with '
                                       'workflow_run_get, or stop it with workflow_run_cancel')

    def own_run(self, ctx, uow, identity) -> dict:
        run = self.run(uow, identity)
        if run['agent_id'] != ctx.principal_id:
            raise DomainError('forbidden', 'This workflow run was given to another agent')
        if run['state'] != 'running':
            raise DomainError('invalid_transition',
                              f'This run is {run["state"]}, not running: nothing more is finished in it')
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
            raise DomainError('operation_unavailable', _UNKNOWN_ENGINE_RUN)
        pending = unfinished(view)
        if pending:
            raise DomainError('validation_error', f'These steps are not finished: {", ".join(pending)}. Mark each with '
                                                  'workflow_step_done (or ask Ordubashy to skip it), then finish the run')
        self.engine.record_output(run['engine_run_id'], args.get('output'), args['summary'])
        self.keep(plan, True)

    def finish_apply(self, ctx, plan, uow):
        ctx = self.finisher(ctx, uow)
        self.take(plan)
        args = plain(plan.arguments)
        run = self.own_run(ctx, uow, args['run_id'])
        identity, now = run['id'], self.now()
        uow.repository(RUNS).update(identity, {
            'state': 'done', 'finished_at': now, 'engine_settled_at': now,
            'result_json': {'summary': args['summary'], 'output': args.get('output')}})
        session = store.get(uow.connection, run['agent_id'])
        if session is None:
            agent = uow.repository('principals').get(run['agent_id']) or {}
            name = agent.get('display_name') or 'An agent'
            # The actor is never told, so a coordinator who finishes the run himself hears nothing.
            inbox.tell_coordinator(uow, inbox.FINISHED, identity,
                                   f'Workflow run finished: {run["workflow_ref"]} by {name}. {args["summary"]}',
                                   actor_id=ctx.principal_id)
        elif session['state'] in store.LIVE_STATES and session['end_reason'] != 'done':
            # Finishing a session's run reports done, which is the coordinator's one notice.
            self.runtime.sessions.report_in_uow(uow, session, 'done', args['summary'], args.get('output'))
        return {'run': self._shown(uow, identity)}


def register(runtime, *, clock=utc_clock, runs=None) -> WorkflowRunOperations:
    return WorkflowRunOperations(runtime, clock=clock, runs=runs).register()
