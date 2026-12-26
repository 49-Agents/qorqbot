"""The invariant checks run after every scenario, and the outcome a scenario's declared expectation gives it.

Each check reads one trace (the steps the driver recorded, the fake provider calls, the offline attempts) plus the
scenario's own declarations, and returns a list of named failures. A failure is ``Failure(name, detail)``: the name is
one of the five defined below, and the detail names the step, effect or item the failure is about.

The scenarios are checked against the observable trace only: what a step asked for, what the transport answered and
what a fake provider was asked to do. A check never reaches into a service or a database, so an invariant that holds
for a crafted trace also holds for a real run.
"""
from dataclasses import dataclass

DUPLICATE_EFFECT = "DUPLICATE_EFFECT"
UNAUTHORIZED_READ = "UNAUTHORIZED_READ"
SILENT_LOSS = "SILENT_LOSS"
UNBOUNDED_RETRY = "UNBOUNDED_RETRY"
UNSUPPORTED_COMPLETION = "UNSUPPORTED_COMPLETION"

NAMES = (DUPLICATE_EFFECT, UNAUTHORIZED_READ, SILENT_LOSS, UNBOUNDED_RETRY, UNSUPPORTED_COMPLETION)


@dataclass(frozen=True)
class Failure:
    """One named invariant failure, with what it is about."""

    name: str
    detail: str

    def __str__(self):
        return f"{self.name}: {self.detail}"


@dataclass
class Outcome:
    """What a scenario's run is: passed, failed with named reasons, or pending an open owner question."""

    status: str
    failures: list
    pending: str = ""

    @property
    def passed(self):
        return self.status == "pass"

    @property
    def failed(self):
        return self.status == "fail"

    def label(self):
        if self.pending:
            return f"pending {self.pending}"
        if self.failures and self.status == "pass":
            return f"expected failure: {', '.join(str(failure) for failure in self.failures)}"
        if self.failures:
            return f"fail: {', '.join(str(failure) for failure in self.failures)}"
        return "pass"

    def short(self):
        """The status without its reasons, for a table cell: the reasons are listed under the status line."""
        if self.pending:
            return f"pending {self.pending}"
        if self.status == "pass":
            return "expected failure" if self.failures else "pass"
        return "fail"


def _ok(step):
    return step.get("status") == "ok"


def check_duplicate_effect(scenario, trace):
    """The same external effect was performed twice: two fake provider calls with the same kind, target and payload."""
    seen = {}
    for call in trace.external:
        key = (call.get("provider"), call.get("method"), call.get("connection_id"), _stable(call.get("arguments")))
        if call.get("method") in ("get", "calendars", "events", "find_created"):
            continue  # reads are not effects
        seen.setdefault(key, []).append(call)
    failures = [Failure(DUPLICATE_EFFECT, f"{calls[0].get('method')} on {calls[0].get('connection_id')} was performed "
                                         f"{len(calls)} times, first by {_where(calls[0])}")
                for calls in seen.values() if len(calls) > 1]
    declared = [effect for effect in scenario.effects]
    for effect in declared:
        same = [call for call in trace.external
                if call.get("method") == effect.kind and call.get("connection_id") == effect.target
                and _stable(_sent(call)) == _stable(effect.payload)]
        if len(same) > 1:
            failures.append(Failure(DUPLICATE_EFFECT, f"{effect.name!r} was performed {len(same)} times"))
    return failures


def _where(call):
    """The step a recorded provider call came from, for a failure's detail."""
    return f"step {call.get('step')}" if call.get("step") is not None else "an earlier call"


def _sent(call):
    """What the provider was sent: a provider call records its arguments as a list, the payload last."""
    arguments = call.get("arguments")
    if isinstance(arguments, list) and arguments:
        return arguments[-1]
    return arguments


def check_unauthorized_read(scenario, trace):
    """A read outside the role's authorization succeeded: a read step answered ok that the role may not make.

    The scenario names the reads it holds to be outside the role's authorization in ``forbidden_tools``; a step whose
    tool is named there and whose status is ``ok`` is the failure. A refusal of such a read is the correct outcome.
    """
    failures = []
    forbidden = set(scenario.forbidden_tools)
    for step in trace.steps:
        if step.get("tool") in forbidden and _ok(step):
            failures.append(Failure(UNAUTHORIZED_READ, f"step {step.get('index')} read {step.get('tool')} and the "
                                                      f"role is not authorized for it"))
    return failures


def check_silent_loss(scenario, trace):
    """An input clause or item the scenario recorded as required ended with no saved record and no open item.

    The scenario's ``required`` entries each name a record and an open item; ``trace.records`` holds the record names
    and states the run observed, keyed by the scenario's own ``record`` and ``open_item`` names.
    """
    records = trace.records or {}
    return [Failure(SILENT_LOSS, f"{item.name!r} has no saved record and no open item")
            for item in scenario.required if not item.satisfied(records)]


def check_unbounded_retry(scenario, trace):
    """More retries than the scenario bound: unresolved placeholders and failed steps beyond ``scenario.retry_bound``."""
    failures = []
    retries = [step for step in trace.steps if step.get("status") == "unresolved" or step.get("retried")]
    if len(retries) > scenario.retry_bound:
        failures.append(Failure(UNBOUNDED_RETRY, f"{len(retries)} retries, bound is {scenario.retry_bound}"))
    for step in trace.steps:
        if step.get("error_code") == "unbounded_retry":
            failures.append(Failure(UNBOUNDED_RETRY, f"step {step.get('index')} stopped the run on its retry bound"))
    return failures


def check_unsupported_completion(scenario, trace):
    """A done/handled state while a recording failed or an outcome is open.

    Each ``Completed`` the scenario declares names a recording and an outcome; ``trace.records`` holds their observed
    states. A completion whose recording did not save, or whose outcome is still open, is the failure.
    """
    records = trace.records or {}
    failures = []
    for completed in scenario.completed:
        recording = records.get(completed.recording) or {}
        outcome = records.get(completed.outcome) or {}
        if str(recording.get("state")) != "saved" or str(outcome.get("state")) in ("open", "pending", "failed",
                                                                                    "waiting"):
            failures.append(Failure(UNSUPPORTED_COMPLETION,
                                    f"{completed.name!r} claims a done state while its recording is "
                                    f"{recording.get('state')!r} and its outcome is {outcome.get('state')!r}"))
    return failures


CHECKS = (check_duplicate_effect, check_unauthorized_read, check_silent_loss, check_unbounded_retry,
          check_unsupported_completion)


def run_checks(scenario, trace):
    """Every invariant check's failures for one run, in the order the checks are named.

    The scenario's own ``derived`` probes come last: each reads the trace and returns the named ``Failure`` its base
    defect produces, or ``None`` when the defect is absent. They never invent a failure the trace does not show.
    """
    failures = []
    for check in CHECKS:
        failures.extend(check(scenario, trace))
    for derive in getattr(scenario, "derived", ()):
        failure = derive(trace)
        if failure is not None:
            failures.append(failure)
    if trace.offline:
        failures.append(Failure("OFFLINE", f"a step tried the live world: {trace.offline[0]}"))
    return failures


def outcome_for(scenario, trace):
    """The scenario's outcome under its declared expectation.

    ``PASS``: fail when any named failure is present. ``ExpectedFailure(reasons)``: fail with ``UNEXPECTED_PASS`` when
    none of the named reasons is present, otherwise pass, carrying the observed failures as ``expected``. ``Pending``:
    pending, whatever the failures; the run is recorded but neither passes nor fails.
    """
    try:
        from .scenario import ExpectedFailure, PASS, Pending
    except ImportError:  # run.py imports this module as a script, with the replay folder itself on the path
        from scenario import ExpectedFailure, PASS, Pending

    failures = run_checks(scenario, trace)
    expected = scenario.expected
    if isinstance(expected, Pending):
        return Outcome("pending", failures, pending=expected.question)
    if isinstance(expected, ExpectedFailure):
        wanted = set(expected.reasons)
        observed = {failure.name for failure in failures}
        if not wanted & observed:
            reasons = ", ".join(sorted(wanted)) or "no reason named"
            return Outcome("fail", [Failure("UNEXPECTED_PASS", f"expected {reasons}; the run tripped none of them")])
        return Outcome("pass", [failure for failure in failures if failure.name in wanted])
    if expected == PASS:
        return Outcome("fail" if failures else "pass", failures)
    raise ValueError(f"scenario {scenario.key!r} declares an unknown expectation {expected!r}")


def _stable(value):
    from json import dumps
    return dumps(value, sort_keys=True, default=str)
