"""The Claude Code and Codex conversations started on this machine beside Qorqbot.

A conversation started in ``<operations>/expert-agents`` or in any folder below it by any client — the Claude app, a
terminal, Codex — is a conversation Qorqbot may adopt: it is read here and nowhere written, and the store decides which of
them becomes a row. This module knows where a client keeps its own files and what they say:

* Claude Code: ``<config home>/projects/<cwd, every non-alphanumeric as "-">/<conversation id>.jsonl``. Records carry
  ``cwd``; the title is the last ``agent-name``/``custom-title`` record in the file; ``<id>/`` folders beside it hold
  subagents and are never sessions. A running client keeps ``<config home>/sessions/<pid>.json`` while it runs, which is
  how the client that holds a conversation now is found.
* Codex: ``<codex home>/sessions/YYYY/MM/DD/rollout-<time>-<conversation id>.jsonl``, whose first line is ``session_meta``
  with ``cwd``. An older conversation is compressed; a file that is not plain JSONL is skipped. Codex keeps no record of its
  running clients: the process that has the rollout file open is the one that holds it.

There are several configuration homes (the service's own, the owner's ``~/.claude`` and siblings such as ``~/.claude-b``),
each with its own sign-in, so a conversation is always read, and later resumed, from the home it lives in. ``homes`` is an
argument, never discovered here: a test gives its own temporary folders and no real home is ever read.

The service scans every few seconds, so a file is cached by (size, mtime_ns): its head is read until ``cwd`` and the first
message are known or its first 4 MB were searched, and then only the last 256 KB when it changed, for the title, the last
activity and the model. A transcript reaches 80 MB and is never read whole. Any unreadable file or folder is skipped,
never an error.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import functools
import json
import os
from pathlib import Path
import re
import time

from qorqut.managed_runtime import state as layout
from qorqut_system import processes

CLAUDE, CODEX = "claude", "codex"
CLIENTS = (CLAUDE, CODEX)
# How a client names the expert-agents root: Claude Code's project folder keeps every non-alphanumeric as "-".
ROOT_MARKER = "operations-expert-agents"
WORK_DIRECTORY = "work"
JSONL = ".jsonl"
CLAUDE_PROJECTS, CLAUDE_SESSIONS = "projects", "sessions"
CODEX_SESSIONS = "sessions"
DEFAULT_CLAUDE_HOME = ".claude"
DEFAULT_CODEX_HOME = ".codex"
SIBLING_CLAUDE_HOME = ".claude-"
CLAUDE_ENTRYPOINT, CLAUDE_APP = "claude-desktop", "claude-app"
# A live record's status while the client is not answering: ``idle``, and ``shell`` for a finished turn that left a
# background command running (such a record stays that way for days). Anything else is a turn in progress.
CLAUDE_IDLE = ("idle", "shell")
# The Codex client's own program names, and the rollout file a turn writes while it runs. A process that only reads the
# file is never the one that holds the conversation; a program serving several conversations is never signalled.
CODEX_PROGRAMS = ("codex", "codex.exe")
CODEX_WRAPPERS = ("node", "nodejs", "node.exe")
ROLLOUT_PREFIX = "rollout-"
# Codex puts its project instructions in front of a conversation as a user item: the owner typed neither.
CODEX_PROJECT_INSTRUCTIONS = re.compile(r"^#\s+AGENTS\.md instructions for\b", re.I)
# A pasted block opens and closes on lines of its own, which are the client's markup, not the message.
PASTED_TAG = re.compile(r"^</?pasted_content\b[^>]*>$", re.I)
HEAD_STEP = 256 * 1024
HEAD_LIMIT = 4 * 1024 * 1024
TAIL_BYTES = 256 * 1024
FIRST_MESSAGE_CHARS = 120
RECENT_DAYS = 60
ANCESTOR_HOPS = 64
PARENT_HOPS = 24
PROC_CACHE_SECONDS = 2.0
CLASS_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
# What a client records as an owner message although the owner typed nothing: a slash command and its wrappers, a task
# notification, a system reminder, and the two blocks Codex puts in front of a conversation.
NOISE_BLOCK = re.compile(
    r"<(command-[a-z-]*|local-command-[a-z-]*|task-notification|system-reminder|environment_context|user_instructions)"
    r"\b[^>]*>.*?</\1>", re.S | re.I)
# The module a Qorqbot host runs: a client whose parent chain holds one is that host's client, never a client elsewhere.
HOST_MODULE = "qorqut.managed_runtime.host"
CODEX_TURN_STARTED = ("task_started", "turn_started")
CODEX_TURN_ENDED = ("task_complete", "turn_finished", "turn_aborted", "task_aborted")


@dataclass(frozen=True)
class Home:
    """One client's configuration home: the client it belongs to, and whether it is that client's default home."""

    client: str
    path: str
    default_home: bool


@dataclass(frozen=True)
class Conversation:
    """One conversation a client keeps on disk, as its own files say it is now."""

    client: str
    conversation_id: str
    home: str
    default_home: bool
    path: str
    cwd: str
    title: str
    first_message: str
    last_active_at: str | None
    model: str | None


def owner_home(environ=None) -> Path:
    """The owner's own home: ``QORQUT_NATIVE_USER_ENV`` names it when the service runs with another one (as ``agent_cli_launch``
    reads it), and the invoking user's ``HOME`` otherwise."""
    env = dict(os.environ if environ is None else environ)
    try:
        from qorqut import agent_cli_launch
        native = agent_cli_launch.owner_variables(env).get("HOME")
    except Exception:  # noqa: BLE001 - looking for the owner's home never raises
        native = None
    return Path(native or env.get("HOME") or os.path.expanduser("~"))


def default_homes(environ=None) -> list[Home]:
    """The Claude and Codex homes the owner's machine has: the service's configured one when it is set, the owner's own, and
    every sibling Claude home that holds a ``projects`` folder."""
    env = dict(os.environ if environ is None else environ)
    home = owner_home(env)
    found = []
    own = home / DEFAULT_CLAUDE_HOME
    configured = env.get("CLAUDE_CONFIG_DIR")
    if configured:
        # The service may run with the owner's own home set explicitly: it is still the default one, and the client must
        # be started without the variable for it.
        found.append(Home(CLAUDE, str(Path(configured)), _same_path(configured, own)))
    for candidate in [own, *sorted(home.glob(SIBLING_CLAUDE_HOME + "*"))]:
        if candidate != own and not (candidate / CLAUDE_PROJECTS).is_dir():
            continue
        found.append(Home(CLAUDE, str(candidate), _same_path(candidate, own)))
    default_codex = home / DEFAULT_CODEX_HOME
    codex = env.get("CODEX_HOME")
    if codex:
        found.append(Home(CODEX, str(Path(codex)), _same_path(codex, default_codex)))
    found.append(Home(CODEX, str(default_codex), True))
    return found


class FoundConversations:
    """The conversations a client keeps in ``root`` (``<operations>/expert-agents``) or below it.

    ``homes`` answers the homes to read (``default_homes`` when it is not given), each a :class:`Home` or a
    ``(client, path, default_home)`` triple. The scan caches per file, so the same conversation is not read twice while its
    file is unchanged."""

    def __init__(self, root, homes=None):
        self.root = Path(root)
        self._homes = homes or (lambda: default_homes())
        self._cache: dict = {}
        self._proc_at, self._proc = 0.0, {}

    @staticmethod
    def _codex_folders(sessions) -> list[Path]:
        return _recent_day_folders(sessions)

    # -- the homes ----------------------------------------------------------------------------------------------------

    def homes(self) -> list[Home]:
        """The homes to read, each once: two names of one folder (a bind mount) are one home."""
        found, seen = [], set()
        for item in self._homes():
            home = item if isinstance(item, Home) else Home(str(item[0]), str(item[1]), bool(item[2]))
            try:
                info = os.stat(home.path)
            except (OSError, TypeError, ValueError):
                continue                         # a home that is not there holds no conversation
            key = (info.st_dev, info.st_ino)
            if key in seen:
                continue
            seen.add(key)
            found.append(home)
        return found

    # -- the scan -----------------------------------------------------------------------------------------------------

    def scan(self) -> list[Conversation]:
        """Every conversation in the root or below it that one of the homes holds, as its files say it is now."""
        found = []
        below = functools.cache(lambda cwd: within(cwd, self.root))     # for this scan alone: many files name one folder
        for home in self.homes():
            for path in self._files(home):
                conversation = self._conversation(home, path, below)
                if conversation is not None:
                    found.append(conversation)
        return found

    def conversation(self, client, conversation_id, path, home="", default_home=False) -> Conversation | None:
        """One conversation by the row's own fields, read from the file it names; None when it cannot be read."""
        if client not in CLIENTS or not isinstance(path, str) or not path:
            return None
        entry = self._entry(Path(path), client)
        if entry is None or not entry["cwd"]:
            return None
        return self._build(Home(client, str(home or ""), bool(default_home)), Path(path), entry)

    def _files(self, home: Home) -> list[Path]:
        """The conversation files of one home: Claude's project folders of the expert-agents root below, Codex's last
        ``RECENT_DAYS`` days of rollout files."""
        if home.client == CLAUDE:
            return self._claude_files(home)
        return self._codex_files(home)

    def _claude_files(self, home) -> list[Path]:
        projects = Path(home.path) / CLAUDE_PROJECTS
        try:
            folders = sorted(projects.iterdir(), key=lambda item: item.name)
        except (OSError, TypeError):
            return []
        found = []
        for folder in folders:
            if ROOT_MARKER not in folder.name:
                continue
            found.extend(_jsonl_files(folder))
        return found

    def _codex_files(self, home) -> list[Path]:
        found = []
        for folder in self._codex_folders(Path(home.path) / CODEX_SESSIONS):
            found.extend(path for path in _jsonl_files(folder) if path.name.startswith(ROLLOUT_PREFIX))
        return found

    def _conversation(self, home: Home, path: Path, below) -> Conversation | None:
        """One file as a conversation, when it belongs to the root and holds a message a person typed."""
        entry = self._entry(path, home.client)
        if entry is None or not entry["cwd"] or not entry["first_message"]:
            return None
        if not below(entry["cwd"]):
            return None
        return self._build(home, path, entry)

    def _build(self, home: Home, path: Path, entry: dict) -> Conversation:
        return Conversation(client=home.client, conversation_id=_conversation_id(home.client, path),
                            home=str(home.path), default_home=bool(home.default_home), path=str(path),
                            cwd=str(entry["cwd"]), title=str(entry["title"] or ""),
                            first_message=str(entry["first_message"] or ""), last_active_at=entry["last_active_at"],
                            model=entry["model"])

    # -- one file, read once and then only what changed ----------------------------------------------------------------

    def _entry(self, path: Path, client: str) -> dict | None:
        """The facts of one file, read from it only when it changed; None when it cannot be read."""
        try:
            info = os.stat(path)
        except OSError:
            self._cache.pop(str(path), None)
            return None
        key = str(path)
        entry = self._cache.get(key)
        if entry is not None and entry["size"] == info.st_size and entry["mtime_ns"] == info.st_mtime_ns:
            return entry
        if entry is None or entry["client"] != client or info.st_size < entry["size"]:
            entry = {"client": client, "size": 0, "mtime_ns": None, "head": None, "title": None,
                     "last_active_at": None, "model": None}
        # A client writes a file before the owner's first message is in it: a head that misses a fact is read again when the
        # file changed, until the last reading covered all of the window a head is searched in.
        if entry["head"] is None or (entry["size"] < HEAD_LIMIT and not (entry["cwd"] and entry["first_message"])):
            head = self._head(path, client, info.st_size)
            if head is None:
                self._cache.pop(key, None)
                return None
            entry["head"] = head
            entry["cwd"], entry["first_message"] = head["cwd"], head["first_message"]
        tail = self._tail(path, client, info.st_size)
        if tail is not None:
            # A title record later in the file wins; one only in the head (an early title nobody changed since) stands.
            if tail["title"] is not None:
                entry["title"] = tail["title"]
            if tail["last_active_at"] is not None:
                entry["last_active_at"] = tail["last_active_at"]
            if tail["model"] is not None:
                entry["model"] = tail["model"]
        if entry["title"] is None:
            entry["title"] = entry["head"]["title"]
        if entry["model"] is None:
            entry["model"] = entry["head"]["model"]
        entry.update(size=info.st_size, mtime_ns=info.st_mtime_ns)
        self._cache[key] = entry
        return entry

    def _head(self, path: Path, client: str, size: int) -> dict | None:
        """``cwd``, the first typed message, the title and the model, read from the head of the file.

        The window grows until both facts are known: a first message behind a long tool transcript is still found, while
        an ordinary file costs one small read."""
        head = {"cwd": None, "first_message": None, "title": None, "model": None}
        window = HEAD_STEP
        while True:
            end = min(window, size)
            try:
                data = _read_bytes(path, 0, end)
            except OSError:
                return None
            for record in _records(data, first_partial=False, last_partial=end < size):
                _head_record(record, client, head)
                if head["cwd"] and head["first_message"]:
                    return head
            if end >= size or end >= HEAD_LIMIT:
                return head
            window = min(window * 2, HEAD_LIMIT)

    def _tail(self, path: Path, client: str, size: int) -> dict | None:
        """The title, the last activity and the model of the last ``TAIL_BYTES`` of the file, or None when unreadable."""
        try:
            records = _tail_records(path, size)
        except OSError:
            return None
        tail = {"title": None, "last_active_at": None, "model": None}
        for record in records:
            _tail_record(record, client, tail)
        return tail

    # -- the client that holds a conversation now ---------------------------------------------------------------------

    def elsewhere(self, conversation, fresh=False) -> dict | None:
        """The client that holds this conversation now: ``{app, busy, pid, started}``, or None when no client does.

        ``app`` is ``claude-app`` for the Claude app and ``terminal`` for anything else. A client that a Qorqbot host
        started is never "elsewhere": that host is Qorqbot itself. ``fresh`` reads the process table again instead of
        using the moment-long cache: a takeover checks it just before it signals."""
        client = _field(conversation, "client")
        try:
            if client == CLAUDE:
                return self._claude_elsewhere(conversation)
            if client == CODEX:
                return self._codex_elsewhere(conversation, fresh=fresh)
        except (OSError, ValueError, TypeError):
            return None
        return None

    def _claude_elsewhere(self, conversation) -> dict | None:
        """The live record of that home that names this conversation, whose exact process is still running."""
        conversation_id = _field(conversation, "conversation_id")
        home = _field(conversation, "home")
        folder = Path(str(home or "")) / CLAUDE_SESSIONS
        try:
            records = sorted(folder.iterdir(), key=lambda item: item.name)
        except (OSError, TypeError):
            return None
        for path in records:
            record = _json_object(path)
            if record is None or record.get("sessionId") != conversation_id:
                continue
            pid, started = record.get("pid"), record.get("procStart")
            if not isinstance(pid, int) or isinstance(pid, bool) or started is None:
                continue
            if not alive(pid, started) or _host_client(pid):
                continue
            return {"app": CLAUDE_APP if record.get("entrypoint") == CLAUDE_ENTRYPOINT else "terminal",
                    "busy": str(record.get("status") or "") not in CLAUDE_IDLE, "pid": pid, "started": str(started)}
        return None

    def _codex_elsewhere(self, conversation, fresh=False) -> dict | None:
        """The Codex client that has this conversation's rollout file open for writing, when there is one.

        Only a process whose own program is the Codex client counts: this service reading the history, a backup or an
        editor holds the file too. A Codex program that also has another conversation's rollout open for writing serves
        several conversations at once, so it is never signalled: its answer carries ``multi``."""
        path = _field(conversation, "path")
        if not isinstance(path, str) or not path:
            return None
        target = _real(path)
        if target is None:
            return None
        for pid in self._open_pids(target, fresh=fresh):
            if pid == os.getpid() or _host_client(pid):
                continue
            if not _codex_program(pid) or not _writes_file(pid, target):
                continue
            started = _process_ticks(pid)
            if started is None:
                continue
            return {"app": "terminal", "busy": self._codex_busy(path), "pid": pid, "started": started,
                    "multi": _serves_several(pid, target)}
        return None

    def _open_pids(self, target: str, fresh=False) -> list[int]:
        """The processes that have the real path ``target`` open, from one reading of ``/proc`` shared by every caller for a moment, or
        from a fresh reading when a takeover asks for one."""
        now = time.monotonic()
        if fresh or now - self._proc_at >= PROC_CACHE_SECONDS:
            self._proc, self._proc_at = _open_paths(), now
        return sorted(self._proc.get(target, ()))

    def _codex_busy(self, path: str) -> bool:
        """Whether the last turn in the rollout file has not ended: Codex writes no record of its own clients."""
        try:
            records = _tail_records(path, os.stat(path).st_size)
        except OSError:
            return False
        busy = False
        for record in records:
            kind = _codex_event(record)
            if kind in CODEX_TURN_STARTED:
                busy = True
            elif kind in CODEX_TURN_ENDED:
                busy = False
        return busy


# -- the files' own records ------------------------------------------------------------------------------------------

def _head_record(record: dict, client: str, head: dict) -> None:
    if client == CODEX:
        _codex_head_record(record, head)
        return
    _claude_head_record(record, head)


def _claude_head_record(record: dict, head: dict) -> None:
    if head["cwd"] is None and _text(record.get("cwd")):
        head["cwd"] = record["cwd"]
    title = _claude_title(record)
    if title is not None:
        head["title"] = title
    if head["model"] is None:
        model = _claude_model(record)
        if model:
            head["model"] = model
    if head["first_message"] is None:
        text = _claude_typed_text(record)
        if text:
            head["first_message"] = text


def _codex_head_record(record: dict, head: dict) -> None:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if head["cwd"] is None:
        cwd = payload.get("cwd") if record.get("type") in ("session_meta", "turn_context") else None
        if _text(cwd):
            head["cwd"] = cwd
    if head["model"] is None:
        model = payload.get("model") if record.get("type") == "turn_context" else None
        if _text(model):
            head["model"] = model
    if head["first_message"] is None:
        text = _codex_typed_text(record)
        if text:
            head["first_message"] = text


def _tail_record(record: dict, client: str, tail: dict) -> None:
    timestamp = record.get("timestamp")
    if _text(timestamp):
        tail["last_active_at"] = timestamp
    if client == CODEX:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if record.get("type") == "turn_context" and _text(payload.get("model")):
            tail["model"] = payload["model"]
        return
    title = _claude_title(record)
    if title is not None:
        tail["title"] = title
    model = _claude_model(record)
    if model:
        tail["model"] = model


def _claude_title(record: dict) -> str | None:
    """The title a title record gives, or None for a record that is not one. ``custom-title`` is the owner's, ``agent-name``
    the client's own; both are the conversation's title and the last record in the file wins."""
    if record.get("type") == "agent-name" and isinstance(record.get("agentName"), str):
        return record["agentName"].strip()
    if record.get("type") == "custom-title" and isinstance(record.get("customTitle"), str):
        return record["customTitle"].strip()
    return None


def _claude_model(record: dict):
    if record.get("type") != "assistant":
        return None
    message = record.get("message")
    model = message.get("model") if isinstance(message, dict) else None
    return model if _text(model) else None


def _claude_typed_text(record: dict):
    """The text of a Claude record the owner typed, or None for a record that is not one.

    Meta records, subagent sidechains and tool results are the client's own bookkeeping, and a record holding only a
    command, a local-command wrapper, a task notification or a system reminder is the client talking to itself."""
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isMeta"):
        return None
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                return None                     # a tool's answer, never something a person typed
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
    else:
        return None
    return _typed_line("\n".join(parts))


def _codex_typed_text(record: dict):
    """The text of a Codex record the owner typed, or None. A rollout line is either a conversation item (``response_item``)
    or an event (``event_msg``) that repeats one. Codex's own project instructions are skipped, as its injected context is."""
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if record.get("type") == "event_msg" and payload.get("type") == "user_message":
        return _codex_typed(payload.get("message"))
    if record.get("type") != "response_item" or payload.get("type") != "message":
        return None
    if payload.get("role") != "user":
        return None
    content = payload.get("content")
    parts = []
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "input_text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return _codex_typed("\n".join(parts))


def _codex_typed(text):
    if not isinstance(text, str):
        return None
    if CODEX_PROJECT_INSTRUCTIONS.match(text.strip()):
        return None                             # Codex's project instructions, not something a person typed
    return _typed_line(text)


def _typed_line(text):
    """The first line of something a person typed, at most ``FIRST_MESSAGE_CHARS``: None for text that is a client block."""
    if not isinstance(text, str):
        return None
    remaining = NOISE_BLOCK.sub("", text).strip()
    if not remaining:
        return None
    # The lines of a pasted block's own tags are the client's markup: the message begins under the opening one.
    lines = [line.strip() for line in remaining.splitlines() if line.strip()]
    line = next((line for line in lines if not PASTED_TAG.match(line)), "")
    return line[:FIRST_MESSAGE_CHARS] or None


def _codex_event(record: dict):
    if record.get("type") != "event_msg":
        return None
    payload = record.get("payload")
    return payload.get("type") if isinstance(payload, dict) else None


# -- small helpers --------------------------------------------------------------------------------------------------

def within(path, ancestor) -> bool:
    """Whether ``path`` is ``ancestor`` or below it, matched by ``samefile`` on the way up: an installation may be reachable
    under two names (a bind mount), so the text of a ``cwd`` is never compared."""
    return relative_parts(path, ancestor) is not None


def relative_parts(path, ancestor) -> tuple | None:
    """The names below ``ancestor`` of ``path``, or None when it is not below it. ``()`` is the ancestor itself."""
    try:
        current = Path(path)
        target = Path(ancestor)
    except (TypeError, ValueError):
        return None
    parts = []
    for _ in range(ANCESTOR_HOPS):
        if _same_path(current, target):
            return tuple(reversed(parts))
        parent = current.parent
        if parent == current:
            return None
        parts.append(current.name)
        current = parent
    return None


def work_class(cwd, root):
    """The class whose work folder holds ``cwd``, or None: a conversation in ``work/<class>/<id>/`` or below it belongs to
    that class, and one in the main folder belongs to none."""
    parts = relative_parts(cwd, root)
    if not parts or len(parts) < 2 or parts[0] != WORK_DIRECTORY or CLASS_ID.fullmatch(parts[1]) is None:
        return None
    return parts[1]


def _same_path(first, second) -> bool:
    try:
        return os.path.samefile(first, second)
    except (OSError, TypeError, ValueError):
        try:
            return os.path.realpath(str(first)) == os.path.realpath(str(second))
        except (OSError, TypeError, ValueError):
            return False


def _real(path):
    try:
        return os.path.realpath(str(path))
    except (OSError, TypeError, ValueError):
        return None


def _entries(folder) -> list:
    """The folder's entries by name, which know their own type without another look at the disk; none when unreadable."""
    try:
        with os.scandir(folder) as entries:
            return sorted(entries, key=lambda item: item.name)
    except (OSError, TypeError):
        return []


def _jsonl_files(folder) -> list:
    found = []
    for entry in _entries(folder):
        try:
            if entry.name.endswith(JSONL) and entry.is_file(follow_symlinks=False):
                found.append(folder / entry.name)
        except OSError:
            continue
    return found


def day_folders(sessions) -> list:
    """Every Codex day folder ``sessions/YYYY/MM/DD``, oldest first."""
    return [day for year in _numbered(sessions) for month in _numbered(year) for day in _numbered(month)]


def _recent_day_folders(sessions) -> list:
    """The day folders of the last ``RECENT_DAYS`` days."""
    today = date.today()
    earliest = today.toordinal() - (RECENT_DAYS - 1)
    found = []
    for day in day_folders(sessions):
        try:
            value = date(int(day.parent.parent.name), int(day.parent.name), int(day.name))
        except ValueError:
            continue
        if earliest <= value.toordinal() <= today.toordinal():
            found.append(day)
    return found


def _numbered(folder) -> list:
    found = []
    for entry in _entries(folder):
        try:
            if entry.name.isdigit() and entry.is_dir(follow_symlinks=False):
                found.append(folder / entry.name)
        except OSError:
            continue
    return found


def _conversation_id(client, path) -> str:
    name = path.name[: -len(JSONL)]
    if client == CLAUDE:
        return name
    # Codex: rollout-<time>-<conversation id>; the id is a uuid, so its five hyphens are the last five of the name.
    parts = name.split("-")
    return "-".join(parts[-5:]) if len(parts) > 5 else name


def _read_bytes(path, start, length) -> bytes:
    with open(path, "rb") as stream:
        stream.seek(start)
        return stream.read(length)


def _tail_records(path, size):
    """The JSON objects of the last ``TAIL_BYTES`` of a transcript of ``size`` bytes."""
    start = max(0, size - TAIL_BYTES)
    return _records(_read_bytes(path, start, size - start), first_partial=start > 0, last_partial=True)


def _records(data, *, first_partial, last_partial):
    """The JSON objects of one window of a transcript: a line a window cut through is not a record."""
    lines = data.decode("utf-8", "replace").splitlines(keepends=True)
    if first_partial and lines:
        lines = lines[1:]
    if last_partial and lines and not lines[-1].endswith(("\n", "\r")):
        lines = lines[:-1]
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            yield value


def _json_object(path):
    """A small JSON object a client wrote beside its conversations, or None when it is not one."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > 64 * 1024:
        return None
    try:
        value = json.loads(data.decode("utf-8", "replace"))
    except (ValueError, RecursionError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _field(conversation, name):
    if isinstance(conversation, dict):
        return conversation.get(name)
    return getattr(conversation, name, None)


def _process_ticks(pid):
    """The process start time in clock ticks, or None when the process is gone: what a live record calls ``procStart``."""
    try:
        return layout.process_ticks(layout.process_identity(int(pid)))
    except (OSError, ValueError, TypeError, IndexError):
        return None


def alive(pid, started) -> bool:
    """The exact process still runs: its start time equals the recorded ``procStart`` (both are clock ticks), and it is not a
    zombie. ``managed_runtime/state.py`` compares a full identity instead, which a live record does not carry."""
    try:
        identity = layout.process_identity(int(pid))
    except (OSError, ValueError, TypeError, IndexError):
        return False
    if layout.process_ticks(identity) != str(started):
        return False
    return layout.process_alive(int(pid), identity)


def _host_client(pid) -> bool:
    """Whether this process is a client a Qorqbot host started: its parent chain holds a host."""
    current = pid
    for _ in range(PARENT_HOPS):
        try:
            current = int(layout.parent_of(int(current)))
        except (OSError, ValueError, TypeError, IndexError):
            return False
        if current <= 1:
            return False
        argv = layout.host_command(current)
        if argv and HOST_MODULE in argv:
            return True
    return False


def _open_paths() -> dict:
    """Every open file of every process, by its real path: one reading of every descriptor table, or nothing where
    the system shows none."""
    found: dict = {}
    try:
        pids = processes.pids()
    except Exception:  # noqa: BLE001 - a process list that cannot be read names no open file
        return found
    for pid in pids:
        for link in _open_links(pid):
            target = _real(link)
            if target is not None:
                found.setdefault(target, set()).add(pid)
    return found


def _codex_program(pid) -> bool:
    """Whether this process is the Codex client itself, by its own executable or by its command line's program."""
    if _codex_name(Path(_process_exe(pid)).name):
        return True
    argv = layout.host_command(int(pid)) or []
    if not argv:
        return False
    if _codex_name(Path(argv[0]).name):
        return True
    return (len(argv) > 1 and Path(argv[0]).name.lower() in CODEX_WRAPPERS
            and _codex_name(Path(argv[1]).name))


def _codex_name(name) -> bool:
    value = str(name or "").lower()
    return value in CODEX_PROGRAMS or value.startswith("codex-") or value.startswith("codex.")


def _process_exe(pid) -> str:
    try:
        return str(processes.exe(int(pid)))
    except Exception:  # noqa: BLE001 - a process that cannot be read has no program of its own
        return ""


def _writes_file(pid, target) -> bool:
    """Whether ``pid`` has the file at ``target`` open for writing: the descriptor table and its ``fdinfo`` flags."""
    return any(_real(opened.path) == target and _writes_descriptor(pid, opened.name) for opened in _open_files(pid))


def _serves_several(pid, target) -> bool:
    """Whether one Codex program has another conversation's rollout open for writing beside this one."""
    for opened in _open_files(pid):
        name = Path(str(opened.path)).name
        if not name.startswith(ROLLOUT_PREFIX) or not name.endswith(JSONL) or _real(opened.path) == target:
            continue
        if _writes_descriptor(pid, opened.name):
            return True
    return False


def _open_files(pid) -> list:
    try:
        return list(processes.open_files(int(pid)))
    except Exception:  # noqa: BLE001 - a process that cannot be read holds nothing for us
        return []


def _writes_descriptor(pid, descriptor) -> bool:
    try:
        return bool(processes.open_flags(int(pid), descriptor) & (os.O_WRONLY | os.O_RDWR))
    except Exception:  # noqa: BLE001 - a descriptor that cannot be read is not known to be written
        return False


def _open_links(pid) -> list:
    """The targets of one process's open descriptors; a missing table is no links."""
    try:
        return processes.open_links(pid)
    except Exception:  # noqa: BLE001 - a process that cannot be read has no links for us
        return []


__all__ = ["CLAUDE", "CODEX", "Conversation", "FoundConversations", "Home", "alive", "default_homes", "owner_home",
           "relative_parts", "within", "work_class"]