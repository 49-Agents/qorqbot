"""The one opener of a managed agent's session, for every input source.

An agent is off (``desired_state`` stopped: only the owner or Ordubashy's start opens it), or on, and asleep while no host
runs. An opened session is sent a first message, since it may not bind without one, and may bind before it: the owner's
message is its own, every other source sends a notice and delivers its input by its own claim afterwards, so nothing is lost
with a failed open or delivered twice.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import functools
import logging
import threading
import time
import uuid

from qorqut_operations.contracts import DomainError
from qorqut import account_state
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import BLOCKED_TEXT
from qorqut.managed_runtime import clients, mode

from . import briefing, selection, store
from .session_work import SessionWork

LOG = logging.getLogger(__name__)

# The leading tag makes Chat hide these.
WAKE_TEXT = ("<qorqut-wake>\nQorqut started this session because input is waiting for you. It is delivered next; "
             "handle it when it arrives. This notice needs no reply.\n</qorqut-wake>")
ATTENTION_WAKE_TEXT = ("<qorqut-wake>\nQorqut started this session because you hold unfinished work on your Todo. "
                       "The reminder is delivered next; handle it when it arrives. This notice needs no reply.\n</qorqut-wake>")
START_TEXT = f"<qorqut-wake>\n{clients.TAKE_UP_WORK}\n</qorqut-wake>"
OFF_STATES = frozenset({"stopped"})
NOT_WAKEABLE = frozenset({"stopped", "paused"})
OWNER_SOURCES = frozenset({"chat", "telegram"})
# These repeat until someone changes something.
REPEATING = frozenset({"cli_unavailable", "cli_not_signed_in", "resume_failed", "resume_unavailable", "driver_unavailable"})
TRANSIENT = frozenset({"open_busy", "session_opening", "open_timeout", "host_unverified", "session_starting", "session_closed",
                       "host_rejected", "host_busy"})
NOT_OPENABLE = frozenset({"managed_unavailable", "not_managed", "terminal_present"})  # not an alarm
SPACING_SECONDS = 10.0
TRANSIENT_SECONDS = 5.0
BACKOFF_SECONDS = (30.0, 60.0, 120.0, 300.0)
MAX_BACKOFF_SECONDS = 600.0
SESSION_OPENING = ("session_opening", "A session is being opened for this agent; try again in a moment")


def _utc() -> datetime:
    return datetime.now(timezone.utc)


class OpenFailures:
    """Per agent ``(code, since, count)`` while its last opens failed with one ``REPEATING`` code. Memory only."""

    def __init__(self, clock=_utc):
        self._clock, self._guard, self._streaks = clock, threading.Lock(), {}

    def failed(self, agent_id: str, code: str) -> None:
        if code not in REPEATING:
            return self.opened(agent_id)
        with self._guard:
            last, since, count = self._streaks.get(agent_id) or (None, None, 0)
            self._streaks[agent_id] = (code, since, count + 1) if last == code else (code, self._clock(), 1)

    def opened(self, agent_id: str) -> None:
        with self._guard:
            self._streaks.pop(agent_id, None)

    def streak(self, agent_id: str):
        with self._guard:
            return self._streaks.get(agent_id)


FAILURES = OpenFailures()


def _counted(kind: str):
    def wrap(method):
        @functools.wraps(method)
        def call(self, *args, **kwargs):
            with self.work.counted(kind):
                return method(self, *args, **kwargs)
        return call
    return wrap


def _closed(message="This agent's session is not open"):
    return DomainError("session_closed", message)


class SessionOpener:
    """``limits()``: the seconds for a whole open, between polls, and for which an owner's open is remembered. ``wake`` nudges
    the observer; ``failure(error)`` turns a manager's error into the refusal callers show."""

    def __init__(self, runtime, *, managed_of, probe, registry, locks, wake, adopt, limits, failure=None, failures=FAILURES,
                 clock=time.monotonic, sleep=time.sleep, spawn=None, work=None):
        self.runtime, self._managed_of, self.probe, self.registry, self.locks = runtime, managed_of, probe, registry, locks
        self._wake_backend, self._adopt, self._limits = wake, adopt, limits
        self._failure = failure or (lambda error: error)
        self.failures, self._clock, self._sleep, self.work = failures, clock, sleep, work or SessionWork()
        self._spawn = spawn or self.work.spawner("managed-wake")
        self._guard = threading.Lock()
        self._flights: dict[str, threading.Lock] = {}
        self._cool: dict[str, tuple[float, str]] = {}  # no wake before this time, for this reason
        self._streak: dict[str, int] = {}
        self._episodes: dict[str, str] = {}  # one wake notice id until an open succeeds
        self._opens: dict[str, tuple[str, float]] = {}  # the owner message that last opened the agent, until when

    @property
    def database(self):
        return self.runtime.database

    @property
    def managed(self):
        return self._managed_of()

    def _paths(self):
        return getattr(self.runtime, "paths", None)

    def _not_switching(self) -> None:
        if mode.switching(self._paths()):
            raise DomainError("runtime_switching", "Agents are being switched. Try again in a minute.", retryable=True)

    # ----- on, off, offered

    def _recorded(self, agent_id) -> str | None:
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent_id,)).fetchone()
        return row and row["desired_state"]

    def desired(self, agent_id: str) -> str | None:
        """None for an agent that never bound a session, which is on."""
        return self._recorded(agent_id)

    def is_off(self, agent_id: str) -> bool:
        return self.desired(agent_id) in OFF_STATES

    def offered(self, agent_id: str) -> bool:
        """The Learning Applier is offered only in the owner's Testing mode; an unreadable preference is off."""
        from qorqut.agents.roles import LEARNING_APPLIER_ROLE, profile_role
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
            if row is None or profile_role(row) != LEARNING_APPLIER_ROLE:
                return True
            owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
        try:
            from qorqut.dashboard_preferences import testing_mode
            return owner is not None and testing_mode(self.runtime.paths.runtime, owner[0])["enabled"]
        except (DomainError, OSError, AttributeError):
            return False

    def close_unoffered(self, agent_id: str) -> bool:
        try:
            managed = self.managed
            return bool(managed is not None and not self.offered(agent_id) and managed.handle(agent_id) is not None
                        and managed.close(agent_id, "graceful"))
        except Exception:
            LOG.debug("Closing the unoffered agent %s failed", agent_id, exc_info=True)
            return False

    def wakeable(self, agent_id: str, *, owner: bool = False) -> bool:
        return (not mode.is_terminal(self._paths()) and self.managed is not None and self.desired(agent_id) not in NOT_WAKEABLE
                and self.offered(agent_id) and (owner or not self.blocked(agent_id)))

    def blocked(self, agent_id: str) -> bool:
        blocked = getattr(getattr(self.runtime, "compaction", None), "blocked", None)
        return blocked is not None and blocked(agent_id)

    def set_desired(self, agent_id: str, state: str) -> bool:
        """False when the agent never bound a session: there is no row to record the intent in."""
        current = self._recorded(agent_id)
        if current is None:
            return False
        if current != state:
            with store.writes(self.runtime, "native_chat.desired_state") as uow:
                self._record_desired(uow.connection, agent_id, state)
        return True

    @staticmethod
    def _record_desired(conn, agent_id, state) -> None:
        conn.execute("UPDATE native_session_owners SET desired_state=? WHERE agent_id=?", (state, agent_id))
        store.bump(conn, agent_id)

    def stop_all(self) -> None:
        """For a restore: it runs while writes are closed, when ``set_desired`` refuses."""
        with self.database.transaction(operation="native_chat.desired_state") as uow:
            for row in uow.connection.execute("SELECT agent_id FROM native_session_owners WHERE desired_state<>'stopped'").fetchall():
                self._record_desired(uow.connection, row["agent_id"], "stopped")

    def turn_on(self, agent_id: str) -> bool:
        return self.set_desired(agent_id, "running")

    def turn_off(self, agent_id: str) -> bool:
        return self.set_desired(agent_id, "stopped")

    # ----- the owner's own opens

    def _recent_open(self, agent_id) -> str | None:
        with self._guard:
            key, until = self._opens.get(agent_id, (None, 0))
        return key if key is not None and until > self._clock() else None

    def opened_by(self, agent_id: str, key: str) -> bool:
        return key is not None and self._recent_open(agent_id) == key

    @contextmanager
    def owner_on_the_way(self, agent_id: str):
        """Yields whether an open or an owner's message is under way; when not, no open can start inside the block."""
        lock = self._lock(agent_id)
        if not lock.acquire(blocking=False):
            yield True
            return
        try:
            found = self._recent_open(agent_id) is not None
            if not found:
                with self.database.read() as uow:
                    found = store.owner_input_pending(uow.connection, agent_id)
            yield found
        finally:
            lock.release()

    @contextmanager
    def _reported(self, agent_id):
        try:
            yield
        except DomainError as error:
            self._failed(agent_id, error)
            raise self._failure(error) from None

    @_counted("open")
    def open(self, profile: dict, text: str, key: str, new_conversation: bool = False, *, notice: bool = False) -> str:
        """The owner's own open; turns the agent on and returns the binding id. ``notice``: ``text`` is a wake text."""
        agent_id = profile["agent_id"]
        self._not_switching()
        if self.managed is None:
            raise self._failure(DomainError("driver_unavailable", "The session could not be started"))
        if not self.offered(agent_id):
            raise _closed("This agent is not offered while Testing mode is off")
        with self._guard:
            self._opens[agent_id] = (key, self._clock() + self._limits()[2])
        self.turn_on(agent_id)
        blocked = self.blocked(agent_id)
        if blocked and not new_conversation:
            with self._reported(agent_id):  # the message follows into the fresh conversation the ordinary way
                self.runtime.compaction.exit_block(profile)
        total = self._limits()[0]
        deadline = self._clock() + total
        with self._flight(agent_id, deadline, "open_timeout"), self._reported(agent_id):
            found = self._bound(profile, text, key, new_conversation, deadline, total, owner_open=True, briefed=notice)
        if blocked and new_conversation:
            self.runtime.compaction.new_conversation_started(agent_id, self._conversation(agent_id))
        self._opened(agent_id, space=False)
        return found

    # ----- every other source

    def wake(self, profile: dict, source: str, *, wait: bool = False, force: bool = False) -> str:
        """``"live"``, or ``"waking"`` when an open runs in the background. ``force`` is Ordubashy's own start: neither the off
        state nor the pacing holds it back."""
        agent_id = profile["agent_id"]
        self._not_switching()
        if mode.is_terminal(self._paths()) or self.managed is None:
            raise _closed()
        if not self.offered(agent_id):
            raise _closed("This agent is not offered while Testing mode is off")
        if not force and self.desired(agent_id) in NOT_WAKEABLE:
            raise _closed("This agent is turned off")
        # An owner's Chat message has a try of its own elsewhere; one from Telegram has only this.
        if not force and source != "telegram" and account_state.held(agent_id):
            raise _closed("This agent waits for the end of a usage limit")
        if self.blocked(agent_id):
            if not force and source not in OWNER_SOURCES:
                raise _closed(BLOCKED_TEXT)
            self.runtime.compaction.exit_block(profile, wait=wait)
            if not wait:
                return "waking"
        elif not force:
            with self._guard:
                until, code = self._cool.get(agent_id, (None, None))
            if until is not None and self._clock() < until:
                raise DomainError(code, "This agent's session could not be opened a moment ago; it is tried again shortly",
                                  retryable=True)
        if wait:
            total = self._limits()[0]
            deadline = self._clock() + total
            with self.work.counted("wake"), self._flight(agent_id, deadline, SESSION_OPENING[0]):
                return self._woken(profile, source, deadline, total)
        lock = self._lock(agent_id)
        if lock.acquire(blocking=False):
            try:
                self._spawn(self._background, profile, source, lock)
            except BaseException:
                lock.release()
                raise
        return "waking"

    def wake_quietly(self, profile: dict, source: str) -> None:
        try:
            self.wake(profile, source)
        except DomainError:
            LOG.debug("Wake of %s for %s deferred", profile.get("agent_id"), source, exc_info=True)

    def _background(self, profile, source, lock) -> None:
        """``lock`` is the agent's flight, taken by ``wake``."""
        try:
            total = self._limits()[0]
            self._woken(profile, source, self._clock() + total, total)
        except Exception as error:
            LOG.log(logging.DEBUG if isinstance(error, DomainError) else logging.WARNING, "Background wake of %s for %s failed",
                    profile.get("agent_id"), source, exc_info=True)
        finally:
            lock.release()

    def _woken(self, profile, source, deadline, total) -> str:
        agent_id = profile["agent_id"]
        with self._reported(agent_id):
            try:
                if self._live(profile) is None:
                    with self._guard:
                        episode = self._episodes.setdefault(agent_id, uuid.uuid4().hex)
                    text = {"ordubashy": START_TEXT, "attention": ATTENTION_WAKE_TEXT}.get(source, WAKE_TEXT)
                    self._bound(profile, text, f"wake:{episode}", False, deadline, total, briefed=True)
            except DomainError:
                raise
            except Exception:
                LOG.warning("Opening the session of %s failed unexpectedly", agent_id, exc_info=True)
                raise DomainError("driver_unavailable", "The session could not be started") from None
        self._opened(agent_id)
        return "live"

    # ----- closing and opening again

    def _with_briefing(self, text, agent_id) -> str:
        return text + "\n\n" + briefing.wrap(briefing.compose(self.runtime, agent_id))

    @contextmanager
    def _exchange(self, agent_id, replaces, close_seconds):
        """Under the agent's flight: close the running conversation if ``replaces(id)``, and yield the id of one that still
        runs. A failure is neither paced nor counted."""
        with self._flight(agent_id, self._clock() + self._limits()[0], SESSION_OPENING[0]), self.admitted():
            self._require_on(agent_id)
            running = self._conversation(agent_id)
            if running == "":  # a host without a conversation yet: not ours to close
                raise DomainError(*SESSION_OPENING, retryable=True)
            if running is not None and replaces(running):
                self.managed.close(agent_id, "graceful")
                gone = self._clock() + close_seconds
                while self._conversation(agent_id) is not None:
                    if self._clock() >= gone:
                        raise DomainError("close_timeout", "The session did not close in time", retryable=True)
                    self._sleep(self._limits()[1])
                self._require_on(agent_id)  # the owner may have ended it meanwhile
                running = None
            yield running

    def _bound_and_sent(self, profile, text, key, new_conversation, **options) -> str:
        """``_bound``, giving ``text`` to a session that runs already, too."""
        total = self._limits()[0]
        return self._bound(profile, text, key, new_conversation, self._clock() + total, total, to_running=True, **options)

    @_counted("replacement")
    def replace(self, profile: dict, closing: str | None, compose, key: str, *, close_seconds: float = 45.0, handoff=False) -> str:
        """Open a fresh conversation in place of ``closing`` and return its id. ``compose()`` is called once the closed one can
        take nothing more; another conversation that already runs is only given the text. ``handoff``: the text is the staged
        handoff opening, which an ordinary replacement must not overtake."""
        agent_id = profile["agent_id"]
        self._require_managed()
        with self._exchange(agent_id, lambda running: running == closing, close_seconds) as running:
            text = compose()
            if running is None and not handoff:
                text = self._with_briefing(text, agent_id)
            self._bound_and_sent(profile, text, key, running is None, handoff=handoff)
            fresh = self._conversation(agent_id)
            if not fresh or fresh == closing:
                raise DomainError("not_replaced", "The closed conversation was opened again", retryable=True)
            return fresh

    RESTART_NOTICE = ("<qorqut-restart-notice>\nCarry on with what you were doing, and redo that step if it's still "
                      "needed. This notice needs no other reply.\n</qorqut-restart-notice>")

    @_counted("restart")
    def restart(self, profile: dict, text: str | None, key: str, *, between=None, close_seconds: float = 45.0) -> str:
        """Close the session, interrupting its turn, run ``between()`` while none is open, and resume; returns the binding id."""
        self._require_managed()
        self._not_switching()
        with self._exchange(profile["agent_id"], lambda running: True, close_seconds):
            if between is not None:
                between()
            return self._bound_and_sent(profile, self.RESTART_NOTICE + ("" if text is None else "\n" + text), key, False)

    def admitted(self):
        """One writer unit for a whole open, so a stop refuses it before anything is touched or lets it finish."""
        admission = getattr(getattr(self.runtime, "application", None), "writer_admission", None)
        return admission.writer() if admission is not None else nullcontext()

    def _require_managed(self) -> None:
        if self.managed is None:
            raise DomainError("managed_unavailable", "This agent's session is not open")

    def _require_on(self, agent_id: str) -> None:
        if self.desired(agent_id) in NOT_WAKEABLE:
            raise DomainError("agent_off", "This agent is turned off")
        if not self.offered(agent_id):
            raise DomainError("agent_off", "This agent is not offered while Testing mode is off")

    def _conversation(self, agent_id: str) -> str | None:
        """What the agent's host runs: a conversation id, "" while it has none yet, None without a host."""
        try:
            host = self.managed.handle(agent_id)
        except DomainError:
            raise
        except Exception:
            raise DomainError("host_unverified", "A session of this agent could not be verified", retryable=True) from None
        return None if host is None else str(host.record.get("session_id") or "")

    # ----- the open itself

    def _bound(self, profile, text, key, new_conversation, deadline, total, *, handoff=False, owner_open=False,
               briefed=False, to_running=False) -> str:
        """The binding id of the live session, opened with ``text`` as its first message when there is none. ``briefed`` adds the
        startup briefing to a new conversation; ``to_running`` gives ``text`` to a session that runs already, too."""
        agent_id, found = profile["agent_id"], self._live(profile)
        if found is not None:
            if to_running:
                self.managed.send_first(agent_id, text, self.managed.first_message_uuid(agent_id, key, text), deadline)
            return found
        starting = DomainError("session_starting", "The handoff is still opening this conversation", retryable=True)
        if not handoff:
            if not owner_open and self._compaction_replacing(agent_id):
                self._wake_backend()
                raise starting
            workspace = profile["workspace"]
            # A successor that waits for its handoff takes no other first message; only the owner's New conversation gives a
            # paused opening up.
            if compaction_opening.waiting(workspace, None) and not (
                    owner_open and new_conversation and compaction_opening.discard_paused(workspace)):
                if owner_open:
                    if compaction_opening.paused_uncertain(workspace):
                        raise DomainError("resume_failed", "The previous handoff opening could not be confirmed")
                    compaction_opening.rearm(workspace)
                    self._wake_backend()
                raise starting
        with self.admitted():
            opened = self.managed.ensure_open(profile, timeout=total, new_conversation=new_conversation)
            if briefed and not self._is_resumed(agent_id, opened, new_conversation):
                text = self._with_briefing(text, agent_id)
            delivered = text is None  # nothing to hand over
            message_uuid = None if delivered else self.managed.first_message_uuid(agent_id, key, text)
            # A session started here can be live without any message, so it is sent its text before anyone looks for it or is
            # woken for it. One that ran already is sent it only while it is not live, unless ``to_running``.
            if not delivered and (to_running or opened.get("started")):
                self.managed.send_first(agent_id, text, message_uuid, deadline)
                delivered = True
            while True:
                self._wake_backend()
                try:
                    self._adopt(profile)
                except Exception:
                    LOG.debug("Adoption of the new session of %s deferred", agent_id, exc_info=True)
                found = self._live(profile)
                if found is not None:
                    context = getattr(getattr(self.runtime, "resolver", None), "startup_context", None)
                    if delivered and text and context is not None:
                        context.opened(agent_id, found, text)
                    return found
                now = self._clock()
                if not delivered:
                    self.managed.send_first(agent_id, text, message_uuid, deadline)
                    delivered = True
                if now >= deadline:
                    raise DomainError("open_timeout", "The session did not become ready in time", retryable=True)
                self._sleep(self._limits()[1])

    def _is_resumed(self, agent_id, opened, new_conversation) -> bool:
        if new_conversation:
            return False
        opened = opened if isinstance(opened, dict) else {}
        if opened.get("resumed") is not None:
            return bool(opened["resumed"])
        with self.database.read() as uow:
            chosen = selection.selected(uow.connection, agent_id)
        return bool(chosen and chosen.conversation_id) and opened.get("session_id") in (None, "", chosen.conversation_id)

    def _live(self, profile) -> str | None:
        """The binding id of a verified session whose transcript path is known, or not needed."""
        with self.locks(profile["agent_id"]):
            observed = self.probe.observe(profile)
            reconciled = self.registry.reconcile(profile, observed)
        session, seen = reconciled.session, observed.observation
        ready = reconciled.live and session is not None and (session["transcript_path"] or seen is None or not seen.capture_enabled)
        return session["id"] if ready else None

    def _compaction_replacing(self, agent_id: str) -> bool:
        controller = getattr(self.runtime, "compaction", None)
        try:
            return bool(controller is not None and controller.replacing(agent_id))
        except Exception:
            LOG.debug("The compaction of %s could not be read for a wake", agent_id, exc_info=True)
            return False

    # ----- one open at a time, pacing

    def forget(self, agent_id: str) -> None:
        with self._guard:
            lock = self._flights.get(agent_id)
            if lock is not None and not lock.locked():
                del self._flights[agent_id]
            for table in (self._cool, self._streak, self._episodes, self._opens):
                table.pop(agent_id, None)
        self.failures.opened(agent_id)

    def _lock(self, agent_id: str) -> threading.Lock:
        with self._guard:
            return self._flights.setdefault(agent_id, threading.Lock())

    def busy(self, agent_id: str) -> bool:
        return self._lock(agent_id).locked()

    @contextmanager
    def _flight(self, agent_id: str, deadline: float, code: str):
        lock = self._lock(agent_id)
        while not lock.acquire(blocking=False):
            if self._clock() >= deadline:
                raise DomainError(code, SESSION_OPENING[1], retryable=True)
            self._sleep(self._limits()[1])
        try:
            yield
        finally:
            lock.release()

    def _failed(self, agent_id: str, error: DomainError) -> None:
        code = getattr(error, "code", "") or ""
        with self._guard:
            delay = TRANSIENT_SECONDS if code in TRANSIENT else MAX_BACKOFF_SECONDS
            if code not in TRANSIENT | NOT_OPENABLE:
                step = self._streak.get(agent_id, 0)
                self._streak[agent_id] = step + 1
                delay = (*BACKOFF_SECONDS, MAX_BACKOFF_SECONDS)[min(step, len(BACKOFF_SECONDS))]
            self._cool[agent_id] = (self._clock() + delay, code)
        if code not in NOT_OPENABLE:
            self.failures.failed(agent_id, code)

    def _opened(self, agent_id: str, *, space: bool = True) -> None:
        """``space`` keeps an input that closes its session again from waking it in a loop."""
        with self._guard:
            self._streak.pop(agent_id, None)
            self._episodes.pop(agent_id, None)
            self._cool.pop(agent_id, None)
            if space:
                self._cool[agent_id] = (self._clock() + SPACING_SECONDS, "session_starting")
        self.failures.opened(agent_id)
