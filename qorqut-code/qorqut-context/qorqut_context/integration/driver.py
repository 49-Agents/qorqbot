"""The restart-safe, ordered driver of the one Context input queue (P4B).

Operations owns the queue rows, the explicit retry/discard controls and every state transition; Context owns draft and
publication. This driver sits between them for GENERAL source inputs and accepted Action revisions alike and never
reinterprets either:

* It reads exactly what the queue froze: the stored payload bytes and metadata, the recorded submitter, the namespace and,
  for an Action, the revision's frozen tags, pointers, text and revision reference. It never rereads today's Action or
  upload. An edit or removal is submitted as such; a missing prior add is a blocked input, never an inferred add.
* Controlled ``record_context`` evidence ``{scope, provenance}`` is derived from the stored input, never from a tag or from
  public text. For an Action it is the revision's own scope and provenance; for a GENERAL source it is the input's
  namespace with the queue's own facts (input id, submitter, queue time). An Action's frozen ``action_metadata`` is not
  part of it: it is submitted as ``private_context``, which only the interpreting model receives and nothing publishes.
  A row an early version queued with that metadata inside ``provenance`` would publish it, so it is refused before
  an attempt. So is a row whose Action has a later revision in a published digest: its old text would become current again.
* The source is bound to the input's scope (``context_filing``) in the transaction that starts the attempt, before any
  Context work. A source of another scope, or one nobody owns, blocks the input with an ownership error; that refused
  attempt is recorded in the same transaction and never reaches Context or a model.
* The exact event ID is saved with the attempt before Git or a model is touched. Context, Git and model work happen outside
  any SQLite transaction.
* A published event is looked up by its exact ID before any runner call. It is verified against the frozen input (mode,
  source, operation, submitter, bytes or Action fields, record context, commit and an explicit handoff disposition) and only
  then recorded once. A published event is never discarded, rerun or blocked.
* Failures of SQLite recording leave the input ``processing`` with the publication intact: the next ``recover`` or
  ``process_next`` records it mechanically, with no second model call.
* The coordinator is the host's configured coordinator agent (any runtime). Without one no attempt starts and no model runs
  (``not_ready``); if it disappears after publication the exact publication stays pending for recovery and nothing is
  retried or fabricated. Only a committed, nonempty handoff note produces the queue's normal deduplicated notice.

``process_next`` advances the queue by one step and ``recover`` is mechanical startup reconciliation; both return a ``status``
mapping and neither starts a process, a native agent or a runner of its own: all model work is the supplied ``Pipeline``'s
existing runner. ``ContextDriverLoop`` (``loop.py``) supplies bounded start/stop around them.

* Order (``transitions.order``): an interrupted processing input is reconciled first, then a requested discard, then the
  oldest blocked input with a pending retry, then the next input in queue order. One input is processing at a time.
* Automatic retry: a failure whose stored error is ``retryable`` (a propagation failure such as a model error, a dropped
  connection or a time limit; a storage or unexpected error; an interrupted attempt) is retried by the driver itself, at
  most ``len(retry_delays)`` times per input, each after its wait (``AUTOMATIC_RETRY_DELAYS``: 1, 5 and 15 minutes). The
  plan is stored with the blocked input's error (``automatic_retry {retry, of, due_at}``), so it survives a restart; when it
  is due the driver records its own pending retry control (requested by the driver principal, ``request_evidence.automatic``)
  and the attempt starts exactly as after an explicit ``context_queue_retry``. While the input waits, every later input waits
  with it and no notice is sent.
* Later automatic retries: once those are used up the input steps aside and the driver keeps retrying it
  (``LATER_RETRY_DELAYS``: every hour for a day, then once a day until it publishes or is discarded), because a usage limit
  or an outage outlasts the first ones. Such a plan carries ``aside: true`` and holds nothing but its own source. The
  coordinator's ``context.input_blocked`` notice goes out once, when the day is over; after that also for each explicit retry
  that fails. An input that publishes after such a notice sends ``context.input_unblocked``. A refusal (Context's validation
  of the input, an ownership refusal, a graph-edit refusal, a published event that is not this input) is never retried
  automatically.
* Step aside: a blocked input whose first automatic retries are used up, or that has none (a refusal, whose notice goes out
  at once), stays blocked but no longer holds the queue: later inputs go on, except an input for the same source (the same
  Context path for a GENERAL input, the same Action for an Action input), which waits behind every earlier unfinished input
  of that source. An explicit retry of a stepped-aside input runs next. Context keeps one
  unpublished draft at a time, so a draft a blocked input left behind is discarded mechanically before another input
  begins; the retry stages it again from the frozen input.

* A controlled deterministic graph edit (``context_graph_edits``, see ``graph_edit.py``) is a GENERAL input bound by its companion
  row, found by input ID and never by path or JSON shape. Before any fresh execution or explicit retry the driver rechecks, through
  the typed ``graph_authority`` port, that nothing the plan depends on changed since its base, that the frozen targets still hold
  and that the *original caller's* current registration still allows it (the driver's system identity is never that permission);
  a refusal blocks the input with the reason and starts no attempt, except ``stale_base``, which no retry can clear: that input is
  discarded at once through the queue's discard transition, with a notice to the coordinator and the original caller. The edit
  runs on the published head as ``graph_edit.plan_on(stored plan, attribution, revision)`` (``execution_plan``), rebuilt the same
  way from the base an existing event was staged on. If the exact event is already published or pending, that real result is
  reconciled first whatever the caller's authority now is. The edit
  runs through ``Context.begin_edit``/``Pipeline.submit_edit`` with that plan, original submitter, reserved event ID and
  controlled record context; it never reaches a model, a runner or a usage receipt, and a collision or mismatch of the reserved
  ID blocks instead of reallocating.

Terminal outcomes are required, not optional. Every transition that makes an input ``published`` or ``discarded`` receives the
supplied ``outcomes`` contribution (``context_filing.FilingOutcomes``), so a filing's stable completion receipt is recorded in
that same transaction. Before every step, under the driver lock and without any Context or model work, the driver also
closes the mechanical gaps that remain (``reconcile``): receipts of final bound inputs that have none, receipts whose bound
job or frozen definition can no longer apply them, and unfinished inputs whose registered job was cancelled (through the
queue's own discard mechanism, with the job's state and error as evidence, which a pending discard keeps through its
resolution; a retry still pending for such an input is rejected with that evidence instead of starting another attempt).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets
import string

from qorqut_context import Conflict, ContextError, Pipeline, PropagationError, graph_edits as library
from qorqut_context import input_modes as modes
from qorqut_context.integration import filing as context_filing
from qorqut_context.integration import graph_edits as context_graph_edits
from qorqut_context.integration.action_digest import newer_revision_filed
from qorqut_context.integration.filing import completion
from qorqut_context.integration.graph_edits.graph_edit import GraphEditRefused, MergeConflict, plan_on
from qorqut_context.integration.queue import transitions
from qorqut_context.integration.queue.queue import ACTION_METADATA
from qorqut_context.integration.queue.outcomes import require_outcomes
from qorqut_operations.contracts import DomainError
from qorqut_system import locks

LOCK_NAME = "context-queue-driver.lock"
_EVENT_ID = re.compile(r"[a-z0-9]{5}")
_WRITER_BUSY = "Another writer/query is using this shared context"     # Context's transient lock conflict
_ALPHABET = string.ascii_lowercase + string.digits
# The waits, in seconds, before the driver's own automatic retries of a retryable failure: one entry per retry.
AUTOMATIC_RETRY_DELAYS = (60, 300, 900)
# The waits after those, once the input has stepped aside. The last one repeats for as long as the input keeps failing, and
# the coordinator is told when it is first reached: here after a day of hourly retries, then once a day.
LATER_RETRY_DELAYS = (3600,) * 24 + (86400,)


class NotReady(Exception):
    """The registered coordinator cannot receive the notice a transition requires. Never a Context failure."""


def _random_event_id() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(5))


def writer_busy(error: BaseException) -> bool:
    """A transient Context writer/query lock conflict, which is not a failure of the input."""
    return isinstance(error, Conflict) and _WRITER_BUSY in str(error)


def retryable(error: BaseException, *, deterministic: bool = False) -> bool:
    """Whether the same input can succeed when it is simply run again, which makes it eligible for automatic retries.

    A propagation failure (the model run, its connection or its time limit) and a storage or unexpected error can; a
    refusal cannot: Context's own validation of the input (its size, a missing prior source, an identical edit, a stale
    revision, an ID conflict) and a graph-edit refusal give the same answer every time. A deterministic graph edit has no
    model, so its propagation failure is not retried either."""
    if isinstance(error, GraphEditRefused):
        return False
    if isinstance(error, PropagationError):
        return not deterministic
    return not isinstance(error, ContextError)


def describe(error: BaseException, *, deterministic: bool = False) -> dict:
    """A concise, storable description of a failure. The private diagnostics path of a propagation attempt stays in the
    Context runtime; the queue keeps only that diagnostics exist."""
    if isinstance(error, GraphEditRefused):
        return {"code": error.code, "type": "GraphEditRefused", "message": str(error), "retryable": False, "phase": error.phase}
    code = ("propagation_failed" if isinstance(error, PropagationError)
            else "context_conflict" if isinstance(error, Conflict)
            else "context_error" if isinstance(error, ContextError)
            else "storage_error" if isinstance(error, OSError) else "unexpected_error")
    result = {"code": code, "type": type(error).__name__, "message": str(error) or type(error).__name__,
              "retryable": retryable(error, deterministic=deterministic)}
    if isinstance(error, PropagationError):
        result["phase"] = error.phase
        result["diagnostics_retained"] = bool(error.diagnostics)
    return result


def record_context_of(row: dict) -> dict:
    """The controlled ``{scope, provenance}`` of a stored queue input; a pure function of the frozen row.

    An Action input carries its revision's scope and provenance in its payload. A GENERAL input has only the facts the queue
    itself recorded, so those are its provenance; its caller-supplied metadata (including ``origin_ref``) stays in the
    source metadata as evidence and is not copied into controlled evidence."""
    if row["input_kind"] == "action":
        return {"scope": row["payload"]["scope"], "provenance": row["payload"]["provenance"]}
    provenance = {"input_id": row["id"], "submitted_by": row["submitted_by"], "queued_at": row["created_at"]}
    if row.get("edit") is not None:
        # A graph edit also carries its immutable original attribution: who asked, in which role and namespace.
        provenance["attribution"] = row["edit"]["attribution"]
    return {"scope": row["scope"], "provenance": provenance}


def submission_of(row: dict, event_id: str) -> tuple[tuple, dict]:
    """The exact positional and keyword arguments of the frozen input for ``Context.begin*`` / ``Pipeline.submit*``."""
    payload, evidence = row["payload"], record_context_of(row)
    if row.get("edit") is not None:
        return (edit_plan(row),), {"submitted_by": payload["submitted_by"], "event_id": event_id, "record_context": evidence}
    if row["input_kind"] == "action":
        # An input queued before Action metadata existed has none and submits exactly as it always did.
        private = ({"private_context": {ACTION_METADATA: payload[ACTION_METADATA]}} if ACTION_METADATA in payload else {})
        return (payload["operation"], payload["action_ref"]), {
            "text": payload.get("text"), "revision_ref": payload["revision_ref"], "related_objects": payload["related_objects"],
            "tags": payload["tags"], "submitted_by": payload["submitted_by"], "event_id": event_id, "record_context": evidence,
            **private}
    content = payload["content"]
    return (payload["operation"], payload["path"]), {
        "content": None if content is None else content.encode("utf-8"), "metadata": payload["metadata"],
        "submitted_by": payload["submitted_by"], "event_id": event_id, "record_context": evidence}


def edit_plan(row: dict) -> dict:
    """The plan a bound graph-edit input runs: its frozen normalized plan, checked against the exact stored source bytes, on
    the revision the driver runs it on.

    The library normalizes the plan once more and its canonical encoding must be the stored payload content and the digest
    the binding names. What is dispatched is ``row['edit']['execution_plan']`` when the driver has built it (the plan the gate
    checked on the head, or the one rebuilt for the base an existing event of this edit was staged on); without one it is the
    frozen plan."""
    binding = row["edit"]
    plan = library.normalize(binding["plan"])
    content = library.canonical(plan)
    if content != binding["content"].encode("utf-8") or hashlib.sha256(content).hexdigest() != binding["plan_digest"]:
        raise ContextError("The stored graph-edit plan is not its frozen canonical source")
    return binding.get("execution_plan") or plan


class ContextQueueDriver:
    """Drive queued Context inputs through the Context ``Pipeline`` in queue order, restart-safely.

    ``driver_id`` is the active registered ``system`` principal the queue's transitions require. ``pipeline`` carries the
    only model runner this driver ever uses. ``outcomes`` is the required terminal-outcome contribution and ``programs`` the
    registered program catalog the mechanical completion check reads. ``coordinator`` is the required host callback
    ``coordinator(uow) -> principal ID | None`` that resolves the configured coordinator from the registration inside the
    read snapshot of every lookup (never cached). ``graph_authority`` is the typed port
    (``graph_edit.GraphEditAuthority``) that rechecks a controlled graph edit against the original caller's current authority;
    without it a graph-edit input is refused rather than run, and ordinary inputs are unaffected. ``id_source`` exists for
    deterministic collision checks. ``retry_delays`` are the waits in seconds before each automatic retry of a retryable
    failure while it holds the queue (its length is how many there are), ``later_retry_delays`` the waits once it has stepped
    aside (the last repeats; empty means none) and ``clock`` the aware-UTC ``datetime`` source they are measured with."""

    def __init__(self, database, context, pipeline: Pipeline, *, driver_id: str, outcomes, programs, coordinator,
                 graph_authority=None, id_source=None, retry_delays=AUTOMATIC_RETRY_DELAYS,
                 later_retry_delays=LATER_RETRY_DELAYS, clock=None):
        if pipeline.context is not context:
            raise ValueError("The pipeline must belong to the supplied Context")
        if not isinstance(driver_id, str) or not driver_id:
            raise ValueError("The Context queue driver needs the backend system principal ID")
        self.outcomes = require_outcomes(outcomes)
        if not callable(getattr(programs, "get", None)):
            raise ValueError("The Context queue driver needs the registered program catalog to check pending completions")
        if not callable(coordinator):
            raise ValueError("The Context queue driver needs the coordinator lookup coordinator(uow)")
        self.programs, self.graph_authority, self._coordinator = programs, graph_authority, coordinator
        self.database, self.context, self.pipeline, self.driver_id = database, context, pipeline, driver_id
        self._new_event_id = id_source or _random_event_id
        delays, later = tuple(retry_delays), tuple(later_retry_delays)
        if any(isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay < 0 for delay in delays + later):
            raise ValueError("Automatic retry delays are non-negative numbers of seconds")
        self.retry_delays, self.later_retry_delays, self._clock = delays, later, clock or (lambda: datetime.now(timezone.utc))
        self.last: dict | None = None

    # ------------------------------------------------------------------ operational reads and writes

    def _read(self, function, **arguments):
        with self.database.read() as uow:
            return function(uow, driver_id=self.driver_id, **arguments)

    def _write(self, function, **arguments):
        with self.database.transaction(operation="context_queue_driver_write") as uow:
            return function(uow, driver_id=self.driver_id, **arguments)

    def coordinator(self) -> str | None:
        """The configured coordinator's identity if it can receive notices now, resolved from the registration each time."""
        with self.database.read() as uow:
            return self._coordinator(uow)

    def _attach(self, row: dict) -> dict:
        """Bind a queue input to its graph-edit companion by input ID (never by path or JSON shape), or mark it ordinary.

        ``row['edit']`` is the verified binding or None; ``row['edit_error']`` records a broken binding (a reserved path with no
        or a mismatched companion), which refuses the input instead of treating it as ordinary text. The graph-edit storage is a
        required part of the composed schema: a database without it raises the composition error here, before any Context or
        model work, and is never read as a queue of ordinary inputs."""
        row["edit"], row["edit_error"] = None, None
        try:
            with self.database.read() as uow:
                row["edit"] = context_graph_edits.load(uow, row["id"])
        except DomainError as error:
            if error.code not in context_graph_edits.BINDING_ERRORS:
                raise
            row["edit_error"] = {"code": error.code, "message": error.message}
        return row

    def _reserved_ids(self) -> set:
        """Context event IDs graph edits have reserved: ordinary allocation never uses them."""
        with self.database.read() as uow:
            return context_graph_edits.reserved_event_ids(uow)

    # ------------------------------------------------------------------ the public steps

    @contextmanager
    def _driver_lock(self):
        """One driver per Context across processes; yields False when another holds it."""
        runtime = self.context.runtime
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = locks.open_lock(runtime, LOCK_NAME)
        try:
            try:
                handle.acquire(exclusive=True, wait=False)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                handle.release()
        finally:
            handle.close()

    def process_next(self) -> dict:
        """Advance the oldest unfinished input by one step, never holding a database transaction over Context.

        ``status`` is one of ``idle``, ``busy`` (another process holds the driver, Context reports a transient writer
        conflict, or a Context draft that is no blocked input's is pending: no attempt or failure is invented), ``waiting``
        (a blocked input waits for its automatic retry, due at ``due_at``; later inputs wait with it), ``blocked``
        (nothing can go forward: every unfinished input is blocked with no retry, or waits behind one for its source),
        ``not_ready`` (no eligible coordinator: nothing started, or a publication awaits recording), ``published``,
        ``input_blocked`` (with ``automatic_retry`` when one is planned), ``unrecorded`` (published, SQLite recording
        failed; recovery records it), ``discarded`` or ``discard_failed``."""
        return self._remember(self._step(attempt=True))

    def recover(self) -> dict:
        """Mechanical startup reconciliation: record a published exact input, block an interrupted unpublished attempt (an
        interruption is retryable, so an automatic retry is planned while any is left; otherwise it waits for an explicit
        retry or discard), finish a requested discard. It never starts a model run or a new attempt."""
        return self._remember(self._step(attempt=False))

    def _remember(self, result: dict) -> dict:
        self.last = result
        return result

    def _step(self, *, attempt: bool) -> dict:
        with self._driver_lock() as held:
            if not held:
                return {"status": "busy", "reason": "driver_locked"}
            self.reconcile()
            now = self._read(transitions.order)
            if now["processing"] is not None:
                # The lock proves no live driver owns it: an earlier driver was interrupted.
                return self._reconcile_interrupted(self._input(now["processing"]["id"]))
            if now["discard"] is not None:
                return self._complete_discard(self._input(now["discard"]["id"]))
            chosen = now["retry"] or self._due_aside(now, attempt) or now["next"]
            if chosen is None:
                if now["blocked"]:
                    first = now["blocked"][0]
                    return {"status": "blocked", "input_id": first["id"], "attempt": first["attempt"],
                            "blocked": len(now["blocked"])}
                return {"status": "idle"}
            planned = transitions.automatic_retry(chosen) if chosen is not now["retry"] else None
            if planned is not None:
                at = self._now()
                if not attempt or planned["due_at"] > at:
                    return {"status": "waiting", "input_id": chosen["id"], "attempt": chosen["attempt"], **planned}
                self._write(transitions.request_automatic_retry, input_id=chosen["id"], at=at)
            elif not attempt:
                return {"status": "unchanged", "input_id": chosen["id"], "state": chosen["state"]}
            return self._run_attempt(self._input(chosen["id"]))

    def _input(self, input_id: str) -> dict:
        return self._attach(self._read(transitions.get, input_id=input_id))

    def _now(self) -> str:
        return self._clock().astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def _due_aside(self, now: dict, attempt: bool) -> dict | None:
        """The oldest stepped-aside input whose later automatic retry is due. It goes before the next queued input, but never
        between an input that holds the queue and that input's own retry."""
        if not attempt or (now["next"] is not None and transitions.automatic_retry(now["next"]) is not None):
            return None
        at = self._now()
        return next((row for row in now["aside"] if transitions.automatic_retry(row)["due_at"] <= at), None)

    def _automatic_retry(self, row: dict, problem: dict) -> tuple[dict | None, bool]:
        """The next automatic retry of a retryable failure, and whether the coordinator is told of this failure: every
        automatic retry the input ever had counts (the driver's own retry controls), whatever explicit retries came between.

        The first ones (``retry_delays``) hold the queue; the later ones (``later_retry_delays``, ``aside``) do not, and their
        last wait repeats. The coordinator is told when nothing is planned, when that last wait is first reached, and from
        then on when an explicit retry failed: its requester waits for the outcome."""
        if problem.get("retryable") is not True:
            return None, True
        used = sum(1 for control in row["controls"] if control["intent"] == "retry"
                   and control["requested_by"] == self.driver_id and control["status"] != "rejected")
        first, later = self.retry_delays, self.later_retry_delays
        if used < len(first):
            delay, planned, tell = first[used], {"retry": used + 1, "of": len(first)}, False
        elif later:
            past = used - len(first) - (len(later) - 1)      # how many automatic retries came after the coordinator was told
            asked = bool(row["controls"]) and row["controls"][-1]["requested_by"] != self.driver_id
            delay, planned, tell = later[min(used - len(first), len(later) - 1)], {"retry": used + 1, "aside": True}, (
                past == 0 or past > 0 and asked)
        else:
            return None, True
        due = self._clock().astimezone(timezone.utc) + timedelta(seconds=delay)
        return {**planned, "due_at": due.isoformat(timespec="microseconds").replace("+00:00", "Z")}, tell

    def reconcile(self) -> dict:
        """Mechanical completion reconciliation: one write unit per step and one per receipt it checks, no Context, Git,
        model or provider work.

        It records the receipt of every final bound input that has none, marks a receipt whose bound job was cancelled or
        whose frozen definition is no longer registered as a visible conflict, and discards the unfinished input of a
        cancelled job through the queue's discard control (rejecting any retry still pending for it, so no new attempt starts).
        A published or processing input is never touched by the last. The three steps run in that order, each in its own
        write unit, and every receipt the last one checks runs in its own write unit too: the writer is free between them and
        a failure leaves the steps and the receipts before it committed, where the one unit this replaced wrote all or none."""
        with self.database.transaction(operation="context_queue_driver_reconcile.missing") as uow:
            recorded = context_filing.outcomes.record_missing(uow, driver_id=self.driver_id)
        with self.database.transaction(operation="context_queue_driver_reconcile.stopped") as uow:
            stopped = completion.reconcile_stopped(uow, driver_id=self.driver_id, outcomes=self.outcomes)
        with self.database.read() as uow:
            pending = completion.unapplied(uow)
        conflicts = []
        for receipt_id in pending:
            with self.database.transaction(operation="context_queue_driver_reconcile.verify") as uow:
                conflicts.extend(completion.verify_pending(uow, driver_id=self.driver_id, programs=self.programs,
                                                           receipt_id=receipt_id))
        return {"recorded": len(recorded), "discarded_for_cancelled_job": len(stopped), "conflicts": len(conflicts)}

    # ------------------------------------------------------------------ one attempt

    def _run_attempt(self, head: dict) -> dict:
        coordinator = self.coordinator()
        if coordinator is None:
            return {"status": "not_ready", "reason": "no_coordinator", "input_id": head["id"]}
        persisted = self._read(transitions.used_event_ids) | self._reserved_ids()
        aside = self._clear_stepped_aside(head)
        if aside is not None:
            return aside
        pending = None
        try:
            snapshot, pending = self.context.snapshot(), self.context.pending()
            self._refuse_broken_edit(head)
            event_id = self._event_id_for(head, persisted, snapshot, pending)
            self._refuse_old_action(head, event_id, snapshot)
            exists = self._source_exists(head, snapshot)
            self._gate_edit(head, event_id, snapshot, pending)
        except Exception as error:
            if writer_busy(error):
                return {"status": "busy", "reason": "context_busy", "input_id": head["id"]}   # no attempt is invented
            if self._unretryable(head, error, pending):
                return self._discard_refused(head, {**describe(error), "phase": "preflight"}, coordinator)
            return self._refuse(head, {**describe(error), "phase": "preflight"}, coordinator)
        started, refusal = self._start(head, event_id, exists, coordinator)
        if refusal is not None:
            return refusal
        started["edit"], started["edit_error"] = head["edit"], head["edit_error"]
        try:
            receipt = self._submit(started, event_id)
        except Exception as error:
            return self._after_failure(started, error)
        return self._finish(started, receipt)

    def _clear_stepped_aside(self, head: dict) -> dict | None:
        """Context holds one unpublished draft at a time. Before another input begins, the draft a blocked input left behind
        is discarded mechanically (that input stays blocked with its event ID and history; its later retry stages it again
        from the frozen input). A draft that is no blocked input's (another writer's, or anything unknown) is never
        touched, and neither is this input's own: nothing is started or blocked and the step reports ``busy``. Returns that
        result, or None when this input may go on."""
        own = {head["context_event_id"], (head.get("edit") or {}).get("reserved_event_id")} - {None}
        try:
            pending = self.context.pending()
            if pending is None or pending["id"] in own:
                return None
            with self.database.read() as uow:
                owner = uow.connection.execute("SELECT state FROM context_inputs WHERE context_event_id=?",
                                               (pending["id"],)).fetchone()
            if owner is None or owner["state"] != "blocked":
                return {"status": "busy", "reason": "context_draft_pending", "input_id": head["id"],
                        "pending_event_id": pending["id"]}
            self.pipeline.discard(pending["id"])
        except Exception as error:
            return {"status": "busy", "reason": "context_busy" if writer_busy(error) else "context_draft_discard_failed",
                    "input_id": head["id"], "error": describe(error)}
        return None

    def _start(self, head: dict, event_id: str, exists: bool, coordinator: str) -> tuple[dict | None, dict | None]:
        """Bind the source to the input's scope and start the attempt with its reserved event ID: one transaction, so a
        refusal leaves nothing half-started. An ownership refusal binds nothing and starts nothing: it is recorded as the
        queue's preflight failure (no event ID is allocated for it) and returned instead of a started attempt."""
        with self.database.transaction(operation="context_queue_driver_start") as uow:
            try:
                context_filing.reserve_source(uow, driver_id=self.driver_id, input_id=head["id"], exists=exists)
            except DomainError as refused:
                if refused.code not in (context_filing.SCOPE_CONFLICT, context_filing.UNBOUND):
                    raise
                problem = {"code": refused.code, "message": refused.message, "phase": "ownership", "retryable": False}
                blocked = transitions.record_preflight_failure(uow, driver_id=self.driver_id, input_id=head["id"], error=problem,
                                                               ordubashy_id=coordinator)
                return None, {"status": "input_blocked", "input_id": head["id"], "attempt": blocked["attempt"],
                              "context_event_id": blocked["context_event_id"], "error": problem}
            return transitions.start_attempt(uow, driver_id=self.driver_id, input_id=head["id"], context_event_id=event_id), None

    def _source_exists(self, row: dict, snapshot) -> bool:
        payload = row["payload"]
        return payload["action_ref"] in snapshot.actions if row["input_kind"] == "action" else payload["path"] in snapshot.files

    def _refuse_broken_edit(self, head: dict) -> None:
        if head.get("edit_error") is not None:
            raise GraphEditRefused(head["edit_error"]["code"], head["edit_error"]["message"], "integrity")

    def _refuse_old_action(self, head: dict, event_id: str, snapshot) -> None:
        """Refuse an old Action row that must not be filed any more: its model-only metadata lies in its provenance, which is
        published, or a published digest already carries a later revision of the Action, whose text this row would replace.
        The row is frozen, so no retry helps: it stays blocked until it is discarded. Digests are published by this same
        driver, one input at a time under its lock, so none appears between this check and the filing. An event that is
        already published is recorded as usual."""
        if head["input_kind"] != "action" or event_id in snapshot.events:
            return
        if ACTION_METADATA in (head["payload"].get("provenance") or {}):
            raise ContextError("An older version queued this Action with private evidence in the part that is published, so it "
                               "is not filed. A retry does not help; this entry can be discarded")
        with self.database.read() as uow:
            newer = newer_revision_filed(uow, head["item_id"], head["revision"])
        if newer:
            raise ContextError("A newer version of this Action is already filed, so this older one is not. A retry does not "
                               "help; this entry can be discarded")

    def _gate_edit(self, head: dict, event_id: str, snapshot, pending) -> None:
        """The gate before a fresh execution or explicit retry of a graph edit, once its event ID is known.

        If the exact event is already published, that real result is reconciled first (the library's exact-submission check has just
        verified it, and the result is verified again before it is recorded) whatever authority the caller holds now and whether or
        not the authority port is available: reporting an existing effect is not authorizing a new one. Otherwise missing wiring
        refuses the edit, and the typed port rechecks plan, base, frozen targets and the original caller's current registration;
        a refusal blocks the input."""
        if head.get("edit") is None:
            return
        if self._prior_event(head, event_id, snapshot, pending) == "published":
            return
        if self.graph_authority is None:
            raise GraphEditRefused("authority_unwired", "Graph-edit authority is not wired into the Context driver, so this "
                                   "edit cannot run", "authority")
        with self.database.read() as uow:
            head["edit"]["execution_plan"] = self.graph_authority.recheck(uow, head["edit"], snapshot)

    def _event_id_for(self, head: dict, persisted: set[str], snapshot, pending) -> str:
        edit = head.get("edit")
        if edit is not None:
            # A graph edit has exactly its reserved ID, assigned at its first attempt. Nothing is reallocated: a collision
            # (the ID is used by something that is not this edit) or a mismatch blocks the input.
            reserved = edit["reserved_event_id"]
            if head["context_event_id"] not in (None, reserved):
                raise Conflict("The input's Context event ID is not the one reserved for this graph edit")
            if self._prior_event(head, reserved, snapshot, pending) == "collision":
                raise Conflict("The Context event ID reserved for this graph edit is used by something that is not this edit; "
                               "discard it and submit a newly reviewed plan")
            return reserved
        existing = head["context_event_id"]
        if existing is not None and self._prior_event(head, existing, snapshot, pending) != "collision":
            return existing
        return self._unused_event_id(persisted | set(snapshot.used_ids) | set(pending["reserved_ids"] if pending else ()))

    def _unused_event_id(self, reserved: set[str]) -> str:
        for _ in range(1024):
            candidate = self._new_event_id()
            if _EVENT_ID.fullmatch(candidate) and candidate not in reserved:
                return candidate
        raise Conflict("Could not allocate an unused five-character Context event ID")

    def _prior_event(self, head: dict, event_id: str, snapshot, pending) -> str:
        """Classify a persisted event ID without a model run: ``published``, ``pending`` (ours), ``absent`` or ``collision``
        (the ID is used by something that is not this exact input). An existing event of a graph edit is compared on the base it
        was staged on."""
        if event_id in snapshot.events or (pending and pending["id"] == event_id):
            if head.get("edit") is not None:
                existing = snapshot.events.get(event_id) or pending
                try:
                    self._rebuild(head, existing["base_revision"], snapshot)
                except (ContextError, MergeConflict):
                    return "collision"
            try:
                self._begin(head, event_id)         # Context verifies the exact digest of an existing event
            except Conflict as error:
                if writer_busy(error):
                    raise
                return "collision"
            return "published" if event_id in snapshot.events else "pending"
        return "collision" if event_id in snapshot.used_ids else "absent"

    def _begin(self, row: dict, event_id: str):
        positional, keywords = submission_of(row, event_id)
        begin = (self.context.begin_edit if row.get("edit") is not None else
                 self.context.begin_action if row["input_kind"] == "action" else self.context.begin)
        return begin(*positional, source_bytes=self.pipeline.config.source_bytes, **keywords)

    def _submit(self, row: dict, event_id: str) -> dict:
        """The exact stored input through the Pipeline: the only place a model can run."""
        positional, keywords = submission_of(row, event_id)
        submit = (self.pipeline.submit_edit if row.get("edit") is not None else
                  self.pipeline.submit_action if row["input_kind"] == "action" else self.pipeline.submit)
        return submit(*positional, **keywords)

    # ------------------------------------------------------------------ outcomes

    def _rebuild(self, row: dict, base: str, snapshot) -> None:
        """Set the plan a graph edit runs on ``base``, the base an existing event of it was staged on: its own base or a later
        published revision, rebuilt exactly as the gate built it (``plan_on``)."""
        edit = row["edit"]
        if base != edit["expected_revision"]:
            self.context.git.run("merge-base", "--is-ancestor", edit["expected_revision"], base)
        edit["execution_plan"] = plan_on(edit_plan({"edit": {**edit, "execution_plan": None}}), edit["attribution"], base, snapshot)

    def _published(self, event_id: str):
        """The published ``(event, commit)`` of an exact event ID, or None. A pure lookup: no runner, no staging."""
        snapshot = self.context.snapshot()
        event = snapshot.events.get(event_id)
        return None if event is None else (event, snapshot.event_commits[event_id])

    def _verified(self, row: dict, event_id: str):
        """The published event and commit if, and only if, they are exactly this frozen input."""
        snapshot = self.context.snapshot()
        event = snapshot.events.get(event_id)
        if event is None:
            raise Conflict("The Context event is not published")
        commit = snapshot.event_commits[event_id]
        if row.get("edit") is not None:
            # A graph edit is compared as the plan rebuilt for the base it published on: its own base or a later head.
            try:
                self._rebuild(row, event["base_revision"], snapshot)
            except (ContextError, MergeConflict):
                raise Conflict("The published Context event is not this exact input") from None
        self._begin(row, event_id)                  # Context's own exact submission-digest check (text, tags, evidence)
        payload, limit = row["payload"], self.pipeline.config.source_bytes
        if row.get("edit") is not None:
            matches = self._edit_matches(row, event)
        elif row["input_kind"] == "action":
            action = event.get("action") or {}
            matches = (event.get("input_mode") == modes.ACTION and action.get("action_ref") == payload["action_ref"]
                       and action.get("revision_ref") == payload["revision_ref"]
                       and action.get("tags") == modes.tag_snapshots(payload["tags"])
                       and action.get("pointers") == modes.pointers(payload["related_objects"]))
        else:
            content = payload["content"]
            digest = None if content is None else hashlib.sha256(content.encode("utf-8")).hexdigest()
            source = event.get("source") or {}
            metadata = payload["metadata"] or {}
            matches = (event.get("input_mode") == modes.GENERAL and source.get("path") == payload["path"]
                       and event.get("input_digest") == digest
                       and all(source.get(name) == value for name, value in metadata.items()))
        if (not matches or event.get("operation") != payload["operation"] or event.get("submitted_by") != payload["submitted_by"]
                or event.get("record_context") != modes.record_context(record_context_of(row), limit)):
            raise Conflict("The published Context event is not this exact input")
        note = event.get("handoff_note")
        if (not isinstance(note, dict) or note.get("disposition") not in ("prepared", "empty")
                or not isinstance(note.get("text"), str) or (note["disposition"] == "prepared") != bool(note["text"])):
            raise Conflict("The published Context event has no explicit handoff disposition")
        if row.get("edit") is not None and note != library.HANDOFF:
            raise Conflict("A published graph edit carries the explicit empty handoff")
        return event, commit

    @staticmethod
    def _edit_matches(row: dict, event: dict) -> bool:
        """A published event is this graph edit only with its deterministic marker, plan digest, reserved path, fixed metadata,
        canonical source bytes and fixed base (the library has already checked the recorded changes against the plan)."""
        plan = edit_plan(row)
        source = event.get("source") or {}
        return (event.get("input_mode") == modes.GENERAL and event.get("operation") == "add"
                and event.get("execution") == library.marker(plan)
                and source.get("path") == library.source_path(event["id"]) == row["payload"]["path"]
                and {key: value for key, value in source.items() if key not in ("id", "path")} == library.METADATA
                and event.get("input_digest") == hashlib.sha256(library.canonical(plan)).hexdigest()
                and event.get("base_revision") == plan["expected_revision"])

    def _settle(self, event_id: str) -> None:
        """Mechanical Context completion of a published event whose pending record was left behind (checkout, index and
        cleanup). It never starts a model and never touches a pending record of any other event."""
        pending = self.context.pending()
        if pending is not None and pending["id"] == event_id:
            self.pipeline.recover()

    @staticmethod
    def _receipt(event_id: str, commit: str, receipt: dict | None) -> dict:
        """The bounded publication receipt kept with the input: no local runtime paths and no model transcript."""
        kept = ("source_id", "base_revision", "input_mode", "handoff_disposition", "action_ref", "association_count",
                "execution", "result_counts", "model", "recovered")
        return {"event_id": event_id, "published_commit": commit,
                **({name: receipt[name] for name in kept if name in receipt} if receipt else {"recovered": True})}

    def _finish(self, row: dict, receipt: dict | None) -> dict:
        """Verify the published event of a processing input and record it once."""
        event_id = row["context_event_id"]
        try:
            event, commit = self._verified(row, event_id)
            if receipt is not None and (receipt.get("event_id") != event_id or receipt.get("published_commit") != commit):
                raise Conflict("The Pipeline receipt does not match the published Context event")
        except Exception as error:
            if writer_busy(error):
                return {"status": "unrecorded", "reason": "context_busy", "input_id": row["id"], "context_event_id": event_id}
            if not isinstance(error, Conflict):
                return {"status": "unrecorded", "reason": "verification_unavailable", "input_id": row["id"],
                        "context_event_id": event_id, "error": describe(error)}
            return self._block(row, {"code": "event_conflict", "message": str(error), "retryable": False})
        note = {"disposition": event["handoff_note"]["disposition"], "text": event["handoff_note"]["text"]}
        coordinator = self.coordinator()
        pending = {"input_id": row["id"], "context_event_id": event_id, "published_commit": commit, "handoff_note": note}
        try:
            self._settle(event_id)
        except Exception as error:      # the publication is intact; the next step finishes Context's own cleanup first
            return {"status": "unrecorded", "reason": "busy" if writer_busy(error) else "context_settle_failed",
                    "error": describe(error), **pending}
        if coordinator is None and note["disposition"] == "prepared":
            return {"status": "not_ready", "reason": "no_coordinator", "pending_recovery": True, **pending}
        result = {"context_event_id": event_id, "published_commit": commit, "source_id": event["source"]["id"],
                  "base_revision": event["base_revision"], "input_mode": event["input_mode"],
                  **({"execution": event["execution"]} if "execution" in event else {}),
                  "receipt": self._receipt(event_id, commit, receipt)}
        try:
            self._write(transitions.record_published, input_id=row["id"], result=result, handoff_note=note,
                        ordubashy_id=coordinator or "", outcomes=self.outcomes)
        except DomainError as error:
            if error.code == "validation_error" and note["disposition"] == "prepared":
                return {"status": "not_ready", "reason": "coordinator_ineligible", "pending_recovery": True, **pending}
            return {"status": "unrecorded", "reason": error.code, "error": {"code": error.code, "message": error.message}, **pending}
        except Exception as error:      # SQLite could not complete: the publication stays intact for mechanical recovery
            return {"status": "unrecorded", "reason": "record_failed", "error": describe(error), **pending}
        return {"status": "published", **pending}

    def _after_failure(self, started: dict, error: Exception) -> dict:
        """A submit raised. Whether Context published is unknown until the exact event ID is looked up: a publication that
        exists is recorded, never blocked; a lookup that cannot read Context proves nothing, so the processing attempt and
        its reserved event stay as they are (no blocked notice, no new attempt) until a later step can read Context; only a
        successful lookup that finds nothing blocks the unpublished attempt: for an automatic retry while it is retryable
        and any is left, otherwise for an explicit retry or discard."""
        problem = describe(error, deterministic=started.get("edit") is not None)
        try:
            published = self._published(started["context_event_id"]) is not None
        except Exception as unreadable:
            return {"status": "unrecorded", "reason": "context_unavailable", "input_id": started["id"], "attempt": started["attempt"],
                    "context_event_id": started["context_event_id"], "error": problem, "lookup_error": describe(unreadable)}
        if published:
            return self._finish(started, None)
        return self._block(started, problem)

    def _block(self, row: dict, problem: dict) -> dict:
        problem = {**problem, "message": self._scrub(problem.get("message") or "Context attempt failed")}
        coordinator = self.coordinator()
        if coordinator is None:
            return {"status": "not_ready", "reason": "no_coordinator", "input_id": row["id"], "attempt": row["attempt"],
                    "context_event_id": row["context_event_id"], "error": problem}
        planned, tell = self._automatic_retry(row, problem)
        try:
            self._write(transitions.record_blocked, input_id=row["id"], error=problem, ordubashy_id=coordinator,
                        automatic_retry=planned, notify=tell)
        except DomainError as error:
            if error.code == "validation_error":
                return {"status": "not_ready", "reason": "coordinator_ineligible", "input_id": row["id"], "error": problem}
            raise
        return {"status": "input_blocked", "input_id": row["id"], "attempt": row["attempt"],
                "context_event_id": row["context_event_id"], "error": problem,
                **({"automatic_retry": planned} if planned else {})}

    def _refuse(self, head: dict, problem: dict, coordinator: str) -> dict:
        """Block the input because Context could not be checked before an attempt could safely start: the queue's preflight
        failure. It allocates no event ID (a first failure has none; a retry of an input that had one keeps it) and starts
        no Context work."""
        problem = {**problem, "message": self._scrub(problem.get("message") or "preflight failed")}
        planned, tell = self._automatic_retry(head, problem)
        blocked = self._write(transitions.record_preflight_failure, input_id=head["id"], error=problem, ordubashy_id=coordinator,
                              automatic_retry=planned, notify=tell)
        return {"status": "input_blocked", "input_id": head["id"], "attempt": blocked["attempt"],
                "context_event_id": blocked["context_event_id"], "error": problem,
                **({"automatic_retry": planned} if planned else {})}

    @staticmethod
    def _unretryable(head: dict, error: Exception, pending) -> bool:
        """A graph edit refused as ``stale_base`` with no draft of it in Context: what changed stays changed, so no retry can
        publish it and it is discarded instead of blocking every later input."""
        return (isinstance(error, GraphEditRefused) and error.code == "stale_base" and head.get("edit") is not None
                and not (pending and pending["id"] == head["edit"]["reserved_event_id"]))

    def _discard_refused(self, head: dict, problem: dict, coordinator: str) -> dict:
        """End an unretryable refusal at once through the queue's discard transition (``record_refusal_discarded``): the
        refused attempt, the driver's own discard request and the discarded input with its terminal outcome, in one
        transaction, with a notice to the coordinator and the original caller. No Context work exists to undo."""
        problem = {**problem, "message": self._scrub(problem.get("message") or "preflight refused"), "retryable": False}
        caller = head["edit"]["attribution"].get("principal_id")
        done = self._write(transitions.record_refusal_discarded, input_id=head["id"], error=problem, ordubashy_id=coordinator,
                           caller_id=caller if caller != coordinator else None, outcomes=self.outcomes)
        return {"status": "discarded", "input_id": head["id"], "attempt": done["attempt"], "reason": "refused",
                "context": "no_event" if done["context_event_id"] is None else "no_draft", "error": problem}

    def _scrub(self, message: str) -> str:
        for path in (self.context.runtime, self.context.root):
            message = message.replace(str(path), "[context]")
        return message

    # ------------------------------------------------------------------ recovery and discard

    def _reconcile_interrupted(self, head: dict) -> dict:
        """A processing input with no live driver. Never starts a model: record the exact publication or block (an
        interruption is retryable: re-running the same event is how it is resolved)."""
        event_id = head["context_event_id"]
        try:
            published = self._published(event_id)
        except Exception as error:      # Context cannot be read now: nothing is concluded about the attempt
            return {"status": "busy", "reason": "context_unavailable", "input_id": head["id"], "error": describe(error)}
        if published is not None:
            return {**self._finish(head, None), "recovered": True}
        try:
            pending = self.context.pending()
            retained = bool(pending and pending["id"] == event_id)
        except Exception:
            retained = None
        return self._block(head, {
            "code": "interrupted",
            "message": f"Attempt {head['attempt']} for Context event {event_id} stopped before a verified publication and its "
                       "effect is uncertain; retry the same event or discard it",
            "retryable": True, "draft_retained": retained})

    def _complete_discard(self, head: dict) -> dict:
        """Finish a requested discard mechanically. A published exact event is never discarded."""
        event_id = head["context_event_id"]
        if event_id is None:
            # Blocked before any Context event was allocated: there is no draft and Context is not touched.
            self._write(transitions.record_discarded, input_id=head["id"],
                        result={"context_event_id": None, "context": "no_event", "mechanical": True}, outcomes=self.outcomes)
            return {"status": "discarded", "input_id": head["id"], "context": "no_event"}
        try:
            snapshot, pending = self.context.snapshot(), self.context.pending()
            kind = self._prior_event(head, event_id, snapshot, pending)
            if kind == "published":
                # Published Context is never rewritten; the request closes as published (or stays pending recovery).
                return {**self._finish(head, None), "discard": "rejected"}
            if kind == "pending":
                self.pipeline.discard(event_id)
                outcome = "draft_discarded"
            elif kind == "collision":
                outcome = "foreign_event_id"        # the ID belongs to something that is not this input: none of ours exists
            else:
                outcome = "no_draft"
        except Exception as error:
            problem = describe(error)
            if writer_busy(error):
                return {"status": "busy", "reason": "context_busy", "input_id": head["id"]}
            self._write(transitions.record_discard_failure, input_id=head["id"], error=problem)
            return {"status": "discard_failed", "input_id": head["id"], "error": problem}
        self._write(transitions.record_discarded, input_id=head["id"],
                    result={"context_event_id": event_id, "context": outcome, "mechanical": True}, outcomes=self.outcomes)
        return {"status": "discarded", "input_id": head["id"], "context": outcome}

    # ------------------------------------------------------------------ diagnostics

    def diagnostics(self) -> dict:
        """A bounded, side-effect-free view for the host: head, coordinator readiness and the last step's outcome."""
        head = self._read(transitions.head)
        return {"driver_id": self.driver_id, "coordinator_ready": self.coordinator() is not None,
                "head": None if head is None else {key: head[key] for key in
                                                    ("id", "input_kind", "operation", "state", "attempt", "context_event_id", "error")},
                "last": self.last}
