"""Working the steps of a workflow run through the host's step runner.

The run's agent marks steps done and supplies arguments; the lead (Ordubashy or the owner) also confirms and skips. The
first step's context and ``started`` hooks run when the engine run is started.
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from qorqut_agentic.errors import AgenticError
from qorqut_operations.application.plans import ref, timestamp
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.tasks.types import TARGET_LIMITS

from qorqut.agents.step_runner import (AWAITING, FINISHED, Home, Sides, StepRunner, hand, run_views, skip_warning,
                                       unknown_outcome)
from qorqut.management.identity import configured_ordubashy

from . import access, inbox
from .engine import HOST_ACTOR, records
from .schema import RUNS

OUTPUT_LIMIT = 64000
HOST = SimpleNamespace(principal_id=None)       # the caller of a scheduled start: it is never told of anything
ACTIONS = {'workflow_step_done': 'done', 'workflow_step_skip': 'skip', 'workflow_step_confirm': 'confirm'}
LEAD_ONLY = {
    'workflow_step_skip': ("Skipping a step is Ordubashy's or the owner's decision. Ask Ordubashy with "
                           'agents_message_send, naming the run and the step, and wait for his answer'),
    'workflow_step_confirm': ("Confirming a step is Ordubashy's or the owner's decision. Ordubashy was told when the "
                              'step was handed in; wait for his answer'),
}
# name -> (plan title, plan effect)
PLANS = {
    'workflow_step_done': ('Mark workflow run step done', "Records progress on the workflow run's engine run. Ordubashy "
                           'is told when the step is tagged for it or waits for his confirmation.'),
    'workflow_step_confirm': ('Confirm workflow run step',
                              'Records the decision on a step the agent handed in. The agent is told.'),
    'workflow_step_skip': ('Skip workflow run step', 'Closes a step of the workflow run without doing it. The agent is '
                           'told when the step had been handed in.'),
    'workflow_run_supply': ('Supply workflow run arguments',
                            "Gives the workflow run's engine run the arguments named."),
}
STEP = {'type': 'string', 'minLength': 1, 'maxLength': 40,
        'description': "The step's id as workflow_run_get lists it, such as write-intro."}
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
EVIDENCE = {'type': 'object', 'additionalProperties': False,
            'properties': {name: {'type': 'string', 'minLength': 1, 'maxLength': limit}
                           for name, limit in TARGET_LIMITS.items()},
            'description': ('What shows the step is finished, when the step has a check that does not name it: '
                            'signoff_id for a signoff check, task_id for a task check, path for a file check.')}
DESCRIPTIONS = {
    'workflow_step_done': (
        'Mark one step of a workflow run as done, with an optional short note of what came of it and an optional output: '
        'any JSON value of at most 64,000 characters when written as JSON, which becomes the step\'s output (a later '
        "step's context and the step's check tool read it). The answer lists the run's steps with their states, shows "
        'the step in hand with its context (the sources handed over with it) and notes (the texts its hooks handed to '
        'you), and says whether every step is finished; notes at the top of the answer are what this call\'s hooks '
        'handed to you, also for a step that is now finished. A step whose check is review is only handed in: Ordubashy '
        'is told, the step waits for his confirmation, and you are told when it is confirmed, sent back or skipped. A '
        'step whose check is signoff, task or file is finished only when the owner has responded to that Signoff, that '
        'other Task is done, or that file exists in your own agent folder and is not empty; name it in evidence when the '
        'step does not. A step whose check is tool is finished only when its check tool passes it: when it does not, the '
        "step stays open and the hint carries the tool's feedback; when the check could not run, the hint says why. A "
        'step that waits for an argument is finished after workflow_run_supply gives it. Ordubashy or the owner '
        'completes or approves a step in the same way. When every step is finished, call workflow_run_finish with a '
        'summary and the output.'),
    'workflow_step_confirm': (
        'Decide on a step of a workflow run that its agent handed in for confirmation (workflow_run_get shows it with '
        'awaiting_review). approved true finishes the step; approved false sends it back with feedback saying what is '
        'missing, and the agent hands it in again. The agent is told either way. For Ordubashy and the owner.'),
    'workflow_step_skip': (
        'Close one unfinished step of a workflow run without doing it, with the reason. The agent is told when the step '
        'skipped was one it had handed in for confirmation. For Ordubashy and the owner.'),
    'workflow_run_supply': (
        'Give the arguments a workflow run asks for: arguments maps each argument name to its value, or to a record '
        '{value, note?, confirmed?} (an object that has value and no other key than note and confirmed is a record). '
        'confirmed true confirms an argument the workflow only proposes a default for; a derived argument needs a note '
        "saying how it was derived. workflow_run_get lists the arguments the run asks for now, with their prompts. The "
        "run's agent or Ordubashy or the owner gives them; the source is recorded as run agent or run lead."),
}
# What the step runner's refusals and notices say for a run, which has no project folder and no other Task.
WORDS = {'meanwhile': 'Go on with the other steps of this run, or wait',
         'folders': 'a file in your own agent folder',
         'not_in': 'is not in it',
         'release_named': 'Only the coordinator releases the step, by skipping it',
         'go_on': 'Go on with the run.',
         'read_in_full': 'workflow_run_get'}


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:48]


def requests_of(view: dict | None, step_id: str | None = None) -> list[dict]:
    """The arguments asked for now as ``{name, prompt}``: of ``step_id``, or all."""
    return [{'name': request['name'], 'prompt': request['prompt']}
            for request in (view or {}).get('argument_requests', ())
            if step_id is None or request['step'] == step_id]


def asked(requests: list[dict]) -> str:
    return '; '.join(f"{request['name']} ({request['prompt']})" for request in requests)


def _them(requests) -> str:
    return 'it' if len(requests) == 1 else 'them'


def finish_hint(view: dict | None, *, lead: bool = False) -> str:
    view = view or {}
    described, kind = view.get('output_description'), ''
    if described:
        kind = f' The output is: {described.rstrip(".")}.'
    elif view.get('output_schema') is not None:
        kind = " The output must match the workflow's output schema (workflow_run_get shows it)."
    if lead:
        return ('Every step is finished. The agent finishes the run with workflow_run_finish, with a summary and the '
                'output.') + kind
    return 'Every step is finished. Call workflow_run_finish with a summary and the output.' + kind


def _busy() -> DomainError:
    return DomainError('operation_unavailable', 'The workflow store is busy; call the tool again', retryable=True)


def _conflict(name, arguments, run) -> str | None:
    """Why the engine refused a step action in the state it is in, when that can be told."""
    if run and run['state'] == 'completed':
        return 'Every step of this run is finished. Finish the run with workflow_run_finish'
    if run and run['state'] in ('paused', 'cancelled'):
        return f"This run is {run['state']} and takes no changes"
    states = {step['id']: step for step in (run['steps'] if run else ())}
    step = states.get(arguments.get('step_id'))
    if step is None:
        return None
    identity = step['id']
    if step['state'] in FINISHED:
        return f"Step {identity} is already {step['state']}"
    awaiting = step.get('verification') == AWAITING
    if name == 'workflow_step_confirm' and not awaiting:
        return (f"Step {identity} does not wait for confirmation; a step is confirmed after its agent handed it in with "
                'workflow_step_done')
    if name != 'workflow_step_done':
        return None
    if awaiting:
        return f"Step {identity} already waits for Ordubashy's confirmation. Wait for it"
    before = next((item for item in step.get('depends_on', ()) if states[item]['state'] not in FINISHED), None)
    if before:
        return (f"Step {identity} comes after step {before}, which is not finished. Do the steps in order; only "
                'Ordubashy or the owner can skip one')
    needed = requests_of(run, identity) or requests_of(run)
    if needed:
        return f"Step {identity} waits for {asked(needed)}. Give {_them(needed)} with workflow_run_supply"
    return None


class WorkflowRunHome(Home):
    """One workflow run as the step runner knows it. Its engine run is never started here; a ``file`` check looks only
    in the caller's agent folder, a run having no project folder."""

    actor = HOST_ACTOR
    confirm_tool = 'workflow_step_confirm'
    words = WORDS
    begins = True       # the first step is begun when the engine run starts, not by the first step action

    def __init__(self, steps, run):
        self.steps, self.run, self.key = steps, run, run['id']
        self.title = ' '.join((run['description'] or run['workflow_ref']).split())

    def open(self, workflows):
        return workflows.get(self.run['engine_run_id'])['run']

    read = open

    def sides(self, uow):
        coordinator, asking = configured_ordubashy(uow), self.run['requested_by']
        coordinators = (coordinator,) if coordinator else ()
        starters = coordinators     # the owner and a schedule are no agent
        if asking:
            found = uow.connection.execute('SELECT kind FROM principals WHERE id=?', (asking,)).fetchone()
            if found is not None and found[0] == 'agent':
                starters = (asking,)
        return Sides(coordinators, (self.run['agent_id'],), starters)

    def refusal(self, error, action, arguments, run=None):
        return self.steps.refusal(error, action, arguments, self.steps.view(self.run) if run is None else run)

    def announced(self, uow, marker):
        return inbox.step_announced(uow, self.key, marker)

    def announce(self, uow, ctx, kinds, summary, recipients, marker):
        inbox.tell_step(uow, self.key, kinds, summary, recipients, marker, actor_id=ctx.principal_id)

    def settle(self, uow, operations):
        inbox.settle_submissions(uow, self.key, operations, at=timestamp(self.steps.ops.clock))


class WorkflowRunSteps:
    def __init__(self, operations):
        self.ops, self.runtime, self.app = operations, operations.runtime, operations.app
        self.runner = StepRunner(self.runtime)

    def register(self, write) -> None:
        def declare(name, properties, required, external=self.external, apply=self.apply):
            write(name, {'run_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}, **properties},
                  ('run_id', *required), lambda ctx, args, options, uow: self.prepare(name, ctx, args, uow), apply,
                  external=external,
                  # A saved answer goes only to a caller who may still take the action, however far the run has got.
                  replay_validator=lambda ctx, args, saved, uow: self.caller(name, ctx, args, uow, running=False))

        declare('workflow_step_done', {
            'step_id': STEP,
            'note': {'type': 'string', 'maxLength': 1000, 'description': 'What came of the step, in a sentence.'},
            'output': {'description': 'What the step produced, any JSON value of at most 64,000 characters when written '
                                      'as JSON.'},
            'evidence': EVIDENCE}, ('step_id',))
        declare('workflow_step_confirm', {
            'step_id': STEP,
            'approved': {'type': 'boolean', 'description': 'true finishes the step; false sends it back to the agent.'},
            'feedback': {**TEXT, 'description': 'What is missing, for the agent. Required when approved is false.'}},
            ('step_id', 'approved'))
        declare('workflow_step_skip', {'step_id': STEP,
                                       'reason': {**TEXT, 'description': 'Why the step is not needed.'}},
                ('step_id', 'reason'))
        declare('workflow_run_supply', {'arguments': {
            'type': 'object', 'minProperties': 1, 'maxProperties': 50,
            'description': 'Each argument name with its value, or with a record {value, note?, confirmed?}.'}},
            ('arguments',), self.supply_external, self.supply_apply)

    def caller(self, name, ctx, args, uow, *, running=True):
        """``(context, lead, run)``, proving the run is the caller's to work. With ``running`` it must also be running
        and have its engine run."""
        try:
            ctx, lead = access.requester(self.app, ctx, uow)[0], True
        except DomainError:
            if name in LEAD_ONLY:
                raise DomainError('forbidden', LEAD_ONLY[name]) from None
            ctx, lead = access.worker(self.app, ctx, uow), False
        run = self.ops.run(uow, args['run_id'])
        if not lead and run['agent_id'] != ctx.principal_id:
            raise DomainError('forbidden', 'This workflow run was given to another agent')
        if not running:
            return ctx, lead, run
        if run['state'] != 'running':
            until = ' until it starts' if run['state'] == 'queued' else ''
            raise DomainError('invalid_transition',
                              f'This run is {run["state"]}, not running: its steps take no changes{until}')
        if not run['engine_run_id']:
            raise DomainError('operation_unavailable', 'The workflow engine does not know the run of this workflow run')
        return ctx, lead, run

    @staticmethod
    def said(name, args):
        """What the input schema cannot refuse."""
        if name == 'workflow_step_confirm' and not args['approved'] and not (args.get('feedback') or '').strip():
            raise DomainError('validation_error',
                              'Send a step back with feedback: say what is missing so the agent can fix it')
        output = args.get('output')
        if output is not None and len(json.dumps(output, ensure_ascii=False)) > OUTPUT_LIMIT:
            raise DomainError('validation_error', f'The output is longer than {OUTPUT_LIMIT:,} characters when written '
                                                  'as JSON; give a shorter value')

    def view(self, run):
        """The engine run, or None when it is not there or cannot be read."""
        if not run['engine_run_id']:
            return None
        try:
            return self.ops.engine.view(run['engine_run_id'])
        except DomainError:
            return None

    def start(self, run) -> list:
        """Begin the first step and return what its hooks fired, for ``tell``. Never raises: the call that works a step
        that could not be begun begins it."""
        try:
            return self.runner.begin_current(WorkflowRunHome(self, run))
        except (AgenticError, DomainError):
            return []

    def tell(self, uow, ctx, run, fired) -> None:
        # Texts are no events: the agent reads them as notes of the step in hand, and the run may still be waiting.
        self.runner.tell(WorkflowRunHome(self, run), ctx, uow, fired, texts=False)

    def prepare(self, name, ctx, args, uow):
        ctx, _, run = self.caller(name, ctx, args, uow)
        self.said(name, args)
        title, effect = PLANS[name]
        builder = self.ops.builder(ctx, name, args, title)
        builder.expect(ref(RUNS, run['id'], None), run)      # recorded against the run the caller saw
        builder.effects.append(effect)
        return builder.build()

    def external(self, ctx, plan):
        name, args = plan.operation_name, plain(plan.arguments)
        with self.app.database.read() as uow:
            ctx, lead, run = self.caller(name, ctx, args, uow)
        self.said(name, args)
        outcome = self.runner.act(WorkflowRunHome(self, run), ctx, ACTIONS[name], args, lead=lead, name=name)
        self.ops.keep(plan, outcome)

    def apply(self, ctx, plan, uow):
        outcome, args = self.ops.take(plan), plain(plan.arguments)
        ctx, lead, run = self.caller(plan.operation_name, ctx, args, uow, running=False)
        answer, following = self.runner.apply(WorkflowRunHome(self, run), ctx, outcome, uow)
        result = {'run_id': run['id'], 'steps': answer['plan_steps'], 'next_step': answer['next_step'],
                  'finished': answer['plan_finished']}
        if 'notes' in answer:
            result['notes'] = answer['notes']
        hints = (skip_warning(outcome), self.hint(uow, run, outcome, following, lead))
        hint = ' '.join(filter(None, hints))
        if hint:
            result['hint'] = hint
        return result

    def hint(self, uow, run, outcome, following, lead):
        now = outcome.now
        if following is None:
            return finish_hint(now, lead=lead)
        step, checked, blocked = following['id'], outcome.checked, outcome.blocked
        if unknown_outcome(outcome):
            return (f'Step {checked} is not finished: its check tool may have run, but what came of it is unknown '
                    f'({blocked}), so it is not run again. Tell Ordubashy what you know of it; he can skip the step.')
        if blocked:
            return (f'Step {checked} could not be checked, so it is not finished: the check tool could not give a '
                    f'verdict ({blocked}). Mark the step done again to have it checked again, or ask Ordubashy to skip '
                    'it.')
        if outcome.verdict:
            return (f"Step {checked} is not finished: its check tool did not pass it. Feedback: "
                    f"{outcome.verdict[1] or 'none given'} Fix what it names and mark the step done again.")
        if following.get('awaiting_review'):
            handed = next((attempt['operation_id'] for item in now['steps'] if item['id'] == step
                           for attempt in reversed(item.get('attempts', ())) if attempt['status'] == 'submitted'), None)
            told = 'and no coordinator could be told: tell Ordubashy or the owner yourself. '
            if handed is not None and inbox.step_announced(uow, run['id'], f'{handed}:coordinator'):
                told = 'and he was told. '
            return (f"Step {step} waits for Ordubashy's confirmation, {told}You are told when the step is confirmed, "
                    'sent back or skipped.')
        if following.get('feedback'):
            then = 'The agent fixes it and marks the step done again.' if lead else 'Fix it and mark the step done again.'
            return f"Step {step} was sent back: {following['feedback']} {then}"
        needed = requests_of(now, step)
        if not needed:
            return None
        what = 'an argument' if len(needed) == 1 else 'arguments'
        return (f"Step {step} waits for {what} before it can be worked: {asked(needed)}. Give {_them(needed)} with "
                'workflow_run_supply.')

    def supply_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            ctx, lead, run = self.caller('workflow_run_supply', ctx, args, uow)
        given = records(args['arguments'], 'run lead' if lead else 'run agent')
        actor = {'actor_id': ctx.principal_id, 'actor_kind': 'agent' if ctx.principal_kind == 'agent' else 'owner'}
        try:
            self.runner.workflows().supply_arguments(run['engine_run_id'], given, actor,
                                                     'supply-' + digest(run['id'], given))
        except AgenticError as error:
            raise self.supply_refusal(error) from None
        self.ops.keep(plan, {'fired': self.start(run)})     # a step that was waiting for them may be ready now

    def supply_apply(self, ctx, plan, uow):
        outcome, args = self.ops.take(plan), plain(plan.arguments)
        ctx, _, run = self.caller('workflow_run_supply', ctx, args, uow, running=False)
        mine = self.runner.tell(WorkflowRunHome(self, run), ctx, uow, outcome['fired'])
        view = self.view(run) or {'steps': [], 'ready_steps': []}
        steps = run_views(view)
        following, shown = hand(steps)
        result = {'run_id': run['id'], 'supplied': sorted(args['arguments']), 'steps': steps, 'next_step': shown,
                  'finished': following is None and bool(steps)}
        texts = [{key: item[key] for key in ('step_id', 'event', 'text')}
                 for item in outcome['fired'] if item['type'] == 'text']
        if mine and texts:
            result['notes'] = texts
        if requests_of(view):
            result['argument_requests'] = requests_of(view)
        needed = requests_of(view, following['id']) if following is not None else []
        if needed:
            result['hint'] = (f"Step {following['id']} still waits for {asked(needed)}. Give {_them(needed)} with "
                              'workflow_run_supply.')
        return result

    @staticmethod
    def supply_refusal(error):
        if error.code == 'lock_timeout':
            return _busy()
        if error.code == 'state_conflict':
            return DomainError('validation_error', f'The run refused these arguments: {error.message}')
        issues = error.details.get('issues') if isinstance(error.details, dict) else None
        return DomainError('validation_error', error.message + (f': {issues[0]}' if issues else ''))

    @staticmethod
    def refusal(error, name, arguments, run):
        """The engine's refusal in words the caller can act on; ``run`` is the engine run, or None."""
        if error.code == 'lock_timeout':
            return _busy()
        if error.code == 'not_found':
            return DomainError('not_found', 'The workflow engine does not know the run of this workflow run'
                               if run is None else "This run has no such step; workflow_run_get lists the run's steps")
        why = _conflict(name, arguments, run) if error.code == 'state_conflict' else None
        return DomainError('validation_error', why or 'The run refused this change: ' + error.message)

    def read(self, run, *, lead=False) -> dict:
        about = {'description': run['description']}
        unread = {'workflow': about, 'steps': None, 'next_step': None, 'finished': False}
        if not run['engine_run_id']:
            return unread
        try:
            view = self.ops.engine.view(run['engine_run_id'])
        except DomainError as error:
            return {**unread, 'engine_unavailable': error.message}
        if view is None:
            return {**unread, 'engine_unavailable': 'The workflow engine does not know the run of this workflow run'}
        steps = run_views(view)
        following, shown = hand(steps)
        about.update(add=view['run'].get('add'), output_schema=view['output_schema'],
                     output_description=view['output_description'])
        result = {'workflow': about, 'steps': steps, 'next_step': shown, 'finished': following is None}
        if requests_of(view):
            result['argument_requests'] = requests_of(view)
        if following is None and run['state'] == 'running':
            result['hint'] = finish_hint(view, lead=lead)
        return result
