from __future__ import annotations

import base64
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
import json
import re

from qorqut_operations.contracts import DomainError, canonical_hash
from .contract import EXACT, decimal_text, derived_flags
from .ledger import ScanRecord
from .schema import TOKEN_FIELDS

MAX_PAGE = 100
DEFAULT_PAGE = 50
_SYNC_COLUMNS = ("s.status AS sync_status, s.error_code AS sync_error_code, s.error_message AS sync_error_message, "
                 "s.checked_at AS sync_checked_at")


def _money(value: Decimal | None) -> str | None:
    return None if value is None else decimal_text(value)


@dataclass(frozen=True)
class UsageCall:
    call_id: str
    project_id: str | None
    input_id: str
    context_event_id: str
    attempt_id: str
    library_attempt_sequence: int
    stage: str
    state: str
    started_at: str
    finished_at: str | None
    configured: dict
    observed: dict
    usage: dict
    evidence: dict
    bootstrap_call_id: str | None
    error: dict | None
    recorded_at: str
    updated_at: str
    sync: ScanRecord | None

    def as_dict(self) -> dict:
        return {**asdict(self), "usage": {**self.usage, "cost_usd": _money(self.usage["cost_usd"])}}


@dataclass(frozen=True)
class UsageAggregates:
    """Covers every call the filters match; ``events_not_ready`` counts its events without a ``ready`` scan."""

    calls: int
    unfinished_calls: int
    unknown_cost_calls: int
    calls_without_token_usage: int
    known_cost_usd: Decimal | None
    events: int
    events_not_ready: int

    def as_dict(self) -> dict:
        return {**vars(self), "known_cost_usd": _money(self.known_cost_usd)}


@dataclass(frozen=True)
class UsagePage:
    calls: tuple[UsageCall, ...]
    next_cursor: str | None
    aggregates: UsageAggregates

    def as_dict(self) -> dict:
        return {"calls": [call.as_dict() for call in self.calls], "next_cursor": self.next_cursor,
                "aggregates": self.aggregates.as_dict()}


def _invalid(message: str, field: str) -> DomainError:
    return DomainError("validation_error", message, field_errors={field: message})


def _filter(input_id, start_date, end_date) -> tuple[str, list]:
    """The validated filters as a WHERE clause over calls ``c`` and its parameters."""
    for field, day in (("start_date", start_date), ("end_date", end_date)):
        if day is None:
            continue
        if type(day) is not str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise _invalid("must be a UTC date YYYY-MM-DD", field)
        try:
            date.fromisoformat(day)
        except ValueError:
            raise _invalid("must be a real UTC date YYYY-MM-DD", field)
    if input_id is not None and not isinstance(input_id, str):
        raise _invalid("must be a queue input ID", "input_id")
    where, parameters = "WHERE TRUE", []
    for value, column, parameter in ((input_id, "input_id =", input_id), (start_date, "started_at >=", f"{start_date}T00:00:00.000000Z"),
                                     (end_date, "started_at <=", f"{end_date}T23:59:59.999999Z")):
        if value is not None:
            where += f" AND c.{column} ?"
            parameters.append(parameter)
    return where, parameters


def _cursor(binding: str, after: list) -> str:
    payload = json.dumps({"v": 1, "binding": binding, "after": after}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode()


def _after(cursor, binding: str) -> list:
    try:
        started_at, call_id = after = json.loads(base64.urlsafe_b64decode(cursor))["after"]
        # Only a token issued for this binding encodes back to itself.
        if not (isinstance(started_at, str) and isinstance(call_id, str) and _cursor(binding, after) == cursor):
            raise ValueError
    except (ValueError, TypeError, KeyError) as error:
        raise DomainError("validation_error", "Invalid or differently scoped usage cursor") from error
    return after


def _scan(row) -> ScanRecord:
    code = row["sync_error_code"]
    return ScanRecord(row["input_id"], row["context_event_id"], row["project_id"], row["sync_status"],
                      None if code is None else {"code": code, "message": row["sync_error_message"]}, row["sync_checked_at"])


def _call(row) -> UsageCall:
    counters = {name: row[name] for name in TOKEN_FIELDS}
    cost = None if row["cost_usd"] is None else Decimal(row["cost_usd"])
    return UsageCall(
        **{name: row[name] for name in UsageCall.__annotations__ if name in row.keys()},
        configured={name: row[f"configured_{name}"] for name in ("model", "effort", "service_tier")},
        observed={"provider": row["observed_provider"], "model": row["observed_model"], "thread_id": row["native_thread_id"],
                  "turn_id": row["native_turn_id"]},
        usage={**counters, "cost_usd": cost},
        evidence={**{name: row[name] for name in ("usage_source", "usage_scope", "usage_updates", "ignored_updates")},
                  **derived_flags(row["state"], counters.values(), cost, row["ignored_updates"])},
        error=None if row["error_type"] is None else {"type": row["error_type"], "message": row["error_message"]},
        sync=None if row["sync_status"] is None else _scan(row))


def aggregates(uow, *, input_id: str | None = None, start_date: str | None = None, end_date: str | None = None) -> UsageAggregates:
    where, parameters = _filter(input_id, start_date, end_date)
    totals = uow.connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(c.state = 'started'), 0), COALESCE(SUM(c.cost_usd IS NULL), 0), "
        f"COALESCE(SUM(COALESCE({', '.join(f'c.{name}' for name in TOKEN_FIELDS)}) IS NULL), 0) "
        f"FROM context_usage_calls c {where}", parameters).fetchone()
    events = uow.connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(s.status IS NOT 'ready'), 0) FROM "
        f"(SELECT DISTINCT c.input_id, c.context_event_id FROM context_usage_calls c {where}) e "
        "LEFT JOIN context_usage_sync s ON s.input_id = e.input_id AND s.context_event_id = e.context_event_id",
        parameters).fetchone()
    known = None
    for row in uow.connection.execute(
            f"SELECT c.cost_usd FROM context_usage_calls c {where} AND c.cost_usd IS NOT NULL", parameters):
        known = EXACT.add(known or Decimal(0), Decimal(row[0]))
    return UsageAggregates(*totals, known, *events)


def list_calls(uow, *, input_id: str | None = None, start_date: str | None = None, end_date: str | None = None,
               limit: int = DEFAULT_PAGE, cursor: str | None = None) -> UsagePage:
    """Orders by start time and call ID; the dates are inclusive UTC days of the call start."""
    where, parameters = _filter(input_id, start_date, end_date)
    if start_date is not None and end_date is not None and start_date > end_date:
        raise _invalid("start_date must not be after end_date", "start_date")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise _invalid(f"limit must be an integer from 1 to {MAX_PAGE}", "limit")
    binding = canonical_hash({"input_id": input_id, "start_date": start_date, "end_date": end_date, "limit": limit})
    if cursor is not None:
        parameters += _after(cursor, binding)
        where += " AND (c.started_at, c.call_id) > (?, ?)"
    rows = uow.connection.execute(
        f"SELECT c.*, {_SYNC_COLUMNS} FROM context_usage_calls c LEFT JOIN context_usage_sync s "
        f"ON s.input_id = c.input_id AND s.context_event_id = c.context_event_id {where} "
        "ORDER BY c.started_at, c.call_id LIMIT ?", [*parameters, limit + 1]).fetchall()
    calls = tuple(map(_call, rows[:limit]))
    return UsagePage(calls, _cursor(binding, [calls[-1].started_at, calls[-1].call_id]) if len(rows) > limit else None,
                     aggregates(uow, input_id=input_id, start_date=start_date, end_date=end_date))


def sync_records(uow, *, input_id: str) -> tuple[ScanRecord, ...]:
    """Every scan recorded for one input, also of events without any call."""
    if not isinstance(input_id, str):
        raise _invalid("must be a queue input ID", "input_id")
    return tuple(map(_scan, uow.connection.execute(
        f"SELECT s.*, {_SYNC_COLUMNS} FROM context_usage_sync s WHERE input_id=? ORDER BY context_event_id", (input_id,))))
