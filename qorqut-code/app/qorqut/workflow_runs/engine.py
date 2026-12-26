"""The workflow engine takes the instruction store's lock for every change, which must never be waited for inside the
database's write transaction: call every method here outside any unit of work."""
from __future__ import annotations

import json

from qorqut_agentic.errors import AgenticError
from qorqut_agentic.schemas import validate_instance
from qorqut_operations.contracts import DomainError, Principal

HOST_ACTOR = {'actor_id': 'workflow-runs', 'actor_kind': 'host'}
ARGUMENT_SOURCE = 'run request'
FINISHED = ('completed', 'skipped')
RECORD_KEYS = {'value', 'note', 'confirmed'}


def refusal(error: AgenticError, ref: str | None = None) -> DomainError:
    if error.code == 'lock_timeout':
        return DomainError('operation_unavailable', 'The workflow store is busy; call the tool again', retryable=True)
    if error.code == 'not_found' and ref:
        return DomainError('not_found', f'There is no saved workflow {ref}; catalog.list in your agentic helper shows them')
    if error.code == 'unavailable':
        return DomainError('validation_error', f'{ref or "This workflow"} is not available to this agent: {error.message}')
    return DomainError('validation_error', f'The workflow store refused this: {error.message}')


def record_of(given) -> tuple:
    """``(value, note, confirmed)`` of an argument given plain or as ``{value, note?, confirmed?}``."""
    if isinstance(given, dict) and 'value' in given and set(given) <= RECORD_KEYS:
        return given['value'], given.get('note'), given.get('confirmed')
    return given, None, None


def records(arguments: dict, source: str = ARGUMENT_SOURCE) -> dict:
    found = {}
    for name, given in (arguments or {}).items():
        value, note, confirmed = record_of(given)
        found[name] = {'value': value, 'source': source, **({'note': note} if note is not None else {}),
                       **({'confirmed': confirmed} if confirmed is not None else {})}
    return found


def missing_before_start(definition: dict, arguments: dict) -> list[dict]:
    given = set(arguments or ())
    return [{'name': argument['name'], 'prompt': argument['prompt']} for argument in definition.get('arguments', ())
            if argument['name'] not in given and argument['acquisition'] != 'default'
            and ('step' not in argument or argument['acquisition'] == 'ask_before_start')]


def _require(holds, message):
    if not holds:
        raise DomainError('validation_error', message)


def check_arguments(definition: dict, arguments: dict) -> None:
    known = {argument['name']: argument for argument in definition.get('arguments', ())}
    unknown = sorted(set(arguments or ()) - set(known))
    _require(not unknown, f'This workflow takes no argument named {", ".join(unknown)}; it takes '
                          f'{", ".join(sorted(known)) or "none"}')
    for name, given in (arguments or {}).items():
        value, note, confirmed = record_of(given)
        problems = validate_instance(value, known[name]['schema'])
        if problems:
            raise DomainError('validation_error', f'The argument {name} does not match what the workflow takes: {problems[0]}')
        _require((note is None or isinstance(note, str)) and (confirmed is None or isinstance(confirmed, bool)),
                 f'The argument {name} takes a note that is text and a confirmed that is true or false')
        acquisition = known[name]['acquisition']
        _require(acquisition != 'confirm_default' or confirmed is True,
                 f'The argument {name} must be confirmed: give it as {{value, confirmed: true}}')
        _require(acquisition != 'derive' or (note or '').strip(),
                 f'The argument {name} is derived: give it as {{value, note}}, the note saying how the value was derived')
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
        """The agent's packages; None without an instruction view, which restricts nothing."""
        view, resolver = getattr(self.runtime, 'agentic_view', None), getattr(self.runtime, 'resolver', None)
        if view is None or resolver is None:
            return None
        profile, _ = resolver.profile(Principal(agent_id, 'agent'))
        return view.selection(profile)

    def _entry(self, ref, selection, **options):
        try:
            return self.layer.catalog.read_entry(ref, selection, **options)
        except AgenticError as error:
            raise refusal(error, ref) from None

    def definition(self, ref: str, selection: dict | None) -> dict:
        found = self._entry(ref, selection)
        if found['entry'].get('kind') != 'workflow':
            raise DomainError('validation_error', f'{ref} is not a workflow')
        return found['definition']

    def text(self, ref: str, selection: dict | None) -> str:
        found = self._entry(ref, selection, include_dependency_bodies=True)
        return '\n'.join(part.get('body') or '' for part in (found, *found['dependencies']))

    def start(self, ref: str, arguments: dict, selection: dict | None, operation_id: str) -> dict:
        try:
            return self.workflows.start(ref, HOST_ACTOR, records(arguments), selection, operation_id)['run']
        except AgenticError as error:
            raise refusal(error, ref) from None

    def view(self, engine_run_id: str) -> dict | None:
        try:
            return self.workflows.get(engine_run_id)['run']
        except AgenticError as error:
            if error.code == 'not_found':
                return None
            raise refusal(error) from None

    def cancel(self, engine_run_id: str) -> None:
        try:
            self.workflows.cancel(engine_run_id, HOST_ACTOR, f'cancel-{engine_run_id}')
        except AgenticError as error:
            if error.code not in ('state_conflict', 'not_found'):
                raise refusal(error) from None

    def record_output(self, engine_run_id: str, output, summary: str) -> dict:
        try:
            return self.workflows.set_output(engine_run_id, HOST_ACTOR, f'finish-{engine_run_id}', output, summary)['run']
        except AgenticError as error:
            if error.code == 'invalid_request':
                raise DomainError('validation_error', error.message) from None
            if error.code == 'operation_conflict':
                # An earlier finish recorded the output and ended before the run was: only that output can be its result.
                recorded = self.view(engine_run_id)
                if recorded['output'] == output:
                    return recorded
                raise DomainError('validation_error', 'An earlier workflow_run_finish recorded another output for this run. '
                                  'Finish it with that output: ' + json.dumps(recorded['output'], ensure_ascii=False)) from None
            raise refusal(error) from None


def unfinished(view: dict) -> list[str]:
    return [step['id'] for step in view['steps'] if step['state'] not in FINISHED]
