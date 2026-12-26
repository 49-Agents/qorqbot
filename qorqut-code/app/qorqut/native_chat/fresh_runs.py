"""The driver that starts an agent's runs, each in a conversation of its own, and follows them to their end. ``step`` runs on the
observer's pass: it is paced, never waits and never raises; what is slow has a thread of its own, whose outcome a later pass writes.
An agent has one running run over all sources, and its own start in flight and retry pause."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import logging
import threading
import time

from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import account_errors, clients, mode

from . import store
from .compaction import limit
from .session_work import HELD
from .store import reads, writes

LOG = logging.getLogger(__name__)
STEP_SECONDS = 20.0
RETRY_SECONDS = 120.0  # after a start or a close that failed
SEEN_SECONDS = 60.0  # how often a running run's conversation is recorded as seen
STALL = timedelta(minutes=20)  # a run whose conversation has been gone this long is no longer running
IDLE_STALL = timedelta(minutes=10)  # a run idle for this long has stopped in its conversation
START_ATTEMPTS = 3
RUN_ATTEMPTS = 2  # conversations a run gets

START_FAILED = "A fresh conversation could not be started"
CONVERSATION_ENDED = "The conversation ended before the run was finished"
CONTEXT_FULL = "The conversation reached its context limit before the run was finished"
WENT_IDLE = "The conversation went idle before the run was finished"
ACCOUNT_STOPPED = "The account's usage limit or sign-in stopped the run before it was finished"
NEVER = float("-inf")


class Cancelled(Exception):
    """A start that ended early, having sent nothing: a hold was set, or another conversation had opened."""


def stamp(moment: datetime) -> str:
    return store.utc_stamp(moment)


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _conversation(status) -> str:
    return str(status.get("session_id") or "")


class RunSource:
    """One kind of run; it reads and writes its own table. A run is a dict with at least ``id``, ``agent_id``, ``attempts``,
    ``conversation_id``, ``started_at`` and ``seen_at``; times are ``stamp`` texts. A ``mark_*`` method runs in the driver's
    transaction and answers False (``mark_running``: None) when the run has left the state it was read in."""

    name = ""  # unique in one driver
    label = "Run"  # for the log
    operation = "fresh.run"  # of its transactions; a start adds ``-start``
    retry_seconds = RETRY_SECONDS
    seen_seconds = SEEN_SECONDS
    stall = STALL
    start_attempts = START_ATTEMPTS
    run_attempts = RUN_ATTEMPTS
    replaces_at_limit = False  # a full conversation is closed, also in the middle of a turn, and the run started again
    closes_finished = False  # a finished run's conversation is closed with nothing opened after it
    restarts_idle = False  # a run that stopped in its conversation is started again
    idle_stall = IDLE_STALL

    def agents(self, conn) -> list[str]:
        """Those with a waiting or running run, or with a finished one whose conversation is still to be dealt with."""
        raise NotImplementedError

    def running(self, conn, agent_id: str) -> dict | None:
        raise NotImplementedError

    def waiting(self, conn, agent_id: str) -> dict | None:
        """The oldest."""
        raise NotImplementedError

    def may_start(self, conn, run: dict, agent_id: str) -> bool:
        return True

    def mark_running(self, uow, run: dict, agent_id: str, now: str) -> dict | None:
        """One more attempt, started and seen now, without a conversation. Returns the run as written."""
        raise NotImplementedError

    def mark_opened(self, uow, run: dict, conversation_id: str, now: str) -> bool:
        raise NotImplementedError

    def mark_seen(self, uow, run: dict, now: str) -> bool:
        raise NotImplementedError

    def mark_waiting(self, uow, run: dict, *, clear_seen: bool = False) -> bool:
        """``clear_seen``: the run lost its conversation, as against a start that opened none."""
        raise NotImplementedError

    def mark_abandoned(self, uow, run: dict, reason: str, code: str | None, now: str) -> bool:
        """``code``: of the failed start, if that is why."""
        raise NotImplementedError

    def kickoff(self, run: dict) -> str:
        """The first message, asked for once the old conversation is closed."""
        raise NotImplementedError

    def key(self, run: dict) -> str:
        """The message's identity: another one for every attempt."""
        raise NotImplementedError

    def after_finish(self, conn, agent_id: str) -> dict | None:
        """``{run, text, key}`` of a finished run whose conversation is to be replaced by a fresh one that starts with ``text``."""
        return None

    def finished_conversation(self, conn, agent_id: str, conversation_id: str) -> bool:
        """Asked with ``closes_finished`` only."""
        return False

    def mark_after_finish(self, uow, run: dict, now: str) -> bool:
        """The conversation was replaced, was gone already, or could not be replaced for the last time."""
        raise NotImplementedError


class FreshRuns:
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, step_seconds: float = STEP_SECONDS):
        self.runtime, self._monotonic, self._pace = runtime, monotonic, step_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._spawn = spawn or self._thread
        self._sources: list[RunSource] = []
        self._step_at = NEVER
        self._retry_at: dict[str, float] = {}  # by agent
        self._flows: dict[str, dict] = {}  # by agent: the start in flight; its ``outcome`` is None until the thread is done
        # By (source name, run id):
        self._seen: dict[tuple, float] = {}
        self._closings: dict[tuple, int] = {}  # failed replacements of a finished run's conversation
        self._leaving: dict[tuple, tuple] = {}  # (attempt whose conversation is being closed, next close, why)
        self._endings: dict[str, tuple] = {}  # by agent: (conversation, closes asked, next close)

    @property
    def database(self):
        return self.runtime.database

    def _chat(self, name):
        return getattr(getattr(self.runtime, "native_chat", None), name, None)

    def _thread(self, target, *args) -> None:
        work = self._chat("session_work")
        if work is None:
            threading.Thread(target=target, args=args, name="fresh-run-start", daemon=True).start()
        else:
            work.spawner("fresh-run-start")(target, *args)

    def register(self, source: RunSource) -> RunSource:
        if not source.name or source.name in [other.name for other in self._sources]:
            raise ValueError(f"A run source needs a name that no other source has: {source.name!r}")
        self._sources.append(source)
        return source

    # ----- the pass

    def step(self) -> None:
        tick = self._monotonic()
        if tick - self._step_at >= self._pace:
            self._step_at = tick
            self._guarded(self._step, tick)

    @staticmethod
    def _guarded(work, *args) -> None:
        try:
            work(*args)
        except DomainError:  # writes are closed, or the agent cannot act now
            LOG.debug("Fresh run step deferred", exc_info=True)
        except Exception:
            LOG.warning("Fresh run step failed", exc_info=True)

    def _step(self, tick) -> None:
        in_flight = set(self._flows)
        for agent_id in in_flight:
            self._guarded(self._started, agent_id)
        opener = self._chat("opener")
        if opener is None or opener.managed is None or mode.switching(getattr(self.runtime, "paths", None)):
            return
        with reads(self.database, "fresh_runs.step") as uow:
            conn = uow.connection
            agents = dict.fromkeys(agent_id for source in self._sources for agent_id in source.agents(conn))
            work = [(agent_id, *self._work(conn, agent_id)) for agent_id in agents if agent_id not in in_flight]
        for agent_id, act, source, found in work:
            if act is not None:
                self._guarded(act, opener, source, found, agent_id, tick)
                continue
            for source in self._sources:
                if source.closes_finished:
                    self._guarded(self._end, opener, source, agent_id, tick)

    def _work(self, conn, agent_id) -> tuple:
        """``(method, source, what the source gave)``: a running run is watched, else a waiting one started, else a finished one's
        conversation replaced. The first registered source that has something gives it."""
        def startable(source):
            run = source.waiting(conn, agent_id)
            return run if run is not None and source.may_start(conn, run, agent_id) else None
        for act, ask in ((self._watch, lambda source: source.running(conn, agent_id)), (self._begin, startable),
                         (self._close, lambda source: source.after_finish(conn, agent_id))):
            for source in self._sources:
                found = ask(source)
                if found is not None:
                    return act, source, found
        return None, None, None

    # ----- shared steps

    @staticmethod
    def _host(opener, agent_id) -> dict | None:
        """What the agent's host says: ``{}`` when no session runs, None when it cannot be read now."""
        try:
            host = opener.managed.handle(agent_id)
            if host is None:
                return {}
            status = host.client.status() if host.client is not None else None
        except Exception:
            return None
        return status if isinstance(status, dict) and status.get("status") == "ok" else None

    def _profile(self, agent_id, part):
        with reads(self.database, "fresh_runs." + part) as uow:
            return store.active_profile(uow.connection, agent_id, self.runtime.paths)

    def _record(self, source, change, run, *args, **more) -> bool:
        with writes(self.runtime, source.operation) as uow:
            return getattr(source, change)(uow, run, *args, **more)

    def _pause(self, source, agent_id) -> None:
        self._retry_at[agent_id] = self._monotonic() + source.retry_seconds

    @staticmethod
    def _ask_to_close(opener, agent_id, message, *args) -> None:
        try:
            opener.managed.close(agent_id, "graceful")
        except Exception:  # asked again after the pause
            LOG.info(message, *args, exc_info=True)

    # ----- a running run

    def _watch(self, opener, source, run, agent_id, tick) -> None:
        status, now, key = self._host(opener, run["agent_id"]), self._clock(), (source.name, run["id"])
        if status is None:
            return
        conversation, own = _conversation(status), run["conversation_id"]
        attempt, _, why = self._leaving.get(key, (None, NEVER, None))
        if attempt == run["attempts"]:  # it was asked to close: see it through
            self._leave(opener, source, run, conversation, tick, why)
            return
        if own and conversation == own:
            why = self._stopped(source, run, status, now)
            if why is not None:
                self._leave(opener, source, run, conversation, tick, why)
            elif tick - self._seen.get(key, NEVER) >= source.seen_seconds:
                self._seen[key] = tick
                self._record(source, "mark_seen", run, stamp(now))
            return
        seen = run["seen_at"] or run["started_at"]
        if conversation and not own:
            # The service stopped before it recorded the conversation. One that began after the start is the run's own; an older one
            # never got its first message.
            began = self._began(run["agent_id"], conversation)
            if began is None:
                return
            if began >= moment(run["started_at"]):
                self._record(source, "mark_opened", run, conversation, stamp(now))
                LOG.warning("%s %s was running with no conversation recorded and now follows conversation %s; its first message "
                            "may not have been delivered", source.label, run["id"], conversation)
                return
        elif seen and now - moment(seen) < source.stall:
            return
        if self._again(source, run, CONVERSATION_ENDED, "its conversation ended before it was finished"):
            LOG.info("%s %s lost its conversation before it was finished; it will be started again", source.label, run["id"])

    def _began(self, agent_id, conversation) -> datetime | None:
        """None while the conversation is not bound yet."""
        with reads(self.database, "fresh_runs.began") as uow:
            first = uow.connection.execute("SELECT min(observed_at) FROM native_sessions WHERE agent_id=? AND conversation_id=?",
                                           (agent_id, conversation)).fetchone()[0]
        return moment(first) if first else None

    @staticmethod
    def _stopped(source, run, status, now) -> str | None:
        """Why the run goes no further in the conversation that its host runs, or None."""
        usage, last, client = _dict(status.get("usage")), _dict(status.get("last_turn")), status.get("client")
        if source.replaces_at_limit and isinstance(usage.get("tokens"), int) and usage["tokens"] >= limit(usage.get("window")):
            return CONTEXT_FULL
        if not source.restarts_idle or status.get("phase") != "idle" or status.get("pending"):
            return None
        problem = account_errors.label_of(last, client if clients.known(client) else clients.CLAUDE)
        if problem is not None and problem["kind"] in (account_errors.USAGE_LIMIT, account_errors.SIGN_IN):
            return ACCOUNT_STOPPED
        since = last["finished_at"] if isinstance(last.get("finished_at"), str) else run["started_at"]
        return WENT_IDLE if now - moment(since) > source.idle_stall else None

    def _leave(self, opener, source, run, conversation, tick, why) -> None:
        """Close the conversation, and once it is gone start the run again or give it up. Until then the run stays running, so what the
        agent finishes meanwhile is taken. Only a full conversation is closed while the owner is on the way to the agent."""
        key = source.name, run["id"]
        if conversation != run["conversation_id"]:
            self._again(source, run, why, why)
            self._leaving.pop(key, None)
            return
        attempt, not_before, _ = self._leaving.get(key, (None, NEVER, None))
        if attempt == run["attempts"] and tick < not_before:
            return
        with nullcontext(False) if why == CONTEXT_FULL else opener.owner_on_the_way(run["agent_id"]) as coming:
            if not coming:
                self._leaving[key] = run["attempts"], tick + source.retry_seconds, why
                LOG.info("%s %s: its conversation %s is closed: %s", source.label, run["id"], conversation, why)
                self._ask_to_close(opener, run["agent_id"], "%s: closing the conversation %s failed", source.label, conversation)

    def _again(self, source, run, reason, told) -> bool:
        """Whether the run gets another conversation; else it is given up."""
        self._seen.pop((source.name, run["id"]), None)
        if run["attempts"] < source.run_attempts:
            self._record(source, "mark_waiting", run, clear_seen=True)
            return True
        self._record(source, "mark_abandoned", run, reason, None, stamp(self._clock()))
        LOG.warning("%s %s was abandoned: %s", source.label, run["id"], told)
        return False

    # ----- starting a run, or replacing a finished one's conversation

    def _begin(self, opener, source, run, agent_id, tick) -> None:
        if tick >= self._retry_at.get(agent_id, NEVER):
            self._start(opener, source, run, agent_id)

    def _start(self, opener, source, run, agent_id) -> None:
        if not opener.wakeable(agent_id):
            return
        status = self._host(opener, agent_id)
        if status is None or status and (not _conversation(status) or status.get("phase") != "idle"):
            return
        profile = self._profile(agent_id, "start")
        if profile is None:
            return
        now = stamp(self._clock())
        # While writes are closed the run waits unmarked, so it loses no attempt.
        with opener.admitted(), writes(self.runtime, f"{source.operation}-start") as uow:
            if any(other.running(uow.connection, agent_id) is not None for other in self._sources):
                return
            run = source.mark_running(uow, run, agent_id, now)
        if run is not None:
            self._launch(opener, agent_id, source, run, profile, _conversation(status), lambda: source.kickoff(run), source.key(run))

    def _close(self, opener, source, found, agent_id, tick) -> None:
        if tick < self._retry_at.get(agent_id, NEVER):
            return
        status, run = self._host(opener, agent_id), found["run"]
        if status is None:
            return
        conversation = _conversation(status)
        if not conversation or conversation != run["conversation_id"]:
            self._record(source, "mark_after_finish", run, stamp(self._clock()))
        elif status.get("phase") == "idle" and opener.wakeable(agent_id):
            profile = self._profile(agent_id, "close")
            if profile is not None:
                self._launch(opener, agent_id, source, run, profile, conversation, lambda: found["text"], found["key"], finished=True)

    def _launch(self, opener, agent_id, source, run, profile, closing, compose, key, *, finished=False) -> None:
        flow = self._flows[agent_id] = {"source": source, "run": run, "profile": profile, "closing": closing, "compose": compose,
                                        "key": key, "finished": finished, "outcome": None}
        self._spawn(self._open, opener, flow)

    def _open(self, opener, flow) -> None:
        """On a thread of its own. A hold cancels the start before the old conversation is closed and, for a run, before the fresh one
        is opened: nothing would repeat the open after a finished run's close. A run's start also ends at the second point when
        another conversation of the agent opened since the pass looked (the owner wrote to it); a later pass closes it once idle."""
        source, work = flow["source"], self._chat("session_work")

        def unless_held():
            if work is not None and work.held:
                raise Cancelled

        def compose():
            if not flow["finished"]:
                unless_held()
                status = self._host(opener, flow["profile"]["agent_id"])
                if status is None:
                    raise DomainError("host_unverified", "The agent's session could not be read", retryable=True)
                if status and _conversation(status) != flow["closing"]:
                    raise Cancelled  # somebody else's open came first: that conversation is not the run's
            return flow["compose"]()
        try:
            unless_held()
            flow["outcome"] = "opened", opener.replace(flow["profile"], flow["closing"], compose, flow["key"])
        except Cancelled:
            flow["outcome"] = "cancelled", None
        except Exception as error:
            LOG.info("Starting %s %s failed", source.label.lower(), flow["run"]["id"], exc_info=True)
            code = str(getattr(error, "code", None) or type(error).__name__)
            # Closed writes refuse the open before a session exists, which is no failure of the run's.
            flow["outcome"] = ("cancelled", None) if code == HELD[0] else ("failed", code)

    def _started(self, agent_id) -> None:
        """Write how a start ended; the flow is let go only after that, so a refused write is made on a later pass."""
        flow = self._flows[agent_id]
        if flow["outcome"] is None:
            return
        (how, detail), source, run = flow["outcome"], flow["source"], flow["run"]
        about, opened = (source.label, run["id"]), how == "opened"
        if how == "cancelled":
            if not flow["finished"]:
                self._record(source, "mark_waiting", run)
            LOG.info("%s %s: its start was cancelled before a conversation was opened", *about)
        elif flow["finished"]:
            key = source.name, run["id"]
            failures = self._closings.get(key, 0) + (not opened)
            if opened or failures >= source.start_attempts:
                self._record(source, "mark_after_finish", run, stamp(self._clock()))
                self._closings.pop(key, None)
                if opened:
                    LOG.info("%s %s: its finished conversation was replaced by a fresh one", *about)
                else:
                    LOG.warning("%s %s: its finished conversation could not be replaced (%s); not tried again", *about, detail)
            else:
                self._closings[key] = failures
        elif opened:
            self._record(source, "mark_opened", run, detail, stamp(self._clock()))
            LOG.info("%s %s started in conversation %s", *about, detail)
        elif run["attempts"] < source.start_attempts:
            self._record(source, "mark_waiting", run)
        else:
            self._record(source, "mark_abandoned", run, START_FAILED, detail, stamp(self._clock()))
            LOG.warning("%s %s was abandoned: no fresh conversation could be started (%s)", *about, detail)
        if how == "failed":
            self._pause(source, agent_id)
        del self._flows[agent_id]

    def settle(self) -> None:
        """Called once the pass has ended and the starts were waited for, while the database is still open."""
        for agent_id, flow in list(self._flows.items()):
            about = flow["source"].label, flow["run"]["id"]
            if flow["outcome"] is None:
                LOG.warning("%s %s: its start had not ended when Chat was stopped; its first message may not have been delivered",
                            *about)
                continue
            try:
                self._started(agent_id)
            except Exception:
                LOG.warning("%s %s: how its start ended could not be recorded", *about, exc_info=True)

    # ----- a finished run's conversation that nothing replaces

    def _end(self, opener, source, agent_id, tick) -> None:
        """Close it once the agent is idle and the owner has nothing on the way. The agent stays on."""
        status = self._host(opener, agent_id)
        if status is None:
            return
        conversation, (known, closes, not_before) = _conversation(status), self._endings.get(agent_id, (None, 0, NEVER))
        if known != conversation:
            self._endings.pop(agent_id, None)
            closes, not_before = 0, NEVER
        if not conversation or status.get("phase") != "idle" or closes >= source.start_attempts or tick < not_before:
            return
        with reads(self.database, "fresh_runs.end") as uow:
            if not source.finished_conversation(uow.connection, agent_id, conversation):
                return
        with opener.owner_on_the_way(agent_id) as coming:
            if coming:
                return
            closes += 1
            self._endings[agent_id] = conversation, closes, tick + source.retry_seconds
            self._ask_to_close(opener, agent_id, "%s: closing the finished conversation %s failed", source.label, conversation)
        if closes >= source.start_attempts:
            LOG.warning("%s: the finished conversation %s was asked to close for the last time", source.label, conversation)
