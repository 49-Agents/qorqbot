"""Agent shells live in tmux sessions on a private server, mirrored through a PTY, so they outlive the dashboard.

Only the cleaned dashboard environment reaches the server. Window size is set per window (a global ``manual``
crashes tmux 3.4). Targets: ``=NAME`` is an exact session, window commands take ``=NAME:``.
"""

import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
from uuid import uuid4

RING_CAP = 256 * 1024  # bytes

# Markers of a Claude Code child session: with them an agent's ``claude`` saves no transcript. User config
# (CLAUDE_CONFIG_DIR, ANTHROPIC_*) stays.
_STRIP_EXACT = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT"}
_STRIP_PREFIX = "CLAUDE_CODE_"


def clean_env(base=None):
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if k not in _STRIP_EXACT and not k.startswith(_STRIP_PREFIX)}


class Terminal:
    def __init__(self, key, cmd, cwd, env=None, cols=120, rows=32):
        self.key, self.cmd, self.cwd, self.cols, self.rows = key, cmd, cwd, cols, rows
        self._io_lock = threading.Lock()
        self._stopping = threading.Event()
        self.master_fd, slave_fd = pty.openpty()
        self._set_winsize(rows, cols)
        self.proc = subprocess.Popen(cmd, cwd=cwd, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                                     start_new_session=True, close_fds=True,
                                     env={**clean_env(), **(env or {}), "TERM": "xterm-256color"})
        os.close(slave_fd)
        self._chunks = []
        self._nbytes = 0
        self.seq = 0  # chunks ever appended: the mirror cursor
        self.done = False
        self.exit_code = None
        self._lock = threading.Lock()
        self._output = threading.Condition(self._lock)
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _on_master(self, action):
        with self._io_lock:
            if self._stopping.is_set() or self.master_fd < 0:
                return
            try:
                action(self.master_fd)
            except OSError:
                pass

    def _set_winsize(self, rows, cols):
        self._on_master(lambda fd: fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)))

    def write(self, data):
        self._on_master(lambda fd: os.write(fd, data))

    def resize(self, rows, cols):
        self.rows, self.cols = rows, cols
        self._set_winsize(rows, cols)
        try:
            self.proc.send_signal(signal.SIGWINCH)
        except OSError:
            pass

    def _pump(self):
        while not self._stopping.is_set():
            try:
                ready = select.select([self.master_fd], [], [], 0.5)[0]
            except (OSError, ValueError):
                break
            if self._stopping.is_set():
                break
            if self.master_fd not in ready:
                if self.proc.poll() is not None:
                    break
                continue
            try:
                data = os.read(self.master_fd, 65536)
            except OSError:
                break
            if not data:
                break
            with self._lock:
                self._chunks.append(data)
                self._nbytes += len(data)
                self.seq += 1
                while self._nbytes > RING_CAP and len(self._chunks) > 1:
                    self._nbytes -= len(self._chunks.pop(0))
                self._output.notify_all()
        # Only the reader closes the descriptor: closing elsewhere would let it read a reused fd.
        self._stopping.set()
        with self._io_lock:
            descriptor, self.master_fd = self.master_fd, -1
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        self.exit_code = self.proc.returncode
        with self._lock:
            self.done = True
            self._output.notify_all()

    def wait_output(self, cursor, timeout=0.5):
        with self._output:
            self._output.wait_for(lambda: self.seq > cursor or self.done, timeout)

    def snapshot(self):
        with self._lock:
            return b"".join(self._chunks), self.seq

    def tail_from(self, cursor):
        with self._lock:
            start = max(cursor - (self.seq - len(self._chunks)), 0)
            return b"".join(self._chunks[start:]), self.seq

    def stop(self):
        self._stopping.set()
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except OSError:
            pass
        if threading.current_thread() is not self._reader:
            self._reader.join(timeout=3)


_LOCK = threading.Lock()
_TERMINALS = {}


def get_or_start(key, cmd, cwd, env=None, cols=120, rows=32):
    with _LOCK:
        terminal = _TERMINALS.get(key)
        if terminal is None or terminal.done:
            terminal = _TERMINALS[key] = Terminal(key, cmd, cwd, env=env, cols=cols, rows=rows)
        return terminal


def get(key):
    with _LOCK:
        return _TERMINALS.get(key)


def stop(key):
    with _LOCK:
        terminal = _TERMINALS.pop(key, None)
    if terminal is None:
        return False
    terminal.stop()
    return True


def keys():
    with _LOCK:
        return list(_TERMINALS)


TMUX = shutil.which("tmux")
TMUX_SOCK = os.environ.get("QORQUT_TMUX_SOCKET", "qorqut")
# Runtime files must not mutate an immutable dashboard release.
TMUX_CONFIG_DIR = os.environ.get("QORQUT_DASH_STATE") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "qorqut", "terminals")
TMUX_CONF = """\
set -g status off
set -g prefix None
set -g history-limit 50000
set -sg escape-time 0
set -g default-terminal tmux-256color
set -g mouse on
"""
_NAME_BAD = re.compile(r"[^A-Za-z0-9-]")


def tmux_available():
    return TMUX is not None


def session_prefix(slug):
    """tmux gives ``. : @ % $`` meanings; a slug of letters, digits and dashes never contains ``__``."""
    return f"{_NAME_BAD.sub('-', slug)}__"


def session_name(slug, agent):
    return f"{session_prefix(slug)}{agent}"


def _open_text(path, flags, mode):
    return os.fdopen(os.open(path, flags | os.O_NOFOLLOW, 0o600), mode, encoding="utf-8")


def _conf_path():
    path = os.path.join(TMUX_CONFIG_DIR, f"tmux-{TMUX_SOCK}.conf")
    try:
        if os.path.islink(TMUX_CONFIG_DIR):
            return "/dev/null"
        os.makedirs(TMUX_CONFIG_DIR, mode=0o700, exist_ok=True)
        existing = None
        try:
            with _open_text(path, os.O_RDONLY, "r") as handle:
                existing = handle.read()
        except FileNotFoundError:
            pass
        if existing != TMUX_CONF:
            with _open_text(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, "w") as handle:
                handle.write(TMUX_CONF)
    except OSError:
        pass
    return path


def _command(*args):
    return [TMUX, "-L", TMUX_SOCK, "-f", _conf_path(), *args]


def tmux(*args, env=None):
    if TMUX is None:
        return 127, "tmux not installed"
    try:
        result = subprocess.run(_command(*args), capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=20, env=clean_env() if env is None else env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def session_alive(name):
    return tmux("has-session", "-t", f"={name}")[0] == 0


def submit_input(session, text):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", session):
        raise ValueError("Invalid terminal session")
    buffer, target = 'broadcast-' + uuid4().hex, '=' + session + ':'
    try:
        subprocess.run(_command('load-buffer', '-b', buffer, '-', ';',
                                'paste-buffer', '-d', '-r', '-p', '-b', buffer, '-t', target),
                       input=text, text=True, encoding='utf-8', capture_output=True,
                       timeout=20, check=True, env=clean_env())
        # Codex suppresses submission during its post-paste burst window.
        time.sleep(0.2)
        if tmux('send-keys', '-t', target, 'Enter')[0]:
            raise RuntimeError('Terminal submit outcome is uncertain')
    except Exception:
        tmux('delete-buffer', '-b', buffer)
        raise


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_LOADER = 'set -a; . "$1" || exit 1; rm -f -- "$1"; set +a; shift; exec "$@"'


def _with_private_env(env, cmd):
    """Values go through a 0600 file the wrapper sources and deletes: ``ps`` shows the server's arguments for life."""
    lines = []
    for key, value in env.items():
        if not _ENV_NAME.fullmatch(str(key)):
            raise ValueError(f"Invalid environment variable name: {key!r}")
        lines.append(f"{key}={shlex.quote(str(value))}\n")
    base = os.environ.get("XDG_RUNTIME_DIR")
    fd, path = tempfile.mkstemp(prefix="qorqut-env-", dir=base if base and os.path.isdir(base) else None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(lines))
    except BaseException:
        _remove_quietly(path)
        raise
    return ["/bin/sh", "-c", _ENV_LOADER, "sh", path, *cmd], path


def _remove_quietly(path):
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def ensure_session(name, cmd, cwd, env=None, cols=120, rows=32):
    if session_alive(name):
        return False
    # The server may predate an app restart: give the child the invoking user's own values, unsets included.
    # Per-session ``env`` wins.
    native = json.loads(os.environ.get("QORQUT_NATIVE_USER_ENV", "{}"))
    unset, values = [], []
    for key, value in native.items():
        if key not in (env or {}):
            if value is None:
                unset += ["-u", key]
            else:
                values.append(f"{key}={value}")
    if native:
        cmd = ["/usr/bin/env", *unset, *values, *cmd]
    env_file = None
    if env:
        cmd, env_file = _with_private_env(env, cmd)
    try:
        code, out = tmux("new-session", "-d", "-s", name, "-c", cwd, "-x", str(cols), "-y", str(rows), "--", *cmd)
    except BaseException:
        _remove_quietly(env_file)
        raise
    if code:
        _remove_quietly(env_file)
        # Losing a creation race is the same outcome.
        if "duplicate session" not in out:
            raise RuntimeError(f"tmux new-session failed: {out.strip()}")
        return False
    tmux("set-option", "-w", "-t", f"={name}:", "window-size", "manual")
    return True


def attach_cmd(name):
    return _command("attach-session", "-t", f"={name}")


def resize_session(name, rows, cols):
    tmux("resize-window", "-t", f"={name}:", "-x", str(cols), "-y", str(rows))


def kill_session(name):
    return tmux("kill-session", "-t", f"={name}")[0] == 0


def list_sessions(prefix=""):
    code, out = tmux("list-sessions", "-F", "#{session_name}")
    return [] if code else [name for name in out.split() if name.startswith(prefix)]
