"""The driver that starts an agent's runs in a fresh conversation and follows each one to its end.

A run is a record that some kind of work is to be done by one agent in a conversation of its own. This module owns what
every such run needs and nothing about any one kind: the paced pass (``FreshRuns.step``), the start, the watch and what is
written when a start or a conversation ends. A ``RunSource`` holds one kind of run: its table, its states, its kickoff text,
and who may start it and when. Several sources can be registered with one driver.

``step`` runs on every pass of the native Chat backend and is paced to ``step_seconds`` (``STEP_SECONDS`` unless the driver
is made with another). It never waits and never raises.
For every agent that has work it does one of three things:

* the agent has a running run: watch it (``_watch``). The run stays running while its conversation runs. One whose
  conversation has been gone for ``STALL`` is started once more in another fresh conversation, then given up.
* the agent has a waiting run that its source lets start: start it (``_start``) once the agent is switched on, its host
  answers and its conversation is idle (or it has none). The run is marked running in one transaction, then the idle
  conversation is closed and a fresh one opened (``SessionOpener.replace``) on a thread of its own, with the source's
  kickoff text as its first message. How that ended is written on a later pass (``_started``): opened, or waiting again
  after a pause, or given up after ``START_ATTEMPTS`` starts.
* neither, and a source says that a finished run's conversation is to be closed (``RunSource.after_finish``): close it
  and open a fresh one with the source's text (``_close``), the same way a start does. Only a source that asks for it gets
  this, and only an agent that has no running run and no waiting run that can start now: a start replaces the conversation
  anyway. A waiting run that its source refuses (``may_start``) does not hold this back; whether to close while the agent
  holds other work is the source's decision, and it answers nothing in that case. The source is told the run is dealt with
  (``mark_after_finish``) only once the fresh conversation opened. A failed open is tried again after the retry pause, up to
  ``start_attempts`` times (counted in memory, per agent and run: a restart of the service starts the count again), then
  the run is recorded as dealt with and the failure logged. A finished run whose conversation is already gone, or is not
  the one the agent runs now, is only recorded: nothing is opened for it.

A source that sets ``replaces_at_limit`` also has the context size of a running run's conversation watched, against the limit
at which compaction asks other agents for a handoff (``compaction.limit``). A full conversation is closed, in the middle of a
turn too, and once it is gone the run is put back to waiting, so that it starts again as any waiting run does; a run that has
had ``run_attempts`` conversations is abandoned instead (``_leave``). The run stays running until the conversation is
gone, so what the agent finishes meanwhile is taken, and a finished run is not started again.

A source that sets ``restarts_idle`` also has a running run watched for having stopped while its conversation lives
(``_stopped``): the session is idle with nothing pending, and either its last turn ended in a usage limit or a sign-in
problem, or the last turn (with none, the run's start) is older than ``idle_stall``. Its conversation is closed and the run
goes the same way as a full one, but not while the owner is on the way to the agent.

A source that sets ``closes_finished`` also has the conversation of a finished run closed with nothing opened in its place
(``_end``): when the agent has nothing to watch, start or replace, and the conversation its host runs is one the source calls
finished (``finished_conversation``), it is closed gracefully once the agent is idle and the owner has nothing on its way to
it (``SessionOpener.owner_on_the_way``). The agent is not turned off. Nothing is
written: a host that still runs that conversation after the retry pause is asked again, up to ``start_attempts`` times
(counted in memory).

Each agent has its own start in flight and its own retry pause, so one agent's failure or wait never touches another's. An
agent has at most one running run across all sources, and a waiting run of any source waits while the agent has a running
one. When an agent has waiting runs in several sources, the one that starts is that of the first registered source whose
run its source lets start (``may_start``).

The timings and attempt limits below are defaults. A source overrides the ones that belong to one run (``retry_seconds``,
``seen_seconds``, ``stall``, ``idle_stall``, ``start_attempts``, ``run_attempts``) with attributes of those names; the pace
of the pass is the driver's alone, since one pass serves every source.

A start is counted as session work (``session_work.py``), so stopping Chat waits for it. It ends early at two points only
while such a hold is set: before the old conversation is closed, and after it is closed but before the fresh one is opened
(a finished run's replacement: only before). It also ends at the second when another conversation of the agent opened since
the pass looked (the owner wrote to it), which a later pass finds and closes once it is idle. Nothing was sent at either, so
the run goes back to waiting: the attempt stays counted, but a cancelled start never gives a run up and is not paced.
``settle`` writes the outcome of every ended start while the database is still open.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import logging
import threading
import time

from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import account_errors, clients, mode
from qorqut_operations.storage.database import labelled

from . import store
from .session_work import HELD
from .compaction import limit

LOG = logging.getLogger(__name__)

STEP_SECONDS = 20.0                       # how often the backend pass looks at the runs
RETRY_SECONDS = 120.0                     # after a start that failed
SEEN_SECONDS = 60.0                       # how often a running run's conversation is recorded as seen
STALL = timedelta(minutes=20)             # a running run whose conversation has been gone this long is no longer running
IDLE_STALL = timedelta(minutes=10)        # an idle conversation of a ``restarts_idle`` run has stopped after this long
START_ATTEMPTS = 3                        # starts that fail before the run is given up
RUN_ATTEMPTS = 2                          # conversations a run gets before it is given up

START_FAILED = 'A fresh conversation could not be started'
CONVERSATION_ENDED = 'The conversation ended before the run was finished'
CONTEXT_FULL = 'The conversation reached its context limit before the run was finished'
WENT_IDLE = 'The conversation went idle before the run was finished'
ACCOUNT_STOPPED = "The account's usage limit or sign-in stopped the run before it was finished"


class Cancelled(Exception):
    """A start that ended at one of its two early points because a hold was set, or because another conversation had opened."""


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def moment(text: str) -> datetime:
    return datetime.fromisoformat(text.replace('Z', '+00:00'))


class RunSource:
    """One kind of run, as the driver asks about it. The driver knows no table: a source reads and writes its own.

    A run is a plain dict with at least ``id``, ``agent_id``, ``attempts``, ``conversation_id``, ``started_at`` and
    ``seen_at`` (the two times as the text ``stamp`` makes). The reads take the connection of a read unit. The ``mark_*``
    methods take the writable unit the driver has opened (writes already known to be open); each changes one run only while
    it is still in the state the driver saw it in, and answers False when it is not (the agent finished it meanwhile).
    ``now`` is a ``stamp`` text. Sources are told apart by ``name``, which must be unique in one driver."""

    name = ''                             # unique among the sources of one driver
    label = 'Run'                         # how a log line calls one of this source's runs
    operation = 'fresh.run'               # what its transactions are labelled; a start adds ``-start``
    retry_seconds = RETRY_SECONDS
    seen_seconds = SEEN_SECONDS
    stall = STALL
    start_attempts = START_ATTEMPTS
    run_attempts = RUN_ATTEMPTS
    replaces_at_limit = False             # whether a running run's conversation is replaced when its context is full
    closes_finished = False               # whether a finished run's conversation is closed with nothing opened after it
    restarts_idle = False                 # whether a running run that stopped in its conversation is started again
    idle_stall = IDLE_STALL

    def agents(self, conn) -> list[str]:
        """The agents that have a waiting or a running run, and those with a finished run that ``after_finish`` will name
        or whose conversation is to be closed (``closes_finished``)."""
        raise NotImplementedError

    def running(self, conn, agent_id: str) -> dict | None:
        """The agent's running run, or None."""
        raise NotImplementedError

    def waiting(self, conn, agent_id: str) -> dict | None:
        """The agent's oldest waiting run, or None."""
        raise NotImplementedError

    def may_start(self, conn, run: dict, agent_id: str) -> bool:
        """Whether this waiting run may start for this agent now. A run it refuses waits and is asked about again."""
        return True

    def mark_running(self, uow, run: dict, agent_id: str, now: str) -> dict | None:
        """Mark the waiting run running for this agent: one more attempt, started and seen now, no conversation yet. The
        compare-and-set of the start, inside the driver's transaction. Returns the run as written, or None when it is no
        longer waiting or must not start (another run of this source is running)."""
        raise NotImplementedError

    def mark_opened(self, uow, run: dict, conversation_id: str, now: str) -> bool:
        """Record the fresh conversation the running run was started in (or the one it was found in), seen now."""
        raise NotImplementedError

    def mark_seen(self, uow, run: dict, now: str) -> bool:
        """Record that the running run's conversation was seen now."""
        raise NotImplementedError

    def mark_waiting(self, uow, run: dict, *, clear_seen: bool = False) -> bool:
        """Put the running run back to waiting with no conversation. ``clear_seen``: also forget when it was last seen (the
        run lost its conversation, as against a start that did not open one)."""
        raise NotImplementedError

    def mark_abandoned(self, uow, run: dict, reason: str, code: str | None, now: str) -> bool:
        """Give the running run up, finished now, with a reason and, for a start that failed, the failure's code."""
        raise NotImplementedError

    def kickoff(self, run: dict) -> str:
        """The first message of the run's fresh conversation. Asked after the old conversation was closed."""
        raise NotImplementedError

    def key(self, run: dict) -> str:
        """What gives that message its identity; it must differ for every attempt of every run."""
        raise NotImplementedError

    def after_finish(self, conn, agent_id: str) -> dict | None:
        """A finished run of this agent whose conversation is to be closed and replaced: ``{run, text, key}``. ``run`` carries
        the ``conversation_id`` to close, ``text`` is the first message of the fresh conversation and ``key`` gives it its
        identity. None when there is none, which is the whole answer of a source that never asks for it, and of one that
        will not have the agent's conversation closed now (the agent holds other work, say): the driver only asks."""
        return None

    def finished_conversation(self, conn, agent_id: str, conversation_id: str) -> bool:
        """Whether this is the conversation of a finished run of this agent. Asked only of a source with
        ``closes_finished``."""
        return False

    def mark_after_finish(self, uow, run: dict, now: str) -> bool:
        """Record that the finished run's conversation was dealt with, so ``after_finish`` does not name it again. The driver
        calls it once the fresh conversation opened, when the conversation was already gone, or when replacing it failed for
        the last time."""
        raise NotImplementedError


class FreshRuns:
    def __init__(self, runtime, *, clock=None, monotonic=time.monotonic, spawn=None, step_seconds: float = STEP_SECONDS):
        self.runtime = runtime
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic
        self._spawn = spawn or self._thread
        self._pace = step_seconds
        self._sources: list[RunSource] = []
        self._step_at = float('-inf')
        self._retry_at: dict[str, float] = {}           # per agent: not before this time after a failed start
        self._seen: dict[tuple[str, str], float] = {}   # per (source, run): when its conversation was last recorded
        self._flows: dict[str, dict] = {}               # per agent: the start in flight, its outcome once the thread is done
        self._closings: dict[tuple[str, str], int] = {}  # per (source, run): how many times replacing its conversation failed
        self._endings: dict[str, tuple[str, int, float]] = {}  # per agent: (conversation, closes asked, not asked before)
        # per (source, run): (attempt whose conversation is being closed, next close, why)
        self._leaving: dict[tuple[str, str], tuple[int, float, str]] = {}

    def _thread(self, target, *args) -> None:
        work = self._work_tracker()
        if work is not None:
            work.spawner('fresh-run-start')(target, *args)
        else:
            threading.Thread(target=target, args=args, name='fresh-run-start', daemon=True).start()

    @property
    def database(self):
        return self.runtime.database

    def register(self, source: RunSource) -> RunSource:
        if not source.name or any(other.name == source.name for other in self._sources):
            raise ValueError(f'A run source needs a name that no other source has: {source.name!r}')
        self._sources.append(source)
        return source

    # ----- the pass ---------------------------------------------------------------------------------------------------

    def step(self) -> None:
        """One look at the runs of every agent. Never waits and never raises: it runs on the backend's pass."""
        tick = self._monotonic()
        if tick - self._step_at < self._pace:
            return
        self._step_at = tick
        self._guarded(self._step, tick)

    @staticmethod
    def _guarded(work, *args) -> None:
        try:
            work(*args)
        except DomainError:
            LOG.debug('Fresh run step deferred', exc_info=True)       # writes are closed, or the agent cannot act now
        except Exception:  # noqa: BLE001 - nothing here may stop the backend's pass
            LOG.warning('Fresh run step failed', exc_info=True)

    def _opener(self):
        return getattr(getattr(self.runtime, 'native_chat', None), 'opener', None)

    def _work_tracker(self):
        return getattr(getattr(self.runtime, 'native_chat', None), 'session_work', None)

    def _step(self, tick) -> None:
        # An agent with a start in flight does nothing else on this pass: its outcome is recorded, or waited for.
        busy = set(self._flows)
        for agent_id in busy:
            self._guarded(self._started, agent_id)
        opener = self._opener()
        if opener is None or opener.managed is None or mode.switching(getattr(self.runtime, 'paths', None)):
            return
        with labelled(self.database, 'native_chat.fresh_runs.step'), self.database.read() as uow:
            work = self._work(uow.connection, busy)
        for agent_id, running, start, closing in work:
            self._guarded(self._act, opener, agent_id, running, start, closing, tick)
            if running is None and start is None and closing is None:
                for source in self._sources:
                    if source.closes_finished:
                        self._guarded(self._end, opener, source, agent_id, tick)

    def _work(self, conn, busy) -> list[tuple]:
        """For each agent that has work and no start in flight: ``(agent id, (source, running run) or None, (source, waiting
        run) to start or None, (source, after_finish answer) or None)``. The first registered source whose waiting run may
        start gives the run to start. Finished runs are asked about only for an agent with nothing running and nothing to
        start."""
        agents: list[str] = []
        for source in self._sources:
            for agent_id in source.agents(conn):
                if agent_id not in agents:
                    agents.append(agent_id)
        work = []
        for agent_id in agents:
            if agent_id in busy:
                continue
            running = start = closing = None
            for source in self._sources:
                run = source.running(conn, agent_id)
                if run is not None:
                    running = (source, run)
                    break
            if running is None:
                for source in self._sources:
                    run = source.waiting(conn, agent_id)
                    if run is not None and source.may_start(conn, run, agent_id):
                        start = (source, run)
                        break
            if running is None and start is None:
                for source in self._sources:
                    found = source.after_finish(conn, agent_id)
                    if found is not None:
                        closing = (source, found)
                        break
            work.append((agent_id, running, start, closing))
        return work

    def _act(self, opener, agent_id, running, start, closing, tick) -> None:
        if running is not None:
            self._watch(opener, *running, tick)
        elif tick >= self._retry_at.get(agent_id, float('-inf')):
            if start is not None:
                self._start(opener, *start, agent_id)
            elif closing is not None:
                self._close(opener, *closing, agent_id)

    # ----- what the host says -----------------------------------------------------------------------------------------

    def _status(self, opener, agent_id):
        """What the agent's host says, or None when no session runs; raises when the session cannot be verified now."""
        host = opener.managed.handle(agent_id)
        if host is None:
            return None
        status = host.client.status() if host.client is not None else None
        if not isinstance(status, dict) or status.get('status') != 'ok':
            raise DomainError('host_unverified', "The agent's session could not be read", retryable=True)
        return status

    def _conversation(self, opener, agent_id):
        """``(conversation id or None when no session runs, phase)``; raises when the session cannot be verified now."""
        status = self._status(opener, agent_id)
        if status is None:
            return None, None
        return str(status.get('session_id') or ''), status.get('phase')

    def _began(self, agent_id, conversation):
        """When this conversation was first observed, or ``None`` while it is not bound yet."""
        with labelled(self.database, 'native_chat.fresh_runs.began'), self.database.read() as uow:
            found = uow.connection.execute('SELECT min(observed_at) FROM native_sessions WHERE agent_id=? AND conversation_id=?',
                                           (agent_id, conversation)).fetchone()[0]
        return moment(found) if found else None

    def _record(self, source, change, run, *args, **more) -> bool:
        """Make one of the source's ``mark_*`` changes in a transaction of its own. False when the run is no longer in the
        state it was in: the agent finished it meanwhile."""
        with self.database.transaction(operation=source.operation) as uow:
            self.runtime.application.ensure_writes_open(uow)
            return getattr(source, change)(uow, run, *args, **more)

    # ----- watching ---------------------------------------------------------------------------------------------------

    def _watch(self, opener, source, run, tick) -> None:
        """A running run stays running while its conversation runs. One whose conversation has been gone for the source's
        ``stall`` gets a second fresh conversation, then is given up. A full conversation, or for ``restarts_idle`` one
        where the run stopped, is closed first (``_leave``)."""
        try:
            status = self._status(opener, run['agent_id'])
        except Exception:  # noqa: BLE001 - not known to be gone: looked at again on a later pass
            return
        conversation = None if status is None else str(status.get('session_id') or '')
        now, seen = self._clock(), (source.name, run['id'])
        asked = self._leaving.get(seen)
        if asked is not None and asked[0] == run['attempts']:
            self._leave(opener, source, run, conversation, tick, asked[2])  # closing it was asked: see it through
            return
        if run['conversation_id'] and conversation == run['conversation_id']:
            why = CONTEXT_FULL if source.replaces_at_limit and self._over_limit(status) else None
            if why is None and source.restarts_idle:
                why = self._stopped(source, run, status, now)
            if why is not None:
                self._leave(opener, source, run, conversation, tick, why)
                return
            if tick - self._seen.get(seen, float('-inf')) >= source.seen_seconds:
                self._seen[seen] = tick
                self._record(source, 'mark_seen', run, stamp(now))
            return
        waited = True
        if not run['conversation_id'] and conversation:
            # The service stopped between starting this run and recording its conversation. A conversation that began after
            # the run was started is the fresh one; an older one never got the run's first message.
            began = self._began(run['agent_id'], conversation)
            if began is None:
                return
            if began >= moment(run['started_at']):
                self._record(source, 'mark_opened', run, conversation, stamp(now))
                LOG.warning('%s %s was running with no conversation recorded and now follows conversation %s; its first message '
                            'may not have been delivered', source.label, run['id'], conversation)
                return
            waited = False
        last = run['seen_at'] or run['started_at']
        if waited and last and now - moment(last) < source.stall:
            return
        self._seen.pop(seen, None)
        if run['attempts'] < source.run_attempts:
            self._record(source, 'mark_waiting', run, clear_seen=True)
            LOG.info('%s %s lost its conversation before it was finished; it will be started again', source.label, run['id'])
        else:
            self._record(source, 'mark_abandoned', run, CONVERSATION_ENDED, None, stamp(now))
            LOG.warning('%s %s was abandoned: its conversation ended before it was finished', source.label, run['id'])

    # ----- a conversation that can do no more --------------------------------------------------------------------------

    @staticmethod
    def _over_limit(status) -> bool:
        usage = status.get('usage') if isinstance(status.get('usage'), dict) else {}
        tokens = usage.get('tokens')
        return isinstance(tokens, int) and tokens >= limit(usage.get('window'))

    @staticmethod
    def _stopped(source, run, status, now) -> str | None:
        """Why the run will go no further in the conversation its host runs, or None while it may: the session is idle with
        nothing pending, and its last turn ended on the account (the host's own label) or longer ago than ``idle_stall``.
        With no turn ended yet the time counts from the run's start."""
        if status.get('phase') != 'idle' or status.get('pending'):
            return None
        last = status.get('last_turn') if isinstance(status.get('last_turn'), dict) else {}
        client = status.get('client')
        label = account_errors.label_of(last, client if clients.known(client) else clients.CLAUDE)
        if label is not None and label['kind'] in (account_errors.USAGE_LIMIT, account_errors.SIGN_IN):
            return ACCOUNT_STOPPED
        finished = last.get('finished_at')
        since = finished if isinstance(finished, str) else run['started_at']
        return WENT_IDLE if now - moment(since) > source.idle_stall else None

    def _leave(self, opener, source, run, conversation, tick, why) -> None:
        """The running run cannot go on in its conversation, for the reason ``why``. While the host runs it
        (``conversation``) it is asked to close, and again after the retry pause; once it is gone the run is put back to
        waiting, or given up with ``why`` when it has had its conversations. Neither is written for a run the agent finished
        meanwhile. A full conversation is closed in the middle of a turn too; a stopped one is left alone while the owner has
        something on its way to the agent."""
        key = (source.name, run['id'])
        if conversation == run['conversation_id']:
            asked = self._leaving.get(key)
            if asked is not None and asked[0] == run['attempts'] and tick < asked[1]:
                return
            guard = nullcontext(False) if why == CONTEXT_FULL else opener.owner_on_the_way(run['agent_id'])
            with guard as coming:                               # no open starts between this check and the close
                if coming:
                    return
                self._leaving[key] = (run['attempts'], tick + source.retry_seconds, why)
                LOG.info('%s %s: its conversation %s is closed: %s', source.label, run['id'], conversation, why)
                try:
                    opener.managed.close(run['agent_id'], 'graceful')
                except Exception:  # noqa: BLE001 - asked again after the pause
                    LOG.info('%s: closing the conversation %s failed', source.label, conversation, exc_info=True)
            return
        self._seen.pop(key, None)
        if run['attempts'] < source.run_attempts:
            self._record(source, 'mark_waiting', run, clear_seen=True)
        else:
            self._record(source, 'mark_abandoned', run, why, None, stamp(self._clock()))
            LOG.warning('%s %s was abandoned: %s', source.label, run['id'], why)
        self._leaving.pop(key, None)

    # ----- starting ---------------------------------------------------------------------------------------------------

    def _start(self, opener, source, run, agent_id) -> None:
        if not opener.wakeable(agent_id):
            return                                   # off, paused, or an agent the product does not offer yet: the run waits
        try:
            conversation, phase = self._conversation(opener, agent_id)
        except Exception:  # noqa: BLE001 - a session that cannot be read now is read again on a later pass
            return
        if conversation is not None and (conversation == '' or phase != 'idle'):
            return                                   # in the middle of a turn, starting or closing: let it finish
        with labelled(self.database, 'native_chat.fresh_runs.start'), self.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if profile is None:
            return
        now = stamp(self._clock())
        # While writes are closed the start would be refused before it touched a session. The run waits unmarked instead, so it
        # loses no attempt, and the first pass after they open starts it.
        with opener.admitted(), self.database.transaction(operation=f'{source.operation}-start') as uow:
            self.runtime.application.ensure_writes_open(uow)
            if any(other.running(uow.connection, agent_id) is not None for other in self._sources):
                return
            run = source.mark_running(uow, run, agent_id, now)
            if run is None:
                return
        flow = {'source': source, 'run': run, 'profile': profile, 'closing': conversation or '', 'outcome': None,
                'compose': lambda: source.kickoff(run), 'key': source.key(run), 'finished': False}
        self._flows[agent_id] = flow
        self._spawn(self._open, opener, flow)

    def _open(self, opener, flow) -> None:
        """On a thread of its own: close the idle conversation and open the fresh one with the run's first message."""
        run, source, work = flow['run'], flow['source'], self._work_tracker()

        def unless_held():
            if work is not None and work.held:
                raise Cancelled

        def compose():
            if not flow['finished']:             # after a finished run's close only the open is left, and nothing would repeat it
                unless_held()
                if self._conversation(opener, flow['profile']['agent_id'])[0] not in (None, flow['closing']):
                    raise Cancelled              # somebody else's open came first: that conversation is not the run's
            return flow['compose']()
        try:
            unless_held()
            session = opener.replace(flow['profile'], flow['closing'], compose, flow['key'])
            flow['outcome'] = ('opened', session)
        except Cancelled:
            flow['outcome'] = ('cancelled', None)
        except Exception as error:  # noqa: BLE001 - reported to the pass, which decides whether to try again
            LOG.info('Starting %s %s failed', source.label.lower(), run['id'], exc_info=True)
            code = str(getattr(error, 'code', None) or type(error).__name__)
            # Writes closed since the run was marked refuse the open before a session exists: no more its failure than a cancel.
            flow['outcome'] = ('cancelled', None) if code == HELD[0] else ('failed', code)

    def _started(self, agent_id) -> None:
        """Record how a start ended. The flow is let go only once that is written: a write refused now is made on a later pass."""
        flow = self._flows[agent_id]
        outcome, run, source = flow['outcome'], flow['run'], flow['source']
        if outcome is None:
            return
        if outcome[0] == 'cancelled':
            if not flow['finished']:
                self._record(source, 'mark_waiting', run)
            LOG.info('%s %s: its start was cancelled before a conversation was opened', source.label, run['id'])
            del self._flows[agent_id]
            return
        if flow['finished']:
            self._closed(agent_id, flow)
            return
        if outcome[0] == 'opened':
            self._record(source, 'mark_opened', run, outcome[1], stamp(self._clock()))
            LOG.info('%s %s started in conversation %s', source.label, run['id'], outcome[1])
        elif run['attempts'] >= source.start_attempts:
            self._record(source, 'mark_abandoned', run, START_FAILED, outcome[1], stamp(self._clock()))
            LOG.warning('%s %s was abandoned: no fresh conversation could be started (%s)', source.label, run['id'], outcome[1])
        else:
            self._record(source, 'mark_waiting', run)
        if outcome[0] != 'opened':
            self._retry_at[agent_id] = self._monotonic() + source.retry_seconds
        del self._flows[agent_id]

    def settle(self) -> None:
        """Once the pass has ended and the starts were waited for: write how each one ended, while the database is open. One
        that cannot be written, or that has not ended, is named in the log; the run is then found running by a later service."""
        for agent_id, flow in list(self._flows.items()):
            source, run = flow['source'], flow['run']
            if flow['outcome'] is None:
                LOG.warning('%s %s: its start had not ended when Chat was stopped; its first message may not have been delivered',
                            source.label, run['id'])
                continue
            try:
                self._started(agent_id)
            except Exception:  # noqa: BLE001 - stopping goes on
                LOG.warning('%s %s: how its start ended could not be recorded', source.label, run['id'], exc_info=True)

    # ----- after a run is finished ------------------------------------------------------------------------------------

    def _close(self, opener, source, found, agent_id) -> None:
        """Close the conversation of a finished run and open a fresh one with the source's text, when the agent is idle in
        it. A conversation that is already gone is only recorded: nothing is opened for it."""
        run = found['run']
        try:
            conversation, phase = self._conversation(opener, agent_id)
        except Exception:  # noqa: BLE001 - a session that cannot be read now is read again on a later pass
            return
        if not conversation or conversation != run['conversation_id']:
            self._record(source, 'mark_after_finish', run, stamp(self._clock()))
            return
        if phase != 'idle' or not opener.wakeable(agent_id):
            return
        with labelled(self.database, 'native_chat.fresh_runs.close'), self.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if profile is None:
            return
        flow = {'source': source, 'run': run, 'profile': profile, 'closing': conversation, 'outcome': None,
                'compose': lambda: found['text'], 'key': found['key'], 'finished': True}
        self._flows[agent_id] = flow
        self._spawn(self._open, opener, flow)

    def _closed(self, agent_id, flow) -> None:
        """Record how replacing a finished run's conversation ended: done when it opened, or when it failed for the last time;
        otherwise tried again after the pause."""
        outcome, run, source = flow['outcome'], flow['run'], flow['source']
        key = (source.name, run['id'])
        failed = self._closings.get(key, 0) + (outcome[0] != 'opened')
        if outcome[0] == 'opened' or failed >= source.start_attempts:
            self._record(source, 'mark_after_finish', run, stamp(self._clock()))
            if outcome[0] == 'opened':
                LOG.info('%s %s: its finished conversation was replaced by a fresh one', source.label, run['id'])
            else:
                LOG.warning('%s %s: its finished conversation could not be replaced (%s); not tried again', source.label,
                            run['id'], outcome[1])
            self._closings.pop(key, None)
        else:
            self._closings[key] = failed
        if outcome[0] != 'opened':
            self._retry_at[agent_id] = self._monotonic() + source.retry_seconds
        del self._flows[agent_id]

    def _end(self, opener, source, agent_id, tick) -> None:
        """Close the conversation of a finished run, and open nothing, once the agent is idle in it. A turn is never
        stopped, and the agent stays on, so its next run starts as any other. While the owner has something on its way to
        the agent the session is left alone and looked at again on a later pass: an idle host may not have it yet."""
        try:
            conversation, phase = self._conversation(opener, agent_id)
        except Exception:  # noqa: BLE001 - a session that cannot be read now is read again on a later pass
            return
        asked = self._endings.get(agent_id)
        if asked is not None and asked[0] != conversation:
            del self._endings[agent_id]                       # that conversation is gone: the count was its own
            asked = None
        if not conversation or phase != 'idle':
            return
        if asked is not None and (tick < asked[2] or asked[1] >= source.start_attempts):
            return
        with labelled(self.database, 'native_chat.fresh_runs.end'), self.database.read() as uow:
            if not source.finished_conversation(uow.connection, agent_id, conversation):
                return
        count = 1 if asked is None else asked[1] + 1
        with opener.owner_on_the_way(agent_id) as coming:         # the last check: no open starts between it and the close
            if coming:
                return
            self._endings[agent_id] = (conversation, count, tick + source.retry_seconds)
            try:
                opener.managed.close(agent_id, 'graceful')
            except Exception:  # noqa: BLE001 - tried again after the pause
                LOG.info('%s: closing the finished conversation %s failed', source.label, conversation, exc_info=True)
        if count >= source.start_attempts:
            LOG.warning('%s: the finished conversation %s was asked to close for the last time', source.label, conversation)



__all__ = ['FreshRuns', 'RunSource', 'moment', 'stamp']
