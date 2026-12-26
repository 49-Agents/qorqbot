from __future__ import annotations

import collections
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from qorqut_system import platform, processes

from . import account_errors

INPUT_LIMIT_BYTES = 16 * 1024
SUGGESTION_LIMIT = 10
SUGGESTIONS_TOTAL_BYTES = 8 * 1024
# How ``claude --effort`` writes each level it can take.
EFFORT_LEVELS = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
MODEL_NAME = re.compile(r"(?!-)[A-Za-z0-9._:/\[\]-]{1,100}")
SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
QUESTION_TOOL = "AskUserQuestion"

_CREDENTIAL = r"(?:api[_-]?key|access[_-]?key|token|secret|passw(?:or)?d|pwd|authorization|credential|private[_-]?key)s?"
_SECRETS = [(re.compile(pattern), replacement) for pattern, replacement in (
    (r"(?i)\bbearer\s+\S+", "[redacted]"),
    (rf"""(?i)[A-Za-z0-9_.\-]*{_CREDENTIAL}[A-Za-z0-9_.\-]*["']?\s*[=:]\s*(?:"[^"]*"|'[^']*'|\S+)""", "[redacted]"),
    (r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/@]+@", r"\1[redacted]@"),
    (r"\bsk-[A-Za-z0-9_\-]{6,}", "[redacted]"),
    (r"\beyJ[A-Za-z0-9_\-.]{16,}", "[redacted]"),
    (r"[A-Za-z0-9+/_\-]{32,}", "[redacted]"),
)]

# Becomes the CLI under the same pid, after asking the kernel to kill it with the thread that started it (1 is
# PR_SET_PDEATHSIG). Run with -I -S, so that nothing in the agent's folder shadows a module.
_DIE_WITH_PARENT_SHIM = """\
import os, signal, sys
parent, *command = sys.argv[1:]
try:
    import ctypes
    ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGKILL), 0, 0, 0)
except Exception:
    pass
if os.getppid() != int(parent):
    os._exit(1)
try:
    os.execvp(command[0], command)
except OSError as error:
    sys.stderr.write('could not start the CLI: %s\\n' % type(error).__name__)
    os._exit(127)
"""


class ClaudeSessionError(RuntimeError):
    pass


def _clean(text):
    return " ".join("".join(char if char.isprintable() else " " for char in str(text)).split())


def _bounded(text, limit):
    text = _clean(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def id_safe(text, limit=None):
    return re.sub(r"[^A-Za-z0-9_.:\-]", "", str(text))[:limit]


def said_activity(text):
    return re.sub(r"(?m)^[ \t]*(?:#{1,6}|>|[-*+]|\d+\.)[ \t]+|\*\*|`+", "", str(text or ""))


def scrub_diagnostic(raw, limit=300):
    text = raw.decode(errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    text = _clean(text)[-4 * limit:]
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text if len(text) <= limit else "…" + text[1 - limit:]


def _shorten_input(value, string_limit=2000, depth=0):
    """``(copy, whether anything was cut)``: long strings, more than 50 items, more than six levels."""
    if isinstance(value, str):
        cut = len(value) > string_limit
        return value[:string_limit] + "…" if cut else value, cut
    if depth >= 6:
        return "…", True
    if not isinstance(value, (dict, list, tuple)):
        return value, False
    items = value.values() if isinstance(value, dict) else value
    short = [_shorten_input(item, string_limit, depth + 1) for item in islice(items, 50)]
    copy = [item for item, _ in short]
    if isinstance(value, dict):
        copy = dict(zip(map(str, value), copy))
    return copy, len(value) > 50 or any(cut for _, cut in short)


def _json_size(value):
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode())
    except (TypeError, ValueError):
        return INPUT_LIMIT_BYTES + 1


def _bounded_input(value, limit=INPUT_LIMIT_BYTES):
    for string_limit in (limit, 4000, 2000, 1000, 400, 150):
        shown, cut = _shorten_input(value, string_limit)
        if _json_size(shown) <= limit:
            return shown, cut or string_limit != limit
    return {"…": "input too large to show"}, True


def _bounded_suggestions(suggestions):
    kept, left = [], SUGGESTIONS_TOTAL_BYTES
    for item in suggestions[:SUGGESTION_LIMIT]:
        if _json_size(item) > 2048:
            item = {"type": _bounded(item.get("type") or "", 40) if isinstance(item, dict) else "", "truncated": True}
        left -= _json_size(item)
        if left < 0:
            break
        kept.append(item)
    return kept


_FILE_TOOLS = {"Read": "Reading", "Write": "Writing", "Edit": "Editing", "MultiEdit": "Editing", "NotebookEdit": "Editing"}
_TOOLS = {"Glob": "Searching files", "Grep": "Searching files", "WebSearch": "Searching the web", "Task": "Running a subagent",
          "Agent": "Running a subagent", "ToolSearch": "Looking up tools", "TodoWrite": "Updating the to-do list",
          QUESTION_TOOL: "Asking a question"}


def connector_activity(server, tool):
    return f"Using {id_safe(tool, 40) or 'a tool'} ({id_safe(server, 40) or 'connector'})"


def _tool_activity(name, tool_input):
    """Never the command or the content: only a file name, a host or the model's own description."""
    name = str(name or "")
    data = tool_input if isinstance(tool_input, dict) else {}
    if name in _TOOLS:
        return _TOOLS[name]
    if name in _FILE_TOOLS:
        path = data.get("file_path") or data.get("path") or data.get("notebook_path")
        file = _bounded(os.path.basename(path), 60) if isinstance(path, str) else ""
        return f"{_FILE_TOOLS[name]} {file or 'a file'}"
    if name == "Bash":
        said = data.get("description")
        return _bounded(said, 80) if isinstance(said, str) and said.strip() else "Running a command"
    if name == "WebFetch":
        host = urlsplit(str(data.get("url") or "")).hostname
        return "Fetching " + (_bounded(host, 60) if host else "a web page")
    if name == "Skill":
        skill = data.get("skill") or data.get("name")
        return "Using skill " + id_safe(skill, 40) if skill else "Using a skill"
    if name.startswith("mcp__"):
        server, _, tool = name[5:].partition("__")
        return connector_activity(server, tool)
    return "Using " + (id_safe(name, 40) or "a tool")


def _transcript_path(folder, session_id, env):
    """Claude Code shortens a very long folder name with a hash of its own: such a file is looked up by its session id."""
    config = env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".claude")
    projects, name = Path(config, "projects"), session_id + ".jsonl"
    expected = projects / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(folder)) / name
    if not expected.exists():
        with suppress(OSError):
            return str(next((path for item in projects.iterdir() if (path := item / name).exists()), expected))
    return str(expected)


class _ProcessTransport:
    """A client as a child process that speaks one JSON object per line.

    Its own threads call ``on_message(dict)``, ``on_problem(kind, detail)`` and, once and last, ``on_exit(code)``."""

    MAX_LINE_BYTES = 8 * 1024 * 1024
    MAX_PENDING_WRITE_BYTES = 16 * 1024 * 1024
    STDERR_TAIL_BYTES = 8 * 1024
    DRAIN_SECONDS = 2.0
    DIE_WITH_PARENT = True      # Linux only; the parent is the thread that calls start()

    def __init__(self, argv, cwd, env, on_message, on_problem, on_exit):
        self._argv, self._cwd, self._env = list(argv), cwd, env
        self._on_message, self._on_problem, self._on_exit = on_message, on_problem, on_exit
        self._process = None
        self._threads = {}
        self._wake = threading.Condition()
        self._pending = collections.deque()
        self._pending_bytes = 0
        self._input_closed = False
        self._stderr = b""
        self._exited = threading.Event()
        self._reap_lock = threading.Lock()      # held while signalling and while reaping: a reaped pid may be another's
        self._reaped = False
        self.exit_code = None

    def _spawn_argv(self):
        if not (self.DIE_WITH_PARENT and platform.family() == "linux" and sys.executable and self._argv):
            return self._argv
        program, *rest = self._argv
        if os.sep not in program:
            program = shutil.which(program, path=self._env.get("PATH") or os.defpath)
        if not (program and os.path.isfile(program) and os.access(program, os.X_OK)):
            return self._argv       # refused by Popen, with its own error
        return [sys.executable, "-I", "-S", "-c", _DIE_WITH_PARENT_SHIM, str(os.getpid()), program, *rest]

    def start(self):
        self._process = processes.start_in_background(self._spawn_argv(), cwd=self._cwd, env=self._env, stdin=subprocess.PIPE,
                                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for name, work in {"read": self._read_stdout, "stderr": self._read_stderr, "write": self._write_stdin,
                           "wait": self._wait_exit}.items():
            self._threads[name] = threading.Thread(target=work, name="claude-driver-" + name, daemon=True)
        for thread in self._threads.values():
            thread.start()

    @property
    def pid(self):
        return self._process.pid if self._process else None

    @property
    def exited(self):
        return self._exited.is_set()

    def stderr_tail(self):
        return self._stderr

    def write(self, record):
        data = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        with self._wake:
            if self._input_closed or self.exited:
                raise ClaudeSessionError("the Claude session is not running")
            if self._pending_bytes + len(data) > self.MAX_PENDING_WRITE_BYTES:
                raise ClaudeSessionError("the Claude session is not accepting input (backlog full)")
            self._pending.append(data)
            self._pending_bytes += len(data)
            self._wake.notify_all()

    def close_input(self):
        with self._wake:
            self._input_closed = True
            self._wake.notify_all()

    def close(self, grace, term_grace):
        if self._process is None:
            return
        self.close_input()
        if not self._exited.wait(grace):
            self._signal()
            if not self._exited.wait(term_grace):
                self._signal(gentle=False)
                self._exited.wait(2.0)
        self._signal(gentle=False, group_only=True)
        self.join_all(2.0)

    def join_all(self, timeout):
        deadline = time.monotonic() + timeout
        for thread in self._threads.values():
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    def alive_threads(self):
        return [thread for thread in self._threads.values() if thread.is_alive()]

    def _signal(self, *, gentle=True, group_only=False):
        with self._reap_lock:
            if self._process is None or self._reaped:
                return
            pid = self._process.pid
            if platform.family() in ("linux", "mac"):
                try:
                    (processes.terminate_process_group if gentle else processes.kill_process_group)(pid)
                    return
                except OSError:
                    pass
            if not group_only:
                with suppress(OSError):
                    (processes.terminate_pid if gentle else processes.kill_pid)(pid)

    def _write_stdin(self):
        with suppress(OSError, ValueError), self._process.stdin as stream:
            while True:
                with self._wake:
                    self._wake.wait_for(lambda: self._pending or self._input_closed or self.exited)
                    if not self._pending:
                        return
                    data = self._pending.popleft()
                    self._pending_bytes -= len(data)
                try:
                    stream.write(data)
                    stream.flush()
                except (OSError, ValueError) as error:
                    if not self.exited:
                        self._on_problem("write_failed", type(error).__name__)
                    return

    @staticmethod
    def _ends_turn(head, tail):
        """Whether an oversized record, of which only the first and last bytes are at hand, is the one that ends a turn."""
        kind = rb'"type"\s*:\s*"result"'
        return bool(re.search(kind, tail) or re.match(rb"\s*\{\s*" + kind, head))

    def _read_stdout(self):
        limit = self.MAX_LINE_BYTES
        with suppress(OSError, ValueError):
            while line := self._process.stdout.readline(limit + 1):
                if len(line) > limit and not line.endswith(b"\n"):
                    head, tail, size = line[:128], line[-2048:], len(line)
                    while not tail.endswith(b"\n") and (more := self._process.stdout.readline(limit)):
                        tail, size = (tail + more)[-2048:], size + len(more)
                    self._on_problem("oversized_line", {"bytes": size, "looks_like_result": self._ends_turn(head, tail)})
                elif line := line.strip():
                    self._take(line)

    def _take(self, line):
        try:
            message = json.loads(line)
        except ValueError:
            message = None
        if not isinstance(message, dict):
            self._on_problem("malformed_line", {"bytes": len(line)})
            return
        try:
            self._on_message(message)
        except Exception as error:      # the pipe has to be drained whatever a handler does
            self._on_problem("handler_failed", type(error).__name__)

    def _read_stderr(self):
        with suppress(OSError, ValueError):
            while chunk := self._process.stderr.read1(4096):
                self._stderr = (self._stderr + chunk)[-self.STDERR_TAIL_BYTES:]

    def _wait_exit(self):
        process = self._process
        if processes.wait_for_exit_without_reaping(process.pid):
            with self._reap_lock:       # what the client left behind goes while its pid, and so the group, is still its own
                with suppress(OSError):
                    processes.kill_process_group(process.pid)
                self.exit_code = process.wait()
                self._reaped = True
        else:
            self.exit_code = process.wait()
            with self._reap_lock:
                self._reaped = True
        with self._wake:
            self._exited.set()
            self._wake.notify_all()
        deadline = time.monotonic() + self.DRAIN_SECONDS
        for name in ("read", "stderr"):     # a pipe may be held open by something outside the group
            self._threads[name].join(max(1.0, deadline - time.monotonic()))
        for stream in (process.stdout, process.stderr):
            with suppress(OSError, ValueError):
                stream.close()
        with suppress(Exception):
            self._on_exit(self.exit_code)


class Session:
    """What the sessions of both clients share: a subclass sets CLIENT, SHORT_NAME, THREADS (the prefix of their names), ID_KIND,
    ERROR and OWNED_FLAGS. Thread-safe; events reach ``on_event(dict)`` in order on a thread of their own.

    ``env`` is added to this process's environment, a value of None removes a name; ``args`` follow the executable."""

    transport_class = _ProcessTransport
    CLOSE_GRACE_SECONDS = 5.0
    TERMINATE_GRACE_SECONDS = 3.0
    MAX_MESSAGE_BYTES = 2 * 1024 * 1024
    MAX_QUEUED_EVENTS = 10_000
    MAX_PROBLEM_EVENTS = 20
    RESULT_TEXT_LIMIT = 2000
    USAGE_STEP_TOKENS = 10_000
    SAID_ACTIVITY_SECONDS = 1.0

    def __init__(self, folder, executable, env, args, resume_session_id, on_event):
        self._folder, self._executable = os.fspath(folder), os.fspath(executable)
        args = list(args)
        if not all(isinstance(argument, (str, os.PathLike)) for argument in args):
            raise ValueError("args must be strings")
        self._args = self._own_options([os.fspath(argument) for argument in args])
        for argument in self._args:
            flag = argument.partition("=")[0]
            if flag in self.OWNED_FLAGS:
                raise ValueError(f"{flag} is set by the driver and cannot be passed in args")
        if resume_session_id is not None and not SESSION_ID.fullmatch(str(resume_session_id)):
            raise ValueError(f"resume_session_id must be a {self.ID_KIND} UUID")
        self._resume = str(resume_session_id).lower() if resume_session_id else None
        changes = {str(name): value for name, value in (env or {}).items()}
        self._env = {name: str(value) for name, value in {**os.environ, **changes}.items() if value is not None}

        self._lock = threading.RLock()
        self._state = "new"         # new, starting, running, closing, closed
        self._transport = None
        self._inflight = collections.OrderedDict()      # message uuid -> how far the client got with it
        self._pending_requests = {}
        self._blocked = []
        self._interrupt_requested = False
        self._request_counter = 0
        self._usage = None
        self._usage_told = 0        # tokens, in the last usage event
        self._last_activity = None
        self._said_at = float("-inf")
        self._problem_counts = collections.Counter()
        self._timers = {}
        self._exit_code = None
        self._expected_exit = self._close_claimed = False
        self._closed = threading.Event()

        self._on_event = on_event
        self._events = collections.deque()
        self._events_wake = threading.Condition()
        self._dispatch_done = False
        self._dispatcher = threading.Thread(target=self._dispatch, name=self.THREADS + "-events", daemon=True)

    def _own_options(self, args):
        return args

    @property
    def busy(self):
        with self._lock:
            return bool(self._inflight)

    @property
    def pid(self):
        return self._transport.pid if self._transport else None

    @property
    def command(self):
        return self._argv()

    def start(self):
        """Call it from a thread that lives as long as the session: on Linux the client dies with that thread."""
        with self._lock:
            if self._state != "new":
                raise self.ERROR("the session was already started")
            if not os.path.isdir(self._folder):
                raise self.ERROR("the agent folder does not exist")
            self._state = "starting"
        extra = self._launch_arguments()
        with self._lock:
            if self._state != "starting":
                raise self.ERROR("the session was closed while it started")
            transport = self.transport_class(self._argv(*extra), self._folder, self._env, self._on_message, self._on_problem,
                                             self._finish_exit)
            self._dispatcher.start()
            try:
                transport.start()
            except OSError as error:
                self._state = "closed"
                self._stop_dispatcher()
                raise self.ERROR(f"could not start {self.CLIENT}: {type(error).__name__}") from error
            self._transport, self._state = transport, "running"
            self._opened()

    def _launch_arguments(self):
        """Runs outside the lock, for it may take a while."""
        return ()

    def _opened(self):
        pass

    def send(self, text, message_uuid):
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        if len(text.encode()) > self.MAX_MESSAGE_BYTES:
            raise ValueError("the message is too large")
        try:
            message_uuid = str(uuid.UUID(str(message_uuid)))
        except ValueError:
            raise ValueError("message_uuid must be a UUID") from None
        with self._lock:
            if self._state != "running":
                raise self.ERROR(f"the {self.SHORT_NAME} session is not running")
            if message_uuid in self._inflight:
                raise ValueError("message_uuid is already in use by an unfinished message")
            self._inflight[message_uuid] = "queued"
            try:
                self._hand_over(message_uuid, text)
            except ClaudeSessionError as error:
                self._forget(message_uuid)
                raise self.ERROR(str(error)) from error

    def _forget(self, message_uuid):
        self._inflight.pop(message_uuid, None)

    def answer(self, request_id, decision):
        """False when the request is not pending any more; ValueError, and it stays pending, for a decision it cannot take."""
        with self._lock:
            pending = self._pending_requests.get(request_id)
            if self._state != "running" or pending is None:
                return False
            record = self._answer_record(request_id, decision, pending)
            try:
                self._transport.write(record)
            except ClaudeSessionError:
                return False
            del self._pending_requests[request_id]
            return True

    def close(self, timeout=None):
        """``timeout`` replaces CLOSE_GRACE_SECONDS. Safe to call twice and from ``on_event``."""
        with self._lock:
            first, self._close_claimed = not self._close_claimed, True
            if self._transport is None:
                self._state = "closed"
                self._stop_dispatcher()
                self._closed.set()
                return
            if first and self._state == "running":
                self._state, self._expected_exit = "closing", True
                if self._turn_runs():
                    self._interrupt_requested = True
                    self._send_interrupt()
        if not first:
            if threading.current_thread() is not self._dispatcher:
                self._closed.wait(self.CLOSE_GRACE_SECONDS + self.TERMINATE_GRACE_SECONDS + 6.0)
            return
        try:
            self._transport.close(self.CLOSE_GRACE_SECONDS if timeout is None else float(timeout), self.TERMINATE_GRACE_SECONDS)
            self._transport.join_all(2.0)
        finally:
            self._finish_exit(self._transport.exit_code if self._transport.exited else -9)
            self._closed.set()
        for thread in (self._dispatcher, *self._timers.values()):
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(5.0)

    def alive_threads(self):
        own = (self._dispatcher, *self._timers.values())
        return [thread.name for thread in (*(self._transport.alive_threads() if self._transport else ()), *own)
                if thread.is_alive()]

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()

    def _emit(self, event_type, /, **fields):
        with self._events_wake:
            if event_type != "activity" or len(self._events) < self.MAX_QUEUED_EVENTS:      # outcomes are never dropped
                self._events.append({"type": event_type, **fields})
                self._events_wake.notify()

    def _dispatch(self):
        while True:
            with self._events_wake:
                self._events_wake.wait_for(lambda: self._events or self._dispatch_done)
                if not self._events:
                    return
                event = self._events.popleft()
            if self._on_event is not None:
                with suppress(Exception):
                    self._on_event(event)

    def _stop_dispatcher(self):
        with self._events_wake:
            self._dispatch_done = True
            self._events_wake.notify_all()

    def _later(self, name, seconds, work):
        self._cancel_timer(name)
        timer = self._timers[name] = threading.Timer(seconds, work)
        timer.name, timer.daemon = f"{self.THREADS}-{name}", True
        timer.start()

    def _cancel_timer(self, name):
        if name in self._timers:
            self._timers[name].cancel()

    def _activity(self, text, said=False, **source):
        """``said``: the agent's own words, which come in bursts and are told at most once in SAID_ACTIVITY_SECONDS."""
        text, now = _bounded(text, 100), time.monotonic()
        if said and now - self._said_at < self.SAID_ACTIVITY_SECONDS:
            return
        self._said_at = now if said else self._said_at
        if text and text != self._last_activity:
            self._last_activity = text
            self._emit("activity", text=text, **source)

    def _usage_moved(self, tokens):
        moved = abs(tokens - self._usage_told) >= self.USAGE_STEP_TOKENS
        if moved:
            self._usage_told = tokens
        return moved

    @staticmethod
    def _label(event, found):
        """``error_kind`` is None for a failure of no known kind; without the key nobody looked."""
        event["error_kind"] = found["kind"] if found else None
        event.update({name: found[name] for name in ("resets_at", "resets_text") if found and found[name]})

    def _cancel_requests(self, reason):
        for request_id in list(self._pending_requests):
            del self._pending_requests[request_id]
            self._emit("request_cancelled", request_id=request_id, reason=reason)

    def _on_problem(self, kind, detail):
        sized = isinstance(detail, dict)
        with self._lock:
            if kind == "oversized_line" and sized and detail.get("looks_like_result"):
                self._lost_result()
            self._problem_counts[kind] += 1
            if self._problem_counts[kind] > self.MAX_PROBLEM_EVENTS:
                return
        message = {
            "malformed_line": f"{self.CLIENT} wrote a line that is not valid JSON; it was skipped.",
            "oversized_line": f"{self.CLIENT} wrote a record larger than the limit; it was skipped.",
            "write_failed": f"Could not write to {self.CLIENT}; it is probably exiting.",
            "handler_failed": "An output record could not be processed and was skipped.",
        }.get(kind, f"{self.CLIENT} driver problem.")
        self._emit("error", message=message, kind=kind, **({"bytes": detail.get("bytes")} if sized else {}))

    def _finish_exit(self, code):
        with self._lock:
            if self._exit_code is not None:
                return
            self._exit_code = -1 if code is None else code
            for name in self._timers:
                self._cancel_timer(name)
            unexpected = not self._expected_exit
            self._cancel_requests("session_ended")
            inflight = list(self._inflight)
            for message_uuid in inflight:
                self._forget(message_uuid)
            if unexpected:
                tail = scrub_diagnostic(self._transport.stderr_tail()) if self._transport else ""
                self._emit("error", kind="process_exited",
                           message=f"{self.CLIENT} exited unexpectedly (code {code})" + (": " + tail if tail else ""))
            if inflight:
                self._emit("turn_finished", status="error" if unexpected else "interrupted",
                           reason="process_exited" if unexpected else "session_closed", message_uuids=inflight,
                           blocked_message_uuids=self._blocked, session_id=self.session_id)
            self._blocked = []
            self._state = "closed"
            self._ended()
            self._emit("exited", code=self._exit_code, unexpected=unexpected)
            self._stop_dispatcher()

    def _ended(self):
        pass


def check_settings(model, effort, efforts, effort_error):
    if model is not None and not (isinstance(model, str) and MODEL_NAME.fullmatch(model)):
        raise ValueError("model is not a valid model name")
    if effort is not None and effort not in efforts:
        raise ValueError(effort_error)


class ClaudeSession(Session):
    """One ``claude -p`` process over stream-json. ``_inflight`` holds "queued", "started" or "completed" (the CLI is done with
    the message, but no result covered it yet)."""

    CLIENT = "Claude Code"
    SHORT_NAME = "Claude"
    THREADS = "claude-driver"
    ID_KIND = "session"
    ERROR = ClaudeSessionError
    OWNED_FLAGS = frozenset({
        "-p", "--print", "--input-format", "--output-format", "--permission-prompt-tool", "--resume", "-r", "--session-id",
        "--continue", "-c", "--fork-session", "--replay-user-messages"})
    COMPLETED_GRACE_SECONDS = 2.0
    SETTINGS_SECONDS = 4.0      # below the timeout of the host's client

    def __init__(self, folder, executable, env=None, args=(), resume_session_id=None, on_event=None):
        super().__init__(folder, executable, env, args, resume_session_id, on_event)
        self._session_id = self._resume or str(uuid.uuid4())
        self._announced_session = None
        self._current = None
        self._saw_lifecycle = False
        self._dropped = []
        self._still_queued = None
        self._interrupt_ids = set()
        self._settings_answers = {}     # request id -> None, then whether the CLI took the change
        self._settings_answered = threading.Condition(self._lock)
        self._background = 0
        self._model = self._context_window = None
        self._api_error = {}            # what the failed request of this run said
        self._rate_limit = None

    @property
    def session_id(self):
        return self._announced_session or self._session_id

    @property
    def transcript_path(self):
        return _transcript_path(self._folder, self.session_id, self._env)

    def _argv(self):
        session = f"--resume={self._resume}" if self._resume else f"--session-id={self._session_id}"
        return [self._executable, *self._args, *"-p --input-format stream-json --output-format stream-json --verbose"
                " --permission-prompt-tool stdio".split(), session]

    def _hand_over(self, message_uuid, text):
        self._transport.write({"type": "user", "uuid": message_uuid, "origin": {"kind": "human"},
                               "message": {"role": "user", "content": text}})

    def _new_id(self, kind):
        self._request_counter += 1
        return f"{kind}-{self._request_counter}-{uuid.uuid4().hex[:8]}"

    def _control(self, request_id, request):
        self._transport.write({"type": "control_request", "request_id": request_id, "request": request})

    def _turn_runs(self):
        return self._inflight or self._pending_requests

    def interrupt(self):
        with self._lock:
            if self._state != "running" or not self._pending_requests and set(self._inflight.values()) <= {"completed"}:
                return False
            self._interrupt_requested = True
            return self._send_interrupt()

    def _send_interrupt(self):
        request_id = self._new_id("interrupt")
        self._interrupt_ids.add(request_id)
        try:
            self._control(request_id, {"subtype": "interrupt"})
            return True
        except ClaudeSessionError:
            self._interrupt_ids.discard(request_id)
            return False

    def update_settings(self, model=None, effort=None):
        """From the next model request on. True only when the CLI said within SETTINGS_SECONDS that it took every change."""
        check_settings(model, effort, EFFORT_LEVELS, "effort is not a valid effort level")
        requests = []
        if model is not None:
            requests.append({"subtype": "set_model", "model": model})
        if effort is not None:
            requests.append({"subtype": "apply_flag_settings", "settings": {"effortLevel": EFFORT_LEVELS[effort]}})
        if not requests:
            raise ValueError("nothing to change")
        with self._lock:
            if self._state != "running":
                return False
            asked, answers = {self._new_id("settings"): request for request in requests}, self._settings_answers
            answers.update(dict.fromkeys(asked))
            try:
                for request_id, request in asked.items():
                    self._control(request_id, request)
                self._settings_answered.wait_for(
                    lambda: self._state != "running" or all(answers[item] is not None for item in asked), self.SETTINGS_SECONDS)
                return all(answers[item] for item in asked)
            except ClaudeSessionError:
                return False
            finally:
                for item in asked:
                    del answers[item]

    def _answer_record(self, request_id, decision, pending):
        question = pending["tool"] == QUESTION_TOOL
        if not isinstance(decision, dict):
            word = decision.strip().lower() if isinstance(decision, str) else decision
            decision = {"behavior": "allow" if word is True or word in ("allow", "approve", "yes") else "deny"}
        answers, behavior = decision.get("answers"), decision.get("behavior")
        if answers is not None and not isinstance(answers, dict):
            raise ValueError("answers must be an object")
        if behavior is None and answers is not None and question:
            behavior = "allow"
        if behavior is None:
            raise ValueError("an explicit allow or deny is required")
        behavior = str(behavior).strip().lower()
        if behavior == "allow":
            changed = decision.get("updated_input")
            body = {"behavior": behavior, "updatedInput": dict(changed if isinstance(changed, dict) else pending["input"])}
            if answers is not None and question:
                body["updatedInput"]["answers"] = answers
            if isinstance(decision.get("updated_permissions"), list):
                body["updatedPermissions"] = decision["updated_permissions"]
        elif behavior == "deny":
            body = {"behavior": behavior, "message": str(decision.get("message") or "The user declined this request.")}
            if decision.get("interrupt"):
                body["interrupt"] = True
        else:
            raise ValueError("behavior must be allow or deny")
        return {"type": "control_response", "response": {"subtype": "success", "request_id": request_id, "response": body}}

    def _ended(self):
        self._settings_answered.notify_all()

    def _lost_result(self):
        self._finish_turn({"subtype": "error_result_too_large", "is_error": True}, "result record too large")

    def _on_message(self, message):
        with self._lock:
            match message.get("type"):
                case "result":
                    self._finish_turn(message)
                case "assistant":
                    self._on_assistant(message)
                case "system":
                    self._on_system(message)
                case "command_lifecycle":
                    self._on_lifecycle(message)
                case "control_request":
                    self._on_control_request(message)
                case "control_response":
                    self._on_control_response(message)
                case "control_cancel_request":
                    request_id = message.get("request_id")
                    if self._pending_requests.pop(request_id, None):
                        self._emit("request_cancelled", request_id=request_id, reason="cancelled_by_claude")
                case "rate_limit_event" if isinstance(message.get("rate_limit_info"), dict):
                    self._rate_limit = message["rate_limit_info"]

    def _on_system(self, message):
        match message.get("subtype"):
            case "init":
                self._on_init(message.get("session_id"))
            case "background_tasks_changed":
                tasks = message.get("tasks")
                count = sum(isinstance(task, dict) and not task.get("ambient")
                            for task in (tasks if isinstance(tasks, list) else ()))
                if count != self._background:
                    self._background = count
                    self._emit("background_tasks", count=count)
            case "informational":
                outcome = message.get("prompt_submit_outcome")
                if isinstance(outcome, dict) and outcome.get("kind") == "blocked_by_hook":
                    target = self._current if self._current in self._inflight else next(iter(self._inflight), None)
                    if target:
                        self._blocked.append(target)
                    self._emit("prompt_blocked", message_uuid=target, reason=_bounded(outcome.get("reason") or "", 500))
            case "permission_denied":
                self._activity("Permission was denied for " + id_safe(message.get("tool_name") or "a tool", 40))
            case "api_retry":
                self._activity("Waiting to retry a failed request")

    def _on_init(self, session_id):
        if isinstance(session_id, str) and session_id and session_id != self._announced_session:
            self._announced_session = session_id
            self._emit("session_started", session_id=session_id, transcript_path=self.transcript_path)
        oldest = next(iter(self._inflight), None)
        if oldest is None:      # a turn the CLI starts by itself
            self._activity("Thinking")
        elif not self._saw_lifecycle:       # a CLI that does not tell the lifecycle of messages
            self._mark_started(oldest)

    def _mark_started(self, message_uuid):
        if self._inflight[message_uuid] == "queued":
            self._inflight[message_uuid] = "started"
            self._current = message_uuid
            self._emit("turn_started", message_uuid=message_uuid)

    def _on_lifecycle(self, message):
        message_uuid, state = message.get("command_uuid"), message.get("state")
        self._saw_lifecycle = True
        if message_uuid not in self._inflight:
            return
        if state == "started":
            self._mark_started(message_uuid)
        elif state == "completed":
            # Normally the result came first. This is a steered prompt that a hook blocked, which no result will list: it is
            # finished with the next result, or by the timer when none comes.
            if self._inflight[message_uuid] != "completed":
                self._inflight[message_uuid] = "completed"
                self._later("flush", self.COMPLETED_GRACE_SECONDS, self._flush_completed)
        elif state in ("cancelled", "canceled", "dropped", "discarded", "removed"):
            self._forget(message_uuid)
            self._dropped.append(message_uuid)
            self._later("flush", self.COMPLETED_GRACE_SECONDS, self._flush_completed)    # with no run, no result reports it

    def _flush_completed(self):
        with self._lock:
            states = self._inflight.values()
            if self._state in ("running", "closing") and (self._dropped or "completed" in states) \
                    and "started" not in states and not self._pending_requests:
                self._finish_turn({"subtype": "success", "user_message_uuids": []})

    def _on_assistant(self, message):
        body = message.get("message")
        body = body if isinstance(body, dict) else {}
        source = {}
        if message.get("parent_tool_use_id") is None:
            self._note_failed_request(message)
            self._on_usage(body)
        else:
            source["helper"] = True
        blocks = body.get("content")
        for block in blocks if isinstance(blocks, list) else ():
            match block:
                case {"type": "tool_use"}:
                    self._activity(_tool_activity(block.get("name"), block.get("input")), **source)
                case {"type": "thinking"}:
                    self._activity("Thinking", **source)
                case {"type": "text", "text": words} if str(words or "").strip():
                    self._activity(said_activity(words), said=True, **source)

    def _note_failed_request(self, message):
        code, kind = (message.get(name) if isinstance(message.get(name), str) else None for name in ("error", "api_error"))
        if code or kind or message.get("is_api_error_message"):
            params = message.get("api_error_params")
            info = params.get("rate_limit_info") if isinstance(params, dict) else None
            self._api_error = {"error": code, "api_error": kind,
                               "rate_limit_info": info if isinstance(info, dict) else None}

    def _on_usage(self, body):
        usage = body.get("usage")
        if not isinstance(usage, dict):
            return
        fresh, created, cached, written = (
            value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
            for value in map(usage.get, ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                                         "output_tokens")))
        sent = fresh + created + cached
        if not sent:        # written by the CLI itself, not by a model
            return
        self._usage = {"totalTokens": sent + written, "inputTokens": sent, "cachedInputTokens": cached, "outputTokens": written}
        if isinstance(body.get("model"), str):
            self._model = body["model"]
        if self._usage_moved(sent + written):
            self._emit("usage", **self._usage_record())

    def _usage_record(self):
        return {"last": dict(self._usage), **({"contextWindow": self._context_window} if self._context_window else {})}

    def _on_control_request(self, message):
        request_id, request = message.get("request_id"), message.get("request")
        request = request if isinstance(request, dict) else {}
        if not isinstance(request_id, str) or not request_id:
            return
        if request.get("subtype") != "can_use_tool":
            with suppress(ClaudeSessionError):
                self._transport.write({"type": "control_response", "response": {
                    "subtype": "error", "request_id": request_id, "error": "unsupported request"}})
            self._emit("error", kind="unsupported_request", message="Claude Code sent a request this driver does not support: "
                       + id_safe(request.get("subtype"), 40))
            return
        tool, tool_input = str(request.get("tool_name") or ""), request.get("input")
        tool_input = tool_input if isinstance(tool_input, dict) else {}
        self._pending_requests[request_id] = {"tool": tool, "input": tool_input}
        shown, truncated = _bounded_input(tool_input)
        event = {"input": shown, "input_truncated": truncated, "request_id": request_id,
                 "tool_use_id": _bounded(request.get("tool_use_id") or "", 200) or None}
        if tool == QUESTION_TOOL:
            questions = shown.get("questions")
            self._emit("question", questions=questions if isinstance(questions, list) else [], **event)
            return
        for name in ("title", "display_name", "description", "decision_reason", "agent_id"):
            if isinstance(request.get(name), str):
                event[name] = _bounded(request[name], 500)
        if isinstance(request.get("blocked_path"), str):
            event["blocked_path"] = "".join(char if char.isprintable() else " " for char in request["blocked_path"])[:4096]
        if isinstance(request.get("permission_suggestions"), list):
            event["suggestions"] = _bounded_suggestions(request["permission_suggestions"])
        self._emit("permission_request", tool=_bounded(tool, 200), **event)

    def _on_control_response(self, message):
        response = message.get("response")
        response = response if isinstance(response, dict) else {}
        request_id = response.get("request_id")
        if request_id in self._settings_answers:
            self._settings_answers[request_id] = response.get("subtype") == "success"
            self._settings_answered.notify_all()
        elif request_id in self._interrupt_ids:
            self._interrupt_ids.remove(request_id)
            body = response.get("response")
            queued = body.get("still_queued") if isinstance(body, dict) else None
            if response.get("subtype") == "error":
                self._emit("error", kind="interrupt_failed", message="Claude Code did not accept the interrupt: "
                           + _bounded(response.get("error") or "", 200))
            elif isinstance(queued, list):
                self._still_queued = [item for item in queued if isinstance(item, str)]

    def _covered(self, result, lost):
        """The messages a result finishes: those it lists, else those that started, else all; and what the CLI completed."""
        listed, single = result.get("user_message_uuids"), result.get("user_message_uuid")
        if not isinstance(listed, list) and isinstance(single, str):
            listed = [single]
        if isinstance(listed, list) and not lost:
            covered = [item for item in listed if item in self._inflight]
        else:
            covered = [item for item, state in self._inflight.items() if state != "queued"] or list(self._inflight)
        return covered + [item for item, state in self._inflight.items() if state == "completed" and item not in covered]

    def _finish_turn(self, result, lost=None):
        covered = self._covered(result, lost)
        for item in covered:
            self._forget(item)
        subtype, text = str(result.get("subtype") or ""), result.get("result")
        status = "completed"
        if lost or result.get("is_error") or subtype != "success":
            status = "interrupted" if self._interrupt_requested and not lost else "error"
        event = {"status": status, "message_uuids": covered, "blocked_message_uuids": self._blocked,
                 "session_id": result.get("session_id") or self.session_id, "subtype": subtype or None}
        event.update({name: result[name] for name in ("stop_reason", "terminal_reason", "num_turns", "duration_ms")
                      if result.get(name) is not None})
        said = text if isinstance(text, str) else None
        if status == "error":
            event["error"] = lost or _bounded(said or subtype or "error", 500)
            if not lost:
                failed = self._api_error
                self._label(event, account_errors.classify_claude(
                    failed.get("error"), failed.get("api_error") or result.get("api_error"),
                    failed.get("rate_limit_info") or self._rate_limit,
                    said, result.get("terminal_reason")))
        elif said is not None and not (covered and set(covered) <= set(self._blocked)):
            event["result_text"] = said[:self.RESULT_TEXT_LIMIT]
        self._note_context_window(result.get("modelUsage"))
        if self._usage:
            event["usage"] = self._usage_record()
        if self._dropped:
            event["dropped_message_uuids"] = self._dropped
        if self._still_queued is not None and status == "interrupted":
            event["still_queued"] = self._still_queued
        self._cancel_requests("turn_ended")
        self._blocked, self._dropped, self._still_queued, self._api_error = [], [], None, {}
        self._interrupt_requested = False
        self._current = self._last_activity = None
        self._cancel_timer("flush")
        self._emit("turn_finished", **event)

    def _note_context_window(self, models):
        windows = {name: item["contextWindow"] for name, item in (models.items() if isinstance(models, dict) else ())
                   if isinstance(item, dict) and isinstance(item.get("contextWindow"), int) and item["contextWindow"] > 0}
        if windows:
            self._context_window = windows.get(self._model) or max(windows.values())
