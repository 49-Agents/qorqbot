from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat

from qorqut_system import private_files

from .engine import atomic_write
from .schema import Conflict, encode, ensure, matches, refuse, sha256, strict_json

RECEIPT_FORMAT = "qorqut-context-call-v1"
STAGES = ("bootstrap", "propagation")
TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
OBSERVED = ("provider", "model", "thread_id", "turn_id")
FACTS = ("usage_source", "usage_scope", "usage_updates", "ignored_updates")
FLAGS = ("usage_observed", "counters_complete", "usage_complete", "cost_observed")
MAX_PAGE = 500
RECEIPT_BYTES, ATTEMPT_BYTES = 64 * 1024, 1024 * 1024


@dataclass(frozen=True)
class Usage:
    """Cumulative counters of one call, ``None`` where unknown; the IDs are those the counters were attributed to."""
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    source: str = "runner"


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def count_ok(value):
    return type(value) is int and 0 <= value < 2 ** 63


def cost_ok(value):
    return count_ok(value) or type(value) is float and math.isfinite(value) and value >= 0


def text_ok(value, limit=200):
    return isinstance(value, str) and 0 < len(value) <= limit


def _counters_ok(counters, cost):
    return all(value is None or count_ok(value) for value in counters) and (cost is None or cost_ok(cost))


def derived_evidence(receipt):
    """The evidence with its flags computed from the facts; nothing proves totals final, so usage is never complete."""
    usage, evidence = receipt["usage"], receipt["evidence"]
    counters = [usage[name] for name in TOKEN_FIELDS]
    observed, complete, priced = counters != [None] * 5, None not in counters, usage["cost_usd"] is not None
    limitations = {"unfinished_call": receipt["state"] == "started", "usage_unreported": not observed,
                   "partial_counters": observed and not complete, "final_totals_unproven": observed,
                   "cost_unreported": not priced, "ignored_updates": evidence["ignored_updates"]}
    return {**{name: evidence[name] for name in FACTS}, **dict(zip(FLAGS, (observed, complete, False, priced))),
            "limitations": [name for name, applies in limitations.items() if applies]}


class CallMeter:

    def __init__(self, path, receipt):
        self.path, self.receipt, self.delivered = path, receipt, None
        self.runner_ignored = self.meter_ignored = 0
        self.write()

    def write(self, **changes):
        self.receipt.update(changes)
        self.receipt["evidence"]["ignored_updates"] = self.runner_ignored + self.meter_ignored
        self.receipt["evidence"] = derived_evidence(self.receipt)
        atomic_write(self.path, encode(self.receipt))

    def identity(self, value):
        """Take the native identity a runner announces: thread and turn once, provider and model as they change."""
        observed = dict(self.receipt["observed"])
        for name, key in zip(OBSERVED, ("model_provider", "observed_model", "thread_id", "turn_id")):
            if text_ok(value.get(key)) and (observed[name] is None or name in ("provider", "model")):
                observed[name] = value[key]
        ignored = value.get("usage_updates_ignored")
        ignored = ignored if count_ok(ignored) else self.runner_ignored
        if (observed, ignored) != (self.receipt["observed"], self.runner_ignored):
            self.runner_ignored = ignored
            self.write(observed=observed)

    def _accept(self, usage):
        """Replace the counters; an update that claims native IDs must claim the pair already announced."""
        if not isinstance(usage, Usage):
            return False
        claim, counters = (usage.thread_id, usage.turn_id), {name: getattr(usage, name) for name in TOKEN_FIELDS}
        native = claim != (None, None)
        known = tuple(self.receipt["observed"][name] for name in ("thread_id", "turn_id"))
        if (native and (claim != known or not all(map(text_ok, claim)))
                or not _counters_ok(counters.values(), usage.cost_usd) or not text_ok(usage.source, 64)):
            return False
        self.receipt["usage"] = {**counters, "cost_usd": None if usage.cost_usd is None else float(usage.cost_usd)}
        evidence = self.receipt["evidence"]
        evidence.update(usage_source=usage.source, usage_scope="native" if native else "call",
                        usage_updates=evidence["usage_updates"] + 1)
        return True

    def observe(self, usage):
        self.delivered = usage
        if isinstance(usage, Usage) and all(getattr(usage, name) is None for name in (*TOKEN_FIELDS, "cost_usd")):
            return
        if not self._accept(usage):
            self.meter_ignored += 1
        self.write()

    def settle(self, error=None):
        self.write(state="failed" if error else "completed", finished_at=utc_now(), error=error)


class AttemptCalls:

    def __init__(self, runner, directory, attempt, configured):
        self.runner, self.directory, self.attempt, self.configured = runner, Path(directory), attempt, configured
        self.bootstrap_call_id = None

    def reserve(self, stage):
        ensure(stage in STAGES, "Unknown model stage")
        calls, attempt = self.directory / "calls", self.attempt
        private_files.make_private_directory(calls)
        path = calls / f"{stage}.json"
        ensure(probe(path, "A call receipt") is None, f"This attempt already reserved its {stage} call", Conflict)
        return CallMeter(path, {
            "format": RECEIPT_FORMAT, "call_id": f"{attempt['attempt_id']}:{stage}", "event_id": attempt["event_id"],
            "attempt_id": attempt["attempt_id"], "attempt_sequence": attempt["sequence"], "stage": stage,
            "state": "started", "started_at": utc_now(), "finished_at": None, "configured": dict(self.configured),
            "observed": dict.fromkeys(OBSERVED), "usage": dict.fromkeys((*TOKEN_FIELDS, "cost_usd")),
            "evidence": {"usage_source": None, "usage_scope": None, "usage_updates": 0},
            "bootstrap_call_id": self.bootstrap_call_id if stage == "propagation" else None, "error": None})

    def run(self, *, stage, on_identity=None, **arguments):
        meter = self.reserve(stage)
        if stage == "bootstrap":
            self.bootstrap_call_id = meter.receipt["call_id"]

        def identity(value):
            meter.identity(value)
            if on_identity:
                on_identity(value)

        try:
            result = self.runner.run(stage=stage, on_identity=identity, on_usage=meter.observe, **arguments)
        except Exception as error:
            try:
                meter.settle({"type": type(error).__name__[:80], "message": str(error)[:300]})
            except OSError:
                pass  # The receipt stays started, which reads as unknown and not as free.
            raise
        if result.usage not in (None, meter.delivered):
            meter.observe(result.usage)
        meter.settle(None if result.status == "completed" else {
            "type": "TurnStatus", "message": f"Model turn ended with status {result.status}"[:300]})
        return result


class Unavailable(Exception):
    """Evidence that cannot be shown; reported in a page and never raised to its caller."""

    def __init__(self, message, code="corrupt_evidence"):
        super().__init__(message)
        self.code = code


def _unreadable(message):
    return Unavailable(message, "unreadable_evidence")


def probe(path, label):
    """The ``lstat`` of a path, ``None`` only when it is absent."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unreadable(f"{label} cannot be inspected") from error


def _folder(path, label):
    state = probe(path, label)
    ensure(state is None or stat.S_ISDIR(state.st_mode), f"{label} is invalid", Unavailable)
    return state is not None


def _read(path, limit, label):
    with refuse(OSError, f"{label} cannot be read", _unreadable), \
            refuse(FileNotFoundError, f"{label} is missing", Unavailable):
        ensure(stat.S_ISREG(os.lstat(path).st_mode), f"{label} is not a regular file", Unavailable)
        with os.fdopen(private_files.open_read(path.parent, path.name), "rb") as handle:
            data = handle.read(limit + 1)
    ensure(len(data) <= limit, f"{label} exceeds its size bound", Unavailable)
    with refuse(ValueError, f"{label} is not valid JSON", Unavailable):
        value = strict_json(data)
    ensure(type(value) is dict, f"{label} is not an object", Unavailable)
    return value


def _has(value, members):
    return type(value) is dict and set(value) == set(members)


def _item(value, event_id, attempt_id, sequence, stage):
    moment = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z"
    place = {"format": RECEIPT_FORMAT, "call_id": f"{attempt_id}:{stage}", "event_id": event_id,
             "attempt_id": attempt_id, "attempt_sequence": sequence, "stage": stage}
    members = (*place, "state", "started_at", "finished_at", "configured", "observed", "usage", "evidence",
               "bootstrap_call_id", "error")

    def evidence_ok(evidence, observed):
        source, scope = evidence["usage_source"], evidence["usage_scope"]
        return (count_ok(evidence["usage_updates"]) and count_ok(evidence["ignored_updates"])
                and (source is None or text_ok(source, 64)) and scope in (None, "native", "call")
                and (evidence["usage_updates"] > 0) == (source is not None) == (scope is not None)
                and (scope != "native" or None not in (observed["thread_id"], observed["turn_id"]))
                and all(type(evidence[name]) is bool for name in FLAGS) and evidence == derived_evidence(value))

    def outcome_ok(state, finished, error):
        failed = _has(error, ("type", "message")) and all(isinstance(text, str) for text in error.values())
        return (state in ("started", "completed", "failed") and (state == "started") == (finished is None)
                and (finished is None or matches(moment, finished)) and (failed if state == "failed" else error is None))

    ensure(_has(value, members) and all(value[name] == expected for name, expected in place.items())
           and type(value["attempt_sequence"]) is int and matches(moment, value["started_at"])
           and _has(value["configured"], ("model", "effort", "service_tier"))
           and all(map(text_ok, value["configured"].values())) and _has(value["observed"], OBSERVED)
           and all(name is None or text_ok(name) for name in value["observed"].values())
           and _has(value["usage"], (*TOKEN_FIELDS, "cost_usd"))
           and _counters_ok([value["usage"][name] for name in TOKEN_FIELDS], value["usage"]["cost_usd"])
           and _has(value["evidence"], (*FACTS, *FLAGS, "limitations"))
           and evidence_ok(value["evidence"], value["observed"])
           and outcome_ok(value["state"], value["finished_at"], value["error"])
           and (value["bootstrap_call_id"] is None or stage == "propagation"
                and matches("[0-9a-f]{32}:bootstrap", value["bootstrap_call_id"])),
           f"Call receipt {attempt_id}:{stage} is invalid", Unavailable)
    del value["format"]
    return value


def _attempts(runs, event_id):
    root = runs / event_id
    if not _folder(runs, "The run directory") or not _folder(root, "The event run directory"):
        return []
    with refuse(OSError, "The event run directory cannot be listed", _unreadable):
        names = sorted(private_files.list_entries(root))
    found = {}
    for name in names:
        directory = root / name
        state = probe(directory, "An attempt directory")
        ensure(state is None or not stat.S_ISLNK(state.st_mode), "An attempt directory is invalid", Unavailable)
        if state is None or not stat.S_ISDIR(state.st_mode) or probe(
                directory / "attempt.json", "An attempt record") is None:
            continue
        ensure(matches("[0-9a-f]{32}", name), "An attempt directory is invalid", Unavailable)
        record = _read(directory / "attempt.json", ATTEMPT_BYTES, "An attempt record")
        sequence = record.get("sequence")
        ensure(record.get("event_id") == event_id and record.get("attempt_id") == name and type(sequence) is int
               and sequence >= 1 and sequence not in found, "An attempt record is invalid", Unavailable)
        found[sequence] = directory
    return sorted(found.items())


def _receipts(runs, event_id):
    for sequence, directory in _attempts(Path(runs), event_id):
        if _folder(directory / "calls", "A calls directory"):
            for rank, stage in enumerate(STAGES):
                path = directory / "calls" / f"{stage}.json"
                if probe(path, "A call receipt") is not None:
                    yield (sequence, rank), path


def _encode_cursor(event_id, limit, key):
    payload = json.dumps({"v": 1, "event": event_id, "limit": limit, "after": key}, separators=(",", ":"),
                         sort_keys=True).encode()
    return f"{base64.urlsafe_b64encode(payload).decode().rstrip('=')}.{sha256(payload)[:16]}"


def _decode_cursor(cursor, event_id, limit):
    problem = "Invalid usage receipt cursor"
    ensure(type(cursor) is str and len(cursor) <= 512 and cursor.count(".") == 1, problem)
    body, seal = cursor.split(".")
    with refuse(ValueError, problem):
        payload = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
        value = json.loads(payload)
    ensure(sha256(payload)[:16] == seal and _has(value, ("v", "event", "limit", "after")) and value["v"] == 1
           and type(value["after"]) is list and [type(item) for item in value["after"]] == [int, int]
           and value["after"][0] >= 1 and value["after"][1] in range(len(STAGES)), problem)
    ensure((value["event"], value["limit"]) == (event_id, limit),
           "This usage receipt cursor was issued for a different event or page size")
    return tuple(value["after"])


def page(runs, event_id, *, limit, cursor):
    """``{status, event_id, items, next_cursor, error}``; evidence that is not sound makes the page unavailable."""
    ensure(type(limit) is int and 1 <= limit <= MAX_PAGE, f"limit must be an integer from 1 to {MAX_PAGE}")
    after = (0, 0) if cursor is None else _decode_cursor(cursor, event_id, limit)
    result = {"status": "ready", "event_id": event_id, "items": [], "next_cursor": None, "error": None}
    try:
        later = [(key, path) for key, path in _receipts(runs, event_id) if key > after]
        items = []
        for (sequence, _), path in later[:limit]:
            attempt_id, stage = path.parent.parent.name, path.stem
            items.append(_item(_read(path, RECEIPT_BYTES, f"Call receipt {attempt_id}:{stage}"), event_id, attempt_id,
                               sequence, stage))
    except (Unavailable, OSError) as error:
        problem = error if isinstance(error, Unavailable) else _unreadable("The usage evidence cannot be read")
        return {**result, "status": "unavailable", "error": {"code": problem.code, "message": str(problem)[:300]}}
    return {**result, "items": items,
            "next_cursor": _encode_cursor(event_id, limit, later[limit - 1][0]) if len(later) > limit else None}
