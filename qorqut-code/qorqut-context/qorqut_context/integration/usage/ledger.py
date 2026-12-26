from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
import re
from typing import Any

from qorqut_operations.contracts import DomainError, utc_now
from .contract import ERROR_MESSAGE_LIMIT, EVENT_ID, IDENTITY_FIELDS, CallReceipt, parse_batch
from .schema import SYNC_STATUSES

SCAN_CODE_LIMIT = 64
_RENAMED = {"event_id": "context_event_id", "attempt_sequence": "library_attempt_sequence", "thread_id": "native_thread_id",
            "turn_id": "native_turn_id"}
_COLUMNS = {field.name: _RENAMED.get(field.name, field.name) for field in fields(CallReceipt)}


@dataclass(frozen=True)
class CallOutcome:
    call_id: str
    outcome: str


@dataclass(frozen=True)
class IngestResult:
    inserted: int
    updated: int
    unchanged: int
    stale: int
    calls: tuple[CallOutcome, ...]

    def as_dict(self) -> dict:
        return {**vars(self), "calls": [dict(vars(call)) for call in self.calls]}


@dataclass(frozen=True)
class ScanRecord:
    input_id: str
    context_event_id: str
    project_id: str | None
    status: str
    error: dict | None
    checked_at: str

    def as_dict(self) -> dict:
        return dict(vars(self))


def _project_of(uow, driver_id, input_id) -> str | None:
    """Admits the writer and returns the project that owns the input (None is Global)."""
    uow.require_write()
    if not isinstance(driver_id, str) or uow.connection.execute(
            "SELECT 1 FROM principals WHERE id=? AND kind='system' AND active=1", (driver_id,)).fetchone() is None:
        raise DomainError("forbidden", "Only the backend system principal may write the Context usage ledger")
    owner = isinstance(input_id, str) and uow.connection.execute(
        "SELECT project_id FROM context_inputs WHERE id=?", (input_id,)).fetchone()
    if not owner:
        raise DomainError("not_found", "Context input does not exist")
    return owner["project_id"]


def _reserved(uow, input_id: str) -> set:
    return {row[0] for row in uow.connection.execute(
        "SELECT DISTINCT context_event_id FROM context_input_attempts WHERE input_id=?", (input_id,))}


def _calls_where(uow, column: str, values) -> list:
    return uow.connection.execute(f"SELECT * FROM context_usage_calls WHERE {column} IN ({','.join('?' * len(values))})",
                                  sorted(values)).fetchall()


def _outcome(new: CallReceipt, row, input_id: str) -> str:
    def conflict(kind, message):
        return DomainError(f"usage_{kind}_conflict", message, details={"call_id": new.call_id})

    def pairs(*names):
        return [(getattr(old, name), getattr(new, name)) for name in names]

    if row is None:
        return "inserted"
    old = CallReceipt(*(row[column] for column in _COLUMNS.values()))
    if row["input_id"] != input_id or old.identity != new.identity:
        raise conflict("identity", "A call ID is bound to one input, event, attempt, stage, start, configuration and bootstrap "
                                   "reference")
    if any(None not in pair and pair[0] != pair[1] for pair in pairs("thread_id", "turn_id")):
        raise conflict("identity", "A native thread or turn identity cannot be reassigned")
    final, started = old.state != "started", new.state == "started"
    if final and not started and new.state != old.state:
        raise conflict("outcome", "A call has one terminal outcome")
    if (final and started or new.usage_updates < old.usage_updates or new.ignored_updates < old.ignored_updates
            or any(before is not None and after is None
                   for before, after in pairs("thread_id", "turn_id", "observed_provider", "observed_model"))):
        return "stale"
    if old.observation == new.observation:
        return "unchanged"
    if final:
        raise conflict("outcome", "A completed or failed call is final")
    if new.usage_updates == old.usage_updates and new.usage != old.usage:
        raise conflict("evidence", "The same number of usage updates cannot carry different counters")
    return "updated"


def _check_links(uow, batch: Sequence[CallReceipt], stored: Mapping[str, Any], input_id: str) -> None:
    """A bootstrap call and the calls naming it share one input and event, whichever of them was stored or listed first."""
    homes = {receipt.call_id: (input_id, receipt.event_id) for receipt in batch}
    homes.update((call_id, (row["input_id"], row["context_event_id"])) for call_id, row in stored.items())
    links = [(receipt.call_id, "call_id") if receipt.stage == "bootstrap" else (receipt.bootstrap_call_id, "bootstrap_call_id")
             for receipt in batch]
    users: dict = {}
    for receipt, (bootstrap, _) in zip(batch, links):
        users.setdefault(bootstrap, set()).add((input_id, receipt.event_id))
    for row in _calls_where(uow, "bootstrap_call_id", users.keys() - {None}):
        users[row["bootstrap_call_id"]].add((row["input_id"], row["context_event_id"]))
    errors = {}
    for index, (receipt, (bootstrap, field)) in enumerate(zip(batch, links)):
        own = (input_id, receipt.event_id)
        if bootstrap and homes.get(bootstrap, own) != own:
            errors[f"receipts[{index}].{field}"] = "names a call of another input or Context event"
        elif bootstrap and users[bootstrap] != {own}:
            errors[f"receipts[{index}].{field}"] = "is already referenced by a call of another input or Context event"
    if errors:
        raise DomainError("validation_error", "A bootstrap call and every call that references it belong to one input and Context "
                                              "event", field_errors=errors)


def ingest(uow, *, driver_id: str, input_id: str, receipts: Sequence[Mapping[str, Any]]) -> IngestResult:
    """Decides the whole batch before it writes, so a refused batch changes nothing."""
    project_id = _project_of(uow, driver_id, input_id)
    batch = parse_batch(receipts)
    reserved = _reserved(uow, input_id)
    unreserved = {f"receipts[{index}].event_id": "no queue attempt of this input reserved this Context event"
                  for index, receipt in enumerate(batch) if receipt.event_id not in reserved}
    if unreserved:
        raise DomainError("validation_error", "Receipts must belong to a Context event reserved by this input's queue attempts",
                          field_errors=unreserved)
    wanted = {call_id for receipt in batch for call_id in (receipt.call_id, receipt.bootstrap_call_id) if call_id}
    stored = {row["call_id"]: row for row in _calls_where(uow, "call_id", wanted)}
    outcomes = [_outcome(receipt, stored.get(receipt.call_id), input_id) for receipt in batch]
    _check_links(uow, batch, stored, input_id)
    now = utc_now()
    for receipt, outcome in zip(batch, outcomes):
        values = {column: getattr(receipt, name) for name, column in _COLUMNS.items()
                  if outcome == "inserted" or name not in ("call_id", *IDENTITY_FIELDS)} | {"updated_at": now}
        if outcome == "inserted":
            values |= {"project_id": project_id, "input_id": input_id, "recorded_at": now}
            uow.connection.execute(f"INSERT INTO context_usage_calls({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                                   [*values.values()])
        elif outcome == "updated" and uow.connection.execute(
                f"UPDATE context_usage_calls SET {','.join(f'{column}=?' for column in values)} WHERE call_id=?",
                [*values.values(), receipt.call_id]).rowcount != 1:
            raise DomainError("state_conflict", "The usage call changed before this observation was saved")
    counts = Counter(outcomes)
    return IngestResult(*(counts[name] for name in ("inserted", "updated", "unchanged", "stale")),
                        tuple(map(CallOutcome, (receipt.call_id for receipt in batch), outcomes)))


def bounded_error(error) -> bool:
    return (isinstance(error, Mapping) and set(error) == {"code", "message"} and all(isinstance(text, str) for text in error.values())
            and 1 <= len(error["code"]) <= SCAN_CODE_LIMIT and len(error["message"]) <= ERROR_MESSAGE_LIMIT)


def record_scan(uow, *, driver_id: str, input_id: str, context_event_id: str, status: str, error: Mapping[str, Any] | None = None) -> ScanRecord:
    project_id = _project_of(uow, driver_id, input_id)
    if status not in SYNC_STATUSES:
        raise DomainError("validation_error", f"status must be one of {', '.join(SYNC_STATUSES)}")
    if (not isinstance(context_event_id, str) or not re.fullmatch(EVENT_ID, context_event_id)
            or context_event_id not in _reserved(uow, input_id)):
        raise DomainError("validation_error", "The Context event must be one a queue attempt of this input reserved")
    if error is not None and not bounded_error(error):
        raise DomainError("validation_error", f"error must be {{code, message}} with a code of at most {SCAN_CODE_LIMIT} "
                                              f"and a message of at most {ERROR_MESSAGE_LIMIT} characters")
    if status == "ready" and error is not None or status == "unavailable" and error is None:
        raise DomainError("validation_error", "A ready scan carries no error and an unavailable scan names one")
    code, message = (error["code"], error["message"]) if error else (None, None)
    record = ScanRecord(input_id, context_event_id, project_id, status, {"code": code, "message": message} if error else None,
                        utc_now())
    uow.connection.execute(
        "INSERT INTO context_usage_sync(input_id, context_event_id, project_id, status, error_code, error_message, checked_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(input_id, context_event_id) DO UPDATE SET status=excluded.status, "
        "error_code=excluded.error_code, error_message=excluded.error_message, checked_at=excluded.checked_at",
        (input_id, context_event_id, project_id, status, code, message, record.checked_at))
    return record
