from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any, Protocol

from qorqut_context.integration import usage as context_usage
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import locks
from .contract import ERROR_MESSAGE_LIMIT
from .ledger import bounded_error

MAX_CURSOR = 4096
# Ledger refusals that are about the evidence; any other failure to save a page is about the database.
_EVIDENCE_REFUSALS = {"validation_error": "invalid_receipt", **dict.fromkeys(
    ("usage_identity_conflict", "usage_outcome_conflict", "usage_evidence_conflict"), "receipt_conflict")}


class UsageReader(Protocol):
    def usage_receipts(self, event_id: str, *, limit: int, cursor: str | None = None) -> Mapping[str, Any]: ...


class UsageCollection(Protocol):
    def collect_next(self) -> CollectionStep: ...

    def diagnostics(self) -> dict: ...


class CollectorStorageError(RuntimeError):
    """The ledger or the event inventory could not be used, so nothing is known about the evidence."""


class _Unavailable(Exception):
    def __init__(self, code: str, message: str):
        self.error = {"code": code, "message": message[:ERROR_MESSAGE_LIMIT]}


@dataclass(frozen=True)
class CollectionStep:
    status: str
    input_id: str | None = None
    context_event_id: str | None = None
    pages: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    stale: int = 0
    error: dict | None = None

    def as_dict(self) -> dict:
        return dict(vars(self))


@dataclass
class _Traversal:
    sequence: int
    input_id: str
    event_id: str
    cursor: str | None = None
    seen: set = field(default_factory=set)
    pages: int = 0


class ContextUsageCollector:
    """Traversal state lives in memory: a restart reads every event again, which the ledger takes as unchanged."""

    def __init__(self, database, reader: UsageReader, *, driver_id: str, lock_path, page_size: int = 100, max_pages: int = 5):
        if not isinstance(driver_id, str) or not driver_id:
            raise ValueError("The collector needs the configured backend system principal ID")
        self.lock_path = Path(lock_path)
        if not self.lock_path.is_absolute():
            raise ValueError("The collector lock needs an explicit absolute private runtime path")
        for name, value, most in (("page_size", page_size, context_usage.MAX_BATCH), ("max_pages", max_pages, 100)):
            if type(value) is not int or not 1 <= value <= most:
                raise ValueError(f"{name} must be an integer from 1 to {most}")
        self.database, self.reader, self.driver_id = database, reader, driver_id
        self.page_size, self.max_pages = page_size, max_pages
        # The guard makes diagnostics() consistent while another thread is inside a step.
        self._guard = threading.Lock()
        self._current: _Traversal | None = None
        self._completed: tuple[int, str] | None = None
        self._steps = dict.fromkeys(("busy", "idle", "partial", "ready", "unavailable"), 0)
        self._traversals = self._failures = 0
        self._last: CollectionStep | None = None
        self._last_error: dict | None = None
        self._last_step_at: str | None = None

    def collect_next(self) -> CollectionStep:
        """Reads at most ``max_pages`` pages of one reserved event; the file lock admits one step per installation."""
        folder = self.lock_path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(locks.open_lock(folder, self.lock_path.name)) as lock:
            try:
                lock.acquire(exclusive=True, wait=False)
            except BlockingIOError:
                return self._record(CollectionStep("busy"))
            try:
                step = self._step()
            except CollectorStorageError as failure:
                with self._guard:
                    self._failures += 1
                    self._last_error = _Unavailable("storage_error", str(failure)).error
                    self._last_step_at = utc_now()
                raise
            finally:
                lock.release()
        return self._record(step)

    def diagnostics(self) -> dict:
        with self._guard:
            current, completed, last = self._current, self._completed, self._last
            return {
                "page_size": self.page_size, "max_pages": self.max_pages, "steps": dict(self._steps),
                "traversals": self._traversals, "storage_failures": self._failures, "state": last and last.status,
                "current": current and {"input_id": current.input_id, "context_event_id": current.event_id,
                                        "pages_read": current.pages, "continues": current.cursor is not None},
                "last_completed": completed and {"input_sequence": completed[0], "context_event_id": completed[1]},
                "last": last and last.as_dict(), "last_error": self._last_error, "last_step_at": self._last_step_at}

    def _record(self, step: CollectionStep) -> CollectionStep:
        with self._guard:
            self._steps[step.status] += 1
            self._last, self._last_step_at = step, utc_now()
            if step.error is not None:
                self._last_error = {**step.error, "input_id": step.input_id, "context_event_id": step.context_event_id}
        return step

    def _step(self) -> CollectionStep:
        traversal = self._current or self._next()
        if traversal is None:
            return CollectionStep("idle")
        with self._guard:
            self._current = traversal
        counts, error = Counter(), None
        for pages in range(1, self.max_pages + 1):
            try:
                status = self._page(traversal, counts)
            except _Unavailable as problem:
                status, error = "unavailable", problem.error
                self._save_unavailable(traversal, error)
            if status != "partial":
                with self._guard:
                    self._current, self._completed = None, (traversal.sequence, traversal.event_id)
                break
        return CollectionStep(status, traversal.input_id, traversal.event_id, pages, error=error, **counts)

    def _next(self) -> _Traversal | None:
        def after(key):
            return uow.connection.execute(
                "SELECT DISTINCT i.sequence, a.input_id, a.context_event_id FROM context_input_attempts a "
                "JOIN context_inputs i ON i.id = a.input_id WHERE a.context_event_id IS NOT NULL "
                "AND (i.sequence, a.context_event_id) > (?, ?) ORDER BY i.sequence, a.context_event_id LIMIT 1", key).fetchone()

        start = (-1, "")
        try:
            with self.database.read() as uow:
                row = after(self._completed or start)
                if row is None and self._completed:
                    with self._guard:
                        self._traversals += 1
                        self._completed = None
                    row = after(start)
        except Exception as failure:
            raise CollectorStorageError(
                f"The Context event inventory could not be read ({type(failure).__name__})") from failure
        return row and _Traversal(*row)

    def _page(self, traversal: _Traversal, counts: Counter) -> str:
        """Reads outside any transaction, then saves the receipts and the scan status in one."""
        try:
            page = self.reader.usage_receipts(traversal.event_id, limit=self.page_size, cursor=traversal.cursor)
        except Exception as failure:
            raise _Unavailable("read_failed", f"The Context usage evidence could not be read ({type(failure).__name__})")
        items, following = self._checked(page, traversal)
        status = "ready" if following is None else "partial"
        target = {"driver_id": self.driver_id, "input_id": traversal.input_id}
        try:
            with self.database.transaction(operation="usage_collector.page") as uow:
                calls = context_usage.ingest(uow, **target, receipts=items).calls if items else ()
                context_usage.record_scan(uow, **target, context_event_id=traversal.event_id, status=status)
        except Exception as failure:
            code = _EVIDENCE_REFUSALS.get(failure.code) if isinstance(failure, DomainError) else None
            if code:
                raise _Unavailable(code, "The Context usage receipts were refused by the ledger and were not imported")
            raise _Unavailable("storage_error", "The usage ledger could not save this page")
        counts.update(call.outcome for call in calls)
        traversal.pages += 1
        if following is not None:
            traversal.cursor = following
            traversal.seen.add(following)
        return status

    def _checked(self, page, traversal: _Traversal) -> tuple[list, str | None]:
        if not isinstance(page, Mapping) or set(page) != {"status", "event_id", "items", "next_cursor", "error"}:
            raise _Unavailable("invalid_page", "The library page is not a usage receipt page")
        items, following, error = page["items"], page["next_cursor"], page["error"]
        unavailable = page["status"] == "unavailable"
        problem = None
        if page["event_id"] != traversal.event_id:
            problem = "The library page belongs to a different Context event"
        elif not isinstance(items, list):
            problem = "The library page items are not a list"
        elif following is not None and (type(following) is not str or not 1 <= len(following) <= MAX_CURSOR):
            problem = "The library page continuation is not a cursor"
        elif unavailable:
            if items or following is not None or not isinstance(error, Mapping) or set(error) != {"code", "message"}:
                problem = "An unavailable library page must carry only its error"
            elif not bounded_error(error):
                problem = "The library error is not a bounded code and message"
        elif page["status"] != "ready" or error is not None:
            problem = "The library page status and error disagree"
        elif len(items) > self.page_size:
            problem = "The library page has more receipts than were requested"
        elif following is not None and not items:
            problem = "An empty library page cannot claim a continuation"
        elif following in traversal.seen:
            problem = "The library page repeated a continuation cursor"
        elif any(not isinstance(item, Mapping) or item.get("event_id") != traversal.event_id for item in items):
            problem = "A library receipt belongs to a different Context event"
        if problem:
            raise _Unavailable("invalid_page", problem)
        if unavailable:
            raise _Unavailable(error["code"], error["message"])
        return items, following

    def _save_unavailable(self, traversal: _Traversal, error: dict) -> None:
        try:
            with self.database.transaction(operation="usage_collector.unavailable") as uow:
                context_usage.record_scan(uow, driver_id=self.driver_id, input_id=traversal.input_id,
                                          context_event_id=traversal.event_id, status="unavailable", error=error)
        except Exception as failure:
            raise CollectorStorageError(f"The usage scan of Context event {traversal.event_id} could not be recorded "
                                        f"({type(failure).__name__})") from failure
