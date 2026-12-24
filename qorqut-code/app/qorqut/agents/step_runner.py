"""The host's step runner: what is the same for every run of the workflow engine that the host owns.

The engine only records steps. Who may act on a step, what finishes it, whom to tell, what to hand the agent and which
tools to run are the host's, and they are the same for a delegated Task's plan and for any other run the host works
(``qorqut.agents.task_plans`` is the first user, ``qorqut.workflow_runs.steps`` the second). A user gives the runner a
**home**, which describes one run: how the engine run is started or found and who owns it, who is on the agent side and on
the lead side, who the notice recipients are, where a ``file`` check looks, a title for notices and how an inbox event is
written (see ``Home``).

The runner carries the four actions ``done``, ``add``, ``skip`` and ``confirm`` through the same stages:

* ``act`` runs outside any database transaction: the check lookup, the engine call, the step's context tools and hooks
  (the engine takes the instruction store's lock for every change, and that lock must never be waited for inside the
  database's write transaction). It answers an ``Outcome``.
* ``apply`` runs in the short write transaction that saves the receipt: the notices, the inbox events for texts handed
  over, and the answer.

**Notices.** What to tell is read from the events the engine operation itself recorded, which the engine answers a
repeated operation with too, and each inbox event written carries the operation as its marker (``plan_notice``). So an
action whose write transaction failed is still told when it is repeated, and an action that was told is never told
twice. The acting principal is never told.

**Checks.** ``check`` says what finishes a step besides the agent's word. ``review``: the agent only hands the step in,
and it is finished when the lead side confirms it (or finishes it itself); sent back with feedback, the agent hands it in
again. ``signoff``, ``task`` and ``file`` are looked up when the step is marked done, for every caller and before the
run is touched: the owner has responded to the Signoff (approved, applied or answered; what the answer was is not read),
another Task is done, the file exists in the caller's own agent folder or the home's project folder and is not empty.
``tool``: the engine runs the package tool the check names, and the step is finished only when it passes; a failed
verdict leaves the step unfinished and the answer carries the tool's feedback, and a verification that was blocked (the
tool failed, timed out or could not run) says why. A check that does not hold refuses or says so and records nothing;
skipping stays the lead side's way out.

**Context and hooks.** When a step becomes the step in hand (the first step when the run starts, the next one when a
step is finished or skipped, a step added as the current one) the runner runs each ``context`` tool source of the step,
then fires its ``started`` hooks, each at most once: what was recorded for the step is looked up first and every engine
operation id is derived from the run, the step and what is run. The other hooks fire for what the engine operation did
to a step: ``done``, ``submitted``, ``approved`` (then ``done``), ``returned``, ``skipped``. An action that fails is
recorded as step data and never blocks the step or the other actions. A text, or the text a tool answered, is handed to
the agent side: in the answer of the operation when its caller is on the agent side, else by one inbox event of the kind
``plan_step_note``. A ``notify`` action is one inbox event of the kind that matches the event.

A step is begun only when the engine shows it as ready: one that waits for an argument is begun once it has been supplied.
``begin_current`` begins the step in hand on its own, for a run whose engine run exists before any step action (see
``Home.begins``).

**Output.** A ``done`` may carry ``output`` in its arguments, any JSON value: it becomes the step's output in the engine in place
of the evidence the check records (the check itself is still looked up or run first, and a tool check is handed the value).

The runner opens a layer of its own for its engine calls, with the local tool runtime the native helper registers, so
that a tool check, a tool context source and a tool hook can run. The service's plain layer registers no runtime and is
not changed.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field

from qorqut_agentic.errors import AgenticError, StateConflictError, VerificationBlockedError
from qorqut_operations.contracts import DomainError
from qorqut_operations.discussion.events import SUMMARY_LIMIT
from qorqut_operations.tasks.scope import task_namespace
from qorqut_operations.tasks.types import CHECK_TARGETS

from qorqut.composition.locations import agent_workspace_of, project_root, relative_to_operations
from qorqut.file_viewer.files import open_regular
from qorqut.file_viewer.paths import normalize_path

FINISHED = ('completed', 'skipped')
AWAITING, REJECTED = 'awaiting_review', 'rejected'
# The attempts that leave a step unfinished and ready to be tried again: sent back, a verdict of not passed, a
# verification that was blocked.
UNSUCCESSFUL = (REJECTED, 'failed', 'blocked')
# The Signoff states that finish a ``signoff`` step: the owner responded to it. A proposal was approved (``approved``,
# and ``applied`` once it was carried out) or a request was answered (``answered``); what the answer says is not read.
# Pending, rejected, failed, conflicted and cancelled do not, and neither does a replaced Signoff.
SIGNOFF_DECIDED = ('approved', 'applied', 'answered')
OUTCOME_LIMIT = 256
TITLE_CLIP, TEXT_CLIP, NOTE_CLIP = 60, 100, 150
# What a hook event is told as, and the events whose texts stay with a step while it is in hand.
EVENT_KINDS = {'started': 'plan_step_started', 'done': 'plan_step_done', 'submitted': 'plan_step_submitted',
               'approved': 'plan_step_approved', 'returned': 'plan_step_returned', 'skipped': 'plan_step_skipped'}
STAYING = ('started', 'returned')
# A context item's text or value is cut to this many characters in an answer, with a mark.
CONTEXT_CUT = 8000
NOTE_KIND = 'plan_step_note'
# The phrases of the runner's refusals and notices that name what a run is made of, which a home may word for its own kind of
# run (``Home.words``). These are a Task's plan's, exactly as they have always been.
TASK_WORDS = {
    # What to do while a check holds the step: a Signoff the owner has not answered, another Task that is not done.
    'meanwhile': 'Go on with your next Task meanwhile',
    # Where a ``file`` check looks, and how a path outside it is refused ("<path> <not_in>").
    'folders': "a file in your own agent folder or the Task's project folder",
    'not_in': 'is not in either',
    # How a step whose own definition names its Signoff is released.
    'release_named': 'Only the coordinator releases the step: by skipping it, or with a plan that names another Signoff',
    # What a worker is told to do once a step it handed in was confirmed or skipped.
    'go_on': 'Go on with the plan.',
    # The tool that shows a step's feedback in full, which a notice of a step sent back names when it had to cut the feedback.
    'read_in_full': 'tasks_get',
}


def field_of(step, name):
    """A step's ``check`` or ``notify``: its step field, else what an older plan run kept in its metadata."""
    value = step.get(name)
    return value if value is not None else (step.get('meta') or {}).get(name)


def clip(text, limit):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def sentence(lead, text, *more):
    """``lead: text.`` followed by ``label: value.`` for every value given, and by each label that stands alone."""
    parts = [f"{lead}: {clip(text, TEXT_CLIP).rstrip('.')}."]
    for label, value in more:
        if value is None:
            parts.append(label)
        elif value:
            parts.append(f"{label}: {clip(value, NOTE_CLIP).rstrip('.')}.")
    return ' '.join(parts)


def sent_back(lead, feedback, read, ending=''):
    """The notice that a step was sent back: ``lead`` (the step's name and that it was sent back), the feedback, then ``ending``.

    The step's own text is left out, so that the feedback has the room the inbox's summary leaves (``SUMMARY_LIMIT``). A feedback
    that still does not fit is cut, and the notice then ends by saying where it is in full: ``read`` is the tool that shows it, a
    word of the home's."""
    feedback = ' '.join(str(feedback or '').split()).rstrip('.')
    joined = lambda *parts: ' '.join(part for part in parts if part)
    whole = joined(f'{lead}.', f'Feedback: {feedback}.' if feedback else '', ending)
    if len(whole) <= SUMMARY_LIMIT:
        return whole
    pointer = f'The feedback is cut short; {read} shows it in full.'
    room = SUMMARY_LIMIT - len(joined(f'{lead}. Feedback: …', ending, pointer))
    return joined(f'{lead}. Feedback: {feedback[:max(room, 0)].rstrip()}…', ending, pointer)


def rejection(step):
    """The feedback a step was last sent back with."""
    return next((attempt.get('feedback') or '' for attempt in reversed(step.get('attempts', ()))
                 if attempt['status'] == REJECTED), '')


def handed_in(step):
    """The note a step of a run was last handed in with."""
    return next((attempt.get('note') or '' for attempt in reversed(step.get('attempts', ())) if attempt['status'] == 'submitted'), '')


def verdict(step, operation_id):
    """What the tool check said of the attempt ``operation_id`` made on the step: ``(passed, feedback)``, or ``None``."""
    attempt = next((item for item in reversed(step.get('attempts', ())) if item['operation_id'] == operation_id), None)
    if attempt is None or attempt['status'] not in ('failed', 'blocked'):
        return None
    return attempt['status'] == 'failed', attempt.get('feedback') or ''


def unknown_outcome(outcome):
    """The attempt of a blocked check whose tool may have run without anybody knowing what came of it, or ``None``."""
    attempt = next((item for step in outcome.run['steps'] for item in step.get('attempts', ())
                    if item['operation_id'] == outcome.operation_id), None)
    return attempt if outcome.blocked and attempt is not None and attempt['details'].get('unresolved') else None


def skip_warning(outcome):
    """What the caller of a skip is told when a check of the skipped step may have run its tool, or ``''``."""
    step = next((event['payload']['step_id'] for event in outcome.run.get('events', ()) if event['type'] == 'step_skipped'
                 and event['payload']['operation_id'] == outcome.operation_id and event['payload'].get('unresolved')), None)
    return '' if step is None else (f'Step {step} is skipped, but its check tool may have run: what came of it is unknown, '
                                    'and the skip does not settle that.')


def texts(step):
    """The texts the step's hooks handed to the agent side, oldest first, as ``{event, action, text}``.

    A hook text is recorded as step data when the host handed it over; so is the text a hook tool answered."""
    found = []
    for record in step.get('data', ()):
        data = record['data']
        if record['kind'] != 'hook':
            continue
        value = data.get('value')
        text = data['text'] if isinstance(data.get('text'), str) else value.get('text') if isinstance(value, dict) else None
        if isinstance(text, str) and text:
            found.append({'event': data.get('event'), 'action': data.get('action'), 'text': text})
    return found


def cut(item):
    """A context item as an answer shows it: a text, note, value or output over ``CONTEXT_CUT`` characters is cut and the
    item is marked ``cut``."""
    item = dict(item)
    for name in ('text', 'note', 'value', 'output'):
        if name in item:
            text = item[name] if isinstance(item[name], str) else json.dumps(item[name], ensure_ascii=False)
            if len(text) > CONTEXT_CUT:
                item[name], item['cut'] = text[:CONTEXT_CUT], True
    return item


def tagged(view, notify, check):
    """Add a step's notify tag and the kind of its check to its view, when it carries them."""
    if notify:
        view['notify'] = notify
    if check:
        view['check'] = check['kind']
    return view


def run_views(run):
    """One entry per step of the run, in order: its id, text and state, the note it was closed with, and which step is
    current.

    A step also shows its ``notify`` tag and the kind of its ``check`` when it has them, ``awaiting_review`` while it
    waits for confirmation, and ``feedback`` while it stands sent back. The step in hand (the current one, while it is
    ready to be worked) also shows its ``context``, the resolved sources the engine hands over, and its ``notes``, the
    texts its ``started`` and ``returned`` hooks handed to the agent side; a step that is not in hand shows neither."""
    ready = {item['step_id']: item for item in run.get('ready_steps', ())}
    steps, sources = [], {}
    for step in run['steps']:
        view = {'id': step['id'], 'text': step['instructions'], 'state': step['state']}
        if step.get('completion_note'):
            view['note'] = step['completion_note']
        if step.get('added'):
            view['added'] = True
        tagged(view, field_of(step, 'notify'), field_of(step, 'check'))
        if step['state'] not in FINISHED and step.get('verification') == AWAITING:
            view['awaiting_review'] = True
        elif step['state'] not in FINISHED and step.get('verification') == REJECTED:
            view['feedback'] = rejection(step)
        steps.append(view)
        sources[step['id']] = step
    current = next((step for step in steps if step['state'] not in FINISHED), None)
    if current is not None:
        current['current'] = True
        if current['id'] in ready and not current.get('awaiting_review'):
            items = ready[current['id']].get('context') or []
            if items:
                current['context'] = [cut(item) for item in items]
            notes = [item for item in texts(sources[current['id']]) if item['event'] in STAYING]
            if notes:
                current['notes'] = [item['text'] for item in notes]
    return steps


def hand(steps):
    """The step in hand among ``run_views``'s ``steps`` and what an answer shows of it, as ``(following, shown)``: ``following``
    is the current step, or ``None`` once every step is finished; ``shown`` is its id, text, context and notes, or ``None``
    while it waits for confirmation (nothing of the run can be worked until it is decided)."""
    following = next((step for step in steps if step.get('current')), None)
    if following is None or following.get('awaiting_review'):
        return following, None
    return following, {name: following[name] for name in ('id', 'text', 'context', 'notes') if name in following}


def moves(run, operation_id):
    """What the engine operation ``operation_id`` did to steps, as the hook events it fires: ``(event, step_id)`` in the
    order the engine recorded them. A step passed in review is ``approved`` and then ``done``."""
    found = []
    for event in run.get('events', ()):
        payload = event.get('payload') or {}
        if payload.get('operation_id') != operation_id:
            continue
        if event['type'] == 'step_submitted':
            found.append(('submitted', payload['step_id']))
        elif event['type'] == 'step_reviewed':
            found.append(('approved' if payload['passed'] else 'returned', payload['step_id']))
        elif event['type'] == 'step_completed':
            found.append(('done', payload['step_id']))
        elif event['type'] == 'step_skipped':
            found.append(('skipped', payload['step_id']))
    return found


def in_hand(run, operation_id):
    """The step the engine operation ``operation_id`` made the step in hand, or ``None``.

    That is the next unfinished step when the operation finished or skipped the step that was in hand (every step before
    it is finished), and a step the operation added when it is the first unfinished one. Skipping a later step leaves
    the step in hand where it was."""
    events = {}
    for event in run.get('events', ()):
        if (event.get('payload') or {}).get('operation_id') == operation_id:
            events.setdefault(event['type'], event['payload'])
    steps = run['steps']
    following = next((step for step in steps if step['state'] not in FINISHED), None)
    if following is None:
        return None
    if 'step_added' in events:
        return following['id'] if following['id'] == events['step_added']['step_id'] else None
    changed = events.get('step_completed') or events.get('step_skipped')
    if changed is None:
        return None
    index = next(number for number, step in enumerate(steps) if step['id'] == changed['step_id'])
    return following['id'] if all(step['state'] in FINISHED for step in steps[:index]) else None


def starting(run, operation_id):
    """Whether the engine operation ``operation_id`` is the first one the run has had: nothing but its start and what the
    host recorded for its first step has happened yet, or the first thing that happened was this operation. Then the
    first step is the step in hand that this operation finds, and the operation repeated finds it again."""
    touched = [event for event in run.get('events', ()) if event['type'] not in ('started', 'step_data')]
    return not touched or (touched[0].get('payload') or {}).get('operation_id') == operation_id


def notices(title, run, operation_id, confirm='tasks_step_confirm', go_on=TASK_WORDS['go_on'], read=TASK_WORDS['read_in_full']):
    """What the engine operation ``operation_id`` did that somebody is told about: ``{to, kinds, summary, step}`` entries,
    ``to`` the coordinator or the workers. ``confirm`` is the tool the coordinator is told to confirm a step with, ``go_on``
    what a worker is told to do once a step it handed in was confirmed or skipped, ``read`` the tool that shows the feedback a
    step was sent back with in full.

    Read from the events the operation recorded in the run and from ``run``, the run as the operation left it. The
    engine answers a repeated operation with the same run, so a repeated action finds the same notices; whether each was
    already told is the announcer's question."""
    events = {event['type']: event['payload'] for event in run.get('events', ())
              if (event.get('payload') or {}).get('operation_id') == operation_id}
    changed = next((events[kind] for kind in ('step_submitted', 'step_reviewed', 'step_completed', 'step_skipped')
                    if kind in events), None)
    if changed is None:
        return []
    steps = run['steps']
    index = next(number for number, step in enumerate(steps) if step['id'] == changed['step_id'])
    new = steps[index]
    named = lambda step, said: f"Step {step['id']} of \"{clip(title, TITLE_CLIP)}\" {said}"
    lead, workers = [], []
    if 'step_submitted' in events:
        lead.append(('plan_step_submitted', sentence(named(new, 'waits for your confirmation'), new['instructions'],
                                                     ("Worker's note", handed_in(new)),
                                                     (f'Confirm it or send it back with {confirm}.', None))))
    if 'step_reviewed' in events:
        if events['step_reviewed']['passed']:
            workers.append(('plan_step_approved', sentence(named(new, 'was confirmed'), new['instructions'],
                                                           (go_on, None))))
        else:
            workers.append(('plan_step_returned', sent_back(named(new, 'was sent back'), rejection(new), read,
                                                            'Fix it and mark the step done again.')))
    if events.get('step_skipped', {}).get('withdrawn'):
        # Only a step that waited for confirmation: its worker was told it would hear of the decision.
        workers.append(('plan_step_skipped', sentence(named(new, 'was skipped and no longer waits for confirmation'),
                                                      new['instructions'], ('Reason', new.get('completion_note') or ''),
                                                      (go_on, None))))
    if 'step_completed' in events and field_of(new, 'notify') in ('done', 'both'):
        lead.append(('plan_step_done', sentence(named(new, 'is done'), new['instructions'],
                                                ('Note', new.get('completion_note') or ''))))
    # The step in hand changed only when the step this operation finished was the one in hand: every step before it is
    # finished. Skipping a later step leaves the step in hand where it was, so it is not announced again.
    if (('step_completed' in events or 'step_skipped' in events)
            and all(step['state'] in FINISHED for step in steps[:index])):
        following = next((step for step in steps if step['state'] not in FINISHED), None)
        if following is not None and field_of(following, 'notify') in ('start', 'both'):
            said = f"Step {following['id']} is now in hand" if lead else named(following, 'is now in hand')
            lead.append(('plan_step_started', sentence(said, following['instructions'])))
    return [{'to': to, 'kinds': [kind for kind, _ in found], 'summary': ' '.join(text for _, text in found), 'step': new['id']}
            for to, found in (('coordinator', lead), ('workers', workers)) if found]


def settled(run, operation_id):
    """The engine operations that handed in a step which ``operation_id`` then decided or skipped: their announcements
    no longer apply."""
    found = []
    for event in run.get('events', ()):
        payload = event.get('payload') or {}
        if payload.get('operation_id') != operation_id:
            continue
        if event['type'] == 'step_reviewed' and payload.get('submission_operation_id'):
            found.append(payload['submission_operation_id'])
        elif event['type'] == 'step_skipped' and payload.get('withdrawn'):
            step = next(step for step in run['steps'] if step['id'] == payload['step_id'])
            found.extend(attempt['operation_id'] for attempt in step.get('attempts', ()) if attempt['status'] == 'withdrawn')
    return found


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:40]


def mark(home, step, event, index, recipient, token):
    """A ``notify`` hook action to write in the write stage: whom, what and the marker that keeps it from repeating."""
    said = {'started': 'is now in hand', 'done': 'is done', 'submitted': 'was handed in for review',
            'approved': 'was confirmed', 'returned': 'was sent back', 'skipped': 'was skipped'}[event]
    lead = f"Step {step['id']} of \"{clip(home.title, TITLE_CLIP)}\" {said}"
    more = {'done': ('Note', step.get('completion_note')), 'submitted': ("Worker's note", handed_in(step)),
            'skipped': ('Reason', step.get('completion_note'))}.get(event, ('', ''))
    summary = (sent_back(lead, rejection(step), home.words['read_in_full']) if event == 'returned'
               else sentence(lead, step['instructions'], more))
    return {'type': 'notify', 'to': recipient, 'kind': EVENT_KINDS[event], 'summary': summary, 'step': step['id'], 'token': token,
            'marker': f"{token}:hook:{step['id']}:{event}:{index}"}


@dataclass(frozen=True)
class Sides:
    """The principals a run's notices go to, as ids: the ``coordinator`` side, the ``agent`` side (who work the steps) and
    the ``starter`` (who started the run)."""
    coordinators: tuple = ()
    agents: tuple = ()
    starters: tuple = ()


class Home:
    """What the runner needs to know about one run, as a user of the runner describes it. Subclass and fill in.

    * ``title``: what notices call the run.
    * ``key``: the string that names the run, which engine operation ids are derived from.
    * ``actor``: the engine actor that owns the run; step data and tools run for a step are recorded as this actor.
    * ``project_id``: the project whose folder a ``file`` check may name a file in, or ``None``.
    * ``record_id``: the record a ``task`` check may not name, or ``None``.
    * ``confirm_tool``: the tool the coordinator is told to decide a step handed in for review with.
    * ``words``: the phrases of the refusals and notices that name what the run is made of (see ``TASK_WORDS``, the Task's
      plan's own, which a home leaves alone); a home gives its own for a run that is not a Task's plan.
    * ``begins``: whether the home runs the first step's context and ``started`` hooks itself, when it starts the run
      (``StepRunner.begin_current``), so that the first action does not begin that step again. A Task's plan is started by
      its first action; a workflow run's engine run exists from the request.
    """
    title = ''
    key = ''
    actor = {'actor_id': 'host', 'actor_kind': 'host'}
    project_id = None
    record_id = None
    confirm_tool = 'tasks_step_confirm'
    words = TASK_WORDS
    begins = False

    def open(self, workflows):
        """Start the engine run, or find it when it was started; returns the run as the engine has it now (its view).
        Called for every action, so it must be idempotent."""
        raise NotImplementedError

    def read(self, workflows):
        """The run as the engine has it now (its view), or ``None`` before it was started."""
        raise NotImplementedError

    def sides(self, uow):
        """The ``Sides`` of the run now."""
        raise NotImplementedError

    def scoped(self, ctx, arguments, uow):
        """The context the checks look up Signoffs and Tasks with: the scope the caller selected."""
        return ctx

    def refusal(self, error, action, arguments, run=None):
        """The engine's refusal ``error`` of ``action`` as the ``DomainError`` the caller gets, in words it can act on.
        ``run`` is the run the refusal is about when the caller has it; else the home reads where it stands."""
        raise NotImplementedError

    def announced(self, uow, marker):
        """Whether the inbox event marked ``plan_notice: marker`` was already written for this run."""
        raise NotImplementedError

    def announce(self, uow, ctx, kinds, summary, recipients, marker):
        """Write one inbox event of the kinds ``kinds`` (names of ``qorqut_operations.tasks.events.STEP_EVENTS``) with
        ``summary``, to ``recipients`` only, carrying ``marker`` (a dict with ``plan_notice``, ``plan_operation`` and
        ``plan_step``). The acting principal is never delivered to; nobody eligible writes nothing."""
        raise NotImplementedError

    def settle(self, uow, operations):
        """Acknowledge what told the lead side that the steps handed in by the engine ``operations`` wait for
        confirmation: they were decided or skipped."""
        raise NotImplementedError


@dataclass
class Outcome:
    """What ``act`` did, handed to ``apply``: the run as the operation left it and as it stands now, the engine operation,
    the notices to write (``told``), and what the step's hooks did that is left to tell (``fired``), in the order the
    hooks ran: ``{type: notify}`` entries, one inbox event each, and ``{type: text}`` entries, texts to hand over.
    ``verdict`` and ``blocked`` say what a check came to, and ``checked`` names the step it was made on: the step in hand
    may be another one by now."""
    run: dict
    now: dict
    operation_id: str
    told: list = field(default_factory=list)
    fired: list = field(default_factory=list)
    verdict: tuple | None = None
    blocked: str | None = None
    checked: str | None = None


class StepRunner:
    def __init__(self, runtime, runtimes=None):
        """``runtimes`` maps a tool runtime alias to a runtime; left out, the local process runtime the native helper
        registers (``qorqut.agentic.client.local_runtime``)."""
        self.runtime, self.app = runtime, runtime.application
        self.runtimes, self.layer, self.opening = runtimes, None, threading.Lock()

    # -- the engine --------------------------------------------------------------------------------------------------

    def workflows(self):
        """The engine's workflows on the runner's own layer: the service's store, opened with a tool runtime."""
        with self.opening:
            if self.layer is None:
                base = getattr(self.runtime, 'agentic_layer', None)
                if base is None:
                    raise DomainError('operation_unavailable', 'Plans are unavailable: the workflow store is not open')
                from qorqut.agentic.client import local_runtime
                from qorqut_agentic import AgenticLayer
                runtimes = self.runtimes if self.runtimes is not None else {'python': local_runtime()}
                self.layer = AgenticLayer.open(base.root, base.state, runtimes=runtimes, attribution_source='host_authenticated')
            return self.layer.workflows

    # -- checks ------------------------------------------------------------------------------------------------------

    def verify(self, home, ctx, arguments, step):
        """Look up what a ``signoff``, ``task`` or ``file`` step is finished by; returns the check and its target.

        Refuses, in words the caller can act on, when the target is not named or the check does not hold. A refusal says
        nothing of a target the caller could not read with its ordinary tools."""
        check = field_of(step, 'check')
        kind, name = check['kind'], CHECK_TARGETS[check['kind']]
        # A ``file`` check names its target as a path or as a registered note's document_id; every other kind has one field.
        fields = ('path', 'document_id') if kind == 'file' else (name,)
        this = f"Step {step['id']}"
        evidence = arguments.get('evidence') or {}
        named = {field: check[field] for field in fields if check.get(field)}
        given = named or {field: evidence[field] for field in fields if evidence.get(field)}
        if len(given) > 1:
            raise DomainError('validation_error', f"{this} is finished by a check: name one of "
                              ' or '.join(f"evidence.{field}" for field in fields) + ', not both')
        if not given:
            needed = {'signoff': 'the Signoff the owner responds to', 'task': 'the Task that must be done first',
                      'file': 'the file it produces or the note that holds it'}[kind]
            raise DomainError('validation_error', f"{this} is finished by a check: name {needed} as "
                              f"evidence.{' or evidence.'.join(fields)}")
        field, target = next(iter(given.items()))
        with self.app.database.read() as uow:
            scoped = home.scoped(ctx, arguments, uow)
            if kind == 'file':
                if field == 'document_id':
                    return {'check': kind, 'document_id': self.verify_note(uow, this, target, home)}
                return {'check': kind, 'path': self.verify_file(this, target, self.file_scopes(scoped, home.project_id, uow),
                                                                home.words)}
            if kind == 'signoff':
                self.verify_signoff(scoped, uow, this, target, bool(named), home.words)
            elif target == home.record_id:
                raise DomainError('validation_error', f"{this} is finished once another Task is done; it cannot name its own "
                                                      'Task. Name the Task that must be done first, or ask the coordinator')
            else:
                tasks = self.runtime.domains.tasks
                try:
                    # Read as ``tasks_get`` would let this caller read it, so the refusal tells nothing more.
                    self.app.authorize(scoped, self.app.registry.get('tasks_get'), (), uow,
                                       namespace=task_namespace(scoped, arguments))
                    other = tasks.require(scoped, uow, target)
                except DomainError as error:
                    if error.code not in ('not_found', 'forbidden', 'policy_denied'):
                        raise
                    raise DomainError('validation_error', f"{this} is finished by the Task {target}, and there is no such Task "
                                                          'in this scope. Check the id, or ask the coordinator') from None
                if other['status'] != 'done':
                    raise DomainError('validation_error', f"{this} is finished once the Task {target} is done; it is "
                                                          f"{other['status']}. {home.words['meanwhile']}")
        return {'check': kind, name: target}

    def verify_signoff(self, scoped, uow, this, target, named, words=TASK_WORDS):
        """Hold a ``signoff`` step to its Signoff: one the caller may read as ``signoffs_get`` would let it, that decides
        something, was not replaced, and that the owner has responded to. What the owner answered is not read."""
        signoffs = getattr(self.app, 'signoffs', None)
        if not hasattr(signoffs, '_row'):
            raise DomainError('operation_unavailable', 'Signoffs cannot be read here, so this step cannot be checked')
        try:
            reader = signoffs._context(scoped, uow)
            self.app.authorize(reader, self.app.registry.get('signoffs_get'), (), uow,
                               namespace='project:' + reader.project_id if reader.project_id else 'global')
            row = signoffs._row(reader, target, uow)
        except DomainError as error:
            if error.code not in ('not_found', 'forbidden', 'policy_denied'):
                raise
            # One answer for a Signoff that does not exist, one in another scope and one the caller may not read.
            raise DomainError('validation_error', f"{this} is finished by the Signoff {target}, and you can read no such "
                                                  'Signoff in this scope. Check the id, or ask the coordinator') from None
        # A step whose plan names the Signoff is released only by the coordinator; one named as evidence can name another.
        release = (words['release_named']
                   if named else 'Name another Signoff as evidence, or ask the coordinator to skip the step')
        if row['superseded_by_id']:
            raise DomainError('validation_error', f"{this} is finished once the owner has responded to the Signoff {target}, "
                                                  f"and that one was replaced by a newer one. {release}")
        if row['state'] == 'pending':
            raise DomainError('validation_error', f"{this} is finished once the owner has responded to the Signoff {target}; "
                                                  f"it is pending. {words['meanwhile']}")
        if row['state'] not in SIGNOFF_DECIDED:
            raise DomainError('validation_error', f"{this} is finished once the owner has approved or answered the Signoff "
                                                  f"{target}; it is {row['state']}, which never passes. {release}")

    def file_scopes(self, ctx, project_id, uow):
        """The folders a caller may name a ``file`` check's file in, operations-root-relative; ``None`` for the owner.

        An agent names a file in its own agent folder or, for a run of a project, in that project's folder. The owner
        is held to the file viewer's rules alone, which already show the owner the whole operations root."""
        if ctx.principal_kind != 'agent':
            return None
        paths = getattr(self.runtime, 'paths', None)
        if paths is None:
            raise DomainError('operation_unavailable', 'Files cannot be read here, so this step cannot be checked')
        scopes = []
        try:
            if uow.connection.execute('SELECT 1 FROM agent_profiles WHERE agent_id=?', (ctx.principal_id,)).fetchone() is not None:
                scopes.append(relative_to_operations(paths, agent_workspace_of(paths, ctx.principal_id)))
            if project_id:
                project = uow.connection.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
                if project is not None:
                    scopes.append(relative_to_operations(paths, project_root(paths, project)))
        except DomainError:
            raise DomainError('operation_unavailable', 'Files cannot be read here, so this step cannot be checked') from None
        return scopes

    def verify_file(self, this, target, scopes, words=TASK_WORDS):
        """The operations-root-relative path of the existing, non-empty regular file ``target`` names.

        The path is held to the owner's file viewer rules: beneath the operations root, no ``..``, no symbolic link.
        For an agent it must also lie in one of ``scopes``, which is decided from the path alone, before the file
        system is looked at: a path elsewhere is refused the same way whether or not a file is there."""
        paths = getattr(self.runtime, 'paths', None)
        if paths is None:
            raise DomainError('operation_unavailable', 'Files cannot be read here, so this step cannot be checked')
        root = paths.operations
        shown = clip(target, TEXT_CLIP)
        try:
            relative = normalize_path(target, tuple(dict.fromkeys((str(root), str(root.resolve())))))
        except DomainError as error:
            raise DomainError('validation_error', f"{this} is finished by the file {shown}: {error.message}. "
                                                  'Name it by its path under the operations root') from None
        if scopes is not None and not any(relative.startswith(scope + '/') for scope in scopes):
            raise DomainError('validation_error', f"{this} is finished by {words['folders']}; {shown} {words['not_in']}. "
                                                  'Put the file there, or ask the coordinator')
        try:
            opened = open_regular(root, relative)
        except DomainError as error:
            raise DomainError('validation_error', f"{this} is finished by the file {shown}: {error.message}") from None
        except OSError:
            raise DomainError('validation_error', f"{this} is finished by the file {shown}, which cannot be read") from None
        size = opened.size
        opened.close()
        if not size:
            raise DomainError('validation_error', f"{this} is finished by the file {relative}, which is empty")
        return relative

    def verify_note(self, uow, this, target, home):
        """A registered, unarchived project note in the project this step belongs to."""
        project_id = home.project_id
        row = (uow.connection.execute(
            "SELECT 1 FROM documents WHERE id=? AND project_id=? "
            "AND kind IN ('project_owned_note','project_note') AND archived=0",
            (target, project_id)).fetchone() if project_id and isinstance(target, str) else None)
        if row is None:
            shown = clip(target, TEXT_CLIP)
            raise DomainError('validation_error', f"{this} is finished by a registered, unarchived project note in this "
                                                  f"step's project; {shown} is not one. Name the note by its document_id, "
                                                  'or name the output file by its path')
        return target

    # -- the first stage: outside any transaction ---------------------------------------------------------------------

    def act(self, home, ctx, action, arguments, *, lead, name=None, fields=None):
        """Carry out ``action`` (``done``, ``add``, ``skip`` or ``confirm``) on the run, outside any database transaction.

        ``lead`` says whether the caller is on the lead side: a worker's ``done`` on a ``review`` step only hands it in.
        ``arguments`` are the caller's: ``step_id``, ``note``, ``evidence``, ``text``, ``after``, ``reason``,
        ``approved``, ``feedback``, and for ``add`` the step fields ``notify``, ``check``, ``context`` and ``hooks`` in
        ``fields``. ``name`` is how the caller calls the action, for its refusals. Answers an ``Outcome``; raises
        ``DomainError`` for a refusal."""
        name = name or action
        workflows = self.workflows()
        actor = {'actor_id': ctx.principal_id, 'actor_kind': 'agent' if ctx.principal_kind == 'agent' else 'owner'}
        try:
            # Where the run stands: it was started by an earlier call, or just now.
            before = home.open(workflows)
        except AgenticError as error:
            raise home.refusal(error, name, arguments) from None
        run_id, fired = before['run_id'], []
        step = next((item for item in before['steps'] if item['id'] == arguments.get('step_id')), None)
        kind = (field_of(step, 'check') or {}).get('kind') if step else None
        rejected = sum(attempt['status'] in UNSUCCESSFUL for attempt in (step or {}).get('attempts', ()))
        waiting = step is not None and step['verification'] == AWAITING
        finished = step is not None and step['state'] in FINISHED
        output, engine, given = None, None, arguments.get('output')
        unready = lambda: home.refusal(StateConflictError(f"step {step['id']!r} is not ready"), name, arguments, before)
        if action == 'done' and kind == 'review':
            # A worker only ever hands a review step in, also after it was sent back; the coordinator or the owner finishes
            # it, which for a step that waits is its approval. A step that was finished by its approval is asked of the
            # engine as that approval again, so repeating the action finds the operation that made it.
            approving = waiting or (step['state'] == 'completed' and step['verification'] == 'reviewed')
            engine, output = ('approve' if approving else 'complete') if lead else 'submit', {'check': 'review'}
        elif action == 'done':
            engine = 'complete'
            if kind is not None and finished:
                # Nothing is finished anew: the engine answers the action that finished the step, and refuses any other.
                output = step.get('output')
            elif kind is not None:
                # The check is looked up before the run is touched, whatever the step's state: a step that cannot be
                # marked now is refused here, so no later change of the run lets it through unchecked.
                # An open tool check is let through further down, for the very action that opened it.
                if not step['ready'] and kind != 'tool':
                    raise unready()
                output = {'check': 'tool'} if kind == 'tool' else self.verify(home, ctx, arguments, step)
        else:
            engine = {'add': 'add', 'skip': 'skip', 'confirm': 'review'}[action]
        if given is not None and engine in ('complete', 'submit') and not (finished and kind not in (None, 'review')):
            # What the caller says the step produced is the step's output, in place of the evidence the check records. The
            # check was looked up above; a tool check is handed this value. A step that was finished by a check keeps its own.
            output = given
        said = {item: arguments.get(item) for item in ('step_id', 'note', 'text', 'after', 'reason')}
        # What steps could not carry before is named only when given, so an action said in the old words keeps its key.
        said.update({item: arguments[item] for item in ('evidence', 'output', 'notify', 'check', 'context', 'hooks', 'approved',
                                                        'feedback') if arguments.get(item) is not None})
        # A step that was sent back is handed in again, and decided again, in the same words: each round is its own change.
        rounds = (rejected if engine in ('submit', 'complete')
                  else len(step['attempts']) if step and engine in ('approve', 'review') else 0)
        if rounds:
            said['round'] = rounds
        # A repeated request reaches this stage again before its saved receipt is found, so the engine key is made from
        # what was said, not from the request: saying the same thing twice changes the run once.
        operation_id = 'step-' + hashlib.sha256(json.dumps([name, home.key, said], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:48]
        if action == 'done' and kind == 'tool':
            # A check that was cut short is taken up again only by the same action of the same caller. The engine then goes
            # by the check's receipt: it runs the tool only when there is none.
            opened = next((item for item in step['attempts'] if item['status'] == 'verifying'
                           and item['operation_id'] == operation_id and item['actor'] == actor), None)
            if opened is not None:
                output = opened['output']
            elif not finished and not step['ready']:
                raise unready()
        if not home.begins and starting(before, operation_id):
            # The first step is the step in hand from the start of the run.
            self.begin(workflows, home, run_id, before['steps'][0]['id'], fired)
        outcome_verdict, blocked = None, None
        try:
            note, step_id = arguments.get('note') or '', arguments.get('step_id')
            if engine == 'complete':
                run = workflows.complete_step(run_id, step_id, actor, operation_id, note, output)['run']
            elif engine == 'submit':
                run = workflows.submit_step(run_id, step_id, actor, operation_id, note, output)['run']
            elif engine == 'approve':
                run = workflows.review_step(run_id, step_id, actor, operation_id, True, note)['run']
            elif engine == 'review':
                run = workflows.review_step(run_id, step_id, actor, operation_id, arguments['approved'],
                                            arguments.get('feedback') or '')['run']
            elif engine == 'add':
                run = workflows.add_step(run_id, arguments['text'], actor, operation_id, after=arguments.get('after'),
                                         **(fields or {}))['run']
            else:
                run = workflows.skip_step(run_id, step_id, actor, operation_id, arguments['reason'])['run']
        except VerificationBlockedError as error:
            # The attempt was recorded and the step stays unfinished: the answer says why, it is not a refusal.
            run, blocked = error.details['run'], error.details.get('reason') or error.message
        except AgenticError as error:
            raise home.refusal(error, name, arguments) from None
        if blocked is None and step is not None and kind == 'tool':
            current = next(item for item in run['steps'] if item['id'] == step['id'])
            if engine == 'complete' and any(item['status'] == 'verifying' for item in current['attempts']):
                # Another call is still running the check. That is no answer to keep for this request.
                raise unready()
            outcome_verdict = verdict(current, operation_id)
        # ``run`` is the run as this operation left it, also when the engine answered a repeated operation.
        told = notices(home.title, run, operation_id, home.confirm_tool, home.words['go_on'], home.words['read_in_full'])
        if finished:
            # A hand-in repeated after the step was decided: nothing waits for the coordinator any more.
            told = [notice for notice in told if notice['kinds'] != ['plan_step_submitted']]
        for event, step_id in moves(run, operation_id):
            self.fire(workflows, home, run_id, run, step_id, event, operation_id, fired)
        became = in_hand(run, operation_id)
        if became is not None:
            self.begin(workflows, home, run_id, became, fired)
        try:
            now = home.read(workflows) or run
        except AgenticError:
            now = run
        # What the step in hand needs is also run when an earlier call was cut short: what was recorded is looked up first.
        current = next((item for item in now['steps'] if item['state'] not in FINISHED), None)
        if current is not None and current['id'] != became and current['verification'] != AWAITING:
            self.begin(workflows, home, run_id, current['id'], [], notify=False, view=current)
            try:
                now = home.read(workflows) or now
            except AgenticError:
                pass
        if blocked is not None or outcome_verdict is not None:
            # The check did not finish the step. ``run`` is from the moment it ended, maybe in an identical call. The answer
            # is about the step as it is now; when that cannot be read, about the step as it was then.
            current = next(item for item in now['steps'] if item['id'] == step['id'])
            if current['state'] in FINISHED:
                raise home.refusal(StateConflictError(f"step {step['id']!r} is already {current['state']}"), name, arguments, now)
            if current['attempts'][-1]['operation_id'] != operation_id:
                raise home.refusal(StateConflictError(
                    f"step {step['id']!r} was marked done again by another call; see where the step stands before you go on"),
                    name, arguments, now)
        return Outcome(run=run, now=now, operation_id=operation_id, told=told, fired=fired, verdict=outcome_verdict,
                       blocked=blocked, checked=step['id'] if step else None)

    # -- context and hooks -----------------------------------------------------------------------------------------

    def begin_current(self, home):
        """Run what the step in hand needs now, each at most once, and answer what its hooks fired (see ``fired`` in
        ``Outcome``): its ``context`` tool sources, then its ``started`` hooks. A home whose engine run exists before any step
        action asks for it when the run starts, so the first step's context and notes are there when the agent first reads the
        run, and again after the arguments a step waited for are supplied. What was recorded is looked up first, so a repeat
        runs nothing again and hands no recorded text over again. A step that is not ready (it waits for an argument or for
        confirmation) is left alone."""
        workflows = self.workflows()
        try:
            run = home.open(workflows)
        except AgenticError:
            return []
        fired, current = [], next((item for item in run['steps'] if item['state'] not in FINISHED), None)
        if current is not None and current['verification'] != AWAITING:
            self.begin(workflows, home, run['run_id'], current['id'], fired, view=current, repeat=False)
        return fired

    def begin(self, workflows, home, run_id, step_id, fired, *, notify=True, view=None, repeat=True):
        """Run what a step does when it becomes the step in hand, each at most once: its ``context`` tool sources, then
        its ``started`` hooks. What was recorded for the step is looked up first, so a repeat runs nothing again.

        ``notify`` is false when this only makes up for a call that was cut short: a ``notify`` action, which is not
        recorded, would then be told late. ``view`` is the step as the engine shows it, when the caller has just read it.
        ``repeat`` says whether a text that was recorded by an earlier call is handed over again, as a repeated call finds it.
        A step that is unfinished and that the engine does not show as ready is not begun: it waits for an argument or for
        confirmation, and is begun when it is the step in hand and ready. (A finished step is looked at as before: a repeated
        first call finds what it fired.)"""
        if view is None:
            try:
                view = next(item for item in workflows.get(run_id)['run']['steps'] if item['id'] == step_id)
            except AgenticError:
                return
        if view['state'] not in FINISHED and not view.get('ready', True):
            return
        hooks = (view.get('hooks') or {}).get('started', ())
        if not hooks and not any('tool' in source for source in view.get('context', ())):
            return
        contexts = {record['data'].get('index') for record in view.get('data', ()) if record['kind'] == 'context'}
        recorded = {(record['data'].get('event'), record['data'].get('action')) for record in view.get('data', ())
                    if record['kind'] == 'hook'}
        for index, source in enumerate(view.get('context', ())):
            if 'tool' in source and index not in contexts:
                try:
                    workflows.run_step_tool(run_id, step_id, home.actor, 'ctx-' + digest(run_id, step_id, index), {'context': index})
                except AgenticError:
                    # A tool that fails is recorded by the engine; a call that cannot be made leaves the source pending.
                    pass
        for index, action in enumerate(hooks):
            if 'notify' in action:
                if notify:
                    fired.append(mark(home, view, 'started', index, action['notify'], run_id))
            elif ('started', index) in recorded:
                if notify and repeat:
                    self.again(view, 'started', index, run_id, fired)
            else:
                self.act_on(workflows, home, run_id, view, 'started', index, action, run_id, fired if notify else [])

    def fire(self, workflows, home, run_id, run, step_id, event, operation_id, fired):
        """Fire the hooks a step declares for ``event`` that the engine operation ``operation_id`` caused, in declared order."""
        step = next(item for item in run['steps'] if item['id'] == step_id)
        for index, action in enumerate((step.get('hooks') or {}).get(event, ())):
            if 'notify' in action:
                fired.append(mark(home, step, event, index, action['notify'], operation_id))
            else:
                self.act_on(workflows, home, run_id, step, event, index, action, operation_id, fired)

    def act_on(self, workflows, home, run_id, step, event, index, action, token, fired):
        """Carry out one text or tool hook action: record what it did as step data, and note the text to hand over."""
        operation = 'hook-' + digest(run_id, step['id'], token, event, index)
        try:
            if 'tool' in action:
                run = workflows.run_step_tool(run_id, step['id'], home.actor, operation, {'hook': event, 'action': index})['run']
                found = next((item for item in run['steps'] if item['id'] == step['id']), step)
                record = next((item['data'] for item in reversed(found.get('data', ()))
                               if item['kind'] == 'hook' and item['data'].get('event') == event and item['data'].get('action') == index), {})
                value = record.get('value')
                text = value.get('text') if isinstance(value, dict) else None
            else:
                text = action['text']
                workflows.record_step_data(run_id, step['id'], home.actor, operation, 'hook',
                                           {'event': event, 'action': index, 'text': text})
        except AgenticError as error:
            try:
                workflows.record_step_data(run_id, step['id'], home.actor, operation + '-error', 'hook',
                                           {'event': event, 'action': index, 'error': {'code': error.code, 'message': error.message}})
            except AgenticError:
                pass
            return
        if isinstance(text, str) and text:
            fired.append({'type': 'text', 'step_id': step['id'], 'event': event, 'action': index, 'text': text, 'token': token})

    @staticmethod
    def again(step, event, index, token, fired):
        """A text action that was recorded by an earlier call: hand its text over again, as a repeated call finds it."""
        found = next((item['data'] for item in step.get('data', ())
                      if item['kind'] == 'hook' and item['data'].get('event') == event and item['data'].get('action') == index), {})
        value = found.get('value')
        text = found.get('text') if isinstance(found.get('text'), str) else value.get('text') if isinstance(value, dict) else None
        if text:
            fired.append({'type': 'text', 'step_id': step['id'], 'event': event, 'action': index, 'text': text, 'token': token})

    # -- the second stage: the short write transaction ---------------------------------------------------------------

    def apply(self, home, ctx, outcome, uow):
        """Tell what the operation changed, once, and answer.

        The notices are written in the write transaction that saves the receipt; a notice whose event exists was already
        told, by this request or by an earlier one that said the same thing, and is not written again. A text handed over
        reaches the agent side in the answer when the caller is on it, else by an inbox event. Returns the answer: the
        steps, the step in hand with its context and notes, whether the run is finished, and the ``notes`` this operation's
        hooks handed to the caller."""
        sides = home.sides(uow)
        operation_id = outcome.operation_id
        for notice in outcome.told:
            marker = f"{operation_id}:{notice['to']}"
            recipients = sides.coordinators if notice['to'] == 'coordinator' else sides.agents
            self.announce(home, ctx, uow, marker, operation_id, notice['step'], notice['kinds'], notice['summary'], recipients)
        mine = self.tell(home, ctx, uow, outcome.fired, sides)
        # A step that was decided or skipped no longer waits: what told the coordinator of it is settled.
        home.settle(uow, settled(outcome.run, operation_id))
        steps = run_views(outcome.now)
        following, shown = hand(steps)
        result = {'plan_steps': steps, 'next_step': shown, 'plan_finished': following is None}
        handed = [item for item in outcome.fired if item['type'] == 'text']
        if mine and handed:
            result['notes'] = [{'step_id': item['step_id'], 'event': item['event'], 'text': item['text']} for item in handed]
        return result, following

    def tell(self, home, ctx, uow, fired, sides=None, *, texts=True):
        """Write what a step's hooks fired, once each: a ``notify`` action is one inbox event; a text reaches the agent side
        by an inbox event when the caller is not on it (a caller on it has the text in the answer), unless ``texts`` is
        false. Answers whether the caller is on the agent side. ``ctx`` needs only ``principal_id``, ``None`` for the host."""
        sides = sides or home.sides(uow)
        mine = ctx.principal_id in sides.agents
        for item in fired:
            if item['type'] == 'notify':
                recipients = {'coordinator': sides.coordinators, 'agent': sides.agents, 'starter': sides.starters}[item['to']]
                self.announce(home, ctx, uow, item['marker'], item['token'], item['step'], [item['kind']], item['summary'], recipients)
            elif texts and not mine:
                marker = f"{item['token']}:note:{item['step_id']}:{item['event']}:{item['action']}"
                self.announce(home, ctx, uow, marker, item['token'], item['step_id'], [NOTE_KIND],
                              clip(item['text'], SUMMARY_LIMIT), sides.agents)
        return mine

    def announce(self, home, ctx, uow, marker, operation_id, step, kinds, summary, recipients):
        """Tell the recipients, once: an event that carries ``marker`` was already written. The acting principal is never told."""
        if home.announced(uow, marker):
            return
        home.announce(uow, ctx, kinds, summary, [identity for identity in recipients if identity],
                      {'plan_notice': marker, 'plan_operation': operation_id, 'plan_step': step})


__all__ = ['AWAITING', 'FINISHED', 'Home', 'Outcome', 'REJECTED', 'Sides', 'StepRunner', 'TASK_WORDS', 'field_of', 'hand', 'handed_in',
           'notices', 'run_views', 'sent_back', 'settled']
