from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
import threading

from qorqut_operations.contracts import DomainError

from . import client, store

LOG = logging.getLogger(__name__)
BACKOFF_START, BACKOFF_MAX = 1, 60  # seconds
SEEN_LIMIT = 2048
POLL = 1.0  # seconds a quiet socket waits before checking for stop
CHANNEL_TYPES = {"im", "mpim", "channel", "group"}


def _connect(url):
    from websockets.sync.client import connect
    return connect(url, open_timeout=15, close_timeout=2, max_size=4 * 1024 * 1024)


def _now():
    return datetime.now(timezone.utc)


def normalize(payload) -> dict | None:
    """A message event of an ``events_api`` payload, else None."""
    event = payload.get("event") if isinstance(payload, dict) else None
    if not isinstance(event, dict) or event.get("type") != "message" or not payload.get("event_id"):
        return None
    kind = event.get("channel_type")
    return {"event_id": payload["event_id"], "team_id": payload.get("team_id") or event.get("team"),
            "channel_id": event.get("channel"), "channel_type": kind if kind in CHANNEL_TYPES else "channel",
            "user_id": event.get("user"), "text": event.get("text") or "", "ts": event.get("ts"),
            "thread_ts": event.get("thread_ts"), "bot": client.from_bot(event), "subtype": event.get("subtype")}


class Listener:
    def __init__(self, paths, on_message, *, open_url=client.open_socket_url, connect=_connect, sleep=None, clock=_now,
                 on_reconnect_required=None):
        self.paths, self.on_message, self.on_reconnect_required = paths, on_message, on_reconnect_required
        self._open_url, self._connect, self._sleep, self._clock = open_url, connect, sleep, clock
        self._stop = threading.Event()
        self._lock, self._starting = threading.Lock(), threading.Lock()
        self._thread = self._socket = self._team = None
        self._state = {"connected": False, "last_error": None, "since": None}
        self._seen = {}  # event ids, oldest first
        self._waiting = deque(maxlen=SEEN_LIMIT)  # acknowledged events on_message has not taken yet

    def start(self) -> None:
        with self._starting:
            if self.running():
                return
            try:
                if store.load(self.paths.instance_root) is None:
                    return
            except DomainError:
                return self._set(last_error="store_refused")
            self._stop.clear()
            self._set(last_error=None)
            self._thread = threading.Thread(target=self._run, name="slack-listener", daemon=True)
            self._thread.start()

    def stop(self, timeout=5) -> None:
        self._stop.set()
        with self._lock:
            socket = self._socket
        if socket is not None:
            self._close(socket)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("The Slack listener did not stop")

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _set(self, **changes):
        with self._lock:
            self._state.update(changes)

    @staticmethod
    def _close(socket):
        try:
            socket.close()
        except Exception:
            pass

    def _run(self):
        delay = BACKOFF_START
        while not self._stop.is_set():
            try:
                record = store.load(self.paths.instance_root)
            except DomainError:
                return self._set(connected=False, last_error="store_refused")
            if record is None:
                return self._set(connected=False)
            if self._team != record["team_id"]:
                self._waiting.clear()
                self._team = record["team_id"]
            retry = 0
            try:
                socket = self._connect(self._open_url(record["app_token"]))
            except DomainError as problem:
                if problem.code == "slack_reconnect_required":
                    self._set(connected=False, last_error="reconnect_required")
                    return self._tell_reconnect_required()
                limited = problem.code == "slack_rate_limited"
                self._set(connected=False, last_error="rate_limited" if limited else "unreachable")
                if limited:
                    retry = int((problem.details or {}).get("retry_after") or 0)
            except Exception:
                self._set(connected=False, last_error="unreachable")
            else:
                with self._lock:
                    self._socket = socket
                try:
                    greeted, reason = self._serve(socket)
                finally:
                    with self._lock:
                        self._socket = None
                    self._close(socket)
                    self._set(connected=False)
                if self._stop.is_set():
                    return
                asked = reason == "disconnect"
                if greeted:
                    delay = BACKOFF_START
                    if asked:
                        continue  # Slack asked for it: reconnect at once
                self._set(last_error=None if asked else "unreachable")
            if self._stop.is_set():
                return
            seconds = max(delay, retry)
            if self._sleep is None:
                self._stop.wait(seconds)
            else:
                self._sleep(seconds)
            delay = min(delay * 2, BACKOFF_MAX)

    def _serve(self, socket):
        """(saw_hello, "disconnect" | "dropped" | "stopped")"""
        greeted = False
        while not self._stop.is_set():
            try:
                raw = socket.recv(timeout=POLL)
            except TimeoutError:
                self._hand_over()
                continue
            except Exception:
                return greeted, "dropped"
            try:
                envelope = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(envelope, dict):
                continue
            if envelope.get("envelope_id"):
                try:
                    socket.send(json.dumps({"envelope_id": envelope["envelope_id"]}))
                except Exception:
                    return greeted, "dropped"
            kind = envelope.get("type")
            if kind == "hello":
                greeted = True
                self._set(connected=True, last_error=None, since=self._clock().isoformat())
            elif kind == "disconnect":
                return greeted, "disconnect"
            elif kind == "events_api":
                self._deliver(envelope.get("payload"))
        return greeted, "stopped"

    def _tell_reconnect_required(self):
        if self.on_reconnect_required is not None:
            try:
                self.on_reconnect_required()
            except Exception:
                LOG.info("Slack could not be shown as needing attention")

    def _deliver(self, payload):
        event = normalize(payload)
        if event is None or event["event_id"] in self._seen:
            return
        # The app key names no workspace, so only the event tells whose it is.
        if event["team_id"] and self._team and event["team_id"] != self._team:
            LOG.info("Slack event for another workspace ignored")
            return
        self._seen[event["event_id"]] = None
        while len(self._seen) > SEEN_LIMIT:
            del self._seen[next(iter(self._seen))]
        self._waiting.append(event)
        self._hand_over()

    def _hand_over(self):
        while self._waiting:
            try:
                self.on_message(self._waiting[0])
            except Exception as problem:
                # Slack does not repeat it, so keep it for later; anything else drops only this message.
                if isinstance(problem, DomainError) and problem.retryable:
                    return
            self._waiting.popleft()
