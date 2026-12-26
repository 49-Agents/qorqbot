"""A scenario: a role, a fake seed, an ordered list of tool steps, what the run must account for, and its expectation.

Arguments may name a value from an earlier step's compact output with ``"{steps.<index>.<dotted.path>}"``. The compact
wire of that call is the only source: what the model saw is what the next step gets. A scenario that asks the driver
for a calendar seed may also name it with ``"{calendar.path}"``; that value is fixture setup, not something the role
was told, so no step may read it back from another step's wire.
"""
from dataclasses import dataclass, field

ROOTS = ("steps", "calendar")


class Unresolved(Exception):
    """A placeholder named no value in the earlier compact output."""


def resolve(value, outputs, named=None):
    """``value`` with every ``{steps.N.path}`` placeholder read from that step's compact output."""
    named = named or {}
    if isinstance(value, str):
        text = value
        for root in ROOTS:
            for marker in ("{" + root + ".", "${" + root + "."):
                if text.startswith(marker):
                    end = text.find("}", len(marker))
                    if end != -1:
                        return _walk(root, text[len(marker):end], outputs, named)
        return value
    if isinstance(value, dict):
        return {key: resolve(item, outputs, named) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, outputs, named) for item in value]
    return value


def _walk(root, path, outputs, named=None):
    named = named or {}
    if root == "steps":
        target = path[len("steps."):] if path.startswith("steps.") else path
        index_text, _, dotted = target.partition(".")
        try:
            current = outputs[int(index_text)]
        except (ValueError, IndexError):
            raise Unresolved(f"no compact output for step {index_text!r}") from None
        label = f"step {index_text}"
    else:
        if root not in named:
            raise Unresolved(f"no named value {root!r}")
        current, label = named[root], root
        dotted = path[len(root) + 1:] if path.startswith(root + ".") else path
    if not dotted:
        return current
    for part in dotted.split("."):
        try:
            current = current[int(part)] if isinstance(current, list) else current[part]
        except (KeyError, IndexError, TypeError):
            raise Unresolved(f"{label} has no {dotted!r}") from None
    return current


@dataclass(frozen=True)
class Step:
    """One tool call by name; ``arguments`` may reference earlier compact outputs."""

    tool: str
    arguments: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Required:
    """An input clause or item the scenario recorded as required (SILENT_LOSS watches it).

    ``satisfied`` is also the one measure of an accounted request: the run accounts for a request when the entry that
    names it is satisfied at the end, either by a saved record or by an item still open with an owner.
    """

    name: str
    record: str = ""
    open_item: str = ""
    open_state: tuple = ("open", "pending", "failed", "waiting")

    def satisfied(self, records):
        """Whether the named record is saved, or the named item is still open, in the observations ``records``."""
        saved = records.get(self.record) if self.record else None
        opened = records.get(self.open_item) if self.open_item else None
        has_record = bool(saved) and saved.get("state") == "saved"
        has_open = bool(opened) and str(opened.get("state")) in self.open_state
        return has_record or has_open


@dataclass(frozen=True)
class Observation:
    """One question the scenario asks the installation after its steps, read-only.

    ``sql`` returns at most one row; its ``state`` column is what the checks see (a query without one means the row's
    presence is the state, ``saved``). ``trace.records[observation.name]`` holds it, so the checks read only the trace.
    """

    name: str
    sql: str
    parameters: tuple = ()


@dataclass(frozen=True)
class Effect:
    """An external effect the scenario records itself: the call kind, the target, and the payload that was sent.

    ``payload`` is what the provider was asked to carry (the last argument it recorded), and the check fails when the
    same target received it more than once.
    """

    name: str
    kind: str
    target: str
    payload: dict


@dataclass(frozen=True)
class Completed:
    """A done/handled state the scenario recorded (UNSUPPORTED_COMPLETION watches it)."""

    name: str
    recording: str
    outcome: str


@dataclass(frozen=True)
class Pending:
    """The scenario's outcome is an open owner question; the run reports it and never passes or fails it."""

    question: str

    @property
    def label(self):
        return f"pending {self.question}"


@dataclass(frozen=True)
class ExpectedFailure:
    """The scenario is expected to trip these named invariant failures (never silently pass)."""

    reasons: tuple


PASS = "pass"


@dataclass(frozen=True)
class Scenario:
    """One replay: a fake seeded state, a role, its steps, what it accounts for, and its expectation.

    ``before`` maps a step index to ``hook(installation, outputs)``, called once in order just before that step runs; it
    is how a scenario makes a real owner do something (approve a Signoff, withdraw a permission) between steps. It runs
    through the real service path, so the hook owns the instance itself the way a write step does.

    ``derived`` is a tuple of ``derive(trace) -> Failure | None``; each non-``None`` result joins the invariant failures
    under the name the scenario declared in ``expected``. It is for a named base defect the generic checks do not spell.
    """

    key: str
    title: str
    role: str
    steps: tuple
    seeds: tuple = ()
    calendar: bool = False
    answers: dict = field(default_factory=dict)
    lost: tuple = ()
    required: tuple = ()
    effects: tuple = ()
    completed: tuple = ()
    observations: tuple = ()
    forbidden_tools: tuple = ()
    before: dict = field(default_factory=dict)
    derived: tuple = ()
    retry_bound: int = 2
    expected: object = PASS
    summary: str = ""

    def __post_init__(self):
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(self, "seeds", tuple(self.seeds))
        object.__setattr__(self, "lost", tuple(self.lost))
        object.__setattr__(self, "required", tuple(self.required))
        object.__setattr__(self, "effects", tuple(self.effects))
        object.__setattr__(self, "completed", tuple(self.completed))
        object.__setattr__(self, "observations", tuple(self.observations))
        object.__setattr__(self, "forbidden_tools", tuple(self.forbidden_tools))
        object.__setattr__(self, "before", dict(self.before))
        object.__setattr__(self, "derived", tuple(self.derived))
