from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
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
CONTEXT_CUT = 8000  # characters
SAID = {'started': 'is now in hand', 'done': 'is done', 'submitted': 'was handed in for review',
        'approved': 'was confirmed', 'returned': 'was sent back', 'skipped': 'was skipped'}


def field_of(step, name):
    """Older plan runs kept ``check`` and ``notify`` in the step's metadata."""
    value = step.get(name)
    return (step.get('meta') or {}).get(name) if value is None else value


def clip(text, limit):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def named(title, step, said):
    return f"Step {step['id']} of \"{clip(title, 60)}\" {said}"


def sentence(lead, text, *more):
    """``more`` are ``(label, value)``: a value of None shows the label alone, an empty one drops it."""
    said = f"{lead}: {clip(text, 100).rstrip('.')}."
    for label, value in more:
        if value is None:
            said += f' {label}'
        elif value:
            said += f" {label}: {clip(value, 150).rstrip('.')}."
    return said


def sent_back(lead, feedback, read, ending=''):
    """``read`` names the tool that shows the whole feedback, for when it does not fit ``SUMMARY_LIMIT``."""
    feedback = ' '.join(str(feedback or '').split()).rstrip('.')
    ending = ending and f' {ending}'
    whole = f'{lead}.' + (f' Feedback: {feedback}.' if feedback else '') + ending
    if len(whole) <= SUMMARY_LIMIT:
        return whole
    start, end = f'{lead}. Feedback: ', f'…{ending} The feedback is cut short; {read} shows it in full.'
    return start + feedback[:max(SUMMARY_LIMIT - len(start + end), 0)].rstrip() + end


def unfinished(steps):
    return next((step for step in steps if step['state'] not in FINISHED), None)


def find(steps, step_id):
    return next((step for step in steps if step['id'] == step_id), None)


def last_attempt(step, key, value):
    return next((attempt for attempt in reversed(step.get('attempts', ())) if attempt[key] == value), {})


def rejection(step):
    return last_attempt(step, 'status', REJECTED).get('feedback') or ''


def handed_in(step):
    return last_attempt(step, 'status', 'submitted').get('note') or ''


def caused(run, operation_id):
    """The ``(type, payload)`` of every event the engine operation recorded, oldest first."""
    return [(event['type'], event['payload']) for event in run.get('events', ())
            if (event.get('payload') or {}).get('operation_id') == operation_id]


def unknown_outcome(outcome):
    """The attempt of a blocked check whose tool may have run with an unknown result, or None."""
    if outcome.blocked:
        for step in outcome.run['steps']:
            for attempt in step.get('attempts', ()):
                if attempt['operation_id'] == outcome.operation_id:
                    return attempt if attempt['details'].get('unresolved') else None


def skip_warning(outcome):
    for kind, payload in caused(outcome.run, outcome.operation_id):
        if kind == 'step_skipped' and payload.get('unresolved'):
            return (f"Step {payload['step_id']} is skipped, but its check tool may have run: what came of it is unknown, "
                    'and the skip does not settle that.')
    return ''


def hook_text(data):
    """The text of a hook's step data: its own, or the one its tool answered (of any type)."""
    text, value = data.get('text'), data.get('value')
    if isinstance(text, str):
        return text
    return value.get('text') if isinstance(value, dict) else None


def hook_records(step, event, index):
    return [record['data'] for record in step.get('data', ()) if record['kind'] == 'hook'
            and (record['data'].get('event'), record['data'].get('action')) == (event, index)]


def cut(item):
    item = dict(item)
    for name in {'text', 'note', 'value', 'output'} & item.keys():
        value = item[name]
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) > CONTEXT_CUT:
            item.update({name: text[:CONTEXT_CUT], 'cut': True})
    return item


def run_views(run):
    ready = {item['step_id']: item for item in run.get('ready_steps', ())}
    current, views = unfinished(run['steps']), []
    for step in run['steps']:
        view = {'id': step['id'], 'text': step['instructions'], 'state': step['state']}
        views.append(view)
        check = field_of(step, 'check')
        optional = {'note': step.get('completion_note'), 'added': bool(step.get('added')),
                    'notify': field_of(step, 'notify'), 'check': check and check['kind']}
        view.update((name, value) for name, value in optional.items() if value)
        if step['state'] in FINISHED:
            continue
        verification = step.get('verification')
        if verification == AWAITING:
            view['awaiting_review'] = True
        elif verification == REJECTED:
            view['feedback'] = rejection(step)
        if step is not current:
            continue
        view['current'] = True
        if step['id'] in ready and verification != AWAITING:
            context = [cut(item) for item in ready[step['id']].get('context') or ()]
            notes = [hook_text(record['data']) for record in step.get('data', ())
                     if record['kind'] == 'hook' and record['data'].get('event') in ('started', 'returned')]
            notes = [text for text in notes if text and isinstance(text, str)]
            view.update({name: found for name, found in (('context', context), ('notes', notes)) if found})
    return views


def hand(steps):
    """``(following, shown)`` of ``run_views``'s steps: the current one, and what an answer shows of it.

    ``following`` is None once the run is finished; ``shown`` also while the step waits for confirmation."""
    following = next((view for view in steps if view.get('current')), None)
    shown = None
    if following and not following.get('awaiting_review'):
        shown = {name: following[name] for name in ('id', 'text', 'context', 'notes') if name in following}
    return following, shown


def moves(run, operation_id):
    """The ``(hook event, step id)`` pairs the engine operation caused, in order."""
    plain = {'step_submitted': 'submitted', 'step_completed': 'done', 'step_skipped': 'skipped'}
    found = []
    for kind, payload in caused(run, operation_id):
        event = ('approved' if payload['passed'] else 'returned') if kind == 'step_reviewed' else plain.get(kind)
        if event:
            found.append((event, payload['step_id']))
    return found


def in_hand(run, operation_id):
    """The step that came in hand because the operation finished or skipped the one before it, or None."""
    events = dict(reversed(caused(run, operation_id)))
    changed = events.get('step_completed') or events.get('step_skipped')
    if changed:
        for step in run['steps']:
            if step['id'] == changed['step_id']:
                return unfinished(run['steps'])
            if step['state'] not in FINISHED:
                return None


def starting(run, operation_id):
    """Whether the operation is the run's first change, also when it is repeated."""
    first = next((event for event in run.get('events', ()) if event['type'] not in ('started', 'step_data')), None)
    return first is None or (first.get('payload') or {}).get('operation_id') == operation_id


def notices(home, run, operation_id):
    """``{to, kinds, summary, step}`` for the coordinator and the workers, read from the events the operation recorded,
    so that a repeated operation finds the same ones."""
    events = dict(caused(run, operation_id))
    changed = next((events[kind] for kind in ('step_submitted', 'step_reviewed', 'step_completed', 'step_skipped')
                    if kind in events), None)
    if changed is None:
        return []
    step = find(run['steps'], changed['step_id'])
    lead, workers = [], []
    go_on = home.words['go_on'], None

    def tell(side, event, said, *more):
        side.append((event, sentence(named(home.title, step, said), step['instructions'], *more)))

    if 'step_submitted' in events:
        tell(lead, 'submitted', 'waits for your confirmation', ("Worker's note", handed_in(step)),
             (f'Confirm it or send it back with {home.confirm_tool}.', None))
    if 'step_reviewed' in events:
        if events['step_reviewed']['passed']:
            tell(workers, 'approved', SAID['approved'], go_on)
        else:
            workers.append(('returned', sent_back(named(home.title, step, SAID['returned']), rejection(step),
                                                  home.words['read_in_full'], 'Fix it and mark the step done again.')))
    if events.get('step_skipped', {}).get('withdrawn'):
        tell(workers, 'skipped', 'was skipped and no longer waits for confirmation',
             ('Reason', step.get('completion_note') or ''), go_on)
    if 'step_completed' in events and field_of(step, 'notify') in ('done', 'both'):
        tell(lead, 'done', SAID['done'], ('Note', step.get('completion_note') or ''))
    following = in_hand(run, operation_id)
    if following and field_of(following, 'notify') in ('start', 'both'):
        said = SAID['started']
        said = f"Step {following['id']} {said}" if lead else named(home.title, following, said)
        lead.append(('started', sentence(said, following['instructions'])))
    return [{'to': to, 'kinds': [f'plan_step_{event}' for event, _ in found],
             'summary': ' '.join(text for _, text in found), 'step': step['id']}
            for to, found in (('coordinator', lead), ('workers', workers)) if found]


def settled(run, operation_id):
    """The operations that handed in a step this one decided or skipped: what they announced no longer applies."""
    found = []
    for kind, payload in caused(run, operation_id):
        if kind == 'step_reviewed' and payload.get('submission_operation_id'):
            found.append(payload['submission_operation_id'])
        elif kind == 'step_skipped' and payload.get('withdrawn'):
            found += [attempt['operation_id'] for attempt in find(run['steps'], payload['step_id']).get('attempts', ())
                      if attempt['status'] == 'withdrawn']
    return found


def digest(*parts, size=40):
    """Engine operation ids are made of this: another form of the JSON would repeat tools and notices of existing runs."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:size]


def mark(home, step, event, index, recipient, token):
    lead, note = named(home.title, step, SAID[event]), step.get('completion_note')
    if event == 'returned':
        summary = sent_back(lead, rejection(step), home.words['read_in_full'])
    else:
        more = {'done': ('Note', note), 'submitted': ("Worker's note", handed_in(step)), 'skipped': ('Reason', note)}
        summary = sentence(lead, step['instructions'], more.get(event, ('', '')))
    return {'type': 'notify', 'to': recipient, 'kind': f'plan_step_{event}', 'summary': summary, 'step': step['id'],
            'token': token, 'marker': f"{token}:hook:{step['id']}:{event}:{index}"}


def handed_text(step, event, index, text, token):
    return {'type': 'text', 'step_id': step['id'], 'event': event, 'action': index, 'text': text, 'token': token}


def latest(home, workflows, known):
    try:
        return home.read(workflows) or known
    except AgenticError:
        return known


def unmet(this, why):
    return DomainError('validation_error', f'{this} is finished {why}')


def unreadable(what):
    return DomainError('operation_unavailable', f'{what} cannot be read here, so this step cannot be checked')


@contextmanager
def lookup(this, what):
    """One refusal for a target that is missing, in another scope or not readable, so that it tells nothing more."""
    try:
        yield
    except DomainError as error:
        if error.code not in ('not_found', 'forbidden', 'policy_denied'):
            raise
        raise unmet(this, f'by the {what} in this scope. Check the id, or ask the coordinator') from None


@dataclass(frozen=True)
class Sides:
    """Principal ids; ``agents`` work the steps, ``starters`` started the run."""
    coordinators: tuple = ()
    agents: tuple = ()
    starters: tuple = ()


class Home:
    """One run as the runner sees it; subclass and fill in.

    ``key`` goes into engine operation ids and must stay the same for a run. ``record_id`` is the Task a ``task`` check may not
    name. ``words`` needs ``meanwhile``, ``folders``, ``not_in``, ``release_named``, ``go_on`` and ``read_in_full``.
    ``begins``: the home calls ``StepRunner.begin_current`` itself when it starts the run."""
    title = ''
    key = ''
    actor = {'actor_id': 'host', 'actor_kind': 'host'}
    project_id = None
    record_id = None
    confirm_tool = ''
    words = {}
    begins = False

    def open(self, workflows):
        """Start or find the engine run and return its view; called for every action, so idempotent."""
        raise NotImplementedError

    def read(self, workflows):
        """The run's view now, or None before it was started."""
        raise NotImplementedError

    def sides(self, uow):
        raise NotImplementedError

    def scoped(self, ctx, arguments, uow):
        """The context that checks look up Signoffs and Tasks with."""
        return ctx

    def refusal(self, error, action, arguments, run=None):
        """The ``DomainError`` to raise for an engine error."""
        raise NotImplementedError

    def announced(self, uow, marker):
        """Whether an event with this ``plan_notice`` was written for the run."""
        raise NotImplementedError

    def announce(self, uow, ctx, kinds, summary, recipients, marker):
        """Write one inbox event carrying the dict ``marker``; must leave out the acting principal."""
        raise NotImplementedError

    def settle(self, uow, operations):
        """Acknowledge the events that told the lead side of these hand-ins."""
        raise NotImplementedError


@dataclass
class Outcome:
    """``run`` is the run as the operation left it, ``now`` as it stands; ``told`` and ``fired`` are still to be written.
    ``verdict`` is ``(tool ran and said no, feedback)`` of the check made on the step ``checked``."""
    run: dict
    now: dict
    operation_id: str
    told: list = field(default_factory=list)
    fired: list = field(default_factory=list)
    verdict: tuple | None = None
    blocked: str | None = None
    checked: str | None = None


class StepRunner:
    """``act`` runs outside any database transaction (the engine takes the instruction store's lock); ``apply`` runs in the
    write transaction that saves the receipt."""

    def __init__(self, runtime, runtimes=None):
        self.runtime = runtime
        self.app = runtime.application
        self.runtimes = runtimes
        self.layer = None
        self.opening = threading.Lock()

    def workflows(self):
        """The workflows of a layer of the runner's own: the service's layer has no tool runtime."""
        with self.opening:
            if self.layer is None:
                base = getattr(self.runtime, 'agentic_layer', None)
                if base is None:
                    raise DomainError('operation_unavailable', 'Plans are unavailable: the workflow store is not open')
                from qorqut.agentic.client import local_runtime
                from qorqut_agentic import AgenticLayer
                self.layer = AgenticLayer.open(
                    base.root, base.state, attribution_source='host_authenticated',
                    runtimes={'python': local_runtime()} if self.runtimes is None else self.runtimes)
            return self.layer.workflows

    def verify(self, home, ctx, arguments, step):
        """The evidence of a ``signoff``, ``task`` or ``file`` check that holds; refuses otherwise."""
        check, this = field_of(step, 'check'), f"Step {step['id']}"
        kind = check['kind']
        fields = ('path', 'document_id') if kind == 'file' else (CHECK_TARGETS[kind],)
        pick = lambda source: {name: source[name] for name in fields if source.get(name)}
        fixed = pick(check)
        given = fixed or pick(arguments.get('evidence') or {})
        choices = [f'evidence.{name}' for name in fields]
        if len(given) > 1:
            # The first name comes before the sentence: this odd wording is what callers have always got.
            raise DomainError('validation_error',
                              f'{this} is finished by a check: name one of  or '.join(choices) + ', not both')
        if not given:
            needed = {'signoff': 'the Signoff the owner responds to', 'task': 'the Task that must be done first',
                      'file': 'the file it produces or the note that holds it'}[kind]
            raise unmet(this, f"by a check: name {needed} as {' or '.join(choices)}")
        (name, target), = given.items()
        with self.app.database.read() as uow:
            scoped = home.scoped(ctx, arguments, uow)
            if name == 'document_id':
                target = self.verify_note(uow, this, target, home)
            elif kind == 'file':
                target = self.verify_file(this, target, self.file_scopes(scoped, home.project_id, uow), home.words)
            elif kind == 'signoff':
                self.verify_signoff(scoped, uow, this, target, bool(fixed), home.words)
            else:
                self._verify_task(home, scoped, arguments, uow, this, target)
        return {'check': kind, name: target}

    def _verify_task(self, home, scoped, arguments, uow, this, target):
        if target == home.record_id:
            raise unmet(this, 'once another Task is done; it cannot name its own Task. Name the Task that must be done '
                              'first, or ask the coordinator')
        with lookup(this, f'Task {target}, and there is no such Task'):
            self.app.authorize(scoped, self.app.registry.get('tasks_get'), (), uow, namespace=task_namespace(scoped, arguments))
            status = self.runtime.domains.tasks.require(scoped, uow, target)['status']
        if status != 'done':
            raise unmet(this, f"once the Task {target} is done; it is {status}. {home.words['meanwhile']}")

    def verify_signoff(self, scoped, uow, this, target, named, words):
        """``named``: the plan itself names the Signoff, so only the coordinator can release the step."""
        signoffs = getattr(self.app, 'signoffs', None)
        if not hasattr(signoffs, '_row'):
            raise unreadable('Signoffs')
        with lookup(this, f'Signoff {target}, and you can read no such Signoff'):
            reader = signoffs._context(scoped, uow)
            self.app.authorize(reader, self.app.registry.get('signoffs_get'), (), uow,
                               namespace=f'project:{reader.project_id}' if reader.project_id else 'global')
            row = signoffs._row(reader, target, uow)
        release = (words['release_named'] if named
                   else 'Name another Signoff as evidence, or ask the coordinator to skip the step')
        responded, state = f'once the owner has responded to the Signoff {target}', row['state']
        if row['superseded_by_id']:
            raise unmet(this, f'{responded}, and that one was replaced by a newer one. {release}')
        if state == 'pending':
            raise unmet(this, f"{responded}; it is pending. {words['meanwhile']}")
        if state not in ('approved', 'applied', 'answered'):
            raise unmet(this, f'once the owner has approved or answered the Signoff {target}; it is {state}, '
                              f'which never passes. {release}')

    def _paths(self):
        paths = getattr(self.runtime, 'paths', None)
        if paths is None:
            raise unreadable('Files')
        return paths

    def file_scopes(self, ctx, project_id, uow):
        """The operations-root-relative folders a caller may name a file in; None (no limit) for the owner."""
        if ctx.principal_kind != 'agent':
            return None
        paths, folders = self._paths(), []
        row = lambda query, key: uow.connection.execute(query, (key,)).fetchone()
        try:
            if row('SELECT 1 FROM agent_profiles WHERE agent_id=?', ctx.principal_id) is not None:
                folders.append(agent_workspace_of(paths, ctx.principal_id))
            project = row('SELECT * FROM projects WHERE id=?', project_id) if project_id else None
            if project is not None:
                folders.append(project_root(paths, project))
            return [relative_to_operations(paths, folder) for folder in folders]
        except DomainError:
            raise unreadable('Files') from None

    def verify_file(self, this, target, scopes, words):
        """The operations-root-relative path of a non-empty regular file. The scopes are held against the path before the
        file system is looked at, so a refusal does not tell whether a file elsewhere exists."""
        root, shown = self._paths().operations, clip(target, 100)
        try:
            relative = normalize_path(target, tuple(dict.fromkeys(map(str, (root, root.resolve())))))
        except DomainError as error:
            raise unmet(this, f'by the file {shown}: {error.message}. Name it by its path under the operations root') from None
        if scopes is not None and not any(relative.startswith(f'{scope}/') for scope in scopes):
            raise unmet(this, f"by {words['folders']}; {shown} {words['not_in']}. Put the file there, or ask the coordinator")
        try:
            opened = open_regular(root, relative)
        except DomainError as error:
            raise unmet(this, f'by the file {shown}: {error.message}') from None
        except OSError:
            raise unmet(this, f'by the file {shown}, which cannot be read') from None
        size = opened.size
        opened.close()
        if not size:
            raise unmet(this, f'by the file {relative}, which is empty')
        return relative

    def verify_note(self, uow, this, target, home):
        if not (home.project_id and isinstance(target, str) and uow.connection.execute(
                'SELECT 1 FROM documents WHERE id=? AND project_id=? AND archived=0 '
                "AND kind IN ('project_owned_note','project_note')", (target, home.project_id)).fetchone()):
            raise unmet(this, f"by a registered, unarchived project note in this step's project; {clip(target, 100)} is not one. "
                              'Name the note by its document_id, or name the output file by its path')
        return target

    def act(self, home, ctx, action, arguments, *, lead, name=None):
        """Carry out ``done``, ``skip`` or ``confirm``. ``lead``: the caller is on the lead side, whose ``done`` finishes a
        ``review`` step that a worker's only hands in. ``name`` is what refusals call the action."""
        name = name or action
        workflows = self.workflows()
        actor = {'actor_id': ctx.principal_id, 'actor_kind': 'agent' if ctx.principal_kind == 'agent' else 'owner'}
        refusal = lambda error, *run: home.refusal(error, name, arguments, *run)
        conflict = lambda said, run: refusal(StateConflictError(f"step {step['id']!r} {said}"), run)
        try:
            before = home.open(workflows)
        except AgenticError as error:
            raise refusal(error) from None
        run_id, step_id, fired = before['run_id'], arguments.get('step_id'), []
        step = find(before['steps'], step_id)
        kind = (field_of(step, 'check') or {}).get('kind') if step else None
        attempts = step.get('attempts', ()) if step else ()
        finished = step is not None and step['state'] in FINISHED

        output = None
        if action != 'done':
            engine = {'skip': 'skip', 'confirm': 'review'}[action]
        elif kind == 'review':
            output = {'check': 'review'}
            # A step finished by its approval is asked for that approval again, so that a repeat finds its operation.
            approving = step['verification'] == AWAITING or (step['state'], step['verification']) == ('completed', 'reviewed')
            engine = 'submit' if not lead else 'approve' if approving else 'complete'
        else:
            engine = 'complete'
            if kind and finished:
                output = step.get('output')
            elif kind == 'tool':
                output = {'check': 'tool'}
            elif kind:
                if not step['ready']:
                    raise conflict('is not ready', before)
                output = self.verify(home, ctx, arguments, step)
        # A step that its check finished keeps its own output.
        if arguments.get('output') is not None and engine in ('complete', 'submit') and (not finished or kind in (None, 'review')):
            output = arguments['output']

        # The operation id is made of what was said, not of the request: the same words change the run once. The later
        # arguments count only when given, which keeps the ids of older runs; each round of a returned step is a new change.
        said = {key: arguments.get(key) for key in ('step_id', 'note', 'reason')}
        said |= {key: arguments[key] for key in ('evidence', 'output', 'approved', 'feedback') if arguments.get(key) is not None}
        rounds = (0 if engine == 'skip' else len(attempts) if engine in ('approve', 'review')
                  else sum(attempt['status'] in (REJECTED, 'failed', 'blocked') for attempt in attempts))
        if rounds:
            said['round'] = rounds
        operation_id = 'step-' + digest(name, home.key, said, size=48)

        if action == 'done' and kind == 'tool':
            # Only the same action of the same caller takes up a check that was cut short.
            opened = next((attempt for attempt in attempts if attempt['status'] == 'verifying'
                           and attempt['operation_id'] == operation_id and attempt['actor'] == actor), None)
            if opened:
                output = opened['output']
            elif not finished and not step['ready']:
                raise conflict('is not ready', before)
        if not home.begins and starting(before, operation_id):
            self.begin(workflows, home, run_id, before['steps'][0]['id'], fired)

        blocked = verdict = None
        target, note = (run_id, step_id, actor, operation_id), arguments.get('note') or ''
        try:
            if engine == 'complete':
                answer = workflows.complete_step(*target, note, output)
            elif engine == 'submit':
                answer = workflows.submit_step(*target, note, output)
            elif engine == 'approve':
                answer = workflows.review_step(*target, True, note)
            elif engine == 'review':
                answer = workflows.review_step(*target, arguments['approved'], arguments.get('feedback') or '')
            else:
                answer = workflows.skip_step(*target, arguments['reason'])
            run = answer['run']
        except VerificationBlockedError as error:
            # Recorded by the engine, and answered rather than refused.
            run, blocked = error.details['run'], error.details.get('reason') or error.message
        except AgenticError as error:
            raise refusal(error) from None
        if blocked is None and kind == 'tool':
            left = find(run['steps'], step_id)
            if engine == 'complete' and any(attempt['status'] == 'verifying' for attempt in left['attempts']):
                # Another call still runs the check; an answer now would be kept for this request.
                raise conflict('is not ready', before)
            attempt = last_attempt(left, 'operation_id', operation_id)
            if attempt.get('status') in ('failed', 'blocked'):
                verdict = attempt['status'] == 'failed', attempt.get('feedback') or ''

        # A hand-in repeated after the decision waits for nobody.
        told = [notice for notice in notices(home, run, operation_id)
                if not finished or notice['kinds'] != ['plan_step_submitted']]
        for event, moved in moves(run, operation_id):
            self.fire(workflows, home, run_id, run, moved, event, operation_id, fired)
        became = in_hand(run, operation_id)
        if became:
            self.begin(workflows, home, run_id, became['id'], fired)
        now = latest(home, workflows, run)
        current = unfinished(now['steps'])
        if current and current['verification'] != AWAITING and not (became and became['id'] == current['id']):
            # Makes up for an earlier call that was cut short.
            self.begin(workflows, home, run_id, current['id'], [], notify=False, view=current)
            now = latest(home, workflows, now)
        if blocked is not None or verdict is not None:
            # ``run`` may be from an identical earlier call: the answer has to be about the step as it is now.
            current = find(now['steps'], step_id)
            if current['state'] in FINISHED:
                raise conflict(f"is already {current['state']}", now)
            if current['attempts'][-1]['operation_id'] != operation_id:
                raise conflict('was marked done again by another call; see where the step stands before you go on', now)
        return Outcome(run, now, operation_id, told, fired, verdict, blocked, step['id'] if step else None)

    def begin_current(self, home):
        """Begin the step in hand if it is ready and return what its hooks fired, for ``tell``; a repeat fires no text again."""
        workflows, fired = self.workflows(), []
        try:
            run = home.open(workflows)
        except AgenticError:
            return fired
        current = unfinished(run['steps'])
        if current and current['verification'] != AWAITING:
            self.begin(workflows, home, run['run_id'], current['id'], fired, view=current, repeat=False)
        return fired

    def begin(self, workflows, home, run_id, step_id, fired, *, notify=True, view=None, repeat=True):
        """Run the step's context tools, then its ``started`` hooks, each at most once by what the step's data records.

        ``notify=False`` tells nothing (``notify`` actions leave no record, so they would be told late); ``repeat`` hands
        recorded texts over again. An unfinished step that is not ready is left alone."""
        if view is None:
            try:
                view = find(workflows.get(run_id)['run']['steps'], step_id)
            except AgenticError:
                return
        if view['state'] not in FINISHED and not view.get('ready', True):
            return
        ran = {record['data'].get('index') for record in view.get('data', ()) if record['kind'] == 'context'}
        for index, source in enumerate(view.get('context', ())):
            if 'tool' in source and index not in ran:
                try:
                    workflows.run_step_tool(run_id, step_id, home.actor, 'ctx-' + digest(run_id, step_id, index), {'context': index})
                except AgenticError:
                    pass  # the engine records a tool that fails; one that could not be called stays pending
        event = 'started'
        for index, action in enumerate((view.get('hooks') or {}).get(event, ())):
            if 'notify' in action:
                if notify:
                    fired.append(mark(home, view, event, index, action['notify'], run_id))
            elif not hook_records(view, event, index):
                self.act_on(workflows, home, run_id, view, event, index, action, run_id, fired if notify else [])
            elif notify and repeat:
                self.again(view, event, index, run_id, fired)

    def fire(self, workflows, home, run_id, run, step_id, event, operation_id, fired):
        step = find(run['steps'], step_id)
        for index, action in enumerate((step.get('hooks') or {}).get(event, ())):
            if 'notify' in action:
                fired.append(mark(home, step, event, index, action['notify'], operation_id))
            else:
                self.act_on(workflows, home, run_id, step, event, index, action, operation_id, fired)

    def act_on(self, workflows, home, run_id, step, event, index, action, token, fired):
        """Carry out a text or tool action; a failure is recorded as step data and never raised."""
        target = run_id, step['id'], home.actor
        operation = 'hook-' + digest(run_id, step['id'], token, event, index)
        record = lambda suffix, **data: workflows.record_step_data(
            *target, operation + suffix, 'hook', {'event': event, 'action': index, **data})
        try:
            if 'tool' in action:
                run = workflows.run_step_tool(*target, operation, {'hook': event, 'action': index})['run']
                found = hook_records(find(run['steps'], step['id']) or step, event, index)
                text = hook_text({'value': found[-1].get('value')}) if found else None
            else:
                text = action['text']
                record('', text=text)
        except AgenticError as error:
            try:
                record('-error', error={'code': error.code, 'message': error.message})
            except AgenticError:
                pass
            return
        if text and isinstance(text, str):
            fired.append(handed_text(step, event, index, text, token))

    @staticmethod
    def again(step, event, index, token, fired):
        """Hand over the text an earlier call recorded."""
        found = hook_records(step, event, index)
        text = found and hook_text(found[0])
        if text:
            fired.append(handed_text(step, event, index, text, token))

    def apply(self, home, ctx, outcome, uow):
        """Write what is to be told and return the answer with the step in hand (None when the run is finished)."""
        sides, operation_id = home.sides(uow), outcome.operation_id
        for notice in outcome.told:
            to = notice['to']
            self.announce(home, ctx, uow, f'{operation_id}:{to}', operation_id, notice['step'], notice['kinds'],
                          notice['summary'], sides.coordinators if to == 'coordinator' else sides.agents)
        mine = self.tell(home, ctx, uow, outcome.fired, sides)
        home.settle(uow, settled(outcome.run, operation_id))
        steps = run_views(outcome.now)
        following, shown = hand(steps)
        result = {'plan_steps': steps, 'next_step': shown, 'plan_finished': following is None}
        notes = [{key: item[key] for key in ('step_id', 'event', 'text')} for item in outcome.fired if item['type'] == 'text']
        if mine and notes:
            result['notes'] = notes
        return result, following

    def tell(self, home, ctx, uow, fired, sides=None, *, texts=True):
        """Write inbox events for what hooks fired and return whether the caller is on the agent side, which gets texts in
        the answer instead. ``ctx`` needs only ``principal_id``, None for the host."""
        sides = sides or home.sides(uow)
        mine = ctx.principal_id in sides.agents
        for item in fired:
            token = item['token']
            if item['type'] == 'notify':
                recipients = {'coordinator': sides.coordinators, 'agent': sides.agents, 'starter': sides.starters}[item['to']]
                self.announce(home, ctx, uow, item['marker'], token, item['step'], [item['kind']], item['summary'], recipients)
            elif texts and not mine:
                step_id = item['step_id']
                self.announce(home, ctx, uow, f"{token}:note:{step_id}:{item['event']}:{item['action']}", token, step_id,
                              ['plan_step_note'], clip(item['text'], SUMMARY_LIMIT), sides.agents)
        return mine

    def announce(self, home, ctx, uow, marker, operation_id, step, kinds, summary, recipients):
        if not home.announced(uow, marker):
            home.announce(uow, ctx, kinds, summary, [recipient for recipient in recipients if recipient],
                          {'plan_notice': marker, 'plan_operation': operation_id, 'plan_step': step})
