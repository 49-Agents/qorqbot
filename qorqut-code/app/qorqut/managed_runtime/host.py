"""One detached host process per open managed agent session.

``python -m qorqut.managed_runtime.host --state <runtime>/managed-agents/<agent_id>`` is started detached by the launcher with
this fixed argv; everything else comes from the private ``launch.json`` the launcher wrote first, which the host reads and unlinks
at once (it carries the agent's resolved environment, so it never travels in argv). The host owns one ``ClaudeSession`` (the
driver class is injected: ``launch.json`` names it as ``module:Class``, default ``claude_driver:ClaudeSession``), a control socket
speaking ``protocol.py``, and the event log, so a service restart or release does not end a running turn.

It holds ``host.lock`` for its whole life (a second copy exits 75, after retrying for about a second so that a probe holding the
lock for an instant does not count as a second host), binds the control socket (0600), and refuses any connection
whose peer is not this user (the layer's caller check) or whose request lacks the token. ``status`` and ``pending`` are state,
re-read after a service restart; the event log (monotonic ``seq``, bounded) is for latency and history. Every accepted message
uuid is kept in a ledger, so a client that lost an answer asks ``lookup`` and, if the host has not seen the uuid, fences it
("never accept") so a late arrival cannot be typed after the client gave up on it.

Ready: the real CLI announces its session (``system``/``init``) only after the first message was taken up, so the host does not wait
for that. It is ready once the Claude process has started and stayed alive for ``ready_seconds`` (default 0.4; the session id is the
one the driver chose or resumed), or earlier when the driver announces the session. ``ready_seconds`` 0 turns this off (only the
announcement makes it ready). The transcript file does not exist until a message was processed: ``transcript_path`` is reported
anyway and ``transcript_exists`` says whether the file is there yet.

Permissions: the owner is never asked. A ``permission_request`` from the driver is answered by the host itself (``_answer_permission``):
allow when ``launch.json`` says ``permission_mode`` ``bypass`` (the manager reads the agent's prepared settings), deny for anything
else, including a missing or unknown mode. It is logged (``permission_request`` without its input, then ``permission_answered``) and never
stored as pending, so ``pending`` only ever holds questions (``kind`` ``question``). ``launch.json`` also names the ``client`` (``claude``
or ``codex``; default ``claude``), which is published in ``hello`` and ``host.json``.

Exit codes follow the browser supervisor: 0 stopped (closed on request, idle, or Claude ended cleanly), 1 failed, 75 already
supervised, 78 invalid configuration. ``host.json`` records ``exit{code, reason}``: reasons are ``requested``, ``idle``,
``signal``, ``claude_exited`` (unexpected), ``claude_ended``, ``driver_unavailable`` (the driver or CLI could not start),
``invalid_launch`` and ``host_error``.
"""

from __future__ import annotations

import argparse
import collections
import importlib
import json
import os
import signal
import socket
import sys
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

from qorqut_system import channel, locks, private_files, processes
from qorqut_system.errors import PrivateFileError

from . import clients, protocol, state as layout
from .state import EXIT_BUSY, EXIT_CONFIG, EXIT_FAILED, EXIT_STOPPED

TICK = 0.1
CONNECTION_TIMEOUT = 30.0
MAX_CONNECTIONS = 32
MAX_EVENT_BYTES = 64 * 1024
# While background commands or helpers run, a quiet session is closed only after this long: their end wakes it, and closing
# ends them. Some take a good part of an hour; a server left running does not keep the process for ever.
BACKGROUND_IDLE_SECONDS = 3600
DEFAULT_READY_SECONDS = 0.4
MAX_PENDING = 50
MAX_PENDING_ITEM_BYTES = 32 * 1024
MAX_STATUS_BYTES = 1024 * 1024      # far below protocol.MAX_LINE
ENDING = ("closing", "closed", "failed")
_NOT_LOGGED = {
    "turn_finished": ("result_text",),
    "permission_request": ("input", "suggestions"),
    "permission_answered": ("input",),
    "question": ("input", "questions"),
}


def log(message: str) -> None:
    """To host.log: never a token, an environment value or message text."""
    print(f"{layout.now_iso()} managed host: {message}", file=sys.stderr, flush=True)


def load_driver(path: str):
    module, _, name = str(path).partition(":")
    if module and name:
        return getattr(importlib.import_module(module), name)
    raise ValueError("driver must be module:Class")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _strings(values):
    return [value for value in values or () if isinstance(value, str)]


class _Mirrored:
    """Bounded records in memory and their JSON-lines file, which is rewritten once it has over twice the limit."""

    def __init__(self, path: Path, limit: int):
        self.path, self.limit = path, limit
        self._lines = 0
        self._stream = private_files.open_private_file(path.parent, path.name)

    def _records(self):
        raise NotImplementedError

    def _write(self, line):
        with suppress(OSError):
            self._stream.write(line.encode() + b"\n")
            self._stream.flush()
            self._lines += 1
            if self._lines > 2 * self.limit:
                self._rewrite()

    def _rewrite(self):
        records, fresh = self._records(), self.path.with_name(self.path.name + ".tmp")
        with private_files.open_private_file(fresh.parent, fresh.name) as stream:
            stream.writelines(_json(record).encode() + b"\n" for record in records)
        self._stream.close()        # first: Windows does not replace a file that is open
        try:
            os.replace(fresh, self.path)
        finally:
            self._stream = private_files.open_private_file(self.path.parent, self.path.name, append=True)
            self._lines = len(records)

    def close(self):
        with suppress(OSError):
            self._stream.close()


class EventLog(_Mirrored):
    def __init__(self, path: Path, limit: int):
        super().__init__(path, max(1, int(limit)))
        self.seq = 0
        self.items: collections.deque = collections.deque(maxlen=self.limit)

    def _records(self):
        return self.items

    def append(self, kind: str, fields: dict) -> dict:
        self.seq += 1
        head = {"seq": self.seq, "ts": layout.now_iso(), "type": kind}
        entry = {**head, **{name: value for name, value in fields.items() if name not in head}}
        line = _json(entry)
        if len(line) > MAX_EVENT_BYTES:
            entry = self._shortened(head, entry)
            line = _json(entry)
        self.items.append(entry)
        self._write(line)
        return entry

    @staticmethod
    def _shortened(head, entry):
        kept = {**head, "truncated": True}
        for name, value in entry.items():
            if name in kept:
                continue
            if isinstance(value, str):
                kept[name] = value[:300]
            elif value is None or isinstance(value, (int, float)):
                kept[name] = value
            elif isinstance(value, list) and name.endswith("uuids") and all(
                    isinstance(item, str) and len(item) <= 64 for item in value):
                kept[name] = value[:20]
        if _size(kept) > MAX_EVENT_BYTES // 2:
            kept = {name: kept[name] for name in (*head, "truncated", "request_id", "message_uuid") if name in kept}
        return kept

    def since(self, seq: int, limit: int) -> dict:
        """``next`` is the seq to ask from next; ``gap``: events after ``seq`` are no longer held."""
        oldest = self.items[0]["seq"] if self.items else self.seq + 1
        events = [entry for entry in self.items if entry["seq"] > seq][:limit]
        return {"events": events, "next": events[-1]["seq"] if events else seq, "seq": self.seq, "oldest": oldest,
                "gap": seq < self.seq and seq + 1 < oldest}


class _Ledger(_Mirrored):
    def __init__(self, path: Path):
        super().__init__(path, 5000)
        self.entries: dict = {}

    @staticmethod
    def _record(message_uuid, entry):
        return {"uuid": message_uuid, "state": entry["state"], "mode": entry.get("mode"), "at": entry["at"]}

    def _records(self):
        return [self._record(*item) for item in self.entries.items()]

    def get(self, message_uuid):
        return self.entries.get(message_uuid)

    def add(self, message_uuid, state, **extra):
        entry = {"state": state, "turn_started": False, "finished": False, "outcome": None, "at": layout.now_iso(), **extra}
        self.entries[message_uuid] = entry
        if len(self.entries) > self.limit:
            del self.entries[next(iter(self.entries))]
        self._write(_json(self._record(message_uuid, entry)))
        return entry


def _bounded_pending(item):
    """Drops the least useful parts of an oversized question first; ``input_truncated`` says when its input is not whole."""
    def oversized():
        return _size(item) > MAX_PENDING_ITEM_BYTES

    if not oversized():
        return item
    item.pop("suggestions", None)
    if oversized() and isinstance(item.get("questions"), list):     # they repeat the input
        item.update(input=None, input_truncated=True)
    needed = ("request_id", "kind", "tool", "tool_use_id", "input", "questions", "input_truncated", "decision_reason",
              "blocked_path")
    for name in [name for name in item if name not in needed]:
        if oversized():
            del item[name]
    if oversized():
        item.pop("questions", None)
        item.update(input=None, input_truncated=True)
        for name in ("decision_reason", "blocked_path", "tool_use_id", "tool"):
            if isinstance(item.get(name), str):
                item[name] = item[name][:200]
    return item


def _context_usage(reported):
    """``{tokens, window, at}``: what the context holds after the latest model request and the model's limit, if known."""
    def count(source, name):
        value = source.get(name) if isinstance(source, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    tokens = count(reported.get("last"), "totalTokens") if isinstance(reported, dict) else None
    return tokens and {"tokens": tokens, "window": count(reported, "contextWindow"), "at": layout.now_iso()}


def _ticks(identity):
    return layout.process_ticks(identity) if identity else None


class ManagedHost:
    def __init__(self, state, *, driver_class=None, peer_credentials=None):
        self.state_dir = Path(state)
        self.launch: dict = {}
        self.record: dict = {}              # what host.json says
        self.events: EventLog | None = None
        self.ledger: _Ledger | None = None

        self.phase_state = "starting"       # starting, ready, closing, closed, failed
        self.session_id = self.transcript_path = None
        self.claude_pid = self.claude_identity = None
        self.activity = self.turn_started_at = None
        self.background = 0                 # commands and helpers the client says are running
        self.pending = collections.OrderedDict()    # questions, by request id
        self.inflight = collections.OrderedDict()   # uuid -> "queued" or "started"
        self.last_turn: dict | None = None
        self.usage: dict | None = None
        self.last_error = None
        self.client_compacted: dict | None = None       # {count, at} of the compactions the client made unasked
        self._touch()

        self._driver_class, self._peer_credentials = driver_class, peer_credentials
        self._driver = None
        self._driver_exit = None            # (code, unexpected)
        self._session_confirmed = False     # the client announced the session, or a message was accepted
        self._ready_since = 0.0
        self._stop: threading.Event | None = None
        self._close_request = None          # (mode, reason)
        self._close_after_turn = False
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._command = threading.Lock()    # held while a message is handed to the driver
        self._publish_lock = threading.Lock()
        self._version = self._written = 0
        self._connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._server = None
        self._serving = False
        self._token = ""
        self._socket_path: Path | None = None
        self._socket_identity = None
        self._managed_host_file: Path | None = None

    def run(self, stop: threading.Event) -> int:
        try:
            private_files.require_private_directory(self.state_dir)
            handle = locks.open_lock(self.state_dir, layout.LOCK_FILE)
        except (OSError, ValueError, PrivateFileError):
            log("invalid state directory; nothing was started")
            return EXIT_CONFIG
        try:
            if not layout.acquire_lock(handle.descriptor):
                return EXIT_BUSY
            self._stop = stop
            return self._run_locked()
        finally:
            handle.close()

    def _run_locked(self):
        try:
            self.launch = launch = self._load_launch()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log("launch.json is missing or invalid; nothing was started")
            return self._not_started("invalid_launch", EXIT_CONFIG)
        self._token = launch["token"]
        try:
            identity = layout.process_identity(os.getpid())
        except (OSError, ValueError, IndexError):
            identity = None
        try:
            self.events = EventLog(self.state_dir / layout.EVENTS_FILE, launch["event_limit"])
            self.ledger = _Ledger(self.state_dir / layout.SENT_FILE)
            layout.write_private(self.state_dir / layout.TOKEN_FILE, self._token.encode("ascii"))
            if launch.get("socket_path"):
                self._socket_path, fallback = Path(launch["socket_path"]), True
            else:
                self._socket_path, fallback = layout.socket_path_for(self.state_dir, launch["instance"])
            if not layout.socket_fits(self._socket_path):
                raise RuntimeError("socket path too long")
            self._server = channel.listen(self._socket_path, backlog=16, mode=0o600, timeout=0.25)
            self._socket_identity = layout.socket_identity(self._socket_path)
        except (OSError, RuntimeError, ValueError) as error:
            log("could not set up the control socket: " + type(error).__name__)
            return self._not_started("host_error", EXIT_FAILED)
        self.record = self._new_record(instance=launch["instance"], host_identity=identity, client=launch["client"],
                                       socket_path=str(self._socket_path), socket_fallback=fallback, resumed=self._resumed())
        self._write_managed_host_file()
        self._publish()
        self._serving = True
        threading.Thread(target=self._accept_loop, name="managed-host-accept", daemon=True).start()
        ending = EXIT_FAILED, "host_error", None
        try:
            ending = self._lifecycle()
        except Exception as error:
            log("unexpected failure: " + type(error).__name__)
            ending = EXIT_FAILED, "host_error", type(error).__name__
        finally:
            self._finish(*ending)
        return ending[0]

    def _resumed(self):
        return bool(self.launch.get("resume_session_id"))

    def _load_launch(self) -> dict:
        path = self.state_dir / layout.LAUNCH_FILE
        try:
            launch = json.loads(layout.read_private(path, layout.LAUNCH_LIMIT))
        finally:
            path.unlink(missing_ok=True)        # it holds secrets
        agent_id, token, folder = launch["agent_id"], launch["token"], launch["folder"]
        args, env, host_env = launch.get("args") or [], launch.get("env") or {}, launch.get("host_env") or {}
        client, path = launch.get("client"), launch.get("socket_path")
        if not (launch.get("schema_version") == layout.SCHEMA_VERSION
                and str(uuid.UUID(agent_id)) == agent_id == self.state_dir.name
                and isinstance(token, str) and 16 <= len(token) <= 200 and token.isascii() and token.isprintable()
                and isinstance(folder, str) and os.path.isabs(folder)
                and launch["executable"] and isinstance(launch["executable"], str)
                and isinstance(args, list) and all(isinstance(item, str) for item in args)
                and all(isinstance(item, (str, type(None))) for item in env.values())
                and "" not in host_env and all(isinstance(item, str) for item in host_env.values())
                and isinstance(launch.get("resume_session_id"), (str, type(None)))
                and (client is None or clients.known(client))
                and (path is None or isinstance(path, str) and os.path.isabs(path))):
            raise ValueError("launch")

        def number(name, default):
            return float(default if launch.get(name) is None else launch[name])

        bypass = launch.get("permission_mode") == clients.BYPASS
        return {**launch, "client": client or clients.CLAUDE, "args": args, "env": env, "host_env": host_env,
                "permission_mode": clients.BYPASS if bypass else clients.DENY,
                "instance": str(launch.get("instance") or uuid.uuid4()),
                "driver": str(launch.get("driver") or clients.driver(clients.CLAUDE)),
                "idle_seconds": number("idle_seconds", 900), "close_seconds": number("close_seconds", 20),
                "ready_seconds": number("ready_seconds", DEFAULT_READY_SECONDS),
                "event_limit": int(number("event_limit", 2000))}

    def _new_record(self, **fields):
        now = layout.now_iso()
        return {"schema_version": layout.SCHEMA_VERSION, "agent_id": self.state_dir.name, "instance": None,
                "host_pid": os.getpid(), "host_identity": None, "protocol": layout.PROTOCOL, "state": self.phase_state,
                "started_at": now, "session_id": None, "transcript_path": None, "claude_pid": None, "claude_identity": None,
                "last_activity_at": now, "socket_path": None, "socket_fallback": False, "exit": None, **fields}

    def _not_started(self, reason, code):
        with suppress(OSError):
            layout.write_json_private(self.state_dir / layout.HOST_FILE,
                                      self._new_record(state="failed", exit={"code": code, "reason": reason}))
        return code

    def _publish(self):
        with self._lock:
            for name in ("session_id", "transcript_path", "claude_pid", "claude_identity", "last_activity_at"):
                self.record[name] = getattr(self, name)
            self.record["state"] = self.phase_state
            self._version += 1
            version, snapshot = self._version, dict(self.record)
        with self._publish_lock:        # never takes the state lock, which a caller may hold
            if version < self._written:
                return
            self._written = version
            try:
                layout.write_json_private(self.state_dir / layout.HOST_FILE, snapshot)
            except OSError:
                log("could not write host.json")

    def _write_managed_host_file(self):
        """In the workspace: lets the hook side recognise a headless client by its ancestor, this host."""
        path = Path(self.launch["folder"], ".qorqut", "managed-host.json")
        instance = self.launch["instance"]
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            layout.write_json_private(path, {
                "schema_version": layout.SCHEMA_VERSION, "agent_id": self.launch["agent_id"], "host_id": instance,
                "instance": instance, "host_pid": os.getpid(), "host_ticks": _ticks(self.record["host_identity"])})
            self._managed_host_file = path
        except OSError:
            log("could not write managed-host.json")

    def _identity(self) -> dict:
        try:
            transcript_exists = bool(self.transcript_path) and os.path.isfile(self.transcript_path)
        except (OSError, ValueError):
            transcript_exists = False
        host_identity = self.record.get("host_identity")
        return {"agent_id": self.launch["agent_id"], "instance": self.launch["instance"], "host_pid": os.getpid(),
                "client": self.launch.get("client") or clients.CLAUDE, "host_identity": host_identity,
                "host_ticks": _ticks(host_identity), "state": self.phase_state, "protocol": layout.PROTOCOL,
                "session_id": self.session_id, "transcript_path": self.transcript_path, "transcript_exists": transcript_exists,
                "claude_pid": self.claude_pid, "claude_identity": self.claude_identity,
                "claude_ticks": _ticks(self.claude_identity), "resumed": self._resumed()}

    def _phase(self) -> str:
        if self.phase_state != "ready":
            return "starting" if self.phase_state == "starting" else "closing"
        return "blocked" if self.pending else "working" if self.inflight else "idle"

    def _status(self) -> dict:
        status = {**self._identity(), "phase": self._phase(), "activity": self.activity,
                  "turn_started_at": self.turn_started_at, "pending": [dict(item) for item in self.pending.values()],
                  "last_turn_status": (self.last_turn or {}).get("status"), "last_turn": self.last_turn, "usage": self.usage,
                  "client_compacted": self.client_compacted, "background": self.background,
                  "inflight": list(self.inflight)[:20], "seq": self.events.seq, "last_activity_at": self.last_activity_at,
                  "idle_seconds": self.launch["idle_seconds"], "last_error": self.last_error}
        if _size(status) > MAX_STATUS_BYTES:        # keep every request answerable, drop what decorates it
            kept = ("request_id", "kind", "tool", "tool_use_id", "input_truncated", "decision_reason", "blocked_path",
                    "title", "description")
            status["pending"] = [{**{name: value for name, value in item.items() if name in kept},
                                  "input": None, "input_truncated": True} for item in status["pending"]]
            status["status_truncated"] = True
        return status

    def _accept_loop(self):
        while self._serving:
            try:
                connection = self._server.accept()[0]
            except socket.timeout:
                continue
            except OSError:
                return
            if self._connections.acquire(blocking=False):
                threading.Thread(target=self._connection, args=(connection,), name="managed-host-connection",
                                 daemon=True).start()
            else:
                connection.close()

    def _connection(self, connection):
        try:
            with connection:
                connection.settimeout(CONNECTION_TIMEOUT)
                if channel.check_caller(connection, read_peer=self._peer_credentials):      # else not even an answer
                    self._converse(connection)
        except (OSError, protocol.ProtocolError):
            pass
        finally:
            self._connections.release()

    def _converse(self, connection):
        reader = protocol.LineReader(connection)
        while self._serving:
            try:
                line = reader.readline()
                message = None if line is None else protocol.decode(line)
            except protocol.ProtocolError as error:
                connection.sendall(protocol.encode(protocol.error(None, error.code, str(error))))
                return
            if message is None:
                return
            reply = self._handle(message)
            connection.sendall(protocol.encode(reply))
            if reply.get("error") == protocol.ERROR_UNAUTHORIZED:
                return

    def _handle(self, message: dict) -> dict:
        request_id = message.get("id")
        if not isinstance(request_id, (str, int)):
            request_id = None
        if not channel.token_matches(self._token, message.get("token")):
            return protocol.error(request_id, protocol.ERROR_UNAUTHORIZED)
        try:
            request_id, op, arguments = protocol.validate_request(message)
        except protocol.ProtocolError as error:
            return protocol.error(request_id, error.code, str(error))
        try:
            return getattr(self, "_op_" + op)(request_id, arguments)
        except Exception as error:
            log(f"operation {op} failed: {type(error).__name__}")
            return protocol.error(request_id, protocol.ERROR_INTERNAL, "the host could not carry out the request")

    # The session's life. Methods whose name starts with _enter, _read, _become or _mark run under the lock.

    def _lifecycle(self):
        """``(exit status, reason, detail)``."""
        launch = self.launch
        os.environ.update(launch["host_env"])
        try:
            driver_class = self._driver_class or load_driver(launch["driver"])
        except (ImportError, AttributeError, ValueError):
            return EXIT_FAILED, "driver_unavailable", "driver_import_failed"
        try:
            self._driver = driver_class(launch["folder"], launch["executable"], env=launch["env"], args=tuple(launch["args"]),
                                        resume_session_id=launch.get("resume_session_id"), on_event=self._on_event)
            self._driver.start()
        except ValueError:
            self._record_error("The launch arguments were refused by the driver.")
            return EXIT_CONFIG, "invalid_launch", "driver_refused_arguments"
        except Exception as error:
            self._record_error(f"The session could not be started ({type(error).__name__}).")
            return EXIT_FAILED, "driver_unavailable", "cli_start_failed"
        with self._lock:
            self._read_claude()
        self._ready_since = time.monotonic()
        self._publish()
        while True:
            self._stop.wait(TICK)
            with self._lock:
                if self._driver_exit is not None:
                    return self._client_ended()
                closing = self._due_close()
                if closing:     # marked in the same critical section, so that no send slips in between
                    self._mark_closing(*closing)
                elif self._stayed_up():
                    self._become_ready()
            if closing:
                self._close_session(*closing)
                return EXIT_STOPPED, closing[1], None

    def _client_ended(self):
        if self._close_request is not None:
            return EXIT_STOPPED, self._close_request[1], None
        if not self._driver_exit[1]:
            return EXIT_STOPPED, "claude_ended", None
        lost = self._resumed() and not self._session_confirmed
        return EXIT_FAILED, "resume_failed" if lost else "claude_exited", self.last_error

    def _due_close(self):
        if self._close_request is not None:
            return self._close_request
        if self._stop.is_set():
            return "graceful", "signal"
        if self.phase_state != "ready" or self.inflight or self.pending:
            return None
        if self._close_after_turn and not self.activity:        # activity: a turn the client started by itself
            return "graceful", "after_turn"
        idle = self.launch["idle_seconds"]
        if idle > 0 and self.background:
            idle = max(idle, BACKGROUND_IDLE_SECONDS)
        return ("graceful", "idle") if 0 < idle <= time.monotonic() - self.last_activity_mono else None

    def _stayed_up(self) -> bool:
        """The CLI announces its session only after a first message: until then, having stayed up has to do."""
        wait = self.launch["ready_seconds"]
        if self.phase_state != "starting" or not 0 < wait <= time.monotonic() - self._ready_since or self.claude_pid is None:
            return False
        return self.claude_identity is None or layout.process_alive(self.claude_pid, self.claude_identity)

    def _read_claude(self):
        self.claude_pid = getattr(self._driver, "pid", None) or self.claude_pid
        if self.claude_pid is not None and self.claude_identity is None:
            with suppress(OSError, ValueError, IndexError):
                self.claude_identity = layout.process_identity(self.claude_pid)

    def _touch(self):
        self.last_activity_mono = time.monotonic()
        self.last_activity_at = layout.now_iso()

    def _enter(self, state, **fields):
        self.phase_state = state
        self.events.append("host_state", {"state": state, **fields})
        self._cond.notify_all()

    def _become_ready(self):
        if self.phase_state != "starting":
            return
        self.session_id = self.session_id or getattr(self._driver, "session_id", None)
        self.transcript_path = self.transcript_path or getattr(self._driver, "transcript_path", None)
        self._read_claude()
        self._touch()
        self._enter("ready")
        self._publish()

    def _mark_closing(self, mode, reason):
        self._close_request = self._close_request or (mode, reason)
        if self.phase_state not in ENDING:
            self._enter("closing", reason=reason)

    def _record_error(self, text):
        self.last_error = text[:300]
        self.events.append("error", {"message": self.last_error, "kind": "host"})

    def _close_session(self, mode, reason):
        with self._lock:
            self._mark_closing(mode, reason)
        self._publish()
        closer = threading.Thread(target=self._close_driver, args=(mode,), name="managed-host-close", daemon=True)
        closer.start()
        deadline = time.monotonic() + self.launch["close_seconds"]
        while self._driver_exit is None and time.monotonic() < deadline:
            closer.join(0.05)
            if not closer.is_alive():
                time.sleep(0.01)
        self._stop_claude()

    def _close_driver(self, mode):
        try:
            if mode != "now":
                self._driver.close()
                return
            try:
                self._driver.close(timeout=0.0)
            except TypeError:
                self._driver.close()
        except Exception as error:
            log("driver.close failed: " + type(error).__name__)

    def _stop_claude(self):
        processes.stop_identified_process(self.claude_pid, self.claude_identity)

    def _finish(self, code, reason, detail):
        ending = {"code": code, "reason": reason}
        if detail:
            ending["detail"] = str(detail)[:300]
        with self._lock:
            self.record["exit"] = ending
            self._enter("closed" if code == EXIT_STOPPED else "failed", reason=reason)
        if self._driver is not None and self._driver_exit is None:
            self._stop_claude()
        self._publish()
        self._serving = False
        with suppress(OSError):
            self._server.close()
        # Only what is still this host's: another one may have taken the place by now.
        path = self._managed_host_file
        for mine, left in ((self._socket_identity and layout.socket_identity(self._socket_path) == self._socket_identity,
                            self._socket_path),
                           (True, self.state_dir / layout.TOKEN_FILE),
                           (path and (layout.read_json(path) or {}).get("host_pid") == os.getpid(), path)):
            if mine:
                with suppress(OSError):
                    left.unlink()
        if self.record["socket_fallback"]:
            with suppress(OSError):
                self._socket_path.parent.rmdir()
        self.events.close()
        self.ledger.close()

    # The driver's events: _event_<type> runs under the lock

    def _on_event(self, event: dict):
        if not isinstance(event, dict):
            return
        kind = str(event.get("type") or "event")
        with self._lock:
            getattr(self, "_event_" + kind, lambda _: None)(event)
            hidden = ("type", *_NOT_LOGGED.get(kind, ()))
            self.events.append(kind, {name: value for name, value in event.items() if name not in hidden})
            self._cond.notify_all()
        if kind == "permission_request":
            self._answer_permission(event)

    def _answer_permission(self, event):
        """The owner is never asked. Outside the lock, because the driver writes the reply itself."""
        request_id = event.get("request_id")
        if not request_id or not isinstance(request_id, str) or self._driver is None:
            return
        allow = self.launch.get("permission_mode") == clients.BYPASS
        refusal = {"behavior": "deny", "message": "Qorqbot does not allow this action for this agent."}
        delivered = False
        try:
            delivered = bool(self._driver.answer(request_id, allow or refusal))
        except Exception as error:
            log("permission answer failed: " + type(error).__name__)
        with self._lock:
            self.events.append("permission_answered", {
                "request_id": request_id[:200], "tool": str(event.get("tool") or "")[:200],
                "decision": "allow" if allow else "deny", "delivered": delivered})

    def _event_permission_request(self, _event):
        self._touch()

    def _event_session_started(self, event):
        self._session_confirmed = True
        self.session_id = event.get("session_id") or self.session_id
        self.transcript_path = event.get("transcript_path") or self.transcript_path
        self._read_claude()
        if self.phase_state == "starting":
            self._become_ready()
        else:
            self._publish()

    def _event_turn_started(self, event):
        message_uuid = event.get("message_uuid")
        entry = self.ledger.get(message_uuid)
        if entry:
            entry["turn_started"] = True
        if message_uuid in self.inflight:
            self.inflight[message_uuid] = "started"
        self.turn_started_at = self.turn_started_at or layout.now_iso()
        self._touch()

    def _event_activity(self, event):
        # The words of a helper that outlived its turn are shown only when ``background`` does not tell of it.
        if self.inflight or not event.get("helper") or not self.background:
            self.activity = str(event.get("text") or "")[:200] or None
        self._touch()

    def _event_background_tasks(self, event):
        self.background = event["count"]
        self._touch()

    def _event_question(self, event):
        request_id = event.get("request_id")
        if not isinstance(request_id, str) or len(self.pending) >= MAX_PENDING:
            return
        item = {name: value for name, value in event.items() if name != "type"}
        item.update(kind="question", tool=item.get("tool") or "AskUserQuestion")
        for name, default in (("input_truncated", False), ("decision_reason", None), ("blocked_path", None)):
            item.setdefault(name, default)
        self.pending[request_id] = _bounded_pending(item)
        self._touch()

    def _event_request_cancelled(self, event):
        self.pending.pop(event.get("request_id"), None)

    def _event_usage(self, event):
        found = _context_usage(event)
        if found:
            found["window"] = found["window"] or (self.usage or {}).get("window")
            self.usage = found

    def _event_compacted(self, event):
        if event.get("requested") is not True:
            count = self.client_compacted["count"] if self.client_compacted else 0
            self.client_compacted = {"count": count + 1, "at": layout.now_iso()}

    def _event_turn_finished(self, event):
        status = event.get("status")
        blocked = _strings(event.get("blocked_message_uuids"))
        covered = list(dict.fromkeys([*_strings(event.get("message_uuids")), *blocked]))
        outcomes = {item: "blocked" if item in blocked else status for item in covered}
        for item in _strings(event.get("dropped_message_uuids")):
            outcomes.setdefault(item, "dropped")
        for message_uuid, outcome in outcomes.items():
            self.inflight.pop(message_uuid, None)
            entry = self.ledger.get(message_uuid)
            if entry:
                entry.update(finished=True, outcome=outcome)
        if getattr(self._driver, "busy", None) is False:
            self.inflight.clear()
        if not self.inflight:
            self.activity = self.turn_started_at = None
            self.pending.clear()
        told = ("error", "reason", "blocked_message_uuids", "stop_reason", "resets_at", "resets_text")
        self.last_turn = {"status": status, "message_uuids": covered, "outcomes": dict(list(outcomes.items())[:50]),
                          "finished_at": layout.now_iso(), **{name: event[name] for name in told if event.get(name)}}
        if "error_kind" in event:       # also None: the driver looked and found no known kind
            self.last_turn["error_kind"] = event["error_kind"]
        self.usage = _context_usage(event.get("usage")) or self.usage
        self._touch()

    def _event_error(self, event):
        self.last_error = str(event.get("message") or "")[:300] or self.last_error

    def _event_exited(self, event):
        self._driver_exit = event.get("code"), bool(event.get("unexpected"))
        self.activity = self.turn_started_at = None
        self.inflight.clear()
        self.pending.clear()

    def _op_hello(self, request_id, _arguments):
        with self._lock:
            return protocol.ok(request_id, **self._identity())

    def _op_status(self, request_id, _arguments):
        with self._lock:
            return protocol.ok(request_id, **self._status())

    def _op_events(self, request_id, arguments):
        with self._lock:
            found = self.events.since(arguments["since"], arguments["limit"])
            return protocol.ok(request_id, instance=self.launch["instance"], **found)

    def _refusal(self, request_id):
        """Why the session takes no input now, or None. Under the lock."""
        if self.phase_state == "starting":
            return protocol.rejected(request_id, protocol.REJECT_SESSION_STARTING)
        if self.phase_state == "closing" or self._close_request is not None:
            return protocol.rejected(request_id, protocol.REJECT_SESSION_CLOSING)
        if self.phase_state != "ready" or self._driver_exit is not None:
            return protocol.rejected(request_id, protocol.REJECT_SESSION_CLOSED)
        return None

    def _op_send(self, request_id, arguments):
        message_uuid = arguments["message_uuid"]
        if not self._command.acquire(blocking=False):
            return protocol.rejected(request_id, protocol.REJECT_HOST_BUSY)
        try:
            with self._lock:
                refusal = self._hand_over(request_id, message_uuid, arguments)
                entry = self.ledger.get(message_uuid)
        finally:
            self._command.release()
        if refusal:
            return refusal
        begun = False
        if entry["mode"] == "started":
            with self._lock:
                self._cond.wait_for(lambda: entry["turn_started"] or entry["finished"] or self._driver_exit is not None,
                                    arguments["confirm_seconds"])
                begun = entry["turn_started"] or entry["finished"]
        return protocol.ok(request_id, message_uuid=message_uuid, mode=entry["mode"], duplicate=False, turn_started=begun)

    def _hand_over(self, request_id, message_uuid, arguments):
        """Gives the message to the driver, or returns the reply that says why not. Under the lock."""
        known = self.ledger.get(message_uuid)
        if known and known["state"] == "fenced":
            return protocol.rejected(request_id, protocol.REJECT_FENCED)
        if known:
            return protocol.ok(request_id, message_uuid=message_uuid, mode=known.get("mode"), duplicate=True,
                               turn_started=known["turn_started"] or known["finished"])
        busy = bool(self.inflight or self.pending)
        refusal = self._refusal(request_id)
        if refusal or busy and not arguments["steer"]:
            return refusal or protocol.rejected(request_id, protocol.REJECT_TURN_RUNNING)
        self.ledger.add(message_uuid, "sent", mode="queued" if busy else "started")
        self._session_confirmed = True
        self.inflight[message_uuid] = "queued"
        try:
            self._driver.send(arguments["text"], message_uuid)
        except Exception as error:
            del self.inflight[message_uuid], self.ledger.entries[message_uuid]
            if isinstance(error, ValueError):
                return protocol.error(request_id, protocol.ERROR_BAD_REQUEST, "the driver refused the message")
            return protocol.rejected(request_id, protocol.REJECT_SESSION_CLOSED)
        self._touch()
        return None

    def _op_lookup(self, request_id, arguments):
        message_uuid = arguments["message_uuid"]
        with self._lock:
            entry = self.ledger.get(message_uuid)
            if not entry and arguments["fence"]:
                entry = self.ledger.add(message_uuid, "fenced")
            seen, details = bool(entry) and entry["state"] != "fenced", {}
            if seen:
                details = {name: entry.get(name) for name in ("mode", "turn_started", "finished", "outcome")}
            return protocol.ok(request_id, message_uuid=message_uuid, seen=seen, fenced=bool(entry) and not seen, **details)

    def _op_interrupt(self, request_id, _arguments):
        with self._lock:
            refusal = self._refusal(request_id)
            if refusal:
                return refusal
            sent = bool(self._driver.interrupt())
            if sent:
                self._touch()
        return protocol.ok(request_id, sent=sent)

    def _op_answer(self, request_id, arguments):
        with self._lock:
            refusal = self._refusal(request_id)
            if refusal:
                return refusal
            try:
                delivered = bool(self._driver.answer(arguments["request_id"], arguments["decision"]))
            except ValueError:
                return protocol.error(request_id, protocol.ERROR_BAD_REQUEST, "that decision is not valid for this request")
            self.pending.pop(arguments["request_id"], None)
            if delivered:
                self._touch()
        return protocol.ok(request_id, delivered=delivered)

    def _op_command(self, request_id, arguments):
        name = arguments["name"]
        values = {} if name == "compact" else {"model": arguments["model"], "effort": arguments["effort"]}
        with self._lock:
            refusal = self._refusal(request_id)
            method = getattr(self._driver, "compact" if name == "compact" else "update_settings", None)
            if refusal or method is None:
                return refusal or protocol.rejected(request_id, protocol.REJECT_UNSUPPORTED_COMMAND)
            if values and self._close_after_turn:       # the next process has its own model
                return protocol.ok(request_id, name=name, accepted=False)
        try:        # outside the lock: the driver may wait for an answer that comes in through this host's events
            accepted = bool(method(**values))
        except ValueError:
            return protocol.error(request_id, protocol.ERROR_BAD_REQUEST, "the client refused that value")
        except Exception:
            return protocol.rejected(request_id, protocol.REJECT_SESSION_CLOSED)
        if accepted:
            with self._lock:
                self._touch()
        return protocol.ok(request_id, name=name, accepted=accepted)

    def _op_close(self, request_id, arguments):
        mode = arguments["mode"]
        with self._lock:
            if mode == "after_turn":
                self._close_after_turn = True
            elif self._close_request is None:
                if self.phase_state not in ENDING:
                    self._close_request = mode, "requested"
            elif mode == "now":
                self._close_request = mode, self._close_request[1]
            self._cond.notify_all()
            ready = self.phase_state == "ready" and self._close_request is None
        return protocol.ok(request_id, state="ready" if ready else "closing")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    state = parser.parse_args(argv).state
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    processes.ignore_hangup()
    return ManagedHost(state).run(stop)


if __name__ == "__main__":
    raise SystemExit(main())
