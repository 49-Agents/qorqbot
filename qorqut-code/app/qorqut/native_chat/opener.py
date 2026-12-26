"""The one opener of a managed agent's session, used by every input source, and the agent's on/off state.

A managed session closes after 15 idle minutes and is opened again by the next input. Three words say where an agent stands:

* **asleep** - no host runs for it (never started, idle close, service restart, a crash);
* **off**    - ``native_session_owners.desired_state == 'stopped'``: the owner ended its session, or Ordubashy killed the worker;
* **on**     - anything else.

An asleep-and-on agent is opened by whatever reaches it. An off agent is opened only by the owner's own input (Chat, Telegram,
which also turn it on) or, for a worker, by Ordubashy's start and restart. Idle close, a service restart and a crashed host
change nothing about on/off. ``paused`` (nothing writes it today) is never woken either.

``SessionOpener.open`` is the flow the owner's Chat message always used, generalised: make the host ready
(``ManagedRuntime.ensure_open``, which keeps the limit of concurrent starts and answers ``open_busy`` beyond it), then wait for
the session to be bound, handing the first message to the host (``send_first``) when the session does not announce itself.
Binding cannot appear before the client has taken up a first message, and the host sends a session none of its own, so:

* an owner message is its own first message (the arbiter then recognises its uuid and types it once);
* every other input source wakes the agent with a short notice (``WAKE_TEXT``; ``START_TEXT`` for Ordubashy's own start of an
  agent, where no input waits) as that first message and then delivers its input the ordinary way, through its own record: the
  nudge engine's attempt, the reminder claim, the Telegram queue, the broadcast delivery. The notice carries no input and no secret, so a failed open leaves every input exactly as it was, and an input is
  delivered once, by its own claim, never by the wake.

A wake that resumes an existing conversation carries no startup briefing: the inbox already delivers each new event, so the wake
notice is sent alone. Only a new conversation carries the startup briefing (a wake/notice open that starts a fresh conversation,
or Qorqut's opening of a new conversation); an owner Chat message opens the session as itself and has no briefing attached.

An agent blocked on a context that stays too large (``docs/COMPACTION.md``, "Blocked") is opened only by the owner's own
input and by Ordubashy's start and restart, each with one fresh conversation from the bounded opening; every other wake is
refused and its input waits.

One open per agent at a time (``_flights``); an owner or a synchronous caller waits for the open in progress and then finds the
session bound, any other source is told it is already waking. Non-owner sources are paced (``_cooldown``): nothing retries faster
than the source's own wait/retry loop, and a failing open backs off up to ``MAX_BACKOFF_SECONDS``.

``SessionOpener.replace`` is not an input source: it closes a running conversation and opens a fresh one in its place, under the
same flight, for Qorqbot's own compaction (``native_chat/compaction.py``, ``docs/COMPACTION.md``).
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
from . import briefing
from .session_work import SessionWork

LOG = logging.getLogger(__name__)

# Starts with an opening tag, so Chat shows it as an internal notice and not as something the owner said.
WAKE_TEXT = ('<qorqut-wake>\nQorqut started this session because input is waiting for you. It is delivered next; '
             'handle it when it arrives. This notice needs no reply.\n</qorqut-wake>')
ATTENTION_WAKE_TEXT = ('<qorqut-wake>\nQorqut started this session because you hold unfinished work on your Todo. '
                       'The reminder is delivered next; handle it when it arrives. This notice needs no reply.\n</qorqut-wake>')
# The first message of an agent that Ordubashy starts or restarts: nothing is waiting for it, so the notice says what to do.
START_TEXT = f"<qorqut-wake>\n{clients.TAKE_UP_WORK}\n</qorqut-wake>"
OFF_STATES = frozenset({"stopped"})
# What a source never wakes: off, and paused (a recorded intent not to run).
NOT_WAKEABLE = frozenset({"stopped", "paused"})
# The sources that are the owner's own words (they turn an off agent on; none opens an agent the product does not offer).
OWNER_SOURCES = frozenset({"chat", "telegram"})
# Open failures that repeat until someone changes something; pacing backs off between attempts.
REPEATING = frozenset({"cli_unavailable", "cli_not_signed_in", "resume_failed", "resume_unavailable", "driver_unavailable"})
# A host that is merely busy, starting or slow: asked again soon, never an alarm.
TRANSIENT = frozenset({"open_busy", "session_opening", "open_timeout", "host_unverified", "session_starting", "session_closed",
                       "host_rejected", "host_busy"})
# What an agent answers when nothing can open it here (no managed runtime composed, or the installation runs its agents in
# terminals): not an alarm.
NOT_OPENABLE = frozenset({"managed_unavailable", "not_managed", "terminal_present"})
SWITCHING = ("runtime_switching", "Agents are being switched. Try again in a minute.")
SPACING_SECONDS = 10.0
TRANSIENT_SECONDS = 5.0
BACKOFF_SECONDS = (30.0, 60.0, 120.0, 300.0)
MAX_BACKOFF_SECONDS = 600.0
# A quiet pause after an open in progress or a busy host: the callers' own loops (3 s pass, Telegram backoff) are not faster.
SESSION_OPENING = ("session_opening", "A session is being opened for this agent; try again in a moment")


def _utc() -> datetime:
    return datetime.now(timezone.utc)


class OpenFailures:
    """The streak of failed opens per agent: ``(code, since, count)`` while the last opens failed
    with one of the ``REPEATING`` codes. Memory only; a service restart starts the count again."""

    def __init__(self, clock=_utc):
        self._clock, self._guard, self._streaks = clock, threading.Lock(), {}

    def failed(self, agent_id: str, code: str) -> None:
        with self._guard:
            current = self._streaks.get(agent_id)
            if code not in REPEATING:
                self._streaks.pop(agent_id, None)
                return
            if current is None or current[0] != code:
                self._streaks[agent_id] = (code, self._clock(), 1)
            else:
                self._streaks[agent_id] = (code, current[1], current[2] + 1)

    def opened(self, agent_id: str) -> None:
        with self._guard:
            self._streaks.pop(agent_id, None)

    def streak(self, agent_id: str):
        with self._guard:
            return self._streaks.get(agent_id)


FAILURES = OpenFailures()


def _counted(kind: str):
    """The whole call is session work: refused while a hold is set, and waited for by the one who set it (``session_work.py``)."""
    def wrap(method):
        @functools.wraps(method)
        def call(self, *args, **kwargs):
            with self.work.counted(kind):
                return method(self, *args, **kwargs)
        return call
    return wrap


class SessionOpener:
    """See the module text. ``managed_of()`` returns the ``ManagedRuntime`` (or None while it is not composed). ``probe``, ``registry`` and
    ``locks`` are the native Chat's own; ``wake`` nudges the backend observer; ``adopt(profile)`` lets Chat adopt the new
    conversation; ``limits()`` returns ``(total, poll, record)`` seconds read late (tests change them);
    ``failure(error)`` turns a manager error into the refusal callers show (default: unchanged). ``work`` counts every open,
    close and replacement until it ends (``session_work.py``): stopping Chat refuses new ones and waits for the rest."""

    def __init__(self, runtime, *, managed_of, probe, registry, locks, wake, adopt, limits, failure=None, failures=FAILURES,
                 clock=time.monotonic, sleep=time.sleep, spawn=None, work=None):
        self.runtime, self._managed_of, self.probe, self.registry, self.locks = runtime, managed_of, probe, registry, locks
        self._wake_backend, self._adopt, self._limits = wake, adopt, limits
        self._failure = failure or (lambda error: error)
        self.failures, self._clock, self._sleep = failures, clock, sleep
        self.work = work or SessionWork()
        self._spawn = spawn or self.work.spawner("managed-wake")
        self._guard = threading.Lock()
        self._flights: dict[str, threading.Lock] = {}
        self._cool: dict[str, tuple[float, str]] = {}
        self._streak: dict[str, int] = {}
        self._episodes: dict[str, str] = {}
        # The pinless owner message that last opened (or tried to open) each agent: ``agent_id -> (key, expires)``. A retry of it,
        # after the open gave up while the host kept starting, is admitted for the session that has come up.
        self._opens: dict[str, tuple[str, float]] = {}

    @property
    def database(self):
        return self.runtime.database

    def _paths(self):
        return getattr(self.runtime, "paths", None)

    def _terminals(self) -> bool:
        """Whether the installation runs its agents in terminals now (asked every time): nothing is opened or woken then."""
        return mode.is_terminal(self._paths())

    @property
    def managed(self):
        """The managed runtime, read late: it may be composed or replaced after the opener was built."""
        return self._managed_of()

    # ----- on / off ---------------------------------------------------------------------------------------------------

    def desired(self, agent_id: str) -> str | None:
        """``native_session_owners.desired_state`` of this agent, or None when it never bound a session (it is then on)."""
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent_id,)).fetchone()
        return row["desired_state"] if row is not None else None

    def is_off(self, agent_id: str) -> bool:
        return self.desired(agent_id) in OFF_STATES

    def offered(self, agent_id: str) -> bool:
        """Whether the product offers this agent. The Learning Applier (shown as Overseer) is offered only while the owner's Testing
        mode is on, whether or not it ever had a session: while it is off the agent does not run and nothing is sent to it. Every
        other agent is always offered. An unreadable preference counts as off, as it does on the dashboard."""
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
        """Close the running session of an agent the product does not offer (the Learning Applier while Testing mode is off), as an
        idle close does: ``desired_state`` is left alone, so its needs are delivered once it is offered again. True when a close
        was asked for. Never raises."""
        try:
            managed = self.managed
            if managed is None or self.offered(agent_id) or managed.handle(agent_id) is None:
                return False
            return bool(managed.close(agent_id, "graceful"))
        except Exception:  # noqa: BLE001 - asked again on the next pass
            LOG.debug("Closing the unoffered agent %s failed", agent_id, exc_info=True)
            return False

    def wakeable(self, agent_id: str, *, owner: bool = False) -> bool:
        """Whether an input may open this agent's session: managed runtime composed, not off or paused, and the agent is one the
        product offers (``offered``). Not even the owner's own input opens an agent that is not offered. A blocked agent is
        opened for the ``owner``'s input only."""
        return (not self._terminals() and self.managed is not None and self.desired(agent_id) not in NOT_WAKEABLE
                and self.offered(agent_id) and (owner or not self.blocked(agent_id)))

    def blocked(self, agent_id: str) -> bool:
        """Whether the agent is stopped because its input is too large for its context (``native_chat/compaction.py``)."""
        blocked = getattr(getattr(self.runtime, "compaction", None), "blocked", None)
        return blocked is not None and blocked(agent_id)

    def set_desired(self, agent_id: str, state: str) -> bool:
        """Record the intent durably (the Chat view moves with it). False when there is no owner row to write: an agent that never
        bound a session has nothing recorded and is on."""
        from . import store
        with self.database.read() as uow:
            row = uow.connection.execute("SELECT desired_state FROM native_session_owners WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            return False
        if row["desired_state"] == state:
            return True
        with self.database.transaction(operation="native_chat.desired_state") as uow:
            self.runtime.application.ensure_writes_open(uow)
            uow.connection.execute("UPDATE native_session_owners SET desired_state=? WHERE agent_id=?", (state, agent_id))
            store.bump(uow.connection, agent_id)
        return True

    def stop_all(self) -> None:
        """Turn every agent with a session record off. For a restore: it runs while Qorqbot is stopped and the gate is still
        closed, where ``set_desired`` refuses. An agent without a record stays as it is."""
        from . import store
        with self.database.transaction(operation="native_chat.desired_state") as uow:
            rows = uow.connection.execute("SELECT agent_id FROM native_session_owners WHERE desired_state<>'stopped'").fetchall()
            for row in rows:
                uow.connection.execute("UPDATE native_session_owners SET desired_state='stopped' WHERE agent_id=?", (row["agent_id"],))
                store.bump(uow.connection, row["agent_id"])

    def turn_on(self, agent_id: str) -> bool:
        return self.set_desired(agent_id, "running")

    def turn_off(self, agent_id: str) -> bool:
        return self.set_desired(agent_id, "stopped")

    # ----- the owner's own opens --------------------------------------------------------------------------------------

    def opened_by(self, agent_id: str, key: str) -> bool:
        with self._guard:
            found = self._opens.get(agent_id)
            return found is not None and found[0] == key and found[1] > self._clock()

    @contextmanager
    def owner_on_the_way(self, agent_id: str):
        """Whether the owner has something on its way to this agent, for a caller about to close its session: an open in
        progress (of any source: its flight is held), an owner's open recorded in the last ``limits()[2]`` seconds, or an
        owner message not typed yet. Never waits. When it yields False, the agent's flight is held for the block, so that no
        open starts inside it."""
        lock = self._lock(agent_id)
        if not lock.acquire(blocking=False):
            yield True
            return
        try:
            with self._guard:
                opened = self._opens.get(agent_id)
            found = opened is not None and opened[1] > self._clock()
            if not found:
                from . import store
                with self.database.read() as uow:
                    found = store.owner_input_pending(uow.connection, agent_id)
            yield found
        finally:
            lock.release()

    @_counted("open")
    def open(self, profile: dict, text: str, key: str, new_conversation: bool = False, *, notice: bool = False) -> str:
        """The owner's message opens the agent: its session is made ready and bound, the message handed to the host as its first
        message (the admitted input carries the same uuid, so it is typed once). Returns the binding id the message is admitted for;
        ``DomainError`` with the refusal code when it cannot be opened. Turns the agent on. Waits for an open in progress.
        ``notice`` is the wake text sent for an upload, rather than the owner's own message."""
        agent_id = profile["agent_id"]
        if mode.switching(self._paths()):
            raise DomainError(*SWITCHING, retryable=True)
        if self.managed is None:
            raise self._failure(DomainError("driver_unavailable", "The session could not be started"))
        if not self.offered(agent_id):
            raise DomainError("session_closed", "This agent is not offered while Testing mode is off")
        with self._guard:
            self._opens[agent_id] = (key, self._clock() + self._limits()[2])
        self.turn_on(agent_id)
        blocked = self.blocked(agent_id)
        if blocked and not new_conversation:
            # The message is not the opening: it follows into the fresh conversation the ordinary way, once.
            try:
                self.runtime.compaction.exit_block(profile)
            except DomainError as error:
                self._failed(agent_id, error)
                raise self._failure(error) from None
        total = self._limits()[0]
        deadline = self._clock() + total
        with self._flight(agent_id, deadline, "open_timeout"):
            try:
                if notice:
                    found = self._bind_notice(profile, text, key, new_conversation, deadline, total, owner_open=True)
                else:
                    found = self._bound(profile, text, key, new_conversation, deadline, total, owner_open=True)
            except DomainError as error:
                self._failed(agent_id, error)
                raise self._failure(error) from None
        if blocked and new_conversation:
            self.runtime.compaction.new_conversation_started(agent_id, self._conversation(agent_id))
        self._opened(agent_id, space=False)
        return found

    # ----- every other source -----------------------------------------------------------------------------------------

    def wake(self, profile: dict, source: str, *, wait: bool = False, force: bool = False) -> str:
        """Open an asleep-and-on agent for an input that is not the owner's Chat message.

        ``"live"`` when its session is bound (``wait=True`` waits for the open, an open in progress included, within the usual
        45 seconds); ``"waking"`` when an open runs or was started in the background (``wait=False``: nothing here blocks the
        caller, the source asks again on its own schedule). ``DomainError`` (``retryable``) when it must not or cannot be opened now:
        off, paced, busy or failed; the code is the reason. The input itself is never carried or marked here.

        ``force`` is Ordubashy's start and restart of a worker: neither the off state nor the pacing holds it back (it has just
        turned the agent on), and a failure is still recorded. It also ends a block, as the owner's own sources do."""
        agent_id = profile["agent_id"]
        if mode.switching(self._paths()):
            raise DomainError(*SWITCHING, retryable=True)
        if self._terminals():
            # A terminal agent that is not running receives nothing until it is started: no wake, quiet and not paced.
            raise DomainError("session_closed", "This agent's session is not open")
        if self.managed is None:
            raise DomainError("session_closed", "This agent's session is not open")
        if not self.offered(agent_id):
            raise DomainError("session_closed", "This agent is not offered while Testing mode is off")
        if not force and self.desired(agent_id) in NOT_WAKEABLE:
            raise DomainError("session_closed", "This agent is turned off")
        # An owner's Chat message has its own try (``NativeChat.send``); one from Telegram has only this.
        if not force and source != "telegram" and account_state.held(agent_id):
            raise DomainError("session_closed", "This agent waits for the end of a usage limit")
        if self.blocked(agent_id):
            if not force and source not in OWNER_SOURCES:
                raise DomainError("session_closed", BLOCKED_TEXT)
            self.runtime.compaction.exit_block(profile, wait=wait)
            if not wait:
                return "waking"
        elif not force:
            self._paced(agent_id)
        if wait:
            total = self._limits()[0]
            deadline = self._clock() + total
            with self.work.counted("wake"), self._flight(agent_id, deadline, SESSION_OPENING[0]):
                return self._woken(profile, source, deadline, total)
        lock = self._lock(agent_id)
        if not lock.acquire(blocking=False):
            return "waking"
        try:
            self._spawn(self._background, profile, source, lock)
        except BaseException:
            lock.release()
            raise
        return "waking"

    def wake_quietly(self, profile: dict, source: str) -> None:
        """``wake`` in the background for a source that has no result to give (reminders, overseer, Ordubashy's inbox): whatever
        stops it is already recorded for pacing."""
        try:
            self.wake(profile, source)
        except DomainError:
            LOG.debug("Wake of %s for %s deferred", profile.get("agent_id"), source, exc_info=True)

    def _background(self, profile, source, lock) -> None:
        try:
            deadline = self._clock() + self._limits()[0]
            self._woken(profile, source, deadline, self._limits()[0])
        except DomainError:
            LOG.debug("Background wake of %s for %s failed", profile.get("agent_id"), source, exc_info=True)
        except Exception:  # noqa: BLE001 - nothing may escape a thread of the service
            LOG.warning("Background wake of %s for %s failed", profile.get("agent_id"), source, exc_info=True)
        finally:
            lock.release()

    def _woken(self, profile, source, deadline, total) -> str:
        """Under the agent's flight: the session is already bound (another open finished first), or it is opened now."""
        agent_id = profile["agent_id"]
        try:
            if self._live(profile) is not None:
                self._opened(agent_id)
                return "live"
            with self._guard:
                episode = self._episodes.setdefault(agent_id, uuid.uuid4().hex)
            text = START_TEXT if source == "ordubashy" else ATTENTION_WAKE_TEXT if source == "attention" else WAKE_TEXT
            self._bind_notice(profile, text, f"wake:{episode}", False, deadline, total)
        except DomainError as error:
            self._failed(agent_id, error)
            raise self._failure(error) from None
        except Exception:  # noqa: BLE001 - an unexpected failure is paced like any other, never retried at once
            LOG.warning("Opening the session of %s failed unexpectedly", agent_id, exc_info=True)
            error = DomainError("driver_unavailable", "The session could not be started")
            self._failed(agent_id, error)
            raise self._failure(error) from None
        self._opened(agent_id)
        return "live"

    def _bind_notice(self, profile, text, key, new_conversation, deadline, total, *, owner_open=False):
        agent_id = profile['agent_id']

        def first(opened):
            if self._is_resumed(agent_id, opened, new_conversation):
                return text
            return text + '\n\n' + briefing.wrap(briefing.compose(self.runtime, agent_id))

        return self._bound(profile, text, key, new_conversation, deadline, total, owner_open=owner_open, prepare_first=first)

    def _is_resumed(self, agent_id, opened, new_conversation):
        if new_conversation:
            return False
        if isinstance(opened, dict) and opened.get('resumed') is not None:
            return bool(opened['resumed'])
        session_id = opened.get('session_id') if isinstance(opened, dict) else None
        selected = self._selected_conversation(agent_id)
        if session_id:
            return selected is not None and session_id == selected
        return selected is not None

    def _selected_conversation(self, agent_id):
        from .selection import selected
        with self.database.read() as uow:
            chosen = selected(uow.connection, agent_id)
        return chosen.conversation_id if chosen else None

    # ----- replacing a conversation (Qorqbot's own compaction) --------------------------------------------------------

    @_counted("replacement")
    def replace(self, profile: dict, closing: str | None, compose, key: str, *, close_seconds: float = 45.0, handoff=False) -> str:
        """Close the agent's conversation ``closing`` and open a fresh one whose next message after its instructions is the text
        ``compose()`` returns. ``closing`` is None when there is no current conversation to close. Returns the fresh conversation's id.
        The callers are ``native_chat/compaction.py`` and
        ``experience/runs.py`` (a scheduled workflow run starts in a fresh conversation). ``handoff`` says the text is the staged
        handoff opening itself (compaction): an ordinary replacement is refused while such an opening still waits for its successor.

        All of it runs under the agent's flight: no wake and no owner open can start a session between the close and the open,
        which would resume the conversation just closed. They wait, and find the fresh one bound. ``compose`` is called once the
        closed conversation can take nothing more, so its text can account for everything that reached it.

        This is not an input source. An agent that is off or paused is refused (``agent_off``) and never turned on; nothing is
        turned off (the host is asked to close gracefully, as an idle close does); a failure is neither paced nor counted in the
        failure streak. Only ``closing`` is ever closed: when another conversation already runs (an
        earlier try got that far) it is only given the text. The fresh conversation becomes the selected one when it binds, as
        any new conversation does; until then the closed one stays selected, so a replacement that fails before that leaves the
        agent asleep and its next input resumes the conversation that was closed. ``DomainError`` when it was not replaced."""
        agent_id, managed = profile["agent_id"], self.managed
        if managed is None:
            raise DomainError("managed_unavailable", "This agent's session is not open")
        total, poll = self._limits()[:2]
        with self._flight(agent_id, self._clock() + total, SESSION_OPENING[0]), self.admitted():
            self._require_on(agent_id)
            running = self._conversation(agent_id)
            if running == "":
                raise DomainError(*SESSION_OPENING, retryable=True)      # a host that has no conversation yet: not ours to close
            if running is not None and running == closing:
                managed.close(agent_id, "graceful")
                gone = self._clock() + close_seconds
                while self._conversation(agent_id) is not None:
                    if self._clock() >= gone:
                        raise DomainError("close_timeout", "The session did not close in time", retryable=True)
                    self._sleep(poll)
                self._require_on(agent_id)                               # the owner may have ended it while it closed
                running = None
            text = compose()
            if running is None and not handoff:
                text += '\n\n' + briefing.wrap(briefing.compose(self.runtime, agent_id))
            deadline = self._clock() + total
            self._bound(profile, text, key, running is None, deadline, total, handoff=handoff)
            # A session that was already bound when ``_bound`` looked was not given the text by it; the host keeps one copy of
            # this uuid, so giving it again is harmless.
            managed.send_first(agent_id, text, managed.first_message_uuid(agent_id, key, text), deadline)
            fresh = self._conversation(agent_id)
            if not fresh or fresh == closing:
                raise DomainError("not_replaced", "The closed conversation was opened again", retryable=True)
            return fresh

    # Sent first by every restart: the client records a step the restart cut off as stopped by the user.
    RESTART_NOTICE = ("<qorqut-restart-notice>\nCarry on with what you were doing, and redo that step if it's still "
                      "needed. This notice needs no other reply.\n</qorqut-restart-notice>")

    @_counted("restart")
    def restart(self, profile: dict, text: str | None, key: str, *, between=None, close_seconds: float = 45.0) -> str:
        """Close the agent's open session, run ``between()`` (a change that needs no session open, such as its client), and open it
        again, resuming the conversation the agent's client can resume (a conversation of the other client cannot be: the
        agent then starts a fresh one). The first message is ``RESTART_NOTICE``, followed by ``text`` when given; the host keeps
        one copy of a message uuid, so a retry with the same ``key`` sends it once. Returns the new session's binding id.

        The owner accepts that a restart interrupts the turn that runs (the close is graceful: it stops the turn and ends the
        client). Used for every restart Qorqbot makes: a sign-in change (``account_switch.py``), an extension change
        (``extension_restart.py``), a Google or WhatsApp link. Like ``replace``: all of it runs under the agent's flight, so no
        wake or owner open starts a session in between; an agent that is off or paused is refused (``agent_off``) and never
        turned on; no failure is paced or counted. ``DomainError`` when the session was not restarted."""
        agent_id, managed = profile["agent_id"], self.managed
        if managed is None:
            raise DomainError("managed_unavailable", "This agent's session is not open")
        if mode.switching(self._paths()):
            raise DomainError(*SWITCHING, retryable=True)
        total, poll = self._limits()[:2]
        with self._flight(agent_id, self._clock() + total, SESSION_OPENING[0]), self.admitted():
            self._require_on(agent_id)
            running = self._conversation(agent_id)
            if running == "":
                raise DomainError(*SESSION_OPENING, retryable=True)      # a host that has no conversation yet: not ours to close
            if running is not None:
                managed.close(agent_id, "graceful")
                gone = self._clock() + close_seconds
                while self._conversation(agent_id) is not None:
                    if self._clock() >= gone:
                        raise DomainError("close_timeout", "The session did not close in time", retryable=True)
                    self._sleep(poll)
                self._require_on(agent_id)                               # the owner may have ended it while it closed
            if between is not None:
                between()
            deadline = self._clock() + total
            message = self.RESTART_NOTICE if text is None else self.RESTART_NOTICE + "\n" + text
            binding = self._bound(profile, message, key, False, deadline, total)
            managed.send_first(agent_id, message, managed.first_message_uuid(agent_id, key, message), deadline)
            return binding

    def admitted(self):
        """A writer unit for a whole open, or for a close and the open that follows it. Binding a new session needs one, and a stop
        or a recovery window refuses new ones but lets admitted work finish. So either nothing is touched, or it is completed."""
        admission = getattr(getattr(self.runtime, "application", None), "writer_admission", None)
        return admission.writer() if admission is not None else nullcontext()

    def _require_on(self, agent_id: str) -> None:
        if self.desired(agent_id) in NOT_WAKEABLE:
            raise DomainError("agent_off", "This agent is turned off")
        if not self.offered(agent_id):
            raise DomainError("agent_off", "This agent is not offered while Testing mode is off")

    def _conversation(self, agent_id: str) -> str | None:
        """The conversation the agent's host runs: its id, "" while the host has none yet, None when no host runs."""
        try:
            host = self.managed.handle(agent_id)
        except DomainError:
            raise
        except Exception:  # noqa: BLE001 - the manager's ``HostUnverified``: such a host is not known to be gone
            raise DomainError("host_unverified", "A session of this agent could not be verified", retryable=True) from None
        return None if host is None else str(host.record.get("session_id") or "")

    # ----- the open itself --------------------------------------------------------------------------------------------

    def _bound(self, profile, text, key, new_conversation, deadline, total, *, handoff=False, owner_open=False,
               prepare_first=None) -> str:
        """Make the host ready, then wait for the session to bind; the first message goes to the host at once, since the host sends
        a session none of its own and nothing binds before the client has taken one up. Raises the manager's error."""
        agent_id = profile["agent_id"]
        found = self._live(profile)
        if found is not None:
            return found
        if not handoff and not owner_open and self._compaction_replacing(agent_id):
            # The conversation that filed its handoff is being replaced now. Opening it would resume the one the replacement
            # is about to close, and that close stops whatever turn the open starts. The input waiting for this
            # agent is delivered to the fresh conversation by its own claim, so the source is told to come back.
            self._wake_backend()
            raise DomainError("session_starting", "The handoff is still opening this conversation", retryable=True)
        if not handoff and compaction_opening.waiting(profile["workspace"], None):
            # An ordinary open cannot use its first message to bind a successor that still needs its handoff.
            # An explicit owner open can rearm delivery, then leave the flight free for the compaction controller. The owner's
            # New conversation gives up a paused opening, received or not, and opens the fresh conversation normally.
            discarded = owner_open and new_conversation and compaction_opening.discard_paused(profile["workspace"])
            if not discarded:
                if owner_open:
                    if compaction_opening.paused_uncertain(profile["workspace"]):
                        raise DomainError("resume_failed", "The previous handoff opening could not be confirmed")
                    compaction_opening.rearm(profile["workspace"])
                    self._wake_backend()
                raise DomainError("session_starting", "The handoff is still opening this conversation", retryable=True)
        with self.admitted():
            return self._opened_and_bound(profile, text, key, new_conversation, deadline, total, prepare_first)

    def _opened_and_bound(self, profile, text, key, new_conversation, deadline, total, prepare_first) -> str:
        agent_id, poll = profile["agent_id"], self._limits()[1]
        opened = self.managed.ensure_open(profile, timeout=total, new_conversation=new_conversation)
        if prepare_first is not None:
            text = prepare_first(opened)
        message_uuid = self.managed.first_message_uuid(agent_id, key, text) if text is not None else None
        delivered = text is None      # no text: nothing to hand over
        while True:
            self._wake_backend()
            try:
                self._adopt(profile)
            except Exception:  # noqa: BLE001 - the observer pass retries; adoption is not this call's failure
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
            self._sleep(poll)

    def _live(self, profile) -> str | None:
        """The binding id of the agent's session when it is bound with a transcript Chat can show, else None."""
        with self.locks(profile["agent_id"]):
            observed = self.probe.observe(profile)
            reconciled = self.registry.reconcile(profile, observed)
        if reconciled.live and reconciled.session is not None:
            capture = observed.observation is not None and observed.observation.capture_enabled
            # The transcript path the session row carries is where the file will be, not a file that exists yet.
            if reconciled.session["transcript_path"] or not capture:
                return reconciled.session["id"]
        return None

    def _compaction_replacing(self, agent_id: str) -> bool:
        """Whether Qorqbot's own compaction is replacing this agent's conversation now (``native_chat/compaction.py``). An
        open never fails because the controller could not be asked: an answer other than yes leaves the open as it was."""
        controller = getattr(self.runtime, "compaction", None)
        try:
            return bool(controller is not None and controller.replacing(agent_id))
        except Exception:  # noqa: BLE001
            LOG.debug("The compaction of %s could not be read for a wake", agent_id, exc_info=True)
            return False

    # ----- one open at a time, pacing ---------------------------------------------------------------------------------

    def forget(self, agent_id: str) -> None:
        """Drop what is kept in memory for an agent that will not open again (a session that ended)."""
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
        """Whether an open, a restart or a replacement of this agent's session is under way."""
        return self._lock(agent_id).locked()

    def _flight(self, agent_id: str, deadline: float, error: str):
        opener = self

        class Flight:
            def __enter__(self):
                lock = opener._lock(agent_id)
                while not lock.acquire(blocking=False):
                    if opener._clock() >= deadline:
                        raise DomainError(error, "A session is being opened for this agent; try again in a moment", retryable=True)
                    opener._sleep(opener._limits()[1])
                self.lock = lock

            def __exit__(self, *exc):
                self.lock.release()
        return Flight()

    def _paced(self, agent_id: str) -> None:
        with self._guard:
            held = self._cool.get(agent_id)
        if held is not None and self._clock() < held[0]:
            raise DomainError(held[1], "This agent's session could not be opened a moment ago; it is tried again shortly", retryable=True)

    def _failed(self, agent_id: str, error: DomainError) -> None:
        code = getattr(error, "code", "") or ""
        if code in TRANSIENT:
            delay = TRANSIENT_SECONDS
        elif code in NOT_OPENABLE:
            delay = MAX_BACKOFF_SECONDS
        else:
            with self._guard:
                step = self._streak.get(agent_id, 0)
                self._streak[agent_id] = step + 1
            delay = BACKOFF_SECONDS[step] if step < len(BACKOFF_SECONDS) else MAX_BACKOFF_SECONDS
        with self._guard:
            self._cool[agent_id] = (self._clock() + delay, code)
        if code not in NOT_OPENABLE:
            self.failures.failed(agent_id, code)

    def _opened(self, agent_id: str, *, space: bool = True) -> None:
        """``space``: a wake that succeeded is not repeated within ``SPACING_SECONDS`` (an input that keeps closing its session again
        cannot spin); the owner's own open is not a wake and starts no spacing."""
        with self._guard:
            self._streak.pop(agent_id, None)
            self._episodes.pop(agent_id, None)
            if space:
                self._cool[agent_id] = (self._clock() + SPACING_SECONDS, "session_starting")
            else:
                self._cool.pop(agent_id, None)
        self.failures.opened(agent_id)


def request_wake(runtime, agent_id: str, source: str) -> bool:
    """For a source that only has a runtime in hand (overseer, reminders): start waking this agent in the background when it is
    asleep and on. Never raises, never blocks. True when a wake was requested."""
    try:
        native = getattr(runtime, "native_chat", None)
        opener = getattr(native, "opener", None)
        if opener is None or not opener.wakeable(agent_id):
            return False
        with runtime.database.read() as uow:
            from . import store
            profile = store.active_profile(uow.connection, agent_id, runtime.paths)
        if profile is None:
            return False
        opener.wake_quietly(profile, source)
        return True
    except Exception:  # noqa: BLE001
        LOG.debug("Wake request of %s for %s failed", agent_id, source, exc_info=True)
        return False


__all__ = ["FAILURES", "NOT_WAKEABLE", "OFF_STATES", "OpenFailures", "REPEATING", "START_TEXT", "SessionOpener", "WAKE_TEXT", "request_wake"]
