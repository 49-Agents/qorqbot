"""A delegated Task's plan, worked as a plan run of the workflow engine.

The Task holds the plan as it was handed over: ``plan``, its ordered steps. Where the work stands lives in the workflow
engine. The first step action starts a plan run under a key made from the Task and its plan, so the same Task and plan
always reach the same run and a replaced plan starts a new one. A step action never writes the Task record and moves
nothing on a board.

Who may act is decided by the Task. Its recorded worker marks steps done and adds steps; so may the coordinator and the
installation owner. Only the coordinator or the owner skips a step, which is how a worker's question about a step is
answered, and only they confirm a step that waits for confirmation. A call repeated with its key is given its saved
answer only while the caller may still take that action on the Task (``TaskPlans.replay``).

What is the same for any run the host owns (the check lookup, the engine call outside the database transaction, the
notices, the step's context and hooks, the answer) is the step runner's, ``qorqut.agents.step_runner``. This module is
what is specific to a Task: the plan stored on it, its key, the rule on replacing it, the templates, the four
``tasks_step_*`` operations with their answers, and ``TaskHome``, which tells the runner who the Task's coordinator,
workers and starter are.

A step may carry the step fields ``notify``, ``check``, ``context`` and ``hooks``; they are handed to the engine as the
fields of the step in the plan run, and the runner acts on them (see its module). A plan run that was started with
``notify`` and ``check`` in the steps' metadata keeps working: the runner reads a step's fields and falls back to the
metadata, and a run that exists is never started again, so its key stays what it was.

* ``notify`` (``start``, ``done`` or ``both``) tells the coordinator when the step becomes the step in hand, when it is
  finished, or both. The first step's start is the hand-over itself, so it is never announced, and neither is a step
  that becomes the step in hand by being added.
* ``check`` says what finishes the step besides the worker's word: ``review`` (the coordinator or the owner confirms),
  ``signoff``, ``task``, ``file`` or ``tool`` (see the runner).
* ``context`` hands up to eight sources over with the step when it becomes the step in hand, and ``hooks`` run actions
  when something happens to it. Both are shown to the worker for the step in hand: ``context`` and ``notes``.

While a plan holds an unfinished step with a check, only the coordinator or the owner replaces or removes it
(``TaskPlans.guard``, asked by every Task write that would change the stored plan).

What a step action changed is told through the Task's event writer, inside the write transaction that saves the
receipt: see ``qorqut_operations.tasks.events.STEP_EVENTS``.

A plan that names entries of the instruction store (a tool check, a context source, a hook text or tool) is checked when
it is written: the entries must resolve under the catalog selection the host gives the Task's first recorded worker, or
the coordinator when it has none (``TaskPlans.check_references``).
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import sqlite3
import threading

from qorqut_agentic.errors import AgenticError
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, TEXT, PlanBuilder, ref, schema, timestamp
from qorqut_operations.contracts import DomainError, Principal, plain
from qorqut_operations.tasks.events import announce_step, settle_submissions, step_announced
from qorqut_operations.tasks.lookup import LOCATED
from qorqut_operations.tasks.relocation import moved_location, namespace
from qorqut_operations.tasks.schema import CLOSED_STATES
from qorqut_operations.tasks.scope import task_context, task_namespace
from qorqut_operations.tasks.types import (CHECK_SCHEMA, CONTEXT_SCHEMA, HOOKS_SCHEMA, NOTIFY_SCHEMA, PLAN_STEP_LIMIT,
                                           PLAN_TEXT_LIMIT, STEP_FIELDS, TARGET_LIMITS, attributes, normalize_step,
                                           step_fields, step_tags, step_text)

from qorqut.agents.attention import task_workers
from qorqut.agents.step_runner import (AWAITING, FINISHED, OUTCOME_LIMIT, SIGNOFF_DECIDED, Home, Sides, StepRunner,
                                       field_of, handed_in, run_views, skip_warning, tagged, unknown_outcome)
from qorqut.management.identity import configured_ordubashy, is_active_installation_owner

PLAN_OPERATIONS = ('tasks_step_done', 'tasks_step_add', 'tasks_step_skip', 'tasks_step_confirm')
# The coordinator's or the owner's decisions; a worker asks for them and goes on with its next Task meanwhile.
LEAD_OPERATIONS = {
    'tasks_step_skip': "Skipping a step is the coordinator's decision. Ask him with agents_message_send, naming the Task "
                       'and the step, and go on with your next Task meanwhile',
    'tasks_step_confirm': "Confirming a step is the coordinator's decision. He was told when the step was handed in; go on "
                          'with your next Task meanwhile',
}
ACTIONS = {'tasks_step_done': 'done', 'tasks_step_add': 'add', 'tasks_step_skip': 'skip', 'tasks_step_confirm': 'confirm'}
# The plan run is started by the host on the Task's behalf; each step records the agent or person who acted on it.
HOST_ACTOR = {'actor_id': 'task-plans', 'actor_kind': 'host'}
TEXT_CLIP = 100

SCOPE = {'scope': {'enum': ['project', 'global']}}
STEP = {'type': 'string', 'minLength': 1, 'maxLength': 40,
        'description': "The step's id as the Task's plan_steps lists it, such as s2."}
STEP_TEXT = {'type': 'string', 'minLength': 1, 'maxLength': PLAN_TEXT_LIMIT}
EVIDENCE = {'type': 'object', 'additionalProperties': False,
            'properties': {name: {'type': 'string', 'minLength': 1, 'maxLength': limit} for name, limit in TARGET_LIMITS.items()},
            'description': "What shows the step is finished, when the step has a check that does not name it: signoff_id "
                           "for a signoff check, task_id for a task check, path for a file check, or document_id for a "
                           "registered note in the Task's project."}
DESCRIPTIONS = {
    'tasks_step_done': (
        "Mark one step of a Task's plan as done, with an optional short note of what came of it. Steps are done in "
        "order. The answer lists the plan with every step's state and names the next step. A step whose check is review "
        "is only handed in: the coordinator is told, the step waits for his confirmation, and you go on with your next "
        "Task meanwhile. A step whose check is signoff, task or file is finished only when the owner has responded to "
        "that Signoff (approved or answered it; a rejected or cancelled one never passes), that other Task is done, or "
        "that file exists in your own agent folder or the Task's project folder and is not empty, or that a registered, "
        "unarchived note belongs to the Task's project; name a file by path or a note by document_id in evidence when "
        "the step does not. A step whose check is tool is finished only when its check tool passes it: when it does "
        "not, the step stays open and the hint carries the tool's feedback; when the check could not run, the hint says "
        "why. "
        "The answer shows the step in hand (next_step, and its entry in plan_steps) with its context, the sources "
        "handed over with it, and its notes, the texts its hooks handed to you; notes at the top of the answer are what "
        "this call's hooks handed to you, also for a step that is now finished. "
        "The coordinator is told about a step tagged notify. When the last step is finished, verify the result and "
        "close the Task with tasks_complete."),
    'tasks_step_add': (
        "Add a step to a Task's plan when the work turns out to need one. It goes right after the step named in after, "
        "or at the end of the plan when after is left out. A step cannot be placed before work that has already "
        "started. notify, check, context and hooks mean what they mean in a plan handed over with tasks_delegate; a "
        "context from_step may name only a step at or before the one it goes after."),
    'tasks_step_skip': (
        "Close one unfinished step of a Task's plan without doing it, with the reason. This is the coordinator's or the "
        "owner's decision: a worker asks the coordinator and goes on with its next Task meanwhile. The worker is told "
        "when the step skipped was one it had handed in for confirmation."),
    'tasks_step_confirm': (
        "Decide on a step of a Task's plan that a worker handed in for confirmation (plan_steps shows it with "
        "awaiting_review). approved true finishes the step; approved false sends it back with feedback saying what is "
        "missing, and the worker hands it in again. The worker is told either way. This is the coordinator's or the "
        "owner's decision."),
}
TITLES = {'tasks_step_done': 'Mark plan step done', 'tasks_step_add': 'Add plan step', 'tasks_step_skip': 'Skip plan step',
          'tasks_step_confirm': 'Confirm plan step'}


def plan_key(task):
    """The engine operation ID a Task's plan runs under: one per Task and plan."""
    # Sorted keys keep a tagged step's key independent of how its fields were ordered; a plan of plain texts has none.
    material = json.dumps([task.get('project_id'), task['id'], task['created_at'], attributes(task)['plan']],
                          ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return 'plan-' + hashlib.sha256(material.encode()).hexdigest()[:48]


def plan_items(plan):
    """The Task's plan as the engine takes it: each step's text, or the text with the step's fields (``notify``, ``check``,
    ``context``, ``hooks``) when it has any."""
    return [{'instructions': step_text(step), **step_fields(step)} if step_fields(step) else step_text(step) for step in plan]


def refers(step):
    """Whether a stored plan step names an entry of the instruction store: a tool check, a context ref or tool, a hook
    text_ref or tool."""
    fields = step_fields(step)
    return ((fields.get('check') or {}).get('kind') == 'tool'
            or any('ref' in item or 'tool' in item for item in fields.get('context', ()))
            or any('text_ref' in action or 'tool' in action for actions in fields.get('hooks', {}).values() for action in actions))


def step_views(plan, run):
    """One entry per step, in order: its id, text and state, the note it was closed with, and which step is current.

    A step also shows its ``notify`` tag and the kind of its ``check`` when it has them, ``awaiting_review`` while it
    waits for confirmation, and ``feedback`` while it stands sent back. The step in hand also shows its ``context`` and
    ``notes`` (see ``qorqut.agents.step_runner.run_views``). Before the plan run exists, the plan as stored."""
    if run is not None:
        return run_views(run)
    steps = [tagged({'id': f's{number}', 'text': step_text(step), 'state': 'pending'}, step_tags(step).get('notify'),
                    step_tags(step).get('check')) for number, step in enumerate(plan, 1)]
    if steps:
        steps[0]['current'] = True
    return steps


def standing(plan, run):
    """Where a plan stands, for a reminder: how many steps it has and which one is in hand.

    ``number`` is the place of the step in hand, counted from one, or ``None`` once every step is finished. With it come
    the step's ``id`` and ``text``; ``awaiting_review`` and the ``note`` it was handed in with while it waits for
    confirmation; ``feedback`` while it stands sent back."""
    steps = step_views(plan, run)
    found = {'total': len(steps), 'number': None}
    for number, step in enumerate(steps, 1):
        if not step.get('current'):
            continue
        found.update(number=number, id=step['id'], text=step['text'])
        if step.get('awaiting_review'):
            found.update(awaiting_review=True, note=handed_in(next(item for item in run['steps'] if item['id'] == step['id'])))
        elif 'feedback' in step:
            found['feedback'] = step['feedback']
    return found


def position(found):
    """``step 3 of 5``, or ``all 5 steps finished``."""
    return f"step {found['number']} of {found['total']}" if found['number'] else f"all {found['total']} steps finished"


def checked(plan, run):
    """Whether the plan holds an unfinished step that carries a check: in the plan run when it was started, else as stored."""
    if run is not None:
        return any(step['state'] not in FINISHED and field_of(step, 'check') for step in run['steps'])
    return any(step_tags(step).get('check') for step in plan)


class TaskHome(Home):
    """A Task's plan run, as the step runner needs to know it: the Task's key, its coordinator, workers and starter."""

    actor = HOST_ACTOR

    def __init__(self, plans, task, selection=None):
        self.plans, self.task, self.selection = plans, task, selection
        self.title, self.key = task['title'], plan_key(task)
        self.project_id, self.record_id = task.get('project_id'), task['id']
        self.origin = f"task:{task.get('project_id') or 'global'}:{task['id']}"

    def open(self, workflows):
        try:
            workflows.start_plan(plan_items(attributes(self.task)['plan']), self.actor, self.origin, self.key,
                                 selection=self.selection)
        except AgenticError as error:
            # A run that exists is used as it is, whatever fields its steps carry and wherever it keeps them. One started
            # by an older host (``notify`` and ``check`` in the steps' metadata) or under another selection is the same
            # run under the same key, so nothing starts a second one.
            if error.code != 'operation_conflict':
                raise
        # ``start_plan`` answers a started plan with the run as it began, so where it stands now is read apart.
        return workflows.plan_run(self.key)['run']

    def read(self, workflows):
        found = workflows.plan_run(self.key)
        return found['run'] if found else None

    def sides(self, uow):
        coordinator = configured_ordubashy(uow)
        workers = tuple(sorted(task_workers(self.task)))
        creator = self.task.get('created_by')
        kind = uow.connection.execute('SELECT kind FROM principals WHERE id=?', (creator,)).fetchone() if creator else None
        coordinators = (coordinator,) if coordinator else ()
        # The agent that created the Task, when it is not one of its workers; else the coordinator.
        starters = (creator,) if kind is not None and kind[0] == 'agent' and creator not in workers else coordinators
        return Sides(coordinators, workers, starters)

    def scoped(self, ctx, arguments, uow):
        return task_context(ctx, arguments, uow)

    def refusal(self, error, action, arguments, run=None):
        return self.plans.refusal(error, action, arguments, run if run is not None else self.plans.run(self.task))

    def announced(self, uow, marker):
        return step_announced(uow, self.project_id, self.task['id'], marker)

    def announce(self, uow, ctx, kinds, summary, recipients, marker):
        announce_step(uow, self.project_id, self.task, ctx.principal_id, kinds, summary, recipients, marker)

    def settle(self, uow, operations):
        settle_submissions(uow, self.project_id, self.task['id'], operations, at=timestamp(self.plans.tasks.clock))


class TaskPlans:
    def __init__(self, runtime):
        self.runtime, self.app = runtime, runtime.application
        self.tasks = runtime.domains.tasks
        self.runner = StepRunner(runtime)
        self.outcomes, self.lock = {}, threading.Lock()
        # Where this thread's call found a Task it named by id alone (``locate``).
        self.found = threading.local()

    def register(self):
        common = dict(supports_signoff=False, scope_kinds=frozenset({'project', 'global'}),
                      global_capability='read_global_context', resolve_namespace=task_namespace,
                      locate_scope=self.locate, external=self.external, apply=self.apply)
        shared = {**SCOPE, 'task_id': IDENTITY, 'rationale': TEXT}
        inputs = {
            'tasks_step_done': ({'step_id': STEP, 'note': {'type': 'string', 'maxLength': 1000,
                                                           'description': 'What came of the step, in a sentence.'},
                                 'evidence': EVIDENCE},
                                ('task_id', 'step_id')),
            'tasks_step_add': ({'text': {**STEP_TEXT, 'description': 'The instruction of the new step.'},
                                'after': {**STEP, 'description': 'The id of the step the new one follows; '
                                                                 'left out, the step goes at the end.'},
                                'notify': NOTIFY_SCHEMA, 'check': CHECK_SCHEMA, 'context': CONTEXT_SCHEMA, 'hooks': HOOKS_SCHEMA},
                               ('task_id', 'text')),
            'tasks_step_skip': ({'step_id': STEP, 'reason': {**STEP_TEXT, 'description': 'Why the step is not needed.'}},
                                ('task_id', 'step_id', 'reason')),
            'tasks_step_confirm': ({'step_id': STEP,
                                    'approved': {'type': 'boolean', 'description': 'true finishes the step; false sends it '
                                                                                   'back to the worker.'},
                                    'feedback': {**STEP_TEXT, 'description': 'What is missing, for the worker. Required '
                                                                             'when approved is false.'}},
                                   ('task_id', 'step_id', 'approved')),
        }
        for name, (properties, required) in inputs.items():
            self.app.registry.register(OperationDescriptor(
                name, schema({**shared, **properties}, required), description=DESCRIPTIONS[name] + LOCATED,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, uow),
                replay_validator=lambda ctx, args, saved, uow, op=name: self.replay(op, ctx, args, uow), **common))
        # ``tasks_get`` shows where the plan stands through this reading.
        self.tasks.plan_steps = self.steps
        # ``tasks_delegate`` copies a named template's steps into the Task through this one.
        self.tasks.plan_template = self.template
        # Every Task write that would change the stored plan asks this one first.
        self.tasks.plan_guard = self.guard
        # A write that sets a plan has the entries it names resolved through this one.
        self.tasks.plan_check = self.check_references
        return self

    # -- reading ---------------------------------------------------------------------------------------------------

    def workflows(self):
        layer = getattr(self.runtime, 'agentic_layer', None)
        if layer is None:
            raise DomainError('operation_unavailable', 'Plans are unavailable: the workflow store is not open')
        return layer.workflows

    def run(self, task):
        """The Task's plan run as it stands, or ``None`` before its first step action or when the store cannot be read."""
        try:
            found = self.workflows().plan_run(plan_key(task))
        except (AgenticError, DomainError, OSError):
            # A Task stays readable when the workflow store is not; its plan then shows as not started.
            return None
        return found['run'] if found else None

    def steps(self, ctx, task, uow):
        return step_views(attributes(task)['plan'], self.run(task))

    def standing(self, task):
        """Where the Task's plan stands (see ``standing``), for a reminder; ``None`` for a Task without a plan and when
        the workflow store cannot be read, so a reminder never shows a plan it could not read as not started.

        ``task`` needs only what names the plan run: the Task's id, project, creation time and stored fields. This is
        one read of the engine's database on a read-only connection. It never takes the instruction store's lock."""
        plan = attributes(task)['plan']
        if not plan:
            return None
        try:
            found = self.workflows().plan_run(plan_key(task))
        except (AgenticError, DomainError, OSError, sqlite3.Error):
            return None
        return standing(plan, found['run'] if found else None)

    def template(self, ref):
        """The step instructions of the saved workflow ``ref``, when a Task's plan can carry it.

        A template is a workflow entry of the instruction store, saved through the owner's approval like any other
        instruction. It is only read here: the hand-over copies its steps into the Task, so the Task's plan no longer
        depends on the template and is worked, added to and skipped like a plan written by hand.
        """
        try:
            steps = self.workflows().plan_template(ref)['steps']
        except AgenticError as error:
            if error.code == 'lock_timeout':
                raise DomainError('operation_unavailable', 'The template store is busy; call the tool again') from None
            if error.code == 'not_found':
                raise DomainError('not_found', f'There is no template {ref}. Templates are the saved workflows of the '
                                               'instruction store; catalog.list in your agentic helper shows them') from None
            raise DomainError('validation_error', f'{ref} cannot be handed over as a plan: {error.message}') from None
        if len(steps) > PLAN_STEP_LIMIT or any(len(step) > PLAN_TEXT_LIMIT for step in steps):
            raise DomainError('validation_error', f'{ref} cannot be handed over as a plan: a plan holds at most '
                                                  f'{PLAN_STEP_LIMIT} steps of at most {PLAN_TEXT_LIMIT} characters each')
        return steps

    # -- authority -------------------------------------------------------------------------------------------------

    @staticmethod
    def check(name, ctx, task, uow):
        """Refuse a new call on the Task's plan, for the Task's state and then for the caller; returns as ``allowed`` does."""
        if not attributes(task)['plan']:
            raise DomainError('validation_error', 'This Task has no plan; work from its brief')
        if task['status'] in CLOSED_STATES:
            raise DomainError('validation_error', 'This Task is closed; its plan takes no more changes')
        return TaskPlans.allowed(name, ctx, task, uow)

    @staticmethod
    def allowed(name, ctx, task, uow):
        """Refuse a caller who may not take this action on the Task; returns whether it is the coordinator or the owner."""
        if ctx.principal_kind == 'agent':
            lead = ctx.principal_id == configured_ordubashy(uow)
            if not lead and ctx.principal_id not in task_workers(task):
                raise DomainError('forbidden', "A plan is worked by the Task's recorded worker or the coordinator")
        else:
            lead = is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)
            if not lead:
                raise DomainError('forbidden', "A plan is worked by the Task's recorded worker, the coordinator or the owner")
        if name in LEAD_OPERATIONS and not lead:
            raise DomainError('forbidden', LEAD_OPERATIONS[name])
        return lead

    def guard(self, ctx, task, uow):
        """Refuse a caller who may not replace or remove the plan ``task`` holds: while it has an unfinished step that
        carries a check, that is the coordinator's or the owner's decision. Otherwise a worker could hand itself a plan
        without the check. A plan run that cannot be read is judged by the stored plan."""
        plan = attributes(task)['plan']
        if not plan or not checked(plan, self.run(task)):
            return
        if ctx.principal_kind == 'agent':
            lead = ctx.principal_id == configured_ordubashy(uow)
        else:
            lead = is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind)
        if not lead:
            raise DomainError('forbidden', "This Task's plan has an unfinished step that is finished by a check, so only the "
                                           'coordinator or the owner replaces or removes the plan. Ask the coordinator '
                                           'with agents_message_send, naming the Task and what should change')

    @staticmethod
    def said(name, arguments):
        """Refuse what the input schema cannot: a step sent back without feedback, a step field of the wrong shape."""
        if name == 'tasks_step_confirm' and not arguments['approved'] and not (arguments.get('feedback') or '').strip():
            raise DomainError('validation_error', 'Send a step back with feedback: say what is missing so the worker can fix it')
        if name == 'tasks_step_add':
            normalize_step(TaskPlans.new_step(arguments))

    @staticmethod
    def new_step(arguments):
        """The step ``tasks_step_add`` was asked for, as a plan step: its text and the fields it names."""
        return {'text': arguments['text'], **{item: arguments[item] for item in STEP_FIELDS if arguments.get(item) is not None}}

    # -- saved answers ------------------------------------------------------------------------------------------------

    def locate(self, ctx, arguments, uow):
        """The Task lookup, remembering where it found a Task named by its id alone, for ``refuse_as_new``."""
        arguments, found = self.tasks.lookup(ctx, arguments, uow)
        self.found.call = (ctx.request_id, found)
        return arguments, found

    def replay(self, name, ctx, arguments, uow):
        """Run by the engine before it returns a saved answer. The caller must still be allowed the action on the Task,
        wherever the Task is now; how far the plan or the Task has got since takes nothing from that caller. A caller who
        is no longer allowed it is refused as a new call would be."""
        arguments = plain(arguments)
        try:
            scoped = task_context(ctx, arguments, uow)
            task = uow.repository('tasks', project_id=scoped.project_id).get(arguments['task_id'])
            if task is None:
                moved = moved_location(uow, scoped.project_id, arguments['task_id'])
                if moved is not None:
                    scoped = self.moved_context(name, scoped, moved, uow)
                task = self.tasks.require(scoped, uow, arguments['task_id'])
            self.allowed(name, scoped, task, uow)
        except DomainError:
            self.refuse_as_new(name, ctx, arguments, uow)
            raise

    def moved_context(self, name, ctx, project_id, uow):
        """The caller's context in the project that holds the Task now, once the operation is allowed there."""
        ctx = replace(ctx.select_project(project_id), review_project_id=project_id)
        self.app.authorize(ctx, self.app.registry.get(name), (), uow, namespace=namespace(project_id))
        return ctx

    def refuse_as_new(self, name, ctx, arguments, uow):
        """Raise what a new call with these arguments is refused with: it looks for the Task where the call points, and
        at the Task's state before the caller's place on it."""
        request, found = getattr(self.found, 'call', (None, None))
        if request == ctx.request_id and found and found.startswith('project:'):
            ctx = self.moved_context(name, ctx, found.removeprefix('project:'), uow)
        ctx = task_context(ctx, arguments, uow)
        self.check(name, ctx, self.tasks.require(ctx, uow, arguments['task_id']), uow)

    # -- the plan's references ---------------------------------------------------------------------------------------

    def selection(self, task, uow):
        """The catalog selection the Task's plan is checked and started under: the first recorded worker's, as the host
        gives it to an agent's own toolkit, or the coordinator's when the Task has no worker. ``None`` when the plan names
        no entry (nothing is resolved then), and when this host has no way to derive one."""
        if not any(refers(step) for step in attributes(task)['plan']):
            return None
        view, resolver = getattr(self.runtime, 'agentic_view', None), getattr(self.runtime, 'resolver', None)
        if view is None or resolver is None:
            return None
        workers = sorted(task_workers(task))
        agent = workers[0] if workers else configured_ordubashy(uow)
        if not agent:
            return None
        profile, _ = resolver.profile(Principal(agent, 'agent'), connection=uow.connection)
        return view.selection(profile, project_id=task.get('project_id'))

    def check_references(self, ctx, task, uow):
        """Refuse a plan whose references cannot be resolved, with the engine's message. ``task`` is the Task as the write
        leaves it. A plan that names no entry is not looked at: its shape was already checked."""
        plan = attributes(task)['plan']
        if not any(refers(step) for step in plan):
            return
        selection = self.selection(task, uow)
        try:
            self.workflows().check_plan(plan_items(plan), selection)
        except AgenticError as error:
            if error.code == 'lock_timeout':
                raise DomainError('operation_unavailable', 'The instruction store is busy; call the tool again') from None
            raise DomainError('validation_error', f'The plan cannot be handed over: {error.message}') from None

    # -- the three stages ------------------------------------------------------------------------------------------

    def prepare(self, name, ctx, arguments, uow):
        ctx = task_context(ctx, arguments, uow)
        task = self.tasks.require(ctx, uow, arguments['task_id'])
        self.check(name, ctx, task, uow)
        self.said(name, arguments)
        builder = PlanBuilder(ctx, name, arguments, TITLES[name], clock=self.tasks.clock, namespace=task_namespace(ctx, arguments),
                              affected_scope={'kind': 'project', 'project_id': ctx.project_id} if ctx.project_id else {'kind': 'global'})
        # Pinned so the step is recorded against the Task and plan the caller saw.
        builder.expect(ref('tasks', task['id'], ctx.project_id), task)
        builder.effects.append("Records progress on the Task's plan. The Task record is not changed. The coordinator is told "
                               "when the step is tagged for it or waits for his confirmation, and the worker is told of the "
                               "decision on a step it handed in, also when that step is skipped.")
        return builder.build()

    def external(self, ctx, plan):
        name, arguments = plan.operation_name, plain(plan.arguments)
        with self.app.database.read() as uow:
            scoped = task_context(ctx, arguments, uow)
            task = self.tasks.require(scoped, uow, arguments['task_id'])
            lead = self.check(name, scoped, task, uow)
            try:
                selection = self.selection(task, uow)
            except DomainError:
                # The selection only matters to a run that is not started yet; one that is running goes on without it.
                if self.run(task) is None:
                    raise
                selection = None
        self.said(name, arguments)
        fields = step_fields(normalize_step(self.new_step(arguments))) if name == 'tasks_step_add' else None
        outcome = self.runner.act(TaskHome(self, task, selection), ctx, ACTIONS[name], arguments, lead=lead, name=name,
                                  fields=fields)
        # Two requests that say the same thing share ``plan.payload_hash``; each is handed its own outcome, by the thread
        # that runs its ``external`` and then its ``apply``.
        with self.lock:
            while len(self.outcomes) >= OUTCOME_LIMIT:
                self.outcomes.pop(next(iter(self.outcomes)))
            self.outcomes[threading.get_ident(), plan.payload_hash] = outcome

    def apply(self, ctx, plan, uow):
        with self.lock:
            outcome = self.outcomes.pop((threading.get_ident(), plan.payload_hash), None)
        if outcome is None:
            raise DomainError('operation_unavailable', 'The plan change was not carried out; call the tool again')
        arguments = plain(plan.arguments)
        scoped = task_context(ctx, arguments, uow)
        task = self.tasks.require(scoped, uow, arguments['task_id'])
        home = TaskHome(self, task)
        answer, following = self.runner.apply(home, ctx, outcome, uow)
        result = {'task_id': plan.arguments['task_id'], **answer}
        waiting = following is not None and following.get('awaiting_review')
        unknown, warning = unknown_outcome(outcome), skip_warning(outcome)
        if unknown:
            result['hint'] = (f"Step {outcome.checked} is not finished: its check tool may have run, but what came of it is "
                              f'unknown ({outcome.blocked}), so it is not run again. ' + self.recovery(ctx, unknown))
        elif outcome.blocked:
            result['hint'] = (f"Step {outcome.checked} could not be checked, so it is not finished: the check tool could not "
                              f"give a verdict ({outcome.blocked}). Mark the step done again to have it checked again, or ask "
                              'the coordinator to skip it.')
        elif outcome.verdict:
            result['hint'] = (f"Step {outcome.checked} is not finished: its check tool did not pass it. Feedback: "
                              f"{outcome.verdict[1] or 'none given'} Fix what it names and mark the step done again.")
        elif following is None:
            result['hint'] = 'Every step is finished. Verify the result, then close the Task with tasks_complete.'
        elif waiting:
            # Nothing of this plan can be worked until the step is decided, so no next step is named. That the coordinator
            # was told is said only when the event that told him exists.
            handed = next((attempt['operation_id'] for item in outcome.now['steps'] if item['id'] == following['id']
                           for attempt in reversed(item.get('attempts', ())) if attempt['status'] == 'submitted'), None)
            heard = handed is not None and step_announced(uow, home.project_id, task['id'], f'{handed}:coordinator')
            result['hint'] = (f"Step {following['id']} waits for the coordinator's confirmation, "
                              + ('and the coordinator was told. ' if heard else
                                 'and no coordinator could be told: tell the coordinator or the owner yourself. ')
                              + 'The worker goes on with its next Task meanwhile and is told when the step is confirmed, '
                                'sent back or skipped.')
        elif following.get('feedback'):
            result['hint'] = (f"Step {following['id']} was sent back: {following['feedback']} "
                              'The worker fixes it and marks the step done again.')
        if warning:
            result['hint'] = ' '.join(filter(None, (warning, result.get('hint'))))
        return result

    @staticmethod
    def recovery(ctx, attempt):
        """How the caller settles a check whose outcome is unknown. Only the agent or owner whose check it was is given its
        invocation id: the receipt belongs to that actor, and nobody else can read or reconcile it."""
        skip = 'Or ask the coordinator to skip the step.'
        kind = 'agent' if ctx.principal_kind == 'agent' else 'owner'
        if attempt['actor'] != {'actor_id': ctx.principal_id, 'actor_kind': kind}:
            return 'Only the one who started this check can settle it. ' + skip
        call = attempt['invocation_id']
        operator = 'the authorized operator settles it with the trusted local recovery procedure for tool receipts'
        if kind == 'owner':
            return (f'The call is {call}: {operator}, and then you mark the step done again to have it checked again. '
                    'Or skip the step.')
        return (f'Find out what the tool did. Read its receipt with tools.receipt in your agentic helper, invocation_id {call}, '
                'and record what you found with tools.reconcile, only with evidence for it. Then mark the step done again to '
                f'have it checked again. If you cannot use the helper, {operator}. {skip}')

    @staticmethod
    def refusal(error, name, arguments, run):
        """The engine's refusal in words the caller can act on."""
        if error.code == 'lock_timeout':
            return DomainError('operation_unavailable', 'The plan store is busy; call the tool again')
        states = {step['id']: step for step in (run['steps'] if run else ())}
        step = states.get(arguments.get('step_id'))
        if error.code == 'not_found':
            return DomainError('not_found', "This plan has no such step; tasks_get lists the plan's steps")
        if error.code == 'state_conflict':
            if run and run['state'] == 'completed':
                return DomainError('validation_error', 'Every step of this plan is finished. Close the Task with tasks_complete')
            if run and run['state'] != 'running':
                return DomainError('validation_error', f"This plan is {run['state']} and takes no changes")
            if step is not None and step['state'] in FINISHED:
                return DomainError('validation_error', f"Step {step['id']} is already {step['state']}")
            if name == 'tasks_step_confirm' and step is not None and step['verification'] != AWAITING:
                return DomainError('validation_error', f"Step {step['id']} does not wait for confirmation; a step is "
                                                       'confirmed after its worker handed it in with tasks_step_done')
            if name == 'tasks_step_done' and step is not None and step['verification'] == AWAITING:
                return DomainError('validation_error', f"Step {step['id']} already waits for the coordinator's confirmation. "
                                                       'Go on with your next Task meanwhile')
            if name == 'tasks_step_done' and step is not None:
                waiting = next((item for item in step.get('depends_on', ()) if states[item]['state'] not in FINISHED), None)
                if waiting:
                    return DomainError('validation_error', f"Step {step['id']} comes after step {waiting}, which is not finished. "
                                                           'Do the steps in order; only the coordinator can skip one')
        return DomainError('validation_error', 'The plan refused this change: ' + error.message)


def register_task_plans(runtime):
    existing = getattr(runtime, 'task_plans', None)
    if existing is not None:
        if isinstance(existing, TaskPlans) and existing.runtime is runtime:
            return existing
        raise DomainError('invalid_configuration', 'Conflicting task plan attachment')
    runtime.task_plans = TaskPlans(runtime).register()
    return runtime.task_plans


__all__ = ['PLAN_OPERATIONS', 'SIGNOFF_DECIDED', 'TaskPlans', 'plan_key', 'position', 'register_task_plans', 'standing',
           'step_views']
