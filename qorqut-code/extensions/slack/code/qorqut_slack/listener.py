"""The Socket Mode listener: one daemon thread inside the service that turns Slack message events into ``on_message`` calls.

Guarantees: dormant (contacts nobody) while no connection record exists; every envelope that has an ``envelope_id`` is
acknowledged at once, before it is processed; an event Slack redelivers (same ``event_id``) reaches ``on_message`` once; an
event that names another workspace than the connected one is acknowledged and dropped; an exception in ``on_message`` is
caught and never ends the loop, and a message the host could not store just then (a retryable ``DomainError``) is handed
over again, as Slack will not repeat it; a dropped socket or a ``disconnect`` envelope reconnects with a fresh address,
backing off 1 s doubling to 60 s; a keys-no-longer-valid answer (``slack_reconnect_required``) stops the loop until the next ``start()``
and is told once to ``on_reconnect_required``, which is how the host shows Slack as needing attention. ``last_error`` is
always one fixed word, never an exception text. Messages that arrive while the service is not running are not replayed."""

from __future__ import annotations

from collections import OrderedDict, deque
from datetime import datetime, timezone
import json
import logging
import threading

from qorqut_operations.contracts import DomainError

from . import client, store

LOG = logging.getLogger(__name__)
BACKOFF_START, BACKOFF_MAX = 1, 60
SEEN_LIMIT = 2048
POLL = 1.0   # how often a quiet socket wakes to check for stop
CHANNEL_TYPES = {"im", "mpim", "channel", "group"}


def _connect(url):
    from websockets.sync.client import connect
    return connect(url, open_timeout=15, close_timeout=2, max_size=4 * 1024 * 1024)


def _now():
    return datetime.now(timezone.utc)


def normalize(payload) -> dict | None:
    """``{event_id, team_id, channel_id, channel_type, user_id, text, ts, thread_ts, bot, subtype}`` from an ``events_api``
    payload, or None when it is not a message event. ``user_id``, ``thread_ts`` and ``subtype`` are None when absent."""
    event = payload.get("event") if isinstance(payload, dict) else None
    if not isinstance(event, dict) or event.get("type") != "message" or not payload.get("event_id"):
        return None
    channel_type = event.get("channel_type")
    return {"event_id": payload["event_id"], "team_id": payload.get("team_id") or event.get("team"),
            "channel_id": event.get("channel"), "channel_type": channel_type if channel_type in CHANNEL_TYPES else "channel",
            "user_id": event.get("user"), "text": event.get("text") or "", "ts": event.get("ts"),
            "thread_ts": event.get("thread_ts"),
            "bot": bool(event.get("bot_id")) or event.get("subtype") == "bot_message", "subtype": event.get("subtype")}


class Listener:
    """``Listener(paths, on_message, *, open_url, connect, sleep, clock)``; ``paths.instance_root`` locates the store.

    ``open_url(app_token) -> wss url``, ``connect(url) -> socket`` (``recv(timeout=)`` returning text, ``send(text)``,
    ``close()``; ``TimeoutError`` from ``recv`` means quiet), ``sleep(seconds)`` for backoff (default: waits on the stop
    flag) and ``clock() -> aware datetime`` are injectable for tests. ``on_reconnect_required()``, when given, is called
    once, on the listener's thread, when Slack no longer accepts the app key; whatever it raises is dropped."""

    def __init__(self, paths, on_message, *, open_url=client.open_socket_url, connect=_connect, sleep=None, clock=_now,
                 on_reconnect_required=None):
        self.paths, self.on_message, self._open_url, self._connect = paths, on_message, open_url, connect
        self._sleep, self._clock = sleep, clock
        self.on_reconnect_required = on_reconnect_required
        self._stop, self._lock = threading.Event(), threading.Lock()
        self._starting = threading.Lock()   # one start at a time, so two callers never make two threads
        self._thread = self._socket = None
        self._connected, self._error, self._since = False, None, None
        self._team = None                   # the workspace of the record this connection was made from
        self._seen = OrderedDict()
        self._waiting = deque(maxlen=SEEN_LIMIT)   # acknowledged messages ``on_message`` has not taken yet, oldest first

    def start(self) -> None:
        """Start the thread unless it is already running. Does nothing, and contacts nobody, with no connection record."""
        with self._starting:
            if self.running():
                return
            try:
                if store.load(self.paths.instance_root) is None:
                    return
            except DomainError:
                self._set(error="store_refused")
                return
            self._stop.clear()
            self._set(error=None)
            self._thread = threading.Thread(target=self._run, name="slack-listener", daemon=True)
            self._thread.start()

    def stop(self, timeout=5) -> None:
        """Ask the thread to end, close its socket and wait at most ``timeout`` seconds for it. ``TimeoutError`` when it is
        still alive then: the host counts only a thread that has ended as a stop."""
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
        """``{"connected": bool, "last_error": str | None, "since": ISO UTC | None}``; ``since`` is when the current
        connection (or, while disconnected, the last one) was made."""
        with self._lock:
            return {"connected": self._connected, "last_error": self._error, "since": self._since}

    # -- internals ---------------------------------------------------------------------------------------------------

    def _set(self, *, connected=None, error="keep", since=None):
        with self._lock:
            if connected is not None:
                self._connected = connected
            if error != "keep":
                self._error = error
            if since is not None:
                self._since = since

    @staticmethod
    def _close(socket):
        try:
            socket.close()
        except Exception:
            pass

    def _wait(self, seconds):
        if self._sleep is not None:
            self._sleep(seconds)
        else:
            self._stop.wait(seconds)

    def _run(self):
        delay = BACKOFF_START
        while not self._stop.is_set():
            try:
                record = store.load(self.paths.instance_root)
            except DomainError:
                self._set(connected=False, error="store_refused")
                return
            if record is None:
                self._set(connected=False)
                return
            if self._team != record["team_id"]:
                self._waiting.clear()
            self._team = record["team_id"]
            retry = 0
            try:
                socket = self._connect(self._open_url(record["app_token"]))
            except DomainError as problem:
                if problem.code == "slack_reconnect_required":
                    self._set(connected=False, error="reconnect_required")
                    self._tell_reconnect_required()
                    return
                self._set(connected=False, error="rate_limited" if problem.code == "slack_rate_limited" else "unreachable")
                retry = int((problem.details or {}).get("retry_after") or 0) if problem.code == "slack_rate_limited" else 0
            except Exception:
                self._set(connected=False, error="unreachable")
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
                if greeted:
                    delay = BACKOFF_START
                    if reason == "disconnect":
                        continue   # Slack asked for this; a fresh address at once
                self._set(error=None if reason == "disconnect" else "unreachable")
            if self._stop.is_set():
                return
            self._wait(max(delay, retry))
            delay = min(delay * 2, BACKOFF_MAX)

    def _serve(self, socket):
        """Read envelopes until the socket ends. Returns ``(saw_hello, reason)``; reason is ``disconnect``, ``dropped`` or
        ``stopped``."""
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
                self._set(connected=True, error=None, since=self._clock().isoformat())
            elif kind == "disconnect":
                return greeted, "disconnect"
            elif kind == "events_api":
                self._deliver(envelope.get("payload"))
        return greeted, "stopped"

    def _tell_reconnect_required(self):
        if self.on_reconnect_required is None:
            return
        try:
            self.on_reconnect_required()
        except Exception:
            LOG.info("Slack could not be shown as needing attention")   # the host's own fault; never an exception text

    def _deliver(self, payload):
        event = normalize(payload)
        if event is None or event["event_id"] in self._seen:
            return
        if event["team_id"] and self._team and event["team_id"] != self._team:
            # The app key does not say which workspace it belongs to, so the events do: another workspace's is not ours.
            LOG.info("Slack event for another workspace ignored")
            return
        self._seen[event["event_id"]] = None
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)
        self._waiting.append(event)
        self._hand_over()

    def _hand_over(self):
        while self._waiting:
            try:
                self.on_message(self._waiting[0])
            except DomainError as problem:
                if problem.retryable:
                    return
            except Exception:
                pass   # one bad message never ends the loop; nothing about it is logged (it may hold message text)
            self._waiting.popleft()
