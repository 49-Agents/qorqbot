"""The workflow engine as workflow runs use it.

The host owns the engine run of a workflow run: it starts the engine
run under one fixed host actor and the agent acts only through host operations. The engine takes the instruction store's lock
for every change, and that lock must never be waited for inside the database's write transaction, so every method here is
called outside any unit of work. A method that needs a table reads it in a unit of its own and lets it go before the engine
is touched.
"""
from __future__ import annotations

import json

from qorqut_agentic.errors import AgenticError
from qorqut_agentic.schemas import validate_instance
from qorqut_operations.contracts import DomainError, Principal

# The engine run of a workflow run belongs to the host; each step records the agent who acted on it.
HOST_ACTOR = {'actor_id': 'workflow-runs', 'actor_kind': 'host'}
# Where the arguments the requester named came from, as the engine records them.
ARGUMENT_SOURCE = 'run request'
FINISHED = ('completed', 'skipped')


def refusal(error: AgenticError, ref: str | None = None) -> DomainError:
    """The engine's refusal in words the caller can act on."""
    if error.code == 'lock_timeout':
        return DomainError('operation_unavailable', 'The workflow store is busy; call the tool again', retryable=True)
    if error.code == 'not_found' and ref:
        return DomainError('not_found', f'There is no saved workflow {ref}; catalog.list in your agentic helper shows them')
    if error.code == 'unavailable':
        return DomainError('validation_error', f'{ref or "This workflow"} is not available to this agent: {error.message}')
    return DomainError('validation_error', f'The workflow store refused this: {error.message}')


RECORD_KEYS = {'value', 'note', 'confirmed'}


def record_of(given) -> tuple:
    """``(value, note, confirmed)`` of one argument as a caller gave it: a plain value, or a record ``{value, note?,
    confirmed?}``. An object that has ``value`` and no key but those three is a record."""
    if isinstance(given, dict) and 'value' in given and set(given) <= RECORD_KEYS:
        return given['value'], given.get('note'), given.get('confirmed')
    return given, None, None


def records(arguments: dict, source: str = ARGUMENT_SOURCE) -> dict:
    """The arguments a caller named, as the engine takes them: each with where it came from. A record's note and
    confirmation are passed on; ``confirmed: true`` from a caller is the confirmation a ``confirm_default`` argument needs."""
    found = {}
    for name, given in (arguments or {}).items():
        value, note, confirmed = record_of(given)
        found[name] = {'value': value, 'source': source, **({'note': note} if note is not None else {}),
                       **({'confirmed': confirmed} if confirmed is not None else {})}
    return found


def missing_before_start(definition: dict, arguments: dict) -> list[dict]:
    """The arguments of a workflow that must be given before it can start and that ``arguments`` does not give, each with its
    prompt. An argument with a default is filled in by the engine. One that belongs to a step is asked for when that step
    comes, unless it must be asked before the start. Nothing is started and the catalog is not touched: the definition is
    what ``Engine.definition`` returned."""
    given = set(arguments or ())
    return [{'name': argument['name'], 'prompt': argument['prompt']} for argument in definition.get('arguments', ())
            if argument['name'] not in given and argument['acquisition'] != 'default'
            and ('step' not in argument or argument['acquisition'] == 'ask_before_start')]


def check_arguments(definition: dict, arguments: dict) -> None:
    """Refuse arguments that the definition does not take, whose value breaks its schema or that lack what their kind needs
    (the confirmation of a ``confirm_default`` argument, the note of a ``derive`` one), and name what must still be given
    before the start. The same checks the engine makes when it starts a run, without starting one."""
    known = {argument['name']: argument for argument in definition.get('arguments', ())}
    unknown = sorted(set(arguments or ()) - set(known))
    if unknown:
        raise DomainError('validation_error', f'This workflow takes no argument named {", ".join(unknown)}; it takes '
                                              f'{", ".join(sorted(known)) or "none"}')
    for name, given in (arguments or {}).items():
        value, note, confirmed = record_of(given)
        problems = validate_instance(value, known[name]['schema'])
        if problems:
            raise DomainError('validation_error', f'The argument {name} does not match what the workflow takes: {problems[0]}')
        if (note is not None and not isinstance(note, str)) or (confirmed is not None and not isinstance(confirmed, bool)):
            raise DomainError('validation_error', f'The argument {name} takes a note that is text and a confirmed that is true or false')
        if known[name]['acquisition'] == 'confirm_default' and confirmed is not True:
            raise DomainError('validation_error', f'The argument {name} must be confirmed: give it as {{value, confirmed: true}}')
        if known[name]['acquisition'] == 'derive' and not (note or '').strip():
            raise DomainError('validation_error', f'The argument {name} is derived: give it as {{value, note}}, the note saying how '
                                                  'the value was derived')
    missing = missing_before_start(definition, arguments)
    if missing:
        raise DomainError('validation_error', needs(missing))


def needs(missing: list[dict]) -> str:
    return 'This workflow needs these arguments before it can start: ' + '; '.join(
        f'{item["name"]} ({item["prompt"]})' for item in missing)


class Engine:
    def __init__(self, runtime):
        self.runtime = runtime

    @property
    def layer(self):
        layer = getattr(self.runtime, 'agentic_layer', None)
        if layer is None:
            raise DomainError('operation_unavailable', 'Workflow runs are unavailable: the workflow store is not open')
        return layer

    @property
    def workflows(self):
        return self.layer.workflows

    def selection(self, agent_id: str) -> dict | None:
        """What the host gives this agent to choose from (its packages), as the engine takes it; None when the host has no
        instruction view (a narrow composition), which restricts nothing."""
        view, resolver = getattr(self.runtime, 'agentic_view', None), getattr(self.runtime, 'resolver', None)
        if view is None or resolver is None:
            return None
        profile, _ = resolver.profile(Principal(agent_id, 'agent'))
        return view.selection(profile)

    def definition(self, ref: str, selection: dict | None) -> dict:
        """The saved workflow's definition as this selection sees it, with its ``description``. Refuses a workflow that is not
        there, is not valid, is not a workflow or is not available to the selection."""
        try:
            found = self.layer.catalog.read_entry(ref, selection)
        except AgenticError as error:
            raise refusal(error, ref) from None
        if found['entry'].get('kind') != 'workflow':
            raise DomainError('validation_error', f'{ref} is not a workflow')
        return found['definition']

    def text(self, ref: str, selection: dict | None) -> str:
        """All a run of the saved workflow gives its agent to read: its own file and those of the entries it depends on."""
        try:
            found = self.layer.catalog.read_entry(ref, selection, include_dependency_bodies=True)
        except AgenticError as error:
            raise refusal(error, ref) from None
        return '\n'.join(part.get('body') or '' for part in (found, *found['dependencies']))

    def start(self, ref: str, arguments: dict, selection: dict | None, operation_id: str) -> dict:
        """Start the engine run: the run as it begins. The arguments carry the source ``run request``; a record carries its
        note and confirmation too."""
        try:
            return self.workflows.start(ref, HOST_ACTOR, records(arguments), selection, operation_id)['run']
        except AgenticError as error:
            raise refusal(error, ref) from None

    def view(self, engine_run_id: str) -> dict | None:
        """The engine run as it stands, or None when the engine does not know it."""
        try:
            return self.workflows.get(engine_run_id)['run']
        except AgenticError as error:
            if error.code == 'not_found':
                return None
            raise refusal(error) from None

    def cancel(self, engine_run_id: str) -> None:
        """Cancel the engine run. One that is already finished or cancelled is left as it is: the engine refuses that change,
        and it needs no other. A busy store is raised, for the caller to try again later."""
        try:
            self.workflows.cancel(engine_run_id, HOST_ACTOR, f'cancel-{engine_run_id}')
        except AgenticError as error:
            if error.code == 'lock_timeout':
                raise refusal(error) from None
            if error.code not in ('state_conflict', 'not_found'):
                raise refusal(error) from None

    def record_output(self, engine_run_id: str, output, summary: str) -> dict:
        """Record the result of a completed engine run, once. A value that does not match the workflow's output schema is
        refused with the engine's message."""
        try:
            return self.workflows.set_output(engine_run_id, HOST_ACTOR, f'finish-{engine_run_id}', output, summary)['run']
        except AgenticError as error:
            if error.code == 'invalid_request':
                raise DomainError('validation_error', error.message) from None
            if error.code == 'operation_conflict':
                # An earlier finish recorded the output and ended before the run was: only that output can still be its result.
                recorded = self.view(engine_run_id)
                if recorded['output'] == output:
                    return recorded
                raise DomainError('validation_error', 'An earlier workflow_run_finish recorded another output for this run. '
                                  'Finish it with that output: ' + json.dumps(recorded['output'], ensure_ascii=False)) from None
            raise refusal(error) from None


def unfinished(view: dict) -> list[str]:
    """The ids of the steps of an engine run that are neither completed nor skipped."""
    return [step['id'] for step in view['steps'] if step['state'] not in FINISHED]
