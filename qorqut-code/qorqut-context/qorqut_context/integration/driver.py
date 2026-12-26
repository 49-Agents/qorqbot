from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone

from qorqut_operations.contracts import DomainError
from qorqut_system import locks

from .. import Conflict, ContextError, Pipeline, PropagationError
from ..controlled import GRAPH, HANDOFF
from ..input_modes import ACTION, GENERAL, pointers, record_context, tag_snapshots
from ..schema import ensure, matches, pick, sha256
from . import graph_edits
from .action_digest.digest import newer_revision_filed, stamp
from .filing import SCOPE_CONFLICT, UNBOUND, completion, outcomes as filing_outcomes, reserve_source
from .graph_edits.graph_edit import GraphEditRefused, MergeConflict, plan_on, random_id
from .queue import transitions
from .queue.outcomes import require_outcomes
from .queue.queue import ACTION_METADATA

LOCK_NAME = "context-queue-driver.lock"
AUTOMATIC_RETRY_DELAYS = (60, 300, 900)  # seconds before each automatic retry
# The waits after those, once the input has stepped aside. The last one repeats for as long as the input keeps failing, and
# the coordinator is told when it is first reached: here after a day of hourly retries, then once a day.
LATER_RETRY_DELAYS = (3600,) * 24 + (86400,)
_ERROR_CODES = ((PropagationError, "propagation_failed"), (Conflict, "context_conflict"), (ContextError, "context_error"),
                (OSError, "storage_error"), (Exception, "unexpected_error"))
_RECEIPT = ("source_id", "base_revision", "input_mode", "handoff_disposition", "action_ref", "association_count",
            "execution", "result_counts", "model", "recovered")


def writer_busy(error) -> bool:
    return isinstance(error, Conflict) and "Another writer/query is using this shared context" in str(error)


def describe(error, *, deterministic=False) -> dict:
    """The stored form of a failure. Only what the same input can survive when it simply runs again is ``retryable``; a
    ``deterministic`` edit has no model whose failure could pass."""
    name = type(error).__name__
    refused = isinstance(error, GraphEditRefused)
    code = error.code if refused else next(code for kind, code in _ERROR_CODES if isinstance(error, kind))
    result = {"code": code, "type": name, "message": str(error) if refused else str(error) or name}
    if refused:
        return {**result, "retryable": False, "phase": error.phase}
    if not isinstance(error, PropagationError):
        return {**result, "retryable": not isinstance(error, ContextError)}
    # The diagnostics are a private path of the Context runtime.
    return {**result, "retryable": not deterministic, "phase": error.phase, "diagnostics_retained": bool(error.diagnostics)}


def _record_context(row):
    if row["input_kind"] == "action":
        return pick(row["payload"], "scope", "provenance")
    provenance = {"input_id": row["id"], "submitted_by": row["submitted_by"], "queued_at": row["created_at"]}
    if row.get("edit"):
        provenance["attribution"] = row["edit"]["attribution"]
    return {"scope": row["scope"], "provenance": provenance}


def _plan(edit):
    """The plan an edit runs: the one the driver built for a newer base, else the frozen one."""
    plan = GRAPH.normalize(edit["plan"])
    content = GRAPH.canonical(plan)
    ensure(content == edit["content"].encode() and sha256(content) == edit["plan_digest"],
           "The stored graph-edit plan is not its frozen canonical source")
    return edit.get("execution_plan") or plan


def _content(payload):
    return None if payload["content"] is None else payload["content"].encode()


def submission_of(row: dict, event_id: str) -> tuple[tuple, dict]:
    """The arguments of ``Context.begin*`` and ``Pipeline.submit*`` for a stored input."""
    payload = row["payload"]
    common = {"submitted_by": payload["submitted_by"], "event_id": event_id, "record_context": _record_context(row)}
    if row.get("edit"):
        return (_plan(row["edit"]),), common
    if row["input_kind"] == "general":
        return (payload["operation"], payload["path"]), {
            "content": _content(payload), "metadata": payload["metadata"], **common}
    private = pick(payload, ACTION_METADATA)
    return (payload["operation"], payload["action_ref"]), {
        "text": payload.get("text"), **pick(payload, "revision_ref", "related_objects", "tags"), **common,
        **({"private_context": private} if private else {})}


def _holds(found, expected):
    return all(found.get(name) == value for name, value in expected.items())


def _is_input(event, row, source_bytes):
    """Whether a published event is exactly the stored input."""
    payload, source, edit = row["payload"], event.get("source") or {}, row["edit"]
    if row["input_kind"] == "action":
        same = event.get("input_mode") == ACTION and _holds(event.get("action") or {}, {
            **pick(payload, "action_ref", "revision_ref"), "tags": tag_snapshots(payload["tags"]),
            "pointers": pointers(payload["related_objects"])})
    else:
        content, wanted = _content(payload), {"path": payload["path"], **(payload["metadata"] or {})}
        same = event.get("input_mode") == GENERAL
        if edit:
            plan, wanted = _plan(edit), {"path": GRAPH.source_path(event["id"]), **GRAPH.metadata(event["id"])}
            content = GRAPH.canonical(plan)
            same = (same and payload["path"] == wanted["path"] and set(source) <= {"id", *wanted}
                    and _holds(event, {"execution": GRAPH.marker(plan), "base_revision": plan["expected_revision"]}))
        same = same and _holds(source, wanted) and event.get("input_digest") == sha256(content)
    return same and _holds(event, {**pick(payload, "operation", "submitted_by"),
                                   "record_context": record_context(_record_context(row), source_bytes)})


def _valid(condition, message):
    if not condition:
        raise ValueError(message)


class ContextQueueDriver:
    """Moves the queue forward, one input at a time. A step holds no database transaction over Context, Git or model work.

    An event that is published is only ever recorded: it is never discarded, run again or blocked."""

    def __init__(self, database, context, pipeline: Pipeline, *, driver_id: str, outcomes, programs, coordinator,
                 graph_authority=None, id_source=None, retry_delays=AUTOMATIC_RETRY_DELAYS,
                 later_retry_delays=LATER_RETRY_DELAYS, clock=None):
        _valid(pipeline.context is context, "The pipeline must belong to the supplied Context")
        _valid(isinstance(driver_id, str) and driver_id, "The Context queue driver needs the backend system principal ID")
        self.outcomes = require_outcomes(outcomes)
        _valid(callable(getattr(programs, "get", None)),
               "The Context queue driver needs the registered program catalog to check pending completions")
        _valid(callable(coordinator), "The Context queue driver needs the coordinator lookup coordinator(uow)")
        self.retry_delays = tuple(retry_delays)
        self.later_retry_delays = tuple(later_retry_delays)
        _valid(all(type(delay) is not bool and isinstance(delay, (int, float)) and delay >= 0
                   for delay in self.retry_delays + self.later_retry_delays),
               "Automatic retry delays are non-negative numbers of seconds")
        self.database, self.context, self.pipeline, self.driver_id = database, context, pipeline, driver_id
        self.programs, self.graph_authority, self._coordinator = programs, graph_authority, coordinator
        self._new_event_id = id_source or random_id
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.last: dict | None = None

    def _read(self, function, **arguments):
        with self.database.read() as uow:
            return function(uow, driver_id=self.driver_id, **arguments)

    def _write(self, function, *, label="write", uow=None, **arguments):
        """In a transaction of its own, unless it joins that of ``uow``."""
        with (self.database.transaction(operation=f"context_queue_driver_{label}") if uow is None
              else nullcontext(uow)) as uow:
            return function(uow, driver_id=self.driver_id, **arguments)

    def coordinator(self) -> str | None:
        """The agent that can receive notices now, looked up each time."""
        with self.database.read() as uow:
            return self._coordinator(uow)

    def _time(self, delay=0):
        return stamp(self._clock().astimezone(timezone.utc) + timedelta(seconds=delay))

    def process_next(self) -> dict:
        """Advance the queue by one step; the ``status`` of the result says how it went."""
        return self._step(True)

    def recover(self) -> dict:
        """Settle what an earlier driver left behind. Starts no model and no new attempt."""
        return self._step(False)

    def _step(self, attempt):
        with self._lock() as held:
            self.last = self._advance(attempt) if held else {"status": "busy", "reason": "driver_locked"}
        return self.last

    @contextmanager
    def _lock(self):
        runtime = self.context.runtime
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(locks.open_lock(runtime, LOCK_NAME)) as lock:
            try:
                lock.acquire(exclusive=True, wait=False)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                lock.release()

    def _advance(self, attempt):
        self.reconcile()
        now = self._read(transitions.order)
        if now["processing"]:  # The lock shows that its driver is gone.
            return self._settle_interrupted(self._input(now["processing"]))
        if now["discard"]:
            return self._discard(self._input(now["discard"]))
        chosen = now["retry"] or self._due_aside(now, attempt) or now["next"]
        if chosen is None:
            blocked = now["blocked"]
            return {"status": "blocked", "input_id": blocked[0]["id"], "attempt": blocked[0]["attempt"],
                    "blocked": len(blocked)} if blocked else {"status": "idle"}
        planned = None if now["retry"] else transitions.automatic_retry(chosen)
        if planned:
            at = self._time()
            if not attempt or planned["due_at"] > at:
                return {"status": "waiting", "input_id": chosen["id"], "attempt": chosen["attempt"], **planned}
            self._write(transitions.request_automatic_retry, input_id=chosen["id"], at=at)
        elif not attempt:
            return {"status": "unchanged", "input_id": chosen["id"], "state": chosen["state"]}
        return self._attempt(self._input(chosen))

    def _input(self, chosen):
        """The stored input with its graph ``edit``, or with the ``edit_error`` that refuses a broken binding."""
        row = {**self._read(transitions.get, input_id=chosen["id"]), "edit": None, "edit_error": None}
        try:
            with self.database.read() as uow:
                row["edit"] = graph_edits.load(uow, row["id"])
        except DomainError as error:
            if error.code not in graph_edits.BINDING_ERRORS:
                raise
            row["edit_error"] = GraphEditRefused(error.code, error.message, "integrity")
        return row

    def _due_aside(self, now, attempt):
        """The oldest stepped-aside input whose later automatic retry is due. It goes before the next queued input, but never
        between an input that holds the queue and that input's own retry."""
        if not attempt or (now["next"] is not None and transitions.automatic_retry(now["next"]) is not None):
            return None
        at = self._time()
        return next((row for row in now["aside"] if transitions.automatic_retry(row)["due_at"] <= at), None)

    def reconcile(self) -> dict:
        """Close the gaps between inputs, completion receipts and jobs, without any Context work. Each step and each
        receipt has a transaction of its own, so the writer is free in between."""
        recorded = self._write(filing_outcomes.record_missing, label="reconcile.missing")
        stopped = self._write(completion.reconcile_stopped, label="reconcile.stopped", outcomes=self.outcomes)
        with self.database.read() as uow:
            pending = completion.unapplied(uow)
        changed = [self._write(completion.verify_pending, label="reconcile.verify", programs=self.programs,
                               receipt_id=receipt_id) for receipt_id in pending]
        return {"recorded": len(recorded), "discarded_for_cancelled_job": len(stopped), "conflicts": sum(map(len, changed))}

    def _attempt(self, head):
        coordinator = self.coordinator()
        if coordinator is None:
            return {"status": "not_ready", "reason": "no_coordinator", "input_id": head["id"]}
        with self.database.read() as uow:
            used = graph_edits.taken_event_ids(uow)
        busy = self._clear_draft(head)
        if busy:
            return busy
        pending = None
        try:
            snapshot, pending = self.context.snapshot(), self.context.pending()
            if head["edit_error"]:
                raise head["edit_error"]
            event_id, prior = self._event_id(head, used, snapshot, pending)
            if prior != "published":
                self._refuse_stale_action(head)
                self._gate(head["edit"], snapshot)
            payload = head["payload"]
            exists = (payload["action_ref"] in snapshot.actions if head["input_kind"] == "action"
                      else payload["path"] in snapshot.files)
        except Exception as error:
            if writer_busy(error):
                return {"status": "busy", "reason": "context_busy", "input_id": head["id"]}
            problem = {**describe(error), "phase": "preflight"}
            # What changed under a stale edit stays changed. Its draft, if there is one, needs the usual discard.
            if (isinstance(error, GraphEditRefused) and error.code == "stale_base" and head["edit"]
                    and not (pending and pending["id"] == head["edit"]["reserved_event_id"])):
                return self._discard_refused(head, problem, coordinator)
            return self._refuse(head, problem, coordinator)
        with self.database.transaction(operation="context_queue_driver_start") as uow:
            try:
                reserve_source(uow, driver_id=self.driver_id, input_id=head["id"], exists=exists)
            except DomainError as error:
                if error.code not in (SCOPE_CONFLICT, UNBOUND):
                    raise
                return self._refuse(head, {"code": error.code, "message": error.message, "phase": "ownership",
                                           "retryable": False}, coordinator, uow)
            started = transitions.start_attempt(uow, driver_id=self.driver_id, input_id=head["id"], context_event_id=event_id)
        started["edit"] = head["edit"]
        try:
            receipt = self._call(self.pipeline, "submit", started, event_id)
        except Exception as error:
            return self._after_failure(started, error)
        return self._finish(started, receipt)

    def _clear_draft(self, head):
        """Context holds one draft at a time: discard the one a blocked input left, whose retry stages it again. Any other
        foreign draft is left alone, and the result says that the queue has to wait."""
        busy = {"status": "busy", "reason": "context_draft_pending", "input_id": head["id"]}
        try:
            pending = self.context.pending()
            if not pending or pending["id"] in (head["context_event_id"], (head["edit"] or {}).get("reserved_event_id")):
                return None
            with self.database.read() as uow:
                owner = uow.connection.execute("SELECT 1 FROM context_inputs WHERE context_event_id=? AND state='blocked'",
                                               (pending["id"],)).fetchone()
            if not owner:
                return {**busy, "pending_event_id": pending["id"]}
            self.pipeline.discard(pending["id"])
        except Exception as error:
            return {**busy, "reason": "context_busy" if writer_busy(error) else "context_draft_discard_failed",
                    "error": describe(error)}
        return None

    def _event_id(self, head, used, snapshot, pending):
        """The event ID to run with and what ``_prior`` says of it. An edit has only its reserved one."""
        edit, event_id = head["edit"], head["context_event_id"]
        if edit:
            if event_id not in (None, edit["reserved_event_id"]):
                raise Conflict("The input's Context event ID is not the one reserved for this graph edit")
            event_id = edit["reserved_event_id"]
        if event_id is not None:
            prior = self._prior(head, event_id, snapshot, pending)
            if prior != "collision":
                return event_id, prior
            if edit:
                raise Conflict("The Context event ID reserved for this graph edit is used by something that is not this edit; "
                               "discard it and submit a newly reviewed plan")
        used = {*used, *snapshot.used_ids, *(pending["reserved_ids"] if pending else ())}
        for _ in range(1024):
            candidate = self._new_event_id()
            if matches("[a-z0-9]{5}", candidate) and candidate not in used:
                return candidate, "absent"
        raise Conflict("Could not allocate an unused five-character Context event ID")

    def _prior(self, head, event_id, snapshot, pending):
        """``published`` or ``pending`` when Context holds exactly this input under the ID, ``collision`` when it holds
        something else, or ``absent``."""
        held = snapshot.events.get(event_id) or (pending if pending and pending["id"] == event_id else None)
        if held is None:
            return "collision" if event_id in snapshot.used_ids else "absent"
        if head["edit"] and not self._rebuild(head["edit"], held["base_revision"], snapshot):
            return "collision"
        try:
            self._verify_submission(head, event_id)
        except Conflict as error:
            if writer_busy(error):
                raise
            return "collision"
        return "published" if event_id in snapshot.events else "pending"

    def _rebuild(self, edit, base, snapshot):
        """Give the edit the plan it ran with on ``base``, where its event was staged; False if there is none."""
        try:
            if base != edit["expected_revision"]:
                self.context.git.run("merge-base", "--is-ancestor", edit["expected_revision"], base)
            edit["execution_plan"] = plan_on(_plan({**edit, "execution_plan": None}), edit["attribution"], base, snapshot)
        except (ContextError, MergeConflict):
            return False
        return True

    def _call(self, target, verb, row, event_id, **options):
        kind = "_edit" if row["edit"] else "_action" if row["input_kind"] == "action" else ""
        positional, keywords = submission_of(row, event_id)
        return getattr(target, verb + kind)(*positional, **keywords, **options)

    def _verify_submission(self, row, event_id):
        """For an event that exists: Context compares the submission digests and stages nothing."""
        self._call(self.context, "begin", row, event_id, source_bytes=self.pipeline.config.source_bytes)

    def _refuse_stale_action(self, head):
        if head["input_kind"] != "action":
            return
        ensure(ACTION_METADATA not in (head["payload"].get("provenance") or {}),
               "An older version queued this Action with private evidence in the part that is published, so it is not filed. "
               "A retry does not help; this entry can be discarded")
        with self.database.read() as uow:
            newer = newer_revision_filed(uow, head["item_id"], head["revision"])
        ensure(not newer, "A newer version of this Action is already filed, so this older one is not. A retry does not help; "
               "this entry can be discarded")

    def _gate(self, edit, snapshot):
        """Recheck an edit against the head and its original caller's authority, and take the plan for that head."""
        if not edit:
            return
        if self.graph_authority is None:
            raise GraphEditRefused("authority_unwired", "Graph-edit authority is not wired into the Context driver, so this "
                                   "edit cannot run", "authority")
        with self.database.read() as uow:
            edit["execution_plan"] = self.graph_authority.recheck(uow, edit, snapshot)

    def _verified(self, row):
        """The event and commit of an input. A ``Conflict`` says that what is published is not this input."""
        event_id, snapshot = row["context_event_id"], self.context.snapshot()
        event, mismatch = snapshot.events.get(event_id), "The published Context event is not this exact input"
        ensure(event is not None, "The Context event is not published", Conflict)
        ensure(not row["edit"] or self._rebuild(row["edit"], event["base_revision"], snapshot), mismatch, Conflict)
        self._verify_submission(row, event_id)
        ensure(_is_input(event, row, self.pipeline.config.source_bytes), mismatch, Conflict)
        note = event.get("handoff_note")
        ensure(isinstance(note, dict) and isinstance(note.get("text"), str)
               and note.get("disposition") == ("prepared" if note["text"] else "empty"),
               "The published Context event has no explicit handoff disposition", Conflict)
        ensure(not row["edit"] or note == HANDOFF, "A published graph edit carries the explicit empty handoff", Conflict)
        return event, snapshot.event_commits[event_id]

    def _finish(self, row, receipt=None):
        """Record a published input. Until that succeeds it stays ``processing``, for a later step to record."""
        event_id = row["context_event_id"]
        facts = {"input_id": row["id"], "context_event_id": event_id}
        try:
            event, commit = self._verified(row)
            ensure(receipt is None or _holds(receipt, {"event_id": event_id, "published_commit": commit}),
                   "The Pipeline receipt does not match the published Context event", Conflict)
        except Exception as error:
            if writer_busy(error):
                return {"status": "unrecorded", "reason": "context_busy", **facts}
            if isinstance(error, Conflict):
                return self._block(row, {"code": "event_conflict", "message": str(error), "retryable": False})
            return {"status": "unrecorded", "reason": "verification_unavailable", **facts, "error": describe(error)}
        note, coordinator = pick(event["handoff_note"], "disposition", "text"), self.coordinator()
        facts |= {"published_commit": commit, "handoff_note": note}
        not_ready = {"status": "not_ready", "reason": "no_coordinator", "pending_recovery": True, **facts}
        try:
            pending = self.context.pending()
            if pending and pending["id"] == event_id:  # Context's own cleanup of this publication was interrupted.
                self.pipeline.recover()
        except Exception as error:
            return {"status": "unrecorded", "reason": "busy" if writer_busy(error) else "context_settle_failed",
                    "error": describe(error), **facts}
        if coordinator is None and note["text"]:
            return not_ready
        result = {"context_event_id": event_id, "published_commit": commit, "source_id": event["source"]["id"],
                  **pick(event, "base_revision", "input_mode", "execution"),
                  "receipt": {"event_id": event_id, "published_commit": commit,
                              **(pick(receipt, *_RECEIPT) if receipt else {"recovered": True})}}
        try:
            self._write(transitions.record_published, input_id=row["id"], result=result, handoff_note=note,
                        ordubashy_id=coordinator or "", outcomes=self.outcomes)
        except DomainError as error:
            if error.code == "validation_error" and note["text"]:
                return {**not_ready, "reason": "coordinator_ineligible"}
            return {"status": "unrecorded", "reason": error.code, "error": {"code": error.code, "message": error.message},
                    **facts}
        except Exception as error:
            return {"status": "unrecorded", "reason": "record_failed", "error": describe(error), **facts}
        return {"status": "published", **facts}

    def _after_failure(self, started, error):
        """Whether a failed submission published is unknown until Context can be read; nothing is concluded before that."""
        event_id, problem = started["context_event_id"], describe(error, deterministic=bool(started["edit"]))
        try:
            published = event_id in self.context.snapshot().events
        except Exception as unreadable:
            return {"status": "unrecorded", "reason": "context_unavailable", "input_id": started["id"],
                    "attempt": started["attempt"], "context_event_id": event_id, "error": problem,
                    "lookup_error": describe(unreadable)}
        return self._finish(started) if published else self._block(started, problem)

    def _scrubbed(self, problem):
        message = problem["message"]
        for path in (self.context.runtime, self.context.root):
            message = message.replace(str(path), "[context]")
        return {**problem, "message": message}

    def _planned_retry(self, row, problem):
        """The next automatic retry of a retryable failure, and whether the coordinator is told of this failure. Every
        automatic retry the input ever had counts, whatever explicit ones came in between. The first ones hold the queue;
        the later ones (``aside``) do not, and their last wait repeats. The coordinator is told when nothing is planned, when
        that last wait is first reached, and from then on when an explicit retry failed: its requester waits for it."""
        if problem["retryable"] is not True:
            return None, True
        used = sum(control["intent"] == "retry" and control["requested_by"] == self.driver_id
                   and control["status"] != "rejected" for control in row["controls"])
        first, later = self.retry_delays, self.later_retry_delays
        if used < len(first):
            delay, planned, tell = first[used], {"retry": used + 1, "of": len(first)}, False
        elif later:
            past = used - len(first) - (len(later) - 1)      # how many automatic retries came after the coordinator was told
            asked = bool(row["controls"]) and row["controls"][-1]["requested_by"] != self.driver_id
            delay, planned = later[min(used - len(first), len(later) - 1)], {"retry": used + 1, "aside": True}
            tell = past == 0 or past > 0 and asked
        else:
            return None, True
        return {**planned, "due_at": self._time(delay)}, tell

    def _record_failure(self, transition, row, problem, coordinator, uow=None):
        planned, tell = self._planned_retry(row, problem)
        blocked = self._write(transition, uow=uow, input_id=row["id"], error=problem, ordubashy_id=coordinator,
                              automatic_retry=planned, notify=tell)
        return {"status": "input_blocked", "input_id": row["id"], **pick(blocked, "attempt", "context_event_id"),
                "error": problem, **({"automatic_retry": planned} if planned else {})}

    def _block(self, row, problem):
        problem, coordinator = self._scrubbed(problem), self.coordinator()
        if coordinator is None:
            return {"status": "not_ready", "reason": "no_coordinator", "input_id": row["id"],
                    **pick(row, "attempt", "context_event_id"), "error": problem}
        try:
            return self._record_failure(transitions.record_blocked, row, problem, coordinator)
        except DomainError as error:
            if error.code != "validation_error":
                raise
            return {"status": "not_ready", "reason": "coordinator_ineligible", "input_id": row["id"], "error": problem}

    def _refuse(self, head, problem, coordinator, uow=None):
        """Block an input whose attempt could not start."""
        return self._record_failure(transitions.record_preflight_failure, head, self._scrubbed(problem), coordinator, uow)

    def _discard_refused(self, head, problem, coordinator):
        problem = self._scrubbed(problem)
        done = self._write(transitions.record_refusal_discarded, input_id=head["id"], error=problem, ordubashy_id=coordinator,
                           caller_id=head["edit"]["attribution"].get("principal_id"), outcomes=self.outcomes)
        return {"status": "discarded", "input_id": head["id"], "attempt": done["attempt"], "reason": "refused",
                "context": "no_event" if done["context_event_id"] is None else "no_draft", "error": problem}

    def _settle_interrupted(self, head):
        event_id = head["context_event_id"]
        try:
            published = event_id in self.context.snapshot().events
        except Exception as error:
            return {"status": "busy", "reason": "context_unavailable", "input_id": head["id"], "error": describe(error)}
        if published:
            return {**self._finish(head), "recovered": True}
        try:
            pending = self.context.pending()
            retained = bool(pending and pending["id"] == event_id)
        except Exception:
            retained = None
        return self._block(head, {
            "code": "interrupted", "message": f"Attempt {head['attempt']} for Context event {event_id} stopped before a "
            "verified publication and its effect is uncertain; retry the same event or discard it",
            "retryable": True, "draft_retained": retained})

    def _discard(self, head):
        event_id, outcome = head["context_event_id"], "no_event"
        try:
            if event_id is not None:
                prior = self._prior(head, event_id, self.context.snapshot(), self.context.pending())
                if prior == "published":
                    return {**self._finish(head), "discard": "rejected"}
                if prior == "pending":
                    self.pipeline.discard(event_id)
                outcome = {"pending": "draft_discarded", "collision": "foreign_event_id", "absent": "no_draft"}[prior]
        except Exception as error:
            if writer_busy(error):
                return {"status": "busy", "reason": "context_busy", "input_id": head["id"]}
            problem = describe(error)
            self._write(transitions.record_discard_failure, input_id=head["id"], error=problem)
            return {"status": "discard_failed", "input_id": head["id"], "error": problem}
        self._write(transitions.record_discarded, input_id=head["id"], outcomes=self.outcomes,
                    result={"context_event_id": event_id, "context": outcome, "mechanical": True})
        return {"status": "discarded", "input_id": head["id"], "context": outcome}

    def diagnostics(self) -> dict:
        head = self._read(transitions.head)
        return {"driver_id": self.driver_id, "coordinator_ready": self.coordinator() is not None,
                "head": head and {name: head[name] for name in ("id", "input_kind", "operation", "state", "attempt",
                                                                "context_event_id", "error")},
                "last": self.last}
