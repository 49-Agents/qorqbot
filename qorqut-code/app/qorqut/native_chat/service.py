"""The observer: it binds, captures, indexes and delivers for every registered agent, whether or not a Chat view is open. It never
launches, resumes or stops an agent."""

from __future__ import annotations

import logging
import os
import time

from qorqut_operations.contracts import DomainError, utc_now
from qorqut.managed_runtime import mode

from . import store
from .arbiter import AgentLocks, InputArbiter, PassLoop
from .captures import Indexer
from .contracts import STATE_SUBMITTED, STATE_SUBMITTING
from .probe import BINDING, MARKER, SessionProbe
from .session_work import SessionWork
from .sessions import SessionRegistry
from .store import reads, writes

LOG = logging.getLogger(__name__)
PASS_SECONDS = 1.0
ACTIVITY_SECONDS = 1.0  # between two changes of the activity line alone
BLOCKED_PASSES = 120  # how long a blocked prompt's report waits for its input to be settled
BUSY_PASS_AGENTS = 8  # a pass that observes this many is logged with its time


def _event(item):
    return item["event"] if isinstance(item, dict) and isinstance(item.get("event"), dict) else item


class NativeBackend(PassLoop):
    """The chat that owns the backend sets ``adopt``, ``release_held``, ``usage_limits`` and ``session_work``."""

    thread_name, title = "native-chat-backend", "Native Chat backend"

    def __init__(self, runtime, probe: SessionProbe, registry: SessionRegistry, indexer: Indexer, arbiter: InputArbiter,
                 locks: AgentLocks, *, interval: float = PASS_SECONDS, managed=None):
        super().__init__(interval)
        self.runtime, self.probe, self.registry = runtime, probe, registry
        self.indexer, self.arbiter, self.locks, self.managed = indexer, arbiter, locks, managed
        self.adopt = self.release_held = self.usage_limits = None
        self.session_work = SessionWork()
        self._recovered = False
        self._working: dict[str, tuple | None] = {}  # what was last published of the session's state
        self._bumped: dict[str, float] = {}
        self._owed: set[str] = set()  # changes the throttle held back
        self._blocked: dict[str, dict[str, list]] = {}  # message uuid: [reason, passes]
        arbiter.wake = self.wake

    stop_observer = PassLoop.stop

    @property
    def database(self):
        return self.runtime.database

    def forget(self, agent_id: str) -> None:
        for memory in (self._working, self._bumped, self._blocked):
            memory.pop(agent_id, None)
        self._owed.discard(agent_id)

    # ----- one pass

    def run_once(self) -> None:
        self.runtime.require_authority()
        if not self._recovered:
            with writes(self.runtime, "native_chat.recover") as uow:
                store.recover_claimed(uow.connection)
            self._recovered = True
        self.undeliver_ineligible()
        with reads(self.database, "service.run_once") as uow:
            profiles = store.observed_agents(uow.connection, self.runtime.paths)
            known = store.held_agents(uow.connection).union(row["agent_id"] for row in store.open_sessions(uow.connection))
        began, seen = time.monotonic(), 0
        for profile in profiles:
            if self._stop_event.is_set():
                return
            # The hook's marker appears with an agent's first session; before that there is nothing to bind.
            files = (os.path.join(profile["workspace"], name) for name in (MARKER, BINDING))
            if profile["agent_id"] in known or any(map(os.path.lexists, files)):
                seen += 1
                try:
                    self.observe(profile)
                except DomainError:
                    raise
                except Exception:
                    LOG.debug("Native Chat observation deferred for %s", profile["agent_id"], exc_info=True)
        if seen >= BUSY_PASS_AGENTS:
            LOG.info("chat_capture_pass observed=%d ms=%d", seen, round((time.monotonic() - began) * 1000))
        self.finish_ended()
        retention, trace, workflows = (getattr(self.runtime, name, None) for name in ("overseer_retention", "trace", "workflow_runs"))
        if retention is not None:
            retention.drain.step()
        self._unless_held(self._start_session_work)
        if trace is not None:
            try:
                if trace.step().more:
                    self.wake()
            except Exception:
                LOG.debug("Trace indexing deferred", exc_info=True)
        if workflows is not None:
            self._unless_held(workflows.step)

    def _unless_held(self, step) -> None:
        """All or nothing: no step may mark work as begun and then be refused the thread for it."""
        with self.session_work.unless_held("chat-pass") as admitted:
            if admitted:
                step()

    def _start_session_work(self) -> None:
        def runs(name):
            owner = getattr(self.runtime, name, None)
            return None if owner is None else owner.runs
        for driver in (self.usage_limits, getattr(self.runtime, "compaction", None), runs("experience"), runs("watcher"),
                       getattr(self.runtime, "sessions", None)):
            if driver is not None:
                driver.step()

    def undeliver_ineligible(self) -> None:
        """An agent that no longer qualifies is not observed, so its waiting inputs are settled here."""
        def inactive(uow, agent_id):
            return store.active_profile(uow.connection, agent_id) is None
        with reads(self.database, "service.undeliver_ineligible") as uow:
            gone = [agent_id for agent_id in store.waiting_agents(uow.connection) if inactive(uow, agent_id)]
        for agent_id in gone:
            if self._stop_event.is_set():
                return
            with self.locks(agent_id), writes(self.runtime, "native_chat.undeliver_ineligible") as uow:
                if inactive(uow, agent_id):  # it may have been restored meanwhile
                    store.undeliver_waiting(uow.connection, agent_id, "agent_inactive")

    def observe(self, profile: dict) -> None:
        if self.adopt is not None:
            self.adopt(profile)
        agent_id = profile["agent_id"]
        managed = None if mode.is_terminal(getattr(self.runtime, "paths", None)) else self.managed
        with self.locks(agent_id):
            refreshed = managed is not None and self._refreshed(managed, agent_id)
            observed = self.probe.observe(profile)
            reconciled = self.registry.reconcile(profile, observed)
            session, state = reconciled.session, None
            if reconciled.live:
                state = session["id"], bool(observed.observation.working)
            if managed is not None:
                self._publish_managed(agent_id, state, observed.observation, refreshed)
                self._apply_blocked(managed, agent_id)
            elif self._working.get(agent_id) != state:
                self._publish(agent_id, state)
            if session is not None and session["transcript_path"] and self.indexer.step(profile, session).more:
                self.wake()
            if self.release_held is not None:
                self.release_held(profile)
            with reads(self.database, "service.observe") as uow:
                waiting = store.has_waiting_inputs(uow.connection, agent_id)
            if waiting:
                self.arbiter.dispatch(agent_id)

    # ----- what a viewer sees of a session

    @staticmethod
    def _refreshed(managed, agent_id: str) -> bool:
        """Whether the host reported a change."""
        try:
            return bool(managed.refresh(agent_id))
        except Exception:
            LOG.debug("Managed runtime refresh failed for %s", agent_id, exc_info=True)
            return False

    def _publish(self, agent_id, state) -> None:
        with writes(self.runtime, "native_chat.working") as uow:
            store.bump(uow.connection, agent_id)
        self._working[agent_id] = state

    def _publish_managed(self, agent_id, state, seen, refreshed) -> None:
        """A change of the activity line alone, or one the viewer's state does not show, is spaced; it stays owed until then."""
        if state is not None:
            requests = tuple(sorted(str(request.get("request_id")) for request in seen.pending))
            state = *state, seen.phase, requests, seen.activity
        before = self._working.get(agent_id)
        if state == before and not refreshed and agent_id not in self._owed:
            return
        minor = state == before or None not in (state, before) and len(state) == len(before) and state[:-1] == before[:-1]
        now = time.monotonic()
        if minor and now - self._bumped.get(agent_id, 0.0) < ACTIVITY_SECONDS:
            self._owed.add(agent_id)
            return
        self._publish(agent_id, state)
        self._bumped[agent_id] = now
        self._owed.discard(agent_id)

    def _apply_blocked(self, managed, agent_id: str) -> None:
        """Note on its submitted input every prompt that a hook of the client blocked."""
        reports = self._blocked.setdefault(agent_id, {})
        try:
            events = managed.drain_events(agent_id) or ()
        except Exception:
            LOG.debug("Managed runtime events failed for %s", agent_id, exc_info=True)
            events = ()
        for event in map(_event, events):
            if isinstance(event, dict) and event.get("type") == "prompt_blocked" and isinstance(event.get("message_uuid"), str):
                reason = event.get("reason")
                reports.setdefault(event["message_uuid"], [reason if isinstance(reason, str) else "", 0])
        for message_uuid, report in list(reports.items()):
            report[1] += 1
            with reads(self.database, "service.apply_blocked") as uow:
                row = store.input_by_message_uuid(uow.connection, agent_id, message_uuid)
            state = row and row["state"]
            if state == STATE_SUBMITTED:
                with writes(self.runtime, "native_chat.prompt_blocked") as uow:
                    store.annotate_input(uow.connection, row["id"], "prompt_blocked", {"prompt_blocked": {"reason": report[0][:500]}})
            elif state in (None, STATE_SUBMITTING) and report[1] < BLOCKED_PASSES:
                continue
            del reports[message_uuid]

    # ----- the final capture of ended sessions

    def finish_ended(self) -> None:
        with reads(self.database, "service.finish_ended") as uow:
            ended = store.unfinalized_sessions(uow.connection)
        for session in ended:
            if self._stop_event.is_set():
                return
            with self.locks(session["agent_id"]):
                self._finish(session)

    def _finish(self, session) -> None:
        with reads(self.database, "service.finish_ended") as uow:
            profile = store.active_profile(uow.connection, session["agent_id"], self.runtime.paths)
        if profile is None:
            self.indexer.give_up_final(session, "agent_inactive")
        elif not session["transcript_path"]:
            with self.database.transaction(operation="native_chat.no_capture_final") as uow:
                store.mark_final_captured(uow.connection, session["id"], utc_now())
        else:
            result = self.indexer.step(profile, session, final=True)
            if result.finalized:
                return
            if result.more:
                self.wake()
                return
            if result.error is None:  # the source still changed while it was read
                result.error, result.retryable = "not_final", True
            if self.indexer.final_failed(session, result):
                self.indexer.give_up_final(session, result.error)
