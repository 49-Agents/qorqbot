from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal
import math
from operator import attrgetter
import re
from typing import Any

from qorqut_operations.contracts import DomainError
from .schema import STAGES, STATES, TOKEN_FIELDS

RECEIPT_FORMAT = "qorqut-context-call-v1"
MAX_BATCH = 500
INT64 = 2 ** 63 - 1
MAX_COST = 10 ** 9
MAX_COST_TEXT = 40
ERROR_MESSAGE_LIMIT = 300
# Sums of stored costs stay exact whatever the ambient decimal context is.
EXACT = Context(prec=80)
EVENT_ID = r"[a-z0-9]{5}"
IDENTITY_FIELDS = ("event_id", "attempt_id", "attempt_sequence", "stage", "started_at", "configured_model", "configured_effort",
                   "configured_service_tier", "bootstrap_call_id")
_FLAGS = ("usage_observed", "counters_complete", "usage_complete", "cost_observed")
_GROUPS = {"configured": {"model", "effort", "service_tier"}, "observed": {"provider", "model", "thread_id", "turn_id"},
           "usage": {*TOKEN_FIELDS, "cost_usd"},
           "evidence": {"usage_source", "usage_scope", "usage_updates", "ignored_updates", *_FLAGS, "limitations"}}
_KEYS = {"call_id", "event_id", "attempt_id", "attempt_sequence", "stage", "state", "started_at", "finished_at", *_GROUPS,
         "bootstrap_call_id", "error"}


@dataclass(frozen=True)
class CallReceipt:
    call_id: str
    event_id: str
    attempt_id: str
    attempt_sequence: int
    stage: str
    state: str
    started_at: str
    finished_at: str | None
    configured_model: str
    configured_effort: str
    configured_service_tier: str
    observed_provider: str | None
    observed_model: str | None
    thread_id: str | None
    turn_id: str | None
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    reasoning_output_tokens: int | None
    total_tokens: int | None
    cost_usd: str | None
    usage_source: str | None
    usage_scope: str | None
    usage_updates: int
    ignored_updates: int
    bootstrap_call_id: str | None
    error_type: str | None
    error_message: str | None

    @property
    def identity(self) -> tuple:
        return attrgetter(*IDENTITY_FIELDS)(self)

    @property
    def counters(self) -> tuple:
        return attrgetter(*TOKEN_FIELDS)(self)

    @property
    def usage(self) -> tuple:
        return attrgetter(*TOKEN_FIELDS, "cost_usd", "usage_source", "usage_scope", "usage_updates")(self)

    @property
    def observation(self) -> tuple:
        """Every fact a later receipt of the same call may change, in field order."""
        return tuple(value for name, value in vars(self).items() if name not in ("call_id", *IDENTITY_FIELDS))


def derived_flags(state: str, counters, cost_usd, ignored_updates: int) -> dict:
    observed, complete = any(value is not None for value in counters), None not in counters
    limitations = {"unfinished_call": state == "started", "usage_unreported": not observed,
                   "partial_counters": observed and not complete, "final_totals_unproven": observed,
                   "cost_unreported": cost_usd is None, "ignored_updates": ignored_updates}
    return {**dict(zip(_FLAGS, (observed, complete, False, cost_usd is not None))),
            "limitations": [name for name, applies in limitations.items() if applies]}


def decimal_text(value: Decimal) -> str:
    """Exact plain text: no exponent, no trailing fractional zeros, ``0`` for any zero."""
    if not value.is_finite():
        raise ValueError("A decimal text needs a finite number")
    text = format(value, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) if value else "0"


def _rule(accepts, message, null=False):
    """A check that returns an accepted value and raises ValueError(message) for any other."""
    def check(value):
        if not (null and value is None or accepts(value)):
            raise ValueError(message)
        return value
    return check


def _text(limit=200, null=False, shortest=1):
    return _rule(lambda value: type(value) is str and shortest <= len(value) <= limit,
                 f"must be {'null or ' * null}a string of at most {limit} characters", null)


def _count(minimum=0, null=False):
    return _rule(lambda value: type(value) is int and minimum <= value <= INT64,
                 f"must be {'null or ' * null}an integer from {minimum} to {INT64}", null)


def _match(pattern, null=False):
    return _rule(lambda value: type(value) is str and re.fullmatch(pattern, value), "has an invalid format", null)


def _choice(options):
    return _rule(lambda value: value in options, f"must be one of {', '.join(options)}")


def _cost(value):
    if value is None:
        return None
    if type(value) is float and not math.isfinite(value):
        raise ValueError("must be finite")
    if type(value) not in (int, float) or not 0 <= value <= MAX_COST:
        raise ValueError(f"must be null or a nonnegative number of at most {MAX_COST}")
    text = decimal_text(Decimal(repr(value)))
    if len(text) > MAX_COST_TEXT:
        raise ValueError(f"has more than {MAX_COST_TEXT} characters in plain decimal form")
    return text


_TIME = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z"
# Receipt field -> check, by the object of the receipt that holds the field, in the order the problems are reported.
_CALL = {"attempt_id": _match(r"[0-9a-f]{32}"), "stage": _choice(STAGES), "state": _choice(STATES), "event_id": _match(EVENT_ID),
         "attempt_sequence": _count(1)}
_TIMES = {"started_at": _match(_TIME), "finished_at": _match(_TIME, True)}
_CHECKS = {
    "configured": dict.fromkeys(("configured_model", "configured_effort", "configured_service_tier"), _text()),
    "observed": dict.fromkeys(("observed_provider", "observed_model", "thread_id", "turn_id"), _text(null=True)),
    "usage": {**dict.fromkeys(TOKEN_FIELDS, _count(null=True)), "cost_usd": _cost},
    "evidence": {"usage_source": _text(64, True),
                 "usage_scope": _rule(lambda value: value in (None, "native", "call"), "must be null, native or call"),
                 "usage_updates": _count(), "ignored_updates": _count()}}
_BOOTSTRAP = {"bootstrap_call_id": _match(r"[0-9a-f]{32}:bootstrap", True)}
_ERROR = {"error_type": _text(80), "error_message": _text(ERROR_MESSAGE_LIMIT, shortest=0)}


def parse_call(value: Any, path: str, errors: dict) -> CallReceipt | None:
    """Records every problem in ``errors`` by its path and then returns None."""
    def fail(name, message):
        errors.setdefault(f"{path}.{name}" if name else path, message)

    def closed(item, keys, name=""):
        if type(item) is not dict:
            return fail(name, "must be an object")
        if item.keys() == keys:
            return item
        extra, missing = sorted(map(str, item.keys() - keys)), sorted(keys - item.keys())
        fail(name, "must have exactly the documented fields" + (f" (unexpected: {', '.join(extra)})" if extra else "")
             + (f" (missing: {', '.join(missing)})" if missing else ""))

    def take(checks, source, group=""):
        for field, check in checks.items():
            facts[field] = None
            key = field.removeprefix(f"{group}_")
            if source is not None:
                try:
                    facts[field] = check(source[key])
                except ValueError as problem:
                    fail(f"{group}.{key}" if group else key, str(problem))

    if type(value) is dict and "format" in value:
        if value["format"] != RECEIPT_FORMAT:
            return fail("format", f"must be {RECEIPT_FORMAT}")
        value = {key: item for key, item in value.items() if key != "format"}
    if closed(value, _KEYS) is None:
        return None
    before, facts = len(errors), {"call_id": value["call_id"]}
    take(_CALL, value)
    attempt_id, stage, state, error = facts["attempt_id"], facts["stage"], facts["state"], value["error"]
    if attempt_id and stage and value["call_id"] != f"{attempt_id}:{stage}":
        fail("call_id", "must be '<attempt_id>:<stage>'")
    take(_TIMES, value)
    if state and (state == "started") != (value["finished_at"] is None):
        fail("finished_at", "is null exactly while the call is started")
    groups = {name: closed(value[name], keys, name) for name, keys in _GROUPS.items()}
    for name, checks in _CHECKS.items():
        take(checks, groups[name], name)
    evidence = groups["evidence"]
    if evidence:
        for flag in _FLAGS:
            if type(evidence[flag]) is not bool:
                fail(f"evidence.{flag}", "must be a real boolean")
        sourced, scope = evidence["usage_source"] is not None, evidence["usage_scope"]
        if not ((facts["usage_updates"] or 0) > 0) == sourced == (scope is not None):
            fail("evidence", "usage updates, source and scope must be present together")
        if scope == "native" and not (facts["thread_id"] and facts["turn_id"]):
            fail("evidence.usage_scope", "native evidence needs the verified thread and turn")
        limitations = evidence["limitations"]
        if type(limitations) is not list or any(type(item) is not str for item in limitations):
            fail("evidence.limitations", "must be a list of strings")
    take(_BOOTSTRAP, value)
    if facts["bootstrap_call_id"] and stage != "propagation":
        fail("bootstrap_call_id", "belongs to a propagation call only")
    take(_ERROR, closed(error, {"type", "message"}, "error") if state == "failed" else None, "error")
    if state not in (None, "failed") and error is not None:
        fail("error", "is null unless the call failed")
    if len(errors) > before:
        return None
    receipt = CallReceipt(**facts)
    expected = derived_flags(state, receipt.counters, receipt.cost_usd, receipt.ignored_updates)
    if any(evidence[flag] != expected[flag] for flag in _FLAGS):
        fail("evidence", "the completeness flags must follow from the counters (usage_complete is always false)")
    if limitations != expected["limitations"]:
        fail("evidence.limitations", "must follow from the call state, counters and cost")
    return None if len(errors) > before else receipt


def parse_batch(receipts: Any) -> tuple[CallReceipt, ...]:
    errors: dict = {}

    def refuse_errors():
        if errors:
            raise DomainError("validation_error", "The usage receipts are not valid qorqut-context-call-v1 receipts",
                              field_errors=errors)

    if type(receipts) not in (list, tuple):
        errors["receipts"] = "must be a list of receipt objects"
    elif len(receipts) > MAX_BATCH:
        errors["receipts"] = f"at most {MAX_BATCH} receipts per batch"
    refuse_errors()
    parsed = tuple(parse_call(item, f"receipts[{index}]", errors) for index, item in enumerate(receipts))
    refuse_errors()
    first: dict = {}
    for index, item in enumerate(parsed):
        if first.setdefault(item.call_id, index) != index:
            errors[f"receipts[{index}].call_id"] = f"repeats receipts[{first[item.call_id]}]"
    refuse_errors()
    return parsed
