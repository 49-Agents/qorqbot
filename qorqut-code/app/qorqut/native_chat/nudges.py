"""The host side of the inbox nudge engine (``qorqut_operations.inbox_nudges``), which keeps the need, the attempts and what each
conversation was already told. A pass reserves at most one notice per agent, sends it through the arbiter and settles the attempt
with what the transport reported; ``submitted`` never proves that the agent read its inbox. The notice shows the rows ``inbox_list``
would give of the events it covers, built just before it is typed; once typed they count as delivered to the conversation. Only
the row of a session update leaves out the ``summary`` that its visible body starts with.

What the owner answers on a card, other than a plain approval, is urgent for Ordubashy: it does not wait for the spacing between
two notices. An owner message a source types to an agent itself (``direct_inputs``, Telegram) goes first: no notice while one is
waiting to be typed, and none of its event in the conversation that got it."""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import threading
import time
from typing import Callable

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError, Principal
from qorqut_operations.inbox import event_ids, intake
from qorqut_operations.inbox_nudges import Binding, InboxNudges, Observation, Outcome, Reservation, Waiting

from qorqut.agents.roles import WATCHER_ROLE, profile_role
from qorqut.inbox.delivery import InboxDelivery
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.sessions import store as session_store
from qorqut.transport import lean

from . import direct_inputs, store
from .arbiter import PassLoop, StaleSession
from .contracts import (InputResult, RESULT_DEFERRED, RESULT_REJECTED, STATE_FAILED, STATE_SUBMITTED, STATE_SUBMITTING,
                        STATE_UNCERTAIN, parse_time)
from .store import reads

LOG = logging.getLogger(__name__)
PASS_SECONDS = 3.0
REVALIDATE_SECONDS = 30.0
REPEAT_SECONDS = 600.0
SLOW_UNIT_SECONDS = 1.0
SLOW_PART_SECONDS = 0.05
MAX_RECEIPT_KEYS = 12
# The rows one notice shows: about 1,200 tokens, at four characters each. The first row may be longer, up to what fits one native
# input with the words around it: the agent has to read that row next in any case.
ROWS_CHARS, FIRST_ROW_CHARS = 4800, 14000
# The transport can never send to this session; the reservation is stale; the session is closed, which is no failed delivery.
UNAVAILABLE_REASONS = frozenset({"unsupported_transport", "unsupported_target", "unsupported_runtime", "capture_disabled",
                                 "terminal_unavailable"})
STALE_REASONS = frozenset({"stale_session", "agent_unavailable"})
CLOSED_REASONS = frozenset({"session_closed"})
STEADY = frozenset({"coalesced", "offline"})  # verdicts that hold until the pending events or the binding change
PASS_STOPPERS = frozenset({"authority_invalid", "maintenance"})
RECOVERY_KIND = "bootstrap_recovery"
RECOVERY_TEXT = ("The session helper has recovered. Your instructions are unchanged for this conversation. "
                 "Continue the owner's authorized work; no startup command or status reply is needed.")


class FailureLog:
    """For a failure that repeats on every pass: a line when it starts, changes, lasts and clears."""

    def __init__(self, clock=time.monotonic):
        self._clock, self._seen = clock, {}  # subject: (code, last line, passes since)

    def failed(self, subject: str, error: BaseException) -> None:
        code, now = getattr(error, "code", None), self._clock()
        if not isinstance(code, str):
            code = type(error).__name__
        known, told, passes = self._seen.get(subject, (None, now, 0))
        passes += 1
        if known != code:
            LOG.warning("%s failed and was skipped: %s", subject, code, exc_info=not isinstance(error, DomainError))
            told, passes = now, 0
        elif now - told >= REPEAT_SECONDS:
            LOG.warning("%s is still failing: %s (%d more passes)", subject, code, passes)
            told, passes = now, 0
        self._seen[subject] = code, told, passes

    def passed(self, subject: str) -> None:
        if self._seen.pop(subject, None):
            LOG.warning("%s recovered", subject)


FAILURES = FailureLog()


def paced(seconds: float, call: Callable, *, monotonic: Callable[[], float] = time.monotonic) -> Callable:
    """``call(uow)`` at most once in ``seconds``, also after a failure. A unit abandoned at its first write (no ``Exception``) runs
    again with the writer, and then calls again."""
    due = None

    def run(uow):
        nonlocal due
        now = monotonic()
        if due is not None and now < due:
            return None
        try:
            result = call(uow)
        except Exception:
            due = now + seconds
            raise
        due = now + seconds
        return result
    return run


class PassTiming:
    """Seconds by part of one pass; ``total`` is the longest of the unit's ``runs``."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self.parts: dict[str, float] = {}
        self.runs, self.total = 0, 0.0

    def part(self, subject: str, seconds: float) -> None:
        if subject.startswith("Board reminder reconcile"):
            subject = "attention_boards"
        self.parts[subject] = self.parts.get(subject, 0.0) + seconds

    def body(self, seconds: float) -> None:
        self.runs, self.total = self.runs + 1, max(self.total, seconds)

    def summary(self) -> str:
        slow = [part for part in self.parts.items() if part[1] >= SLOW_PART_SECONDS]
        return " ".join(f"{name}:{taken * 1000:.0f}ms" for name, taken in sorted(slow, key=lambda part: -part[1])) or "none"


_LOCAL = threading.local()


def pass_timing() -> PassTiming:
    """This thread's own: a pass runs on one thread."""
    if not hasattr(_LOCAL, "timing"):
        _LOCAL.timing = PassTiming()
    return _LOCAL.timing


def _stops_the_pass(error) -> bool:
    return isinstance(error, DomainError) and error.code in PASS_STOPPERS


def isolated(uow, subject: str, call: Callable, *, savepoint: str = "reconcile_part") -> bool:
    """Whether ``call()`` completed in its own savepoint: one failing part of the shared write unit does not undo the others."""
    from qorqut.reminders.service import savepoint as scope
    began = time.monotonic()
    try:
        with scope(uow, savepoint):
            call()
    except Exception as error:
        if _stops_the_pass(error):
            raise
        FAILURES.failed(subject, error)
        return False
    finally:
        pass_timing().part(subject, time.monotonic() - began)
    FAILURES.passed(subject)
    return True


class HostVisibility:
    """The engine's authorization port. An event whose authorization cannot be proven discloses nothing."""

    def __init__(self, inbox):
        self.inbox, self._cached = inbox, (None, None, None)

    def _context(self, uow, agent_id: str):
        """The agent's own context when ``inbox_list`` is allowed to it, else None; kept for the unit and agent asked last."""
        unit, agent, ctx = self._cached
        if unit is uow and agent == agent_id:
            return ctx
        try:
            ctx = self.inbox.context(self.inbox.resolver.runtime_context(Principal(agent_id, "agent")), uow)
            app = self.inbox.app
            listing = app.registry.get("inbox_list")
            if ctx.project_id is not None:
                listing = replace(listing, global_capability=None)
            if app.policy.resolve(ctx, listing, (), uow).mode != "allow":
                ctx = None
        except DomainError:
            ctx = None
        self._cached = uow, agent_id, ctx
        return ctx

    def authorized(self, uow, agent_id: str, events) -> set[int]:
        ctx, granted, known = self._context(uow, agent_id), set(), {}
        for row in events if ctx is not None else ():
            # For events of one Task or document one answer serves this batch; other kinds may have rules for each event.
            shared = row["source_type"] in ("tasks", "documents")
            key = tuple(row[name] for name in ("project_id", "source_type", "source_id", "event_type", "visibility_json")
                        ) if shared else row["id"]
            try:
                if key not in known:
                    known[key] = self.inbox.event_visible(ctx, row, uow)
            except DomainError:
                LOG.debug("Inbox event %s is not provably visible to %s", row["id"], agent_id, exc_info=True)
                continue
            if known[key]:
                granted.add(row["id"])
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


def without_repeats(items: list, updates: set) -> list:
    """``items``, where a row of ``updates`` (the public ids of session updates) has no ``summary`` if its visible body starts
    with every character of it."""
    def shorter(item):
        summary, body = item.get("summary"), (item.get("message") or {}).get("body")
        if item["id"] not in updates or not summary or not (body or "").startswith(summary):
            return item
        return {name: value for name, value in item.items() if name != "summary"}
    return [shorter(item) for item in items]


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


def receipt_of(result: InputResult, binding: Binding) -> dict:
    """Bounded plain facts, never the text."""
    def plain(name, value):
        return (isinstance(name, str) and len(name) <= 40 and name not in ("binding", "effect")
                and (isinstance(value, int) or isinstance(value, str) and len(value) <= 120))
    facts = sorted((name, value) for name, value in result.evidence.items() if plain(name, value))
    return {"input_id": result.input_id, "input_state": result.state, "marker_recorded": bool(result.marker),
            "transport": dict(facts[:MAX_RECEIPT_KEYS]), "binding": binding.public()}


def outcome_of(result: InputResult, binding: Binding) -> Outcome | str:
    """The engine's outcome, or the reason why the reservation is stale (nothing was typed)."""
    state, reason = result.state, result.reason or result.state
    if state in (RESULT_DEFERRED, RESULT_REJECTED):
        base = reason.removeprefix("not_typed:")
        if reason in STALE_REASONS or base in CLOSED_REASONS:
            return base
        state = "unavailable" if base in UNAVAILABLE_REASONS else "deferred"
    elif state not in (STATE_SUBMITTED, STATE_UNCERTAIN, STATE_FAILED):
        state, reason = "uncertain", f"unexpected_result:{state}"[:200]  # it may have reached the session
    return Outcome(state, reason, receipt_of(result, binding))


def binding_of(session: dict) -> Binding:
    return Binding(*(session[name] for name in ("id", "agent_id", "provider", "conversation_id", "generation", "transport",
                                                "process_pid", "process_started")))


class NudgeBackend(PassLoop):
    """``reconcile(uow)`` runs first in every pass, in a write unit of its own; ``before_reconcile()`` just before that unit opens,
    for the hook's work outside the database. Neither can block the notices."""

    thread_name, title = "inbox-nudge-backend", "Inbox nudge backend"

    def __init__(self, runtime, engine: InboxNudges, probe, registry, arbiter, locks, *, interval: float = PASS_SECONDS,
                 reconcile: Callable[[object], object] | None = None, monotonic: Callable[[], float] = time.monotonic,
                 opener=None):
        super().__init__(interval)
        self.runtime, self.engine, self.probe, self.registry = runtime, engine, probe, registry
        self.arbiter, self.locks, self.opener = arbiter, locks, opener
        self.reconcile, self.before_reconcile, self._monotonic = reconcile, None, monotonic
        self._memo: dict[str, tuple] = {}  # agent id: (fingerprint, reason, asked at, not before)
        self.timed, extensions = None, getattr(runtime, "extension_registry", None)
        self.extensions_found = bool(extensions is not None and extensions.found)
        if self.extensions_found:
            from types import SimpleNamespace
            from qorqut.extension_hooks import TimedNudges
            self.timed = TimedNudges(runtime, SimpleNamespace(probe=probe, registry=registry, arbiter=arbiter, opener=opener))

    @classmethod
    def build(cls, runtime, inbox, *, interval: float = PASS_SECONDS, reconcile=None) -> "NudgeBackend":
        chat = runtime.native_chat
        return cls(runtime, InboxNudges(runtime.database, HostVisibility(inbox)), chat.probe, chat.registry, chat.arbiter,
                   chat.arbiter.locks, interval=interval, reconcile=reconcile, opener=getattr(chat, "opener", None))

    @property
    def database(self):
        return self.runtime.database

    def _reads(self, part):
        return reads(self.database, "nudges." + part)

    # ----- one pass

    def run_once(self) -> None:
        self.runtime.require_authority()
        self._run_hook()
        self.reconcile_reservations()
        with self._reads("run_once") as uow:
            profiles = store.observed_agents(uow.connection, self.runtime.paths)
        # Nothing is typed into the Watcher but its scheduled runs.
        profiles = [profile for profile in profiles if profile_role(profile) != WATCHER_ROLE]
        due = set(self.engine.candidates([profile["agent_id"] for profile in profiles]))
        attention = getattr(self.runtime, "attention_runtime", None)
        for profile in profiles:
            agent_id = profile["agent_id"]
            if self._stop_event.is_set():
                return
            if not self._offered(agent_id):  # its needs stay until it is offered again
                self._memo.pop(agent_id, None)
                self.opener.close_unoffered(agent_id)
                continue
            for name, producer in (("Attention reminder", attention), ("Extension nudge", self.timed)):
                if producer is not None:
                    self._one(name, profile, lambda: self._send_due(producer, profile))
            if agent_id in due:
                self._one("Inbox nudge", profile, lambda: self.step(profile))
            else:
                self._memo.pop(agent_id, None)

    @staticmethod
    def _one(name, profile, call) -> None:
        """One agent's failure does not end the pass for the agents after it."""
        subject = f"{name} for {profile['agent_id']}"
        try:
            call()
            FAILURES.passed(subject)
        except DomainError as error:
            if _stops_the_pass(error):
                raise
            FAILURES.failed(subject, error)
        except Exception:
            LOG.debug("%s deferred for %s", name, profile["agent_id"], exc_info=True)

    def _send_due(self, producer, profile) -> None:
        with self.runtime.application.writer_admission.writer():
            producer.send_due(profile)

    def _reconcile_unit(self, uow) -> None:
        began = time.monotonic()
        try:
            self.runtime.application.ensure_writes_open(uow)
            self.reconcile(uow)
        finally:
            pass_timing().body(time.monotonic() - began)

    def _run_hook(self) -> None:
        if self.reconcile is None:
            return
        timing = pass_timing()
        timing.reset()
        try:
            with self.runtime.application.writer_admission.writer():
                if self.before_reconcile is not None:
                    self.before_reconcile()
                # Most passes change nothing: the unit takes SQLite's writer only at its first write, and then runs a second time.
                self.database.write_if_needed(self._reconcile_unit, operation="inbox_nudges.reconcile")
        except DomainError as error:
            if _stops_the_pass(error):
                raise
            LOG.warning("Inbox nudge reconcile hook failed: %s", error.code)
        except Exception:
            LOG.warning("Inbox nudge reconcile hook failed", exc_info=True)
        if timing.total >= SLOW_UNIT_SECONDS:
            LOG.warning("inbox_nudges.reconcile slow: total_ms=%.0f runs=%d parts=%s", timing.total * 1000, timing.runs, timing.summary())

    def _close(self, attempt_id, outcome) -> str:
        """Settle the attempt, or cancel it for the reason that ``outcome`` is."""
        if isinstance(outcome, Outcome):
            self.engine.settle(attempt_id, outcome)
            return outcome.state
        self.engine.cancel(attempt_id, outcome)
        return "stale"

    def reconcile_reservations(self) -> None:
        """Close the attempts that a crash left open, from the stored input alone; nothing is sent again."""
        for attempt in self.engine.unsettled(states=("prepared",)):
            with self.locks(attempt["agent_id"]):
                with self._reads("reconcile_reservations") as uow:
                    row = store.input_by_key(uow.connection, attempt["agent_id"], attempt["source_key"])
                if row is None:
                    self._close(attempt["attempt_id"], "unclaimed")
                elif row["state"] != STATE_SUBMITTING:  # that one waits for the observer's recovery
                    binding = Binding.of(attempt["binding"])
                    result = InputResult(row["state"], row["id"], reason=row["reason"])
                    elsewhere = row["session_id"] != binding.binding_id  # it can only have been typed there
                    self._close(attempt["attempt_id"], outcome_of(result, binding) if not elsewhere else
                                Outcome("uncertain", "input_session_differs", receipt_of(result, binding)))

    # ----- one agent

    def _quiet(self, agent_id: str, fingerprint) -> bool:
        """Whether the last verdict still holds."""
        seen, reason, asked, not_before = self._memo.get(agent_id, (None, None, 0, None))
        if seen != fingerprint or self._monotonic() - asked >= REVALIDATE_SECONDS:
            return False
        return reason in STEADY if not_before is None else parse_time(self.engine.now()) < not_before

    def step(self, profile: dict) -> str:
        """Reserve and send at most one notice. Returns a stable code for what happened."""
        agent_id = profile["agent_id"]
        with self.locks(agent_id):
            with self._reads("step") as uow:
                conn = uow.connection
                session, chat_waits = store.live_session(conn, agent_id), bool(store.waiting_inputs(conn, agent_id))
                pending = conn.execute("SELECT COUNT(*),COALESCE(MAX(event_id),0) FROM inbox_deliveries WHERE agent_id=? "
                                       "AND acknowledged_at IS NULL", (agent_id,)).fetchone()
                owner = conn.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent_id,)).fetchone()
            if not self._offered(agent_id):
                return "not_offered"
            if chat_waits:
                return "chat_input_first"
            if direct_inputs.queued(self.runtime, agent_id):
                return "owner_input_first"      # so is the owner's message a source is about to type
            if owner is not None and owner["desired_state"] in ("paused", "stopped"):
                return "desired_" + owner["desired_state"]
            fingerprint = session and session["id"], *pending
            if self._quiet(agent_id, fingerprint):
                return "quiet"
            binding, working = None, False
            if session is not None:
                observed = self.probe.observe(profile)
                reconciled = self.registry.reconcile(profile, observed)
                if reconciled.live and reconciled.session is not None:
                    session, binding = reconciled.session, binding_of(reconciled.session)
                    working = bool(observed.observation and observed.observation.working)
            verdict = self.engine.prepare(agent_id, binding, Observation(working=working))
            if not isinstance(verdict, Waiting):
                self._memo.pop(agent_id, None)
                return self._send(session, verdict)
            not_before = parse_time(verdict.not_before) if verdict.not_before else None
            self._memo[agent_id] = fingerprint, verdict.reason, self._monotonic(), not_before
            asleep = binding is None and verdict.reason == "offline"
            return "waking" if asleep and self._wake_agent(profile) else verdict.reason

    def _wake_agent(self, profile: dict) -> bool:
        """Whether an open runs now; when not, the need stays as it is."""
        try:
            return self.opener is not None and self.opener.wake(profile, "inbox") == "waking"
        except DomainError:
            return False
        except Exception:
            LOG.debug("Waking %s for its inbox failed", profile["agent_id"], exc_info=True)
            return False

    def _carries_message(self, reservation: Reservation) -> bool:
        """Whether the notice covers a message of Ordubashy, which makes the turn it starts a message turn."""
        from qorqut.management.identity import configured_ordubashy
        events = tuple(reservation.event_ids)
        if not events:
            return False
        with self._reads("carries_message") as uow:
            sender = configured_ordubashy(uow)
            return sender not in (None, reservation.agent_id) and uow.connection.execute(
                "SELECT 1 FROM inbox_events WHERE source_type='agent_messages' AND actor_id=? "
                f"AND id IN ({','.join('?' * len(events))}) LIMIT 1",
                (sender, *events)).fetchone() is not None

    def _answer(self, delivery: InboxDelivery, reservation: Reservation) -> dict:
        return delivery.announced(self.engine.visibility, reservation.agent_id, reservation.binding.conversation_id,
                                  reservation.event_ids)

    def _update_rows(self, events) -> set:
        """The public ids of the rows of ``events`` that are session updates, as the record says."""
        with self._reads("update_rows") as uow:
            return set(event_ids.names(uow, session_store.update_events(uow.connection, events)).values())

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
                items = without_repeats(page["data"]["items"], self._update_rows(reservation.event_ids))
                page = {**page, "data": {**page["data"], "items": items}}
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
        delivery = InboxDelivery(self.runtime)
        text, shown, built = self._notice(delivery, reservation)
        metadata = {"nudge_attempt": reservation.attempt_id, "nudge_kind": reservation.kind}
        if self.extensions_found and self._carries_message(reservation):
            metadata["message_turn"] = True
        valid = True

        def checkpoint() -> None:
            nonlocal valid
            valid = self.engine.validate(reservation.attempt_id, reservation.binding)
            if not valid:  # the engine has closed the attempt itself
                raise StaleSession()
            # A row that was handled, changed or withdrawn since the text was made is not typed: the next pass makes it anew.
            if built is not None and versions(self._answer(delivery, reservation)) != built:
                self.engine.cancel(reservation.attempt_id, "rows_changed")
                valid = False
                raise StaleSession()
        result = self.arbiter.admit_nudge(reservation.agent_id, reservation.source_key, text, metadata=metadata,
                                          expected_binding=session["id"], on_checkpoint=checkpoint)
        if not valid:
            return "stale"
        state = self._close(reservation.attempt_id, outcome_of(result, reservation.binding))
        if state == STATE_SUBMITTED and shown is not None:
            try:
                delivery.record(reservation.agent_id, reservation.binding.conversation_id, shown, attempt=reservation.attempt_id)
            except Exception:  # the next ``inbox_list`` shows the rows whole once more
                LOG.warning("The rows shown to %s could not be recorded", reservation.agent_id, exc_info=True)
        return state

    def recovery_notice(self, agent_id: str, episode_id: str, *, consumer_id: str) -> dict:
        """Wake the session that lost its context, once per episode. ``consumer_id`` is the conversation of the hook that asked; it has
        to be the live one."""
        if not isinstance(consumer_id, str) or not consumer_id:
            raise DomainError("validation_error", "A recovery notice names the conversation it is for")
        with self._reads("recovery_notice") as uow:
            live = store.live_session(uow.connection, agent_id)
        if live is None or live["conversation_id"] != consumer_id:
            result = InputResult(RESULT_DEFERRED, reason="session_not_current")
        else:
            result = self.arbiter.admit_recovery(agent_id, f"{RECOVERY_KIND}:{episode_id}", RECOVERY_TEXT,
                                                 expected_binding=live["id"], metadata={"episode": episode_id})
        return {"state": result.state, "reason": result.reason, "input_id": result.input_id,
                "binding": result.binding.public() if result.binding else None}

    def status(self, agent_id: str) -> dict:
        """The operator's view, for the live conversation; without one, whatever waits is ``pending``."""
        with self._reads("status") as uow:
            live = store.live_session(uow.connection, agent_id)
        if live is not None:
            return self.engine.status(agent_id, binding=binding_of(live))
        view = self.engine.status(agent_id)
        if view["state"] == "idle":
            return view
        return {**view, "state": "pending", "reason": "asleep" if self._wakeable(agent_id) else "offline"}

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
    """The owner's view of the agent's notice; ``unknown`` while the diagnostics are not available."""
    status, reason = {"state": "unknown"}, "nudge_backend_not_running"
    if backend is not None:
        try:
            status = backend.status(agent_id)
            reason = status.get("reason")
        except DomainError:
            reason = "nudge_status_unavailable"
    last = next(iter(status.get("attempts") or ()), None)
    return {"state": status["state"], "reason": reason, "last_attempt_at": last and (last["settled_at"] or last["prepared_at"])}
