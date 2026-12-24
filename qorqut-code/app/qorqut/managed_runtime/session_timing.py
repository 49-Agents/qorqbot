"""One log line per session start: the time from ``sessions_start`` applying (``sessions.started_at``) to the driver's
``turn_started`` event and to the first model response (the first ``usage`` or ``assistant`` event).

    session_start_timing session=<id> to_turn_started_ms=<n> to_first_response_ms=<n>

Nothing is stored and no signal is added: it reads the events the runtime already reads from the host."""
from __future__ import annotations

from datetime import datetime, timezone
import logging

LOG = logging.getLogger(__name__)
FIRST_RESPONSE = ("usage", "assistant")


def _seconds(text):
    if not isinstance(text, str):
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


class StartTiming:
    """``load(agent_id)`` returns the session's ``started_at`` text, or None for anything that is not a session start still to be
    timed. It is asked once per agent."""

    def __init__(self, load, log=None):
        self._load, self._log = load, log or LOG.info
        self._state: dict[str, dict | None] = {}

    def feed(self, agent_id, events):
        state = self._state.get(agent_id, False)
        if state is None or not events:
            return
        if state is False:
            try:
                started = _seconds(self._load(agent_id))
            except Exception:  # noqa: BLE001 - timing never disturbs the runtime
                started = None
            state = self._state[agent_id] = None if started is None else {"start": started, "turn": None}
            if state is None:
                return
        for event in events:
            event = event.get("event") if isinstance(event.get("event"), dict) else event
            at, kind = _seconds(event.get("ts")), event.get("type")
            if at is None:
                continue
            if kind == "turn_started" and state["turn"] is None:
                state["turn"] = at
            elif kind in FIRST_RESPONSE:
                turn = state["turn"] if state["turn"] is not None else at
                self._log("session_start_timing session=%s to_turn_started_ms=%d to_first_response_ms=%d" % (
                    agent_id, round((turn - state["start"]) * 1000), round((at - state["start"]) * 1000)))
                self._state[agent_id] = None
                return
