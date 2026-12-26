"""The inbox nudge backend: an advisory to a running native session with its new, authorized inbox events.

The engine (``qorqut_operations.inbox_nudges``) keeps the durable need, the immutable attempts and the event coverage: which
pending events were already announced (or possibly announced) to one native conversation. This module is the host side of it
and nothing else:

* ``HostVisibility`` answers, from the inbox's own current authorization, which events an agent may see right now.
* ``NudgeBackend`` is one bounded thread, independent of any Chat view. Each pass it finds the agents that have pending events,
  turns the verified native binding into the engine's typed value, reserves at most one notice per agent, sends it through the
  one input arbiter (``admit_nudge``: system origin, ``inbox_nudge`` marker, the reserved exact binding) and settles the attempt
  with exactly what the transport reported. The notice shows the rows ``inbox_list`` would give of the events it covers, built just
  before it is typed; once it was typed they count as delivered to the conversation (``qorqut.inbox.delivery``). Chat inputs,
  replies and the native work/user counters neither rearm nor hold back a notice: only an event not yet announced to the
  conversation makes one due. The ``Observation`` it passes is diagnostic only.

What the owner answers on a card, other than a plain approval, is urgent for Ordubashy: it does not wait for the spacing between
two notices. An owner message a source types to an agent itself (``direct_inputs``, Telegram) goes first: no notice while one is
waiting to be typed, and none of its event in the conversation that got it.

Nothing here stops an agent, acknowledges an event, or changes a Task, Action, Signoff or routine. A closed managed session is an
agent asleep: when something authorized is waiting for it (the engine says ``offline``), the pass asks the session opener
(``opener.py``) to open it in the background and goes on; the notice is then sent the ordinary way once the session is bound, so
the engine's attempt record is touched only by a real delivery, and a failed open leaves the need exactly as it was (asleep, and
asked again no sooner than the opener's own pacing and this pass's 30-second revalidation). An agent whose recorded intent
(``native_session_owners.desired_state``) is paused or stopped is not opened by an inbox event: it keeps its pending need until the
owner (or, for a worker, Ordubashy) turns it on. ``submitted`` is the transport's report, never proof that the agent read its inbox.

The drain is bounded: ``stop`` joins the thread within its timeout and raises ``TimeoutError`` when it survives, keeping the
reference so a later stop can still prove the drain.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
import threading
import time
from typing import Callable

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.inbox import intake
from qorqut_operations.inbox_nudges import Binding, InboxNudges, Observation, Outcome, Reservation, Waiting, source_key
from qorqut_operations.storage.database import labelled

from qorqut.agents.roles import WATCHER_ROLE, profile_role
from qorqut.inbox.delivery import InboxDelivery
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.transport import lean

from . import direct_inputs, store
from .arbiter import StaleSession
from .contracts import (InputResult, RESULT_DEFERRED, RESULT_REJECTED, STATE_FAILED, STATE_SUBMITTED, STATE_SUBMITTING,
                        STATE_UNCERTAIN)

LOG = logging.getLogger(__name__)
PASS_SECONDS = 3.0
REVALIDATE_SECONDS = 30.0
MAX_RECEIPT_KEYS = 12
# The rows one notice shows: about 1,200 tokens, at four characters each. The first row may be longer, up to what fits one native
# input with the words around it: the agent has to read that row next in any case.
ROWS_CHARS, FIRST_ROW_CHARS = 4800, 14000
# Reasons the transport gives when it can never send to this exact session: the nudge is visibly unavailable, never retried at once.
UNAVAILABLE_REASONS = frozenset({"unsupported_transport", "unsupported_target", "unsupported_runtime", "capture_disabled",
                                 "terminal_unavailable"})
# A session that changed or an agent that is no longer registered: the reservation is stale, not a failed delivery.
STALE_REASONS = frozenset({"stale_session", "agent_unavailable"})
# An agent whose session is closed (its host is gone or closed): the steady "offline" state of an agent nobody opened, not
# an error and not a delivery to retry every few seconds. The reservation ended with the session, so it is cancelled as stale and
# the next pass finds no binding and waits (``offline``) for the owner to open one. A host that is merely starting, closing or
# busy is a plain deferral and is asked again.
CLOSED_REASONS = frozenset({"session_closed"})
# Waiting verdicts that cannot change until the pending set or the binding changes (``coalesced``: every pending authorized event
# is already announced or possibly announced to this conversation). Any other reason is asked again on the next pass.
STEADY = frozenset({"coalesced", "offline"})
RECOVERY_TEXT = ("The session helper has recovered. Your instructions are unchanged for this conversation. "
                 "Continue the owner's authorized work; no startup command or status reply is needed.")
RECOVERY_KIND = "bootstrap_recovery"
# The only failures that end a whole pass: this process is not the authority, or writes are closed.
PASS_STOPPERS = frozenset({"authority_invalid", "maintenance"})
REPEAT_SECONDS = 600.0


class FailureLog:
    """Reports a failure that repeats on every pass when it starts, when it changes, every few minutes while it
    lasts and when it clears. The pass runs every few seconds, so one line per pass buries the cause."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._seen = {}

    def failed(self, subject: str, error: BaseException) -> None:
        code = getattr(error, "code", None)
        code = code if isinstance(code, str) else type(error).__name__
        seen = self._seen.get(subject)
        now = self._clock()
        if seen is None or seen[0] != code:
            self._seen[subject] = [code, now, 0]
            LOG.warning("%s failed and was skipped: %s", subject, code, exc_info=not isinstance(error, DomainError))
            return
        seen[2] += 1
        if now - seen[1] >= REPEAT_SECONDS:
            LOG.warning("%s is still failing: %s (%d more passes)", subject, code, seen[2])
            seen[1], seen[2] = now, 0

    def passed(self, subject: str) -> None:
        if self._seen.pop(subject, None) is not None:
            LOG.warning("%s recovered", subject)


FAILURES = FailureLog()


def paced(seconds: float, call: Callable, *, monotonic: Callable[[], float] = time.monotonic) -> Callable:
    """``call(uow)`` at most once per ``seconds``, for a duty of the pass that changes over minutes, not seconds.

    The time is kept once the call has finished, or failed: a fault is retried at the same pace, not on every pass.
    A unit the pass abandons at its first write, to run it again holding the writer, has not finished, so that
    second run calls again."""
    last = [None]

    def run(uow):
        now = monotonic()
        if last[0] is not None and now - last[0] < seconds:
            return None
        try:
            result = call(uow)
        except Exception:
            last[0] = now
            raise
        last[0] = now
        return result
    return run


# What a slow pass is made of. The reconcile unit can hold the writer for a second or more, and the log alone would not
# say which of its parts did that, so the pass keeps its own timings and prints them once when it is slow. Timing only:
# no query, no extra unit and nothing that can change what the pass does.
SLOW_UNIT_SECONDS = 1.0     # the unit's body, the longest of its runs; the hold adds the commit
SLOW_PART_SECONDS = 0.05    # a part worth naming is at least this long
BOARD_PART = 'attention_boards'   # every board of the pass counted as this one part


class PassTiming:
    """The parts of one pass and how long the unit's body took, for the one slow-pass line."""

    def __init__(self):
        self.parts: dict[str, float] = {}
        self.runs = 0
        self.total = 0.0

    def reset(self) -> None:
        self.parts, self.runs, self.total = {}, 0, 0.0

    def part(self, subject: str, seconds: float) -> None:
        name = BOARD_PART if subject.startswith('Board reminder reconcile') else subject
        self.parts[name] = self.parts.get(name, 0.0) + seconds

    def body(self, seconds: float) -> None:
        """One run of the unit's body: the pass may run it twice (an abandoned attempt, then the writer-held one)."""
        self.runs += 1
        self.total = max(self.total, seconds)

    def summary(self) -> str:
        """The parts worth naming, longest first; the total is the log line's own figure."""
        named = sorted(((name, seconds) for name, seconds in self.parts.items() if seconds >= SLOW_PART_SECONDS),
                       key=lambda pair: -pair[1])
        return ' '.join(f"{name}:{seconds * 1000:.0f}ms" for name, seconds in named) or 'none'


_LOCAL = threading.local()


def pass_timing() -> PassTiming:
    """This thread's timings: one pass runs on one thread, so another thread's parts never enter this pass's line."""
    timing = getattr(_LOCAL, 'timing', None)
    if timing is None:
        timing = _LOCAL.timing = PassTiming()
    return timing


def isolated(uow, subject: str, call: Callable, *, savepoint: str = "reconcile_part") -> bool:
    """Run one part of a reconcile pass in its own savepoint; report whether it completed.

    The pass is one write unit shared by every timed duty and every agent's board, so a part that raises would
    otherwise discard all of them, on every pass, for as long as its cause lasts. Only that part is rolled back and
    reported here, and the rest of the pass commits. A failure that ends the whole pass is still raised. The part's own
    time is recorded for the slow-pass line; timing it cannot fail the pass."""
    from qorqut.reminders.service import savepoint as scope
    started = time.monotonic()
    try:
        with scope(uow, savepoint):
            call()
    except DomainError as error:
        if error.code in PASS_STOPPERS:
            raise
        FAILURES.failed(subject, error)
        return False
    except Exception as error:
        FAILURES.failed(subject, error)
        return False
    finally:
        pass_timing().part(subject, time.monotonic() - started)
    FAILURES.passed(subject)
    return True


class HostVisibility:
    """The engine's authorization port, answered by the inbox itself: the agent's own invocation context, the ``inbox_list``
    policy, and ``event_visible`` per event. An event whose authorization cannot be proven discloses nothing."""

    def __init__(self, inbox):
        self.inbox = inbox
        self._cached: tuple | None = None

    def _context(self, uow, agent_id: str):
        cached = self._cached
        if cached is not None and cached[0] is uow and cached[1] == agent_id:
            return cached[2]
        inbox = self.inbox
        try:
            # Delivery needs current identity and policy, not the full native
            # bootstrap (instructions, tools, context and authored files).
            # event_visible still checks each source under current authority.
            ctx = inbox.context(inbox.resolver.runtime_context(Principal(agent_id, "agent")), uow)
            descriptor = inbox.app.registry.get("inbox_list")
            if ctx.project_id is not None:
                descriptor = replace(descriptor, global_capability=None)
            if inbox.app.policy.resolve(ctx, descriptor, (), uow).mode != "allow":
                ctx = None
        except DomainError:
            ctx = None
        self._cached = (uow, agent_id, ctx)
        return ctx

    def authorized(self, uow, agent_id: str, events) -> set[int]:
        ctx = self._context(uow, agent_id)
        if ctx is None:
            return set()
        # This port is used only for automatic announcements. Explicit inbox
        # reads and acknowledgements retain the inbox's normal authorization.
        granted: set[int] = set()
        source_visibility = {}
        for row in events:
            try:
                # These notices follow current source access, except deletion notices
                # also use their historical kind. Reuse only within this batch and
                # recipient; later reads must observe changed grants and sources.
                # Other event kinds can have event-specific authorization.
                key = ((row['project_id'], row['source_type'], row['source_id'],
                        row['event_type'], row['visibility_json'])
                       if row['source_type'] in {'tasks', 'documents'} else None)
                if key is None or key not in source_visibility:
                    visible = self.inbox.event_visible(ctx, row, uow)
                    if key is not None:
                        source_visibility[key] = visible
                else:
                    visible = source_visibility[key]
                if visible:
                    granted.add(row["id"])
            except DomainError:
                LOG.debug("Inbox event %s is not provably visible to %s", row["id"], agent_id, exc_info=True)
        return granted

    def given(self, uow, agent_id: str, coverage, events) -> set[int]:
        return direct_inputs.typed(uow.connection, agent_id, *coverage, events)

    def urgent(self, uow, agent_id: str, events) -> set[int]:
        """For Ordubashy, the owner's words on a card: every answer but a plain approval (a rejection, an approval with words,
        a choice or a text), a note, an edit. Everything else, and every other agent's notices, keeps its pace."""
        if agent_id != configured_ordubashy(uow):
            return set()
        owner, found = installation_owner(uow), set()
        for row in events:
            if row["source_type"] != "signoffs" or row["actor_id"] != owner:
                continue
            submission = json.loads(row["visibility_json"] or "{}").get("submission_id")
            if submission is None:          # words on the card that answer nothing: a note, an edit, a reply by Telegram
                if "note_added" in row["event_type"].split(","):
                    found.add(row["id"])
                continue
            answer = uow.connection.execute(
                "SELECT s.input_kind, s.payload_json, t.status FROM signoff_submissions s JOIN signoff_submission_state t "
                "ON t.submission_id=s.id WHERE s.id=?", (submission,)).fetchone()
            if answer is None or answer["status"] == "handled":      # a blank acknowledgement is handled as it arrives
                continue
            payload = json.loads(answer["payload_json"])
            if not (answer["input_kind"] == "decision" and payload.get("decision") == "approve"
                    and not (payload.get("feedback") or "").strip()):
                found.add(row["id"])
        return found

    def rows(self, uow, agent_id: str, events) -> list[dict]:
        """What ``inbox_list`` shows this agent of exactly ``events``."""
        ctx = self._context(uow, agent_id)
        return [] if ctx is None else intake.of_events(self.inbox, ctx, uow, events)


def versions(answer: dict) -> list:
    """What a notice's rows stand for: each event, its version and its state."""
    return [(item["id"], item.get("source_version"), item.get("status")) for item in answer["data"]["items"]]


def quoted(value) -> str:
    """JSON as a notice shows it. No text in it can close the marker the notice is typed behind (``<``), and no client takes a
    word of it for a file to attach (`` @``)."""
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c").replace(" @", " \\u0040")


def fitting(items: list) -> list:
    """The first of ``items``, as many as one notice shows."""
    size = 0
    for count, item in enumerate(items):
        size += len(quoted(item))
        if size > (ROWS_CHARS if count else FIRST_ROW_CHARS):
            return items[:count]
    return items


def _scalar(value) -> bool:
    return isinstance(value, (bool, int)) or (isinstance(value, str) and len(value) <= 120)


def receipt_of(result: InputResult, binding: Binding) -> dict:
    """The exact, bounded receipt of one transport result: the native input and the report's plain facts. It never carries the
    sent text (the arbiter's evidence does not either)."""
    facts = {key: value for key, value in dict(result.evidence).items()
             if isinstance(key, str) and len(key) <= 40 and _scalar(value) and key not in {"binding", "effect"}}
    return {"input_id": result.input_id, "input_state": result.state, "marker_recorded": bool(result.marker),
            "transport": dict(list(sorted(facts.items()))[:MAX_RECEIPT_KEYS]), "binding": binding.public()}


def outcome_of(result: InputResult, binding: Binding) -> Outcome | str:
    """Map the arbiter's answer to the engine's outcome, or to the reason the reservation is stale (nothing was typed)."""
    reason = result.reason or result.state
    receipt = receipt_of(result, binding)
    if result.state == STATE_SUBMITTED:
        return Outcome("submitted", reason, receipt)
    if result.state == STATE_UNCERTAIN:
        return Outcome("uncertain", reason, receipt)
    if result.state == STATE_FAILED:
        return Outcome("failed", reason, receipt)
    if result.state in {RESULT_DEFERRED, RESULT_REJECTED}:
        if reason in STALE_REASONS:
            return reason
        base = reason.removeprefix("not_typed:")
        if base in CLOSED_REASONS:
            return base
        return Outcome("unavailable" if base in UNAVAILABLE_REASONS else "deferred", reason, receipt)
    # A state this code does not know: it may have reached the session, so it is never assumed untyped.
    return Outcome("uncertain", f"unexpected_result:{result.state}"[:200], receipt)


def binding_of(session: dict) -> Binding:
    return Binding(session["id"], session["agent_id"], session["provider"], session["conversation_id"], session["generation"],
                   session["transport"], session["process_pid"], session["process_started"])


def _moment(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


class NudgeBackend:
    """``reconcile`` is the one optional hook run first in every pass inside its own write transaction (the later combined host
    passes the accepted Task snooze reconciliation here). A failing hook never blocks nudges. ``before_reconcile`` is the one
    optional step run just before that transaction is opened, for the hook's own work outside the database (the agentic layer's
    tree scan): it holds no writer, and it runs once even when the hook's first write is refused and the hook runs again."""

    def __init__(self, runtime, engine: InboxNudges, probe, registry, arbiter, locks, *, interval: float = PASS_SECONDS,
                 reconcile: Callable[[object], object] | None = None, monotonic: Callable[[], float] = time.monotonic,
                 opener=None):
        self.runtime, self.engine, self.probe, self.registry, self.arbiter, self.locks = runtime, engine, probe, registry, arbiter, locks
        # The session opener that wakes an asleep agent (``native_chat/opener.py``); None while nothing is composed to open one.
        self.opener = opener
        self.interval, self.reconcile, self._monotonic = interval, reconcile, monotonic
        # The hook's file work, run before its write unit is opened; None while nothing is composed to run one.
        self.before_reconcile: Callable[[], object] | None = None
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._memo: dict[str, tuple] = {}
        # The ``timed`` entries of extensions (``qorqut.extension_hooks``), only when an extension was found at start.
        self.timed = None
        extensions = getattr(runtime, "extension_registry", None)
        # Whether an extension was found at start: only then may a notice carry the message mark (``_carries_message``).
        self.extensions_found = bool(extensions is not None and extensions.found)
        if self.extensions_found:
            from types import SimpleNamespace
            from qorqut.extension_hooks import TimedNudges
            self.timed = TimedNudges(runtime, SimpleNamespace(probe=probe, registry=registry, arbiter=arbiter, opener=opener))

    @classmethod
    def build(cls, runtime, inbox, *, interval: float = PASS_SECONDS, reconcile=None) -> "NudgeBackend":
        """The default graph of one host runtime: the engine over the inbox's authorization, the native Chat's own probe,
        registry, arbiter and per-agent locks (the same serialization every native input uses)."""
        chat = runtime.native_chat
        return cls(runtime, InboxNudges(runtime.database, HostVisibility(inbox)), chat.probe, chat.registry, chat.arbiter,
                   chat.arbiter.locks, interval=interval, reconcile=reconcile, opener=getattr(chat, "opener", None))

    @property
    def database(self):
        return self.runtime.database

    # ----- lifetime --------------------------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._watch, name="inbox-nudge-backend", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        """Bounded drain. A surviving thread is an unproved drain: the reference is kept so a later stop can prove it."""
        self._stop_event.set()
        self._wake.set()
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("Inbox nudge backend is still draining")
        self._thread = None

    def wake(self) -> None:
        self._wake.set()

    def _watch(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                LOG.debug("Inbox nudge backend paused", exc_info=True)
            self._wake.wait(self.interval)
            self._wake.clear()

    # ----- one pass --------------------------------------------------------------------------------------------------

    def run_once(self) -> None:
        """One complete pass; also the synchronous entry synthetic checks use."""
        self.runtime.require_authority()
        self._run_hook()
        self.reconcile_reservations()
        with labelled(self.database, 'native_chat.nudges.run_once'), self.database.read() as uow:
            agents = store.observed_agents(uow.connection, self.runtime.paths)
        # Only a scheduled run opens the Watcher, and nothing is typed into it, a running run included: no attention
        # reminder, extension nudge or inbox notice.
        agents = [profile for profile in agents if profile_role(profile) != WATCHER_ROLE]
        due = set(self.engine.candidates([profile["agent_id"] for profile in agents]))
        for profile in agents:
            if self._stop_event.is_set():
                return
            if not self._offered(profile["agent_id"]):
                # Not offered (the Learning Applier while Testing mode is off): no notice, no reminder, no open; a running
                # session is closed. Its needs stay as they are and are met once he is offered again.
                self._memo.pop(profile["agent_id"], None)
                if self.opener is not None:
                    self.opener.close_unoffered(profile["agent_id"])
                continue
            attention_runtime = getattr(self.runtime, 'attention_runtime', None)
            if attention_runtime is not None:
                subject = "Attention reminder for " + profile["agent_id"]
                try:
                    with self.runtime.application.writer_admission.writer():
                        attention_runtime.send_due(profile)
                    FAILURES.passed(subject)
                except DomainError as error:
                    # One agent's unreadable board must not end the pass for every agent listed after it.
                    if error.code in PASS_STOPPERS:
                        raise
                    FAILURES.failed(subject, error)
                except Exception:
                    LOG.debug('Attention reminder deferred for %s', profile['agent_id'], exc_info=True)
            if self.timed is not None:
                subject = "Extension nudge for " + profile["agent_id"]
                try:
                    with self.runtime.application.writer_admission.writer():
                        self.timed.send_due(profile)
                    FAILURES.passed(subject)
                except DomainError as error:
                    if error.code in PASS_STOPPERS:
                        raise
                    FAILURES.failed(subject, error)
                except Exception:
                    LOG.debug("Extension nudge deferred for %s", profile["agent_id"], exc_info=True)
            if profile["agent_id"] not in due:
                self._memo.pop(profile["agent_id"], None)
                continue
            subject = "Inbox nudge for " + profile["agent_id"]
            try:
                self.step(profile)
                FAILURES.passed(subject)
            except DomainError as error:
                if error.code in PASS_STOPPERS:
                    raise
                FAILURES.failed(subject, error)
            except Exception:
                LOG.debug("Inbox nudge deferred for %s", profile["agent_id"], exc_info=True)

    def _reconcile_unit(self, uow) -> None:
        started = time.monotonic()
        try:
            self.runtime.application.ensure_writes_open(uow)
            self.reconcile(uow)
        finally:
            pass_timing().body(time.monotonic() - started)

    def _run_hook(self) -> None:
        if self.reconcile is None:
            return
        # One timing record per pass: the try below covers both the unit and everything around it, and the line is
        # written only after the pass, so a fast pass pays two dictionary clears and no log work at all.
        timing = pass_timing()
        timing.reset()
        try:
            # A snooze reconciliation writes events, so it is an admitted writer: the actual write admission first (a pass
            # begun before refusal settles, one begun after it writes nothing), the SQLite transaction inside it.
            # The pass runs every few seconds and usually finds nothing due, so it takes SQLite's writer only from
            # its first real change. The steps registered here must not reach outside the database before they write
            # to it: the hook's own file work is the step just above the unit, so it runs with no write unit open and
            # once, however often the unit itself runs.
            with self.runtime.application.writer_admission.writer():
                if self.before_reconcile is not None:
                    self.before_reconcile()
                self.database.write_if_needed(self._reconcile_unit, operation="inbox_nudges.reconcile")
        except DomainError as error:
            if error.code in PASS_STOPPERS:
                raise
            LOG.warning("Inbox nudge reconcile hook failed: %s", error.code)
        except Exception:
            LOG.warning("Inbox nudge reconcile hook failed", exc_info=True)
        if timing.total >= SLOW_UNIT_SECONDS:
            # Which parts made this pass hold the writer. ``runs`` is 2 when the unit's first write was refused and the
            # database layer ran its body again holding the writer.
            LOG.warning("inbox_nudges.reconcile slow: total_ms=%.0f runs=%d parts=%s",
                        timing.total * 1000, timing.runs, timing.summary())

    # ----- restart reconciliation ------------------------------------------------------------------------------------

    def reconcile_reservations(self) -> None:
        """Settle reservations a crash or an exception left open, from the native input record only.

        A reservation with no native input was never claimed and is cancelled; it is never typed later. One with an input is
        settled with that input's final state. A claim still being recovered (``submitting``) waits for the native backend's own
        restart recovery, which turns it uncertain; nothing is ever sent twice."""
        for attempt in self.engine.unsettled(states=("prepared",)):
            agent_id = attempt["agent_id"]
            with self.locks(agent_id):
                with labelled(self.database, 'native_chat.nudges.reconcile_reservations'), self.database.read() as uow:
                    row = store.input_by_key(uow.connection, agent_id, attempt["source_key"])
                binding = Binding.of(attempt["binding"])
                if row is None:
                    self.engine.cancel(attempt["attempt_id"], "unclaimed")
                    continue
                if row["state"] == STATE_SUBMITTING:
                    continue
                result = InputResult(state=row["state"], input_id=row["id"], reason=row["reason"])
                outcome = outcome_of(result, binding)
                if row["session_id"] != binding.binding_id:
                    # An input for another session than the reservation's can only have been typed there: never assume less.
                    outcome = Outcome("uncertain", "input_session_differs", receipt_of(result, binding))
                if isinstance(outcome, Outcome):
                    self.engine.settle(attempt["attempt_id"], outcome)
                else:
                    self.engine.cancel(attempt["attempt_id"], outcome)

    # ----- one agent -------------------------------------------------------------------------------------------------

    def _fingerprint(self, conn, agent_id: str):
        """What can make a held-back notice due: the live binding and the pending set. Chat inputs, replies and the native work
        and user counters are deliberately not part of it."""
        session = store.live_session(conn, agent_id)
        pending = conn.execute("SELECT COUNT(*),COALESCE(MAX(event_id),0) FROM inbox_deliveries WHERE agent_id=? AND acknowledged_at IS NULL",
                               (agent_id,)).fetchone()
        return (session["id"] if session else None, pending[0], pending[1]), session

    def _quiet(self, agent_id: str, fingerprint) -> bool:
        memo = self._memo.get(agent_id)
        if memo is None or memo[0] != fingerprint or self._monotonic() - memo[2] >= REVALIDATE_SECONDS:
            return False
        reason, not_before = memo[1], memo[3]
        if not_before is not None:
            return _moment(self.engine.now()) < not_before
        return reason in STEADY

    def step(self, profile: dict) -> str:
        """Reserve and send at most one notice for this agent now. Returns a stable code for what happened."""
        agent_id = profile["agent_id"]
        with self.locks(agent_id):
            with labelled(self.database, 'native_chat.nudges.step'), self.database.read() as uow:
                fingerprint, session = self._fingerprint(uow.connection, agent_id)
                chat_waiting = bool(store.waiting_inputs(uow.connection, agent_id))
                owner = uow.connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent_id,)).fetchone()
            if not self._offered(agent_id):
                return "not_offered"
            if chat_waiting:
                return "chat_input_first"  # a direct Chat input is ahead of any advisory; user work keeps its priority
            if direct_inputs.queued(self.runtime, agent_id):
                return "owner_input_first"  # so is the owner's message a source is about to type
            if owner is not None and owner["desired_state"] in {"paused", "stopped"}:
                return "desired_" + owner["desired_state"]  # an explicit stop or pause is not undone by an inbox event
            if self._quiet(agent_id, fingerprint):
                return "quiet"
            binding, working = None, False
            if session is not None:
                observed = self.probe.observe(profile)
                reconciled = self.registry.reconcile(profile, observed)
                if reconciled.session is not None and reconciled.live:
                    session, binding = reconciled.session, binding_of(reconciled.session)
                    working = bool(observed.observation and observed.observation.working)
            # Diagnostic only: whether a turn was running when the notice was reserved. No counter is passed, so nothing the
            # agent or the owner does in Chat can make an unchanged backlog due again or hold a new event back.
            verdict = self.engine.prepare(agent_id, binding, Observation(working=working))
            if isinstance(verdict, Waiting):
                self._memo[agent_id] = (fingerprint, verdict.reason, self._monotonic(),
                                        _moment(verdict.not_before) if verdict.not_before else None)
                if binding is None and verdict.reason == "offline" and self._wake_agent(profile):
                    return "waking"
                return verdict.reason
            self._memo.pop(agent_id, None)
            return self._send(session, verdict)

    def _wake_agent(self, profile: dict) -> bool:
        """Something authorized waits for an agent with no bound session: start opening it, without waiting for it. True when an
        open runs or was started; False when it must not or cannot be opened now (off, paced, no managed runtime): the need stays
        ``offline`` exactly as before and the next revalidation asks again."""
        opener = self.opener
        if opener is None:
            return False
        try:
            return opener.wake(profile, "inbox") == "waking"
        except DomainError:
            return False
        except Exception:
            LOG.debug("Waking %s for its inbox failed", profile["agent_id"], exc_info=True)
            return False

    def _carries_message(self, reservation: Reservation) -> bool:
        """Whether the notice covers a message Ordubashy sent this worker (``agents_message_send``): the turn it starts is then a
        message turn. Reminders, other inbox events and timed nudges are not."""
        events = tuple(reservation.event_ids)
        if not events:
            return False
        from qorqut.management.identity import configured_ordubashy
        with labelled(self.database, 'native_chat.nudges.carries_message'), self.database.read() as uow:
            coordinator = configured_ordubashy(uow)
            if coordinator is None or coordinator == reservation.agent_id:
                return False
            return uow.connection.execute(
                "SELECT 1 FROM inbox_events WHERE source_type='agent_messages' AND actor_id=? AND id IN ("
                + ",".join("?" * len(events)) + ") LIMIT 1", (coordinator, *events)).fetchone() is not None

    def _answer(self, delivery: InboxDelivery, reservation: Reservation) -> dict:
        return delivery.announced(self.engine.visibility, reservation.agent_id, reservation.binding.conversation_id,
                                  reservation.event_ids)

    def _notice(self, delivery: InboxDelivery, reservation: Reservation) -> tuple[str, dict | None, list | None]:
        """The text to type now, the ``inbox_list`` answer it shows, and what it was built from (``versions``). Rows that cannot
        be built never hold the notice back: it then shows none and sends the agent to ``inbox_list``."""
        instructions = self.runtime.resolver.require_agentic_view().runtime_instructions()
        lines, shown, built, left = [], None, None, len(reservation.event_ids)
        try:
            answer = self._answer(delivery, reservation)
            rows = fitting(answer["data"]["items"])
            if rows:
                # Made leaner only now: what fits was measured on the longer rows, so the notice can only be shorter.
                page = lean.shape(lean.Call(self.runtime, reservation.agent_id, reservation.binding.conversation_id, "inbox_list", {}),
                                  {**answer, "data": {**answer["data"], "items": rows}})
                lines = [instructions.render("inbox-nudge-rows", NOW=local_time.shown(self.engine.now())), quoted(page["data"])]
                shown, built = page, versions(answer)       # counts as delivered, so only once its text is there
            left = len(answer["data"]["items"]) - len(rows)
        except Exception:
            LOG.warning("The rows of an inbox notice for %s could not be built", reservation.agent_id, exc_info=True)
        if left:
            try:
                lines.append(instructions.render("inbox-nudge-more", COUNT=str(left)))
            except KeyError:        # an installation whose texts are older than this service: the notice still goes out
                LOG.warning("This installation has no text for the rows an inbox notice does not show")
                lines.append(f"{left} not shown here: call `inbox_list`.")
        return "\n".join([instructions.render("inbox-nudge"), *lines]), shown, built

    def _send(self, session: dict, reservation: Reservation) -> str:
        stale: dict[str, bool] = {}
        delivery = InboxDelivery(self.runtime)
        text, shown, built = self._notice(delivery, reservation)

        def checkpoint() -> None:
            # The freshest check there is: the exact binding and some covered event still pending and authorized, under the
            # arbiter's per-agent serialization, immediately before the durable claim and the first input.
            if not self.engine.validate(reservation.attempt_id, reservation.binding):
                stale["now"] = True
                raise StaleSession()
            # A row that was handled, changed or withdrawn since the text was made is not typed: the next pass makes it anew.
            if built is not None and versions(self._answer(delivery, reservation)) != built:
                self.engine.cancel(reservation.attempt_id, "rows_changed")
                stale["now"] = True
                raise StaleSession()

        metadata = {"nudge_attempt": reservation.attempt_id, "nudge_kind": reservation.kind}
        if self.extensions_found and self._carries_message(reservation):
            metadata["message_turn"] = True
        result = self.arbiter.admit_nudge(
            reservation.agent_id, reservation.source_key, text, expected_binding=session["id"],
            metadata=metadata, on_checkpoint=checkpoint)
        if stale:
            return "stale"
        outcome = outcome_of(result, reservation.binding)
        if isinstance(outcome, Outcome):
            self.engine.settle(reservation.attempt_id, outcome)
            if outcome.state == STATE_SUBMITTED and shown is not None:
                try:
                    delivery.record(reservation.agent_id, reservation.binding.conversation_id, shown, attempt=reservation.attempt_id)
                except Exception:  # the next ``inbox_list`` shows the rows whole once more
                    LOG.warning("The rows shown to %s could not be recorded", reservation.agent_id, exc_info=True)
            return outcome.state
        self.engine.cancel(reservation.attempt_id, outcome)
        return "stale"

    # ----- bootstrap recovery ----------------------------------------------------------------------------------------

    def recovery_notice(self, agent_id: str, episode_id: str, *, consumer_id: str) -> dict:
        """The retained bootstrap context-recovery wake, through the same arbiter, as its own system input type
        (``bootstrap_recovery``, never ``inbox_nudge``). It is unrelated to inbox events: it covers none, acknowledges nothing and
        neither announces an event nor makes an announced one due again. The episode id makes it idempotent: a repeat returns the
        saved result and never types twice.

        ``consumer_id`` is required. It is the native conversation of the hook that asked: the wake is pinned to the live session
        that holds exactly that conversation, and any other session (or none) leaves it ``deferred`` for the caller to ask again.
        Nothing here starts or resumes a session."""
        if not isinstance(consumer_id, str) or not consumer_id:
            raise DomainError("validation_error", "A recovery notice names the conversation it is for")
        with labelled(self.database, 'native_chat.nudges.recovery_notice'), self.database.read() as uow:
            live = store.live_session(uow.connection, agent_id)
        if live is None or live["conversation_id"] != consumer_id:
            return {"state": RESULT_DEFERRED, "reason": "session_not_current", "input_id": None, "binding": None}
        result = self.arbiter.admit_recovery(agent_id, f"{RECOVERY_KIND}:{episode_id}", RECOVERY_TEXT, expected_binding=live["id"],
                                             metadata={"episode": episode_id})
        return {"state": result.state, "reason": result.reason, "input_id": result.input_id,
                "binding": result.binding.public() if result.binding else None}

    # ----- diagnostics -----------------------------------------------------------------------------------------------

    def status(self, agent_id: str) -> dict:
        """The operator view: idle, pending, deferred, submitted, uncertain, stale or unavailable, never 'read'.

        Coverage is read for the live native conversation, so a fresh conversation that has not had a notice yet is ``pending``,
        not ``submitted`` because an earlier conversation was told. An agent with no live native session and anything
        authorized pending is ``pending`` with reason ``asleep`` (managed, on: it is opened for the notice) or ``offline`` (off, or not
        openable), whatever an earlier conversation was told; with nothing pending it stays ``idle``."""
        with labelled(self.database, 'native_chat.nudges.status'), self.database.read() as uow:
            live = store.live_session(uow.connection, agent_id)
        if live is not None:
            return self.engine.status(agent_id, binding=binding_of(live))
        view = self.engine.status(agent_id)
        if view["state"] != "idle":
            # An agent asleep and on is available: its notice waits for the open that something pending starts. Only an agent that is
            # off (or paused, or cannot be opened at all) is offline.
            view = {**view, "state": "pending", "reason": "asleep" if self._wakeable(agent_id) else "offline"}
        return view

    def _offered(self, agent_id: str) -> bool:
        try:
            return self.opener is None or self.opener.offered(agent_id)
        except Exception:
            LOG.debug("Whether %s is offered is unavailable", agent_id, exc_info=True)
            return True

    def _wakeable(self, agent_id: str) -> bool:
        try:
            return self.opener is not None and self.opener.wakeable(agent_id)
        except Exception:
            LOG.debug("The on/off state of %s is unavailable", agent_id, exc_info=True)
            return False


def delivery_view(backend, agent_id: str) -> dict:
    """Where an agent's inbox notice stands, for the owner-facing read models: ``idle``, ``pending``, ``deferred``, ``submitted``,
    ``uncertain``, ``stale`` or ``unavailable``, or ``unknown`` with the reason diagnostics are not available. It says nothing about
    whether the agent read anything and carries no event, count or text. One definition serves the activity list and the owner's
    inbox read."""
    if backend is None:
        return {"state": "unknown", "reason": "nudge_backend_not_running", "last_attempt_at": None}
    try:
        status = backend.status(agent_id)
    except DomainError:
        return {"state": "unknown", "reason": "nudge_status_unavailable", "last_attempt_at": None}
    attempt = status["attempts"][0] if status.get("attempts") else None
    return {"state": status["state"], "reason": status.get("reason"),
            "last_attempt_at": (attempt["settled_at"] or attempt["prepared_at"]) if attempt else None}


__all__ = ["HostVisibility", "NudgeBackend", "RECOVERY_KIND", "RECOVERY_TEXT", "binding_of", "delivery_view", "outcome_of",
           "receipt_of", "source_key"]
