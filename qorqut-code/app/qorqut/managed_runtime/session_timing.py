from __future__ import annotations

import logging
from datetime import datetime, timezone

LOG = logging.getLogger(__name__)


def _seconds(text):
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


class StartTiming:
    """``load(agent_id)`` is asked once: the ``started_at`` text of a session whose start is still to be timed, else None."""

    def __init__(self, load, log=None):
        self._load = load
        self._log = log or LOG.info
        self._starts: dict = {}     # agent id -> [started, turn started] in epoch seconds; None: nothing (more) to time

    def feed(self, agent_id, events):
        if not events:
            return
        if agent_id not in self._starts:
            try:
                started = _seconds(self._load(agent_id))
            except Exception:
                started = None
            self._starts[agent_id] = None if started is None else [started, None]
        times = self._starts[agent_id]
        for event in events if times else ():
            if isinstance(event.get("event"), dict):
                event = event["event"]
            at = _seconds(event.get("ts"))
            if at is None:
                continue
            if event.get("type") == "turn_started" and times[1] is None:
                times[1] = at
            elif event.get("type") in ("usage", "assistant"):
                turn, response = (round((moment - times[0]) * 1000) for moment in (at if times[1] is None else times[1], at))
                self._starts[agent_id] = None
                self._log(f"session_start_timing session={agent_id} to_turn_started_ms={turn} to_first_response_ms={response}")
                return
