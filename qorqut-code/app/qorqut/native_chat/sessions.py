from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging

from qorqut_operations.contracts import utc_now

from . import liveness, selection, store
from .contracts import RUNTIME_PROVIDERS, SessionBinding, aware_time
from .probe import ProbeResult, REASON_LIVE, REASON_SESSION_END

LOG = logging.getLogger(__name__)
REFRESH_SECONDS = 60


@dataclass
class Reconciled:
    session: dict | None  # the open binding row
    live: bool  # the probe verified exactly that binding just now
    probe: ProbeResult
    ended: list[dict] = field(default_factory=list)  # bindings this call closed; their final capture is due
    created: bool = False

    @property
    def binding(self) -> SessionBinding | None:
        return store.binding_of(self.session) if self.session else None


def session_gone(row: dict) -> bool:
    return liveness.of_session(row) == liveness.DEAD


def _stale(stamp: str) -> bool:
    then = aware_time(stamp)
    return then is None or (datetime.now(timezone.utc) - then).total_seconds() >= REFRESH_SECONDS


class SessionRegistry:
    def __init__(self, runtime, *, gone=session_gone):
        self.runtime, self._gone = runtime, gone

    @property
    def database(self):
        return self.runtime.database

    def current(self, agent_id: str) -> dict | None:
        with self.database.read() as uow:
            return store.live_session(uow.connection, agent_id)

    def reconcile(self, profile: dict, result: ProbeResult) -> Reconciled:
        agent_id = profile["agent_id"]
        with self.database.read() as uow:
            latest, chosen = store.live_session(uow.connection, agent_id), selection.selected(uow.connection, agent_id)
        observation = result.observation if result.reason == REASON_LIVE else None
        if observation is None or chosen is None or not chosen.holds(observation):
            # Another conversation or process is bound only once its adoption renewed the selection.
            if latest is None or not self._ended(latest, result):
                return Reconciled(latest, False, result)
            reason = "session_end" if result.reason == REASON_SESSION_END else "process_gone"
            with store.writes(self.runtime, "native_chat.session_end") as uow:
                closed = store.end_session(uow.connection, latest["id"], reason, utc_now())
                row = store.get_session(uow.connection, latest["id"])
            return Reconciled(None, False, result, [row] if closed else [])
        if latest is not None and store.same_session(latest, observation):
            attach = bool(observation.transcript_path and latest["transcript_path"] is None)
            if attach or _stale(latest["verified_at"]):
                with store.writes(self.runtime, "native_chat.session_verified") as uow:
                    store.touch_session(uow.connection, latest["id"], utc_now())
                    if attach:
                        store.attach_transcript(uow.connection, latest, observation.transcript_path)
                        latest = store.get_session(uow.connection, latest["id"])
                        store.ensure_capture(uow.connection, latest)
                        store.bump(uow.connection, agent_id)
            return Reconciled(latest, True, result)
        if latest is not None and chosen.matches(latest["provider"], latest["conversation_id"]) and not self._is_gone(latest):
            return Reconciled(latest, False, result)  # its earlier process still holds it; a second holder is never adopted
        with store.writes(self.runtime, "native_chat.session_bind") as uow:
            conn, now, ended = uow.connection, utc_now(), []
            current = store.live_session(conn, agent_id)
            if current is not None:
                if store.same_session(current, observation):  # bound by another transaction since the read
                    return Reconciled(current, True, result)
                store.end_session(conn, current["id"], "superseded", now)
                ended.append(store.get_session(conn, current["id"]))
            row = store.create_session(conn, observation, now)
            if row["transcript_path"]:
                store.ensure_capture(conn, row)
        LOG.info("Bound native session for %s: generation %s", agent_id, row["generation"])
        return Reconciled(row, True, result, ended, created=True)

    def _is_gone(self, row: dict) -> bool:
        try:
            return bool(self._gone(row))
        except OSError:
            return False

    def _ended(self, latest: dict, result: ProbeResult) -> bool:
        """The end marker must name the binding's own process: a late hook of an earlier one keeps the conversation id."""
        marker = result.marker or {}
        reported = (marker.get("agent_id"), marker.get("session_id"), RUNTIME_PROVIDERS.get(marker.get("runtime")),
                    marker.get("pid"), marker.get("started"))
        bound = tuple(latest[name] for name in ("agent_id", "conversation_id", "provider", "process_pid", "process_started"))
        return result.reason == REASON_SESSION_END and reported == bound or self._is_gone(latest)
