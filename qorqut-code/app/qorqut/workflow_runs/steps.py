"""Working the steps of a workflow run: the home the step runner needs, the step operations and the read of the steps.

The engine run of a workflow run exists from the request (``operations.py``), under the host's actor (``engine.HOST_ACTOR``). The
agent works it only through host operations, which go through the host's step runner (``agents/step_runner.py``) exactly as a
Task's plan does, so a step's checks, notices, context and hooks behave the same:

* ``workflow_step_done(run_id, step_id, note?, output?, evidence?)``: the run's agent marks a step done, or hands it in when
  its check is ``review``; Ordubashy or the owner (the lead) completes or approves it. ``output`` is any JSON value of at most
  ``OUTPUT_LIMIT`` serialized characters and becomes the step's output in the engine.
* ``workflow_step_confirm(run_id, step_id, approved, feedback?)`` and ``workflow_step_skip(run_id, step_id, reason)``: the lead
  only.
* ``workflow_run_supply(run_id, arguments)``: the run's agent or the lead gives arguments the workflow asks for at a step, or asks
  the agent to derive. It is not a step action: the engine takes the arguments, and the step that was waiting for them is begun.

A step operation answers ``{run_id, steps, next_step, finished, notes?, hint?}``; ``workflow_run_get`` answers the same step part
(``WorkflowRunSteps.read``). The run must be ``running``. Identity is proved in each handler, as ``access`` does.

The first step's context and ``started`` hooks are run when the engine run is started (``WorkflowRunSteps.start``), so they are there
when the agent first reads the run. Notices and the texts hooks hand to the agent are inbox events of the source ``workflow_runs``,
required for their recipients (``inbox.py``).
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from qorqut_agentic.errors import AgenticError
from qorqut_operations.application.plans import ref, timestamp
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.tasks.types import TARGET_LIMITS

from qorqut.agents.step_runner import (AWAITING, FINISHED, Home, Sides, StepRunner, TASK_WORDS, hand, run_views, skip_warning,
                                       unknown_outcome)
from qorqut.management.identity import configured_ordubashy

from . import access, inbox
from .engine import HOST_ACTOR, records
from .schema import RUNS

OUTPUT_LIMIT = 64000
# What the host does when nobody is acting: the scheduled start of an engine run. It is never told of anything.
HOST = SimpleNamespace(principal_id=None)
ACTIONS = {'workflow_step_done': 'done', 'workflow_step_skip': 'skip', 'workflow_step_confirm': 'confirm'}
LEAD_ONLY = {
    'workflow_step_skip': "Skipping a step is Ordubashy's or the owner's decision. Ask Ordubashy with agents_message_send, naming "
                          'the run and the step, and wait for his answer',
    'workflow_step_confirm': "Confirming a step is Ordubashy's or the owner's decision. Ordubashy was told when the step was handed "
                             'in; wait for his answer',
}
TITLES = {'workflow_step_done': 'Mark workflow run step done', 'workflow_step_confirm': 'Confirm workflow run step',
          'workflow_step_skip': 'Skip workflow run step', 'workflow_run_supply': 'Supply workflow run arguments'}
EFFECTS = {
    'workflow_step_done': "Records progress on the workflow run's engine run. Ordubashy is told when the step is tagged for it or "
                          'waits for his confirmation.',
    'workflow_step_confirm': "Records the decision on a step the agent handed in. The agent is told.",
    'workflow_step_skip': 'Closes a step of the workflow run without doing it. The agent is told when the step had been handed in.',
    'workflow_run_supply': "Gives the workflow run's engine run the arguments named.",
}
STEP = {'type': 'string', 'minLength': 1, 'maxLength': 40,
        'description': "The step's id as workflow_run_get lists it, such as write-intro."}
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
EVIDENCE = {'type': 'object', 'additionalProperties': False,
            'properties': {name: {'type': 'string', 'minLength': 1, 'maxLength': limit} for name, limit in TARGET_LIMITS.items()},
            'description': "What shows the step is finished, when the step has a check that does not name it: signoff_id for a "
                           "signoff check, task_id for a task check, path for a file check."}
DESCRIPTIONS = {
    'workflow_step_done': (
        "Mark one step of a workflow run as done, with an optional short note of what came of it and an optional output: any "
        "JSON value of at most 64,000 characters when written as JSON, which becomes the step's output (a later step's context "
        "and the step's check tool read it). The answer lists the run's steps with their states, shows the step in hand with its "
        "context (the sources handed over with it) and notes (the texts its hooks handed to you), and says whether every step "
        "is finished; notes at the top of the answer are what this call's hooks handed to you, also for a step that is now "
        "finished. A step whose check is review is only handed in: Ordubashy is told, the step waits for his confirmation, and "
        "you are told when it is confirmed, sent back or skipped. A step whose check is signoff, task or file is finished only "
        "when the owner has responded to that Signoff, that other Task is done, or that file exists in your own agent folder "
        "and is not empty; name it in evidence when the step does not. A step whose check is tool is finished only when its "
        "check tool passes it: when it does not, the step stays open and the hint carries the tool's feedback; when the check "
        "could not run, the hint says why. A step that waits for an argument is finished after workflow_run_supply gives it. "
        "Ordubashy or the owner completes or approves a step in the same way. When every step is finished, call "
        "workflow_run_finish with a summary and the output."),
    'workflow_step_confirm': (
        "Decide on a step of a workflow run that its agent handed in for confirmation (workflow_run_get shows it with "
        "awaiting_review). approved true finishes the step; approved false sends it back with feedback saying what is "
        "missing, and the agent hands it in again. The agent is told either way. For Ordubashy and the owner."),
    'workflow_step_skip': (
        "Close one unfinished step of a workflow run without doing it, with the reason. The agent is told when the step skipped "
        "was one it had handed in for confirmation. For Ordubashy and the owner."),
    'workflow_run_supply': (
        "Give the arguments a workflow run asks for: arguments maps each argument name to its value, or to a record {value, "
        "note?, confirmed?} (an object that has value and no other key than note and confirmed is a record). confirmed true "
        "confirms an argument the workflow only proposes a default for; a derived argument needs a note saying how it was "
        "derived. workflow_run_get lists the arguments the run asks for now, with their prompts. The run's agent or Ordubashy "
        "or the owner gives them; the source is recorded as run agent or run lead."),
}


# What the step runner's refusals and notices say of a workflow run, in place of a Task's plan's phrases: a run has no project
# folder and no other Task to go on with, and it is a run, not a plan.
WORDS = {**TASK_WORDS,
         'meanwhile': 'Go on with the other steps of this run, or wait',
         'folders': 'a file in your own agent folder',
         'not_in': 'is not in it',
         'release_named': 'Only the coordinator releases the step, by skipping it',
         'go_on': 'Go on with the run.',
         'read_in_full': 'workflow_run_get'}


def digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:48]


def requests_of(view: dict | None, step_id: str | None = None) -> list[dict]:
    """The arguments the engine run asks for now, as ``{name, prompt}``: of the step ``step_id`` when it is given, else all."""
    return [{'name': request['name'], 'prompt': request['prompt']} for request in (view or {}).get('argument_requests', ())
            if step_id is None or request['step'] == step_id]


def asked(requests: list[dict]) -> str:
    return '; '.join(f"{request['name']} ({request['prompt']})" for request in requests)


def finish_hint(view: dict | None, *, lead: bool = False) -> str:
    """What to do when every step is finished: finish the run, naming what the output is when the workflow says."""
    described = (view or {}).get('output_description')
    schema = (view or {}).get('output_schema')
    kind = f' The output is: {described.rstrip(".")}.' if described else (
        ' The output must match the workflow\'s output schema (workflow_run_get shows it).' if schema is not None else '')
    if lead:
        return "Every step is finished. The agent finishes the run with workflow_run_finish, with a summary and the output." + kind
    return 'Every step is finished. Call workflow_run_finish with a summary and the output.' + kind


class WorkflowRunHome(Home):
    """One workflow run, as the step runner needs to know it: its engine run, who is on which side and how a notice is written.

    The engine run is the record's ``engine_run_id``; it is never started here. A ``file`` check looks only in the caller's own
    agent folder, since a workflow run has no project folder."""

    actor = HOST_ACTOR
    confirm_tool = 'workflow_step_confirm'
    words = WORDS
    # The engine run exists from the request: its first step is begun when it is started, not by the first step action.
    begins = True

    def __init__(self, steps, run):
        self.steps, self.run = steps, run
        self.title, self.key = ' '.join((run['description'] or run['workflow_ref']).split()), run['id']

    def open(self, workflows):
        return workflows.get(self.run['engine_run_id'])['run']

    read = open

    def sides(self, uow):
        coordinator = configured_ordubashy(uow)
        coordinators = (coordinator,) if coordinator else ()
        asking = self.run['requested_by']
        kind = uow.connection.execute('SELECT kind FROM principals WHERE id=?', (asking,)).fetchone() if asking else None
        # The agent that asked for the run, which is Ordubashy; the owner and a schedule are no agent: then the coordinator.
        starters = (asking,) if kind is not None and kind[0] == 'agent' else coordinators
        return Sides(coordinators, (self.run['agent_id'],), starters)

    def refusal(self, error, action, arguments, run=None):
        return self.steps.refusal(error, action, arguments, run if run is not None else self.steps.view(self.run))

    def announced(self, uow, marker):
        return inbox.step_announced(uow, self.run['id'], marker)

    def announce(self, uow, ctx, kinds, summary, recipients, marker):
        inbox.tell_step(uow, self.run['id'], kinds, summary, recipients, marker, actor_id=ctx.principal_id)

    def settle(self, uow, operations):
        inbox.settle_submissions(uow, self.run['id'], operations, at=timestamp(self.steps.ops.clock))


class WorkflowRunSteps:
    def __init__(self, operations):
        self.ops, self.runtime, self.app = operations, operations.runtime, operations.app
        self.runner = StepRunner(self.runtime)

    def register(self, write) -> None:
        """Register the four operations through ``write``, the registration helper of ``WorkflowRunOperations``."""
        def current(name):
            # A saved answer goes only to a caller who may still take the action, however far the run has got since.
            return lambda ctx, args, saved, uow: self.caller(name, ctx, args, uow, running=False)

        write('workflow_step_done',
              {'run_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}, 'step_id': STEP,
               'note': {'type': 'string', 'maxLength': 1000, 'description': 'What came of the step, in a sentence.'},
               'output': {'description': "What the step produced, any JSON value of at most 64,000 characters when written as "
                                         'JSON.'},
               'evidence': EVIDENCE},
              ('run_id', 'step_id'), lambda ctx, args, options, uow: self.prepare('workflow_step_done', ctx, args, uow),
              self.apply, external=self.external,
              replay_validator=current('workflow_step_done'))
        write('workflow_step_confirm',
              {'run_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}, 'step_id': STEP,
               'approved': {'type': 'boolean', 'description': 'true finishes the step; false sends it back to the agent.'},
               'feedback': {**TEXT, 'description': 'What is missing, for the agent. Required when approved is false.'}},
              ('run_id', 'step_id', 'approved'), lambda ctx, args, options, uow: self.prepare('workflow_step_confirm', ctx, args, uow),
              self.apply, external=self.external,
              replay_validator=current('workflow_step_confirm'))
        write('workflow_step_skip',
              {'run_id': {'type': 'string', 'minLength': 1, 'maxLength': 100}, 'step_id': STEP,
               'reason': {**TEXT, 'description': 'Why the step is not needed.'}},
              ('run_id', 'step_id', 'reason'), lambda ctx, args, options, uow: self.prepare('workflow_step_skip', ctx, args, uow),
              self.apply, external=self.external,
              replay_validator=current('workflow_step_skip'))
        write('workflow_run_supply',
              {'run_id': {'type': 'string', 'minLength': 1, 'maxLength': 100},
               'arguments': {'type': 'object', 'minProperties': 1, 'maxProperties': 50,
                             'description': 'Each argument name with its value, or with a record {value, note?, confirmed?}.'}},
              ('run_id', 'arguments'), lambda ctx, args, options, uow: self.prepare('workflow_run_supply', ctx, args, uow),
              self.supply_apply, external=self.supply_external,
              replay_validator=current('workflow_run_supply'))

    # -- authority ---------------------------------------------------------------------------------------------------

    def caller(self, name, ctx, args, uow, *, running=True):
        """Prove who is calling and that the run is theirs to work: ``(context, lead, run)``.

        The lead is Ordubashy in person or the owner; the run's own agent works its steps. Another agent and a delegated identity
        are refused. With ``running`` the run's record must be ``running`` and have its engine run."""
        try:
            ctx, _ = access.requester(self.app, ctx, uow)
            lead = True
        except DomainError:
            if name in LEAD_ONLY:
                raise DomainError('forbidden', LEAD_ONLY[name]) from None
            ctx, lead = access.worker(self.app, ctx, uow), False
        run = self.ops.run(uow, args['run_id'])
        if not lead and run['agent_id'] != ctx.principal_id:
            raise DomainError('forbidden', 'This workflow run was given to another agent')
        if running and run['state'] != 'running':
            raise DomainError('invalid_transition', f'This run is {run["state"]}, not running: its steps take no changes'
                              + (' until it starts' if run['state'] == 'queued' else ''))
        if running and not run['engine_run_id']:
            raise DomainError('operation_unavailable', 'The workflow engine does not know the run of this workflow run')
        return ctx, lead, run

    @staticmethod
    def said(name, args):
        """Refuse what the input schema cannot: a step sent back without feedback, an output that is too long."""
        if name == 'workflow_step_confirm' and not args['approved'] and not (args.get('feedback') or '').strip():
            raise DomainError('validation_error', 'Send a step back with feedback: say what is missing so the agent can fix it')
        if args.get('output') is not None and len(json.dumps(args['output'], ensure_ascii=False)) > OUTPUT_LIMIT:
            raise DomainError('validation_error', f'The output is longer than {OUTPUT_LIMIT:,} characters when written as JSON; '
                                                  'give a shorter value')

    def view(self, run):
        """The engine run as it stands, or ``None`` when it is not there or cannot be read."""
        if not run['engine_run_id']:
            return None
        try:
            return self.ops.engine.view(run['engine_run_id'])
        except DomainError:
            return None

    # -- the first step ------------------------------------------------------------------------------------------------

    def start(self, run) -> list:
        """Run what the first step needs, now that the engine run exists: its context tools, then its ``started`` hooks. Answers
        what the hooks fired, for ``tell`` to write in the write transaction that saves the record. Never raises: a step that
        could not be begun is begun by the call that works it."""
        try:
            return self.runner.begin_current(WorkflowRunHome(self, run))
        except (AgenticError, DomainError):
            return []

    def tell(self, uow, ctx, run, fired) -> None:
        """Write the ``notify`` actions the first step's hooks fired. A text is not written as an event: the agent reads it as a note
        of the step in hand (``workflow_run_get``), and the run may still be waiting for its turn. ``ctx`` is the caller, or
        ``HOST`` for the scheduled start."""
        self.runner.tell(WorkflowRunHome(self, run), ctx, uow, fired, texts=False)

    # -- the three stages of a step operation --------------------------------------------------------------------------

    def prepare(self, name, ctx, args, uow):
        ctx, lead, run = self.caller(name, ctx, args, uow)
        self.said(name, args)
        builder = self.ops.builder(ctx, name, args, TITLES[name])
        # Pinned so the step is recorded against the run the caller saw.
        builder.expect(ref(RUNS, run['id'], None), run)
        builder.effects.append(EFFECTS[name])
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
        name = plan.operation_name
        ctx, lead, run = self.caller(name, ctx, args, uow, running=False)
        home = WorkflowRunHome(self, run)
        answer, following = self.runner.apply(home, ctx, outcome, uow)
        result = {'run_id': run['id'], 'steps': answer['plan_steps'], 'next_step': answer['next_step'],
                  'finished': answer['plan_finished']}
        if 'notes' in answer:
            result['notes'] = answer['notes']
        hint = ' '.join(filter(None, (skip_warning(outcome), self.hint(uow, run, outcome, following, lead))))
        if hint:
            result['hint'] = hint
        return result

    def hint(self, uow, run, outcome, following, lead):
        """What the caller does next, when the answer calls for it: a check that did not pass, a step that waits, or the end."""
        now = outcome.now
        if following is None:
            return finish_hint(now, lead=lead)
        step = following['id']
        if unknown_outcome(outcome):
            return (f'Step {outcome.checked} is not finished: its check tool may have run, but what came of it is unknown '
                    f'({outcome.blocked}), so it is not run again. Tell Ordubashy what you know of it; he can skip the step.')
        if outcome.blocked:
            return (f'Step {outcome.checked} could not be checked, so it is not finished: the check tool could not give a verdict '
                    f'({outcome.blocked}). Mark the step done again to have it checked again, or ask Ordubashy to skip it.')
        if outcome.verdict:
            return (f"Step {outcome.checked} is not finished: its check tool did not pass it. Feedback: "
                    f"{outcome.verdict[1] or 'none given'} Fix what it names and mark the step done again.")
        if following.get('awaiting_review'):
            handed = next((attempt['operation_id'] for item in now['steps'] if item['id'] == step
                           for attempt in reversed(item.get('attempts', ())) if attempt['status'] == 'submitted'), None)
            heard = handed is not None and inbox.step_announced(uow, run['id'], f'{handed}:coordinator')
            return (f"Step {step} waits for Ordubashy's confirmation, "
                    + ('and he was told. ' if heard else 'and no coordinator could be told: tell Ordubashy or the owner yourself. ')
                    + 'You are told when the step is confirmed, sent back or skipped.')
        if following.get('feedback'):
            return (f"Step {step} was sent back: {following['feedback']} "
                    + ('The agent fixes it and marks the step done again.' if lead else 'Fix it and mark the step done again.'))
        needed = requests_of(now, step)
        if needed:
            return (f"Step {step} waits for {'an argument' if len(needed) == 1 else 'arguments'} before it can be worked: "
                    f"{asked(needed)}. Give {'it' if len(needed) == 1 else 'them'} with workflow_run_supply.")
        return None

    # -- supplying arguments ---------------------------------------------------------------------------------------------

    def supply_external(self, ctx, plan):
        args = plain(plan.arguments)
        with self.app.database.read() as uow:
            ctx, lead, run = self.caller('workflow_run_supply', ctx, args, uow)
        given = records(args['arguments'], 'run lead' if lead else 'run agent')
        actor = {'actor_id': ctx.principal_id, 'actor_kind': 'agent' if ctx.principal_kind == 'agent' else 'owner'}
        try:
            self.runner.workflows().supply_arguments(run['engine_run_id'], given, actor, 'supply-' + digest(run['id'], given))
        except AgenticError as error:
            raise self.supply_refusal(error) from None
        # The step that was waiting for them may be ready now: what it needs is run, once.
        self.ops.keep(plan, {'fired': self.start(run)})

    def supply_apply(self, ctx, plan, uow):
        outcome, args = self.ops.take(plan), plain(plan.arguments)
        ctx, lead, run = self.caller('workflow_run_supply', ctx, args, uow, running=False)
        home = WorkflowRunHome(self, run)
        mine = self.runner.tell(home, ctx, uow, outcome['fired'])
        view = self.view(run) or {'steps': [], 'ready_steps': []}
        steps = run_views(view)
        following, shown = hand(steps)
        result = {'run_id': run['id'], 'supplied': sorted(args['arguments']), 'steps': steps, 'next_step': shown,
                  'finished': following is None and bool(steps)}
        texts = [item for item in outcome['fired'] if item['type'] == 'text']
        if mine and texts:
            result['notes'] = [{'step_id': item['step_id'], 'event': item['event'], 'text': item['text']} for item in texts]
        if requests_of(view):
            result['argument_requests'] = requests_of(view)
        if following is not None:
            needed = requests_of(view, following['id'])
            if needed:
                result['hint'] = (f"Step {following['id']} still waits for {asked(needed)}. Give "
                                  f"{'it' if len(needed) == 1 else 'them'} with workflow_run_supply.")
        return result

    @staticmethod
    def supply_refusal(error):
        if error.code == 'lock_timeout':
            return DomainError('operation_unavailable', 'The workflow store is busy; call the tool again', retryable=True)
        issues = error.details.get('issues') if isinstance(error.details, dict) else None
        if error.code == 'state_conflict':
            return DomainError('validation_error', f'The run refused these arguments: {error.message}')
        return DomainError('validation_error', error.message + (f': {issues[0]}' if issues else ''))

    # -- the engine's refusals -------------------------------------------------------------------------------------------

    @staticmethod
    def refusal(error, name, arguments, run):
        """The engine's refusal of a step action in words the caller can act on. ``run`` is the engine run as it stands, or ``None``."""
        if error.code == 'lock_timeout':
            return DomainError('operation_unavailable', 'The workflow store is busy; call the tool again', retryable=True)
        states = {step['id']: step for step in (run['steps'] if run else ())}
        step = states.get(arguments.get('step_id'))
        if error.code == 'not_found':
            if run is None:
                return DomainError('not_found', 'The workflow engine does not know the run of this workflow run')
            return DomainError('not_found', "This run has no such step; workflow_run_get lists the run's steps")
        if error.code == 'state_conflict':
            if run and run['state'] == 'completed':
                return DomainError('validation_error', 'Every step of this run is finished. Finish the run with workflow_run_finish')
            if run and run['state'] in ('paused', 'cancelled'):
                return DomainError('validation_error', f"This run is {run['state']} and takes no changes")
            if step is not None and step['state'] in FINISHED:
                return DomainError('validation_error', f"Step {step['id']} is already {step['state']}")
            if name == 'workflow_step_confirm' and step is not None and step['verification'] != AWAITING:
                return DomainError('validation_error', f"Step {step['id']} does not wait for confirmation; a step is confirmed "
                                                       'after its agent handed it in with workflow_step_done')
            if name == 'workflow_step_done' and step is not None and step['verification'] == AWAITING:
                return DomainError('validation_error', f"Step {step['id']} already waits for Ordubashy's confirmation. Wait for it")
            if name == 'workflow_step_done' and step is not None:
                waiting = next((item for item in step.get('depends_on', ()) if states[item]['state'] not in FINISHED), None)
                if waiting:
                    return DomainError('validation_error', f"Step {step['id']} comes after step {waiting}, which is not finished. "
                                                           'Do the steps in order; only Ordubashy or the owner can skip one')
                needed = requests_of(run, step['id']) or requests_of(run)
                if needed:
                    return DomainError('validation_error', f"Step {step['id']} waits for {asked(needed)}. Give "
                                                           f"{'it' if len(needed) == 1 else 'them'} with workflow_run_supply")
        return DomainError('validation_error', 'The run refused this change: ' + error.message)

    # -- the read --------------------------------------------------------------------------------------------------------

    def read(self, run, *, lead=False) -> dict:
        """What ``workflow_run_get`` shows from the engine: the workflow's text, the steps as a step operation answers them (with the
        context and notes of the step in hand), the arguments the run asks for now, and what to do when every step is finished
        (told to the agent, or to the lead when ``lead``)."""
        about = {'description': run['description']}
        if not run['engine_run_id']:
            return {'workflow': about, 'steps': None, 'next_step': None, 'finished': False}
        try:
            view = self.ops.engine.view(run['engine_run_id'])
        except DomainError as error:
            return {'workflow': about, 'steps': None, 'next_step': None, 'finished': False, 'engine_unavailable': error.message}
        if view is None:
            return {'workflow': about, 'steps': None, 'next_step': None, 'finished': False,
                    'engine_unavailable': 'The workflow engine does not know the run of this workflow run'}
        steps = run_views(view)
        following, shown = hand(steps)
        result = {'workflow': {**about, 'add': view['run'].get('add'), 'output_schema': view['output_schema'],
                               'output_description': view['output_description']},
                  'steps': steps, 'next_step': shown, 'finished': following is None}
        if requests_of(view):
            result['argument_requests'] = requests_of(view)
        if following is None and run['state'] == 'running':
            result['hint'] = finish_hint(view, lead=lead)
        return result
