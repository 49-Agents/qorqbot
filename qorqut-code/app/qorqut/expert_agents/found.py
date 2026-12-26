from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import functools
import os
from pathlib import Path
import re
import time

from qorqut.managed_runtime import state as layout
from qorqut_system import processes

from .common import CLASS_ID, attempt, listing, mapping, parsed

CLAUDE, CODEX = "claude", "codex"
# Claude Code names a project folder by its path with every non-alphanumeric as "-".
ROOT_MARKER = "operations-expert-agents"
JSONL = ".jsonl"
ROLLOUT_PREFIX = "rollout-"
# A turn that left a background command running stays at ``shell`` for days, and is finished all the same.
CLAUDE_IDLE = ("idle", "shell")
CLAUDE_TITLES = {"custom-title": "customTitle", "agent-name": "agentName"}
CODEX_WRAPPERS = ("node", "nodejs", "node.exe")
CODEX_TURNS = {"task_started": True, "turn_started": True, "task_complete": False, "turn_finished": False,
               "turn_aborted": False, "task_aborted": False}
CODEX_PROJECT_INSTRUCTIONS = re.compile(r"\s*#\s+AGENTS\.md instructions for\b", re.I)
PASTED_TAG = re.compile(r"^</?pasted_content\b[^>]*>$", re.I)
# What a client records as an owner message although the owner typed nothing.
NOISE_BLOCK = re.compile(
    r"<(command-[a-z-]*|local-command-[a-z-]*|task-notification|system-reminder|environment_context|user_instructions)"
    r"\b[^>]*>.*?</\1>", re.S | re.I)
HEAD_STEP = 256 * 1024
HEAD_LIMIT = 4 * 1024 * 1024
TAIL_BYTES = 256 * 1024
RECORD_LIMIT = 64 * 1024
FIRST_MESSAGE_CHARS = 120
RECENT_DAYS = 60
ANCESTOR_HOPS = 64
PARENT_HOPS = 24
PROC_CACHE_SECONDS = 2.0
HOST_MODULE = "qorqut.managed_runtime.host"


@dataclass(frozen=True)
class Home:
    client: str
    path: str
    default_home: bool


@dataclass(frozen=True)
class Conversation:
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
    env = dict(os.environ if environ is None else environ)

    def native():
        from qorqut import agent_cli_launch
        return agent_cli_launch.owner_variables(env).get("HOME")
    return Path(attempt(None, native) or env.get("HOME") or os.path.expanduser("~"))


def default_homes(environ=None) -> list[Home]:
    """The service's configured homes, the owner's own, and each sibling ``~/.claude-*`` that holds projects."""
    env = dict(os.environ if environ is None else environ)
    home = owner_home(env)
    claude, codex = home / ".claude", home / ".codex"
    siblings = [path for path in sorted(home.glob(".claude-*")) if (path / "projects").is_dir()]
    return [Home(client, str(Path(path)), _same_path(path, own))
            for client, own, paths in ((CLAUDE, claude, [env.get("CLAUDE_CONFIG_DIR"), claude, *siblings]),
                                       (CODEX, codex, [env.get("CODEX_HOME"), codex]))
            for path in paths if path]


class FoundConversations:
    """The conversations a client keeps in ``root`` (``<operations>/expert-agents``) or below it. ``homes()`` yields
    ``Home`` items or ``(client, path, default_home)``."""

    recent_days: int | None = RECENT_DAYS    # how far back Codex's day folders are read; None reads all

    def __init__(self, root, homes=None):
        self.root = Path(root)
        self._homes = homes or (lambda: default_homes())
        self._cache = {}
        self._open_at, self._open = 0.0, {}

    def homes(self) -> list[Home]:
        found = {}    # by device and inode: two names of one folder (a bind mount) are one home
        for item in self._homes():
            home = item if isinstance(item, Home) else Home(str(item[0]), str(item[1]), bool(item[2]))
            info = attempt(None, os.stat, home.path)
            if info is not None:
                found.setdefault((info.st_dev, info.st_ino), home)
        return list(found.values())

    def scan(self) -> list[Conversation]:
        found = []
        below = functools.cache(lambda cwd: within(cwd, self.root))     # for this scan alone: many files name one folder
        for home in self.homes():
            for path in self._claude_files(home) if home.client == CLAUDE else self._codex_files(home):
                facts = self._facts(path, home.client)
                if facts and facts["cwd"] and facts["first_message"] and below(facts["cwd"]):
                    found.append(_conversation(home, path, facts))
        return found

    def conversation(self, client, conversation_id, path, home="", default_home=False) -> Conversation | None:
        if client not in (CLAUDE, CODEX) or not isinstance(path, str) or not path:
            return None
        facts = self._facts(Path(path), client)
        if not facts or not facts["cwd"]:
            return None
        return _conversation(Home(client, str(home or ""), bool(default_home)), Path(path), facts)

    def _claude_files(self, home):
        return [path for folder in listing(Path(home.path) / "projects") if ROOT_MARKER in folder.name
                for path in _jsonl_files(folder)]

    def _codex_files(self, home):
        return [path for day in _day_folders(Path(home.path) / "sessions", self.recent_days)
                for path in _jsonl_files(day) if path.name.startswith(ROLLOUT_PREFIX)]

    def _facts(self, path, client) -> dict | None:
        """Cached by size and time: only the tail of a file that changed is read. A client writes a file before the owner's
        first message is in it, so a head that misses a fact is read again until it covered all of ``HEAD_LIMIT``."""
        key = str(path)
        size = self._cache.get(key, {}).get("size", 0)    # before the stat: another thread may find the file longer
        try:
            info = os.stat(path)
            stamp, known = (info.st_size, info.st_mtime_ns), self._cache.get(key)
            if known is not None and known["stamp"] == stamp:
                return known
            if (known is None or known["client"] != client or info.st_size < size
                    or size < HEAD_LIMIT and not (known["cwd"] and known["first_message"])):
                known = {"client": client, "last_active_at": None, **_head(path, client, info.st_size)}
        except OSError:
            self._cache.pop(key, None)
            return None
        news = {}    # gathered first: another thread may be reading the cached entry
        for record in _tail(path, info.st_size) or ():
            _, title, model = _told(record, client)
            told = {"title": title, "model": model, "last_active_at": _text(record.get("timestamp"))}
            news.update((name, value) for name, value in told.items() if value is not None)
        known.update(news, size=info.st_size, stamp=stamp)
        self._cache[key] = known
        return known

    def elsewhere(self, conversation, fresh=False) -> dict | None:
        """``{app, busy, pid, started}`` of the client outside Qorqbot that holds a row's or ``Conversation``'s file now;
        Codex adds ``multi``: its program serves others too. ``fresh`` skips the ``PROC_CACHE_SECONDS`` cache."""
        def field(name):
            return conversation.get(name) if isinstance(conversation, dict) else getattr(conversation, name, None)
        client = field("client")
        if client == CLAUDE:
            return attempt(None, lambda: self._claude_elsewhere(field("conversation_id"), str(field("home") or "")))
        if client == CODEX:
            return attempt(None, lambda: self._codex_elsewhere(field("path"), fresh))
        return None

    def _claude_elsewhere(self, conversation_id, home) -> dict | None:
        for path in listing(Path(home) / "sessions"):
            record = _small_object(path)
            pid, started = record.get("pid"), record.get("procStart")
            if (record.get("sessionId") == conversation_id and type(pid) is int and started is not None
                    and alive(pid, started) and not _host_client(pid)):
                return {"app": "claude-app" if record.get("entrypoint") == "claude-desktop" else "terminal",
                        "busy": str(record.get("status") or "") not in CLAUDE_IDLE, "pid": pid, "started": str(started)}
        return None

    def _codex_elsewhere(self, path, fresh) -> dict | None:
        target = _real(path) if isinstance(path, str) and path else None
        if target is None:
            return None
        now = time.monotonic()
        if fresh or now - self._open_at >= PROC_CACHE_SECONDS:
            self._open, self._open_at = _open_paths(), now
        for pid in sorted(self._open.get(target, ())):
            if pid == os.getpid() or _host_client(pid) or not _codex_program(pid):
                continue
            written = _written_rollouts(pid, target)
            started = _process_ticks(pid) if target in written else None
            if started is not None:
                return {"app": "terminal", "busy": self._codex_busy(path), "pid": pid, "started": started,
                        "multi": len(written) > 1}
        return None

    def _codex_busy(self, path: str) -> bool:
        busy = False
        try:
            size = os.stat(path).st_size
        except OSError:
            return False
        for record in _tail(Path(path), size) or ():
            if record.get("type") == "event_msg":
                kind = mapping(record.get("payload")).get("type")
                busy = CODEX_TURNS.get(kind, busy) if isinstance(kind, str) else busy
        return busy


def _conversation(home, path, facts) -> Conversation:
    name = path.name.removesuffix(JSONL)
    # Codex: rollout-<time>-<conversation id>, whose id is a uuid: the last five parts.
    identity = name if home.client == CLAUDE else "-".join(name.split("-")[-5:])
    return Conversation(**asdict(home) | {"home": str(home.path), "path": str(path)}, conversation_id=identity,
                        cwd=str(facts["cwd"]), title=str(facts["title"] or ""),
                        first_message=str(facts["first_message"] or ""), last_active_at=facts["last_active_at"],
                        model=facts["model"])


def _read_bytes(path, start, length) -> bytes:
    with open(path, "rb") as stream:
        stream.seek(start)
        return stream.read(length)


def _records(data, whole_start, whole_end):
    """The JSON objects of one window of a transcript, without a line the window cuts through."""
    lines = data.decode("utf-8", "replace").splitlines(keepends=True)
    if not whole_start:
        lines = lines[1:]
    if not whole_end and lines and not lines[-1].endswith(("\n", "\r")):
        lines.pop()
    return filter(None, (parsed(line.strip()) for line in lines))


def _tail(path, size):
    """The records of the last ``TAIL_BYTES``; None when they cannot be read."""
    start = max(0, size - TAIL_BYTES)
    try:
        return _records(_read_bytes(path, start, size - start), start == 0, False)
    except OSError:
        return None


def _head(path, client, size):
    head = dict.fromkeys(("cwd", "first_message", "title", "model"))
    window = HEAD_STEP
    while True:
        end = min(window, size)
        for record in _records(_read_bytes(path, 0, end), True, end == size):
            cwd, title, model = _told(record, client)
            if title is not None:
                head["title"] = title
            head["cwd"], head["model"] = head["cwd"] or cwd, head["model"] or model
            head["first_message"] = head["first_message"] or _typed(record, client)
            if head["cwd"] and head["first_message"]:
                return head
        if end == size or end >= HEAD_LIMIT:
            return head
        window = min(window * 2, HEAD_LIMIT)


def _told(record, client):
    """The ``(cwd, title, model)`` one record names; an empty title counts, and takes an earlier one back."""
    kind = record.get("type")
    if client == CODEX:
        payload, turn = mapping(record.get("payload")), kind == "turn_context"
        return (_text(payload.get("cwd")) if turn or kind == "session_meta" else None, None,
                _text(payload.get("model")) if turn else None)
    title = record.get(CLAUDE_TITLES[kind]) if kind in ("agent-name", "custom-title") else None
    return (_text(record.get("cwd")), title.strip() if isinstance(title, str) else None,
            _text(mapping(record.get("message")).get("model")) if kind == "assistant" else None)


def _typed(record, client) -> str | None:
    """The first line of what the owner typed in this record, None for one that is the client's own bookkeeping."""
    kind, wanted = record.get("type"), "text"
    if client == CODEX:
        payload, wanted = mapping(record.get("payload")), "input_text"
        said = kind, payload.get("type")
        if said == ("event_msg", "user_message"):
            content, form = payload.get("message"), str
        elif said == ("response_item", "message") and payload.get("role") == "user":
            content, form = payload.get("content"), list
        else:
            return None
    elif kind == "user" and not record.get("isSidechain") and not record.get("isMeta"):
        content, form = mapping(record.get("message")).get("content"), (str, list)
    else:
        return None
    if not isinstance(content, form):
        return None
    if isinstance(content, list):
        blocks = [block for block in content if isinstance(block, dict)]
        if client == CLAUDE and any(block.get("type") == "tool_result" for block in blocks):
            return None
        content = "\n".join(block["text"] for block in blocks
                            if block.get("type") == wanted and isinstance(block.get("text"), str))
    if client == CODEX and CODEX_PROJECT_INSTRUCTIONS.match(content):
        return None
    lines = (line.strip() for line in NOISE_BLOCK.sub("", content).splitlines())
    return next((line[:FIRST_MESSAGE_CHARS] for line in lines if line and not PASTED_TAG.match(line)), None)


def _small_object(path):
    data = attempt(b"", path.read_bytes)
    return parsed(data.decode("utf-8", "replace")) if len(data) <= RECORD_LIMIT else {}


def _text(value):
    return value if isinstance(value, str) and value.strip() else None


def within(path, ancestor) -> bool:
    return relative_parts(path, ancestor) is not None


def relative_parts(path, ancestor) -> tuple | None:
    """The names below ``ancestor``, () for itself, None outside it. By ``samefile``: a folder may have two names."""
    try:
        path, ancestor = Path(path), Path(ancestor)
    except (TypeError, ValueError):
        return None
    for depth, folder in enumerate((path, *path.parents)[:ANCESTOR_HOPS]):
        if _same_path(folder, ancestor):
            return path.parts[len(path.parts) - depth:]
    return None


def work_class(cwd, root):
    parts = relative_parts(cwd, root) or ()
    return parts[1] if len(parts) > 1 and parts[0] == "work" and CLASS_ID.fullmatch(parts[1]) else None


def _same_path(first, second):
    same = attempt(None, os.path.samefile, first, second)
    return _real(first) == _real(second) is not None if same is None else same


def _real(path):
    return attempt(None, os.path.realpath, str(path))


def _jsonl_files(folder):
    return [path for path in listing(folder)
            if path.name.endswith(JSONL) and os.path.isfile(path) and not os.path.islink(path)]


def _day_folders(sessions, days=None):
    """The ``YYYY/MM/DD`` folders, oldest first: all of them, or those of the last ``days`` days."""
    folders = [sessions]
    for _ in range(3):
        folders = [entry for folder in folders for entry in listing(folder)
                   if entry.name.isdigit() and os.path.isdir(entry) and not os.path.islink(entry)]
    if days is None:
        return folders
    today = date.today()

    def recent(folder):
        try:
            return 0 <= (today - date(*map(int, folder.parts[-3:]))).days < days
        except ValueError:
            return False
    return [folder for folder in folders if recent(folder)]


def _process_ticks(pid):
    return attempt(None, lambda: layout.process_ticks(layout.process_identity(int(pid))))


def alive(pid, started) -> bool:
    """``started`` is the start time in clock ticks, so a reused pid is another process."""
    identity = attempt(None, lambda: layout.process_identity(int(pid)))
    return (identity is not None and layout.process_ticks(identity) == str(started)
            and layout.process_alive(int(pid), identity))


def _host_client(pid) -> bool:
    for _ in range(PARENT_HOPS):
        pid = attempt(0, lambda: int(layout.parent_of(int(pid))))
        if pid <= 1:
            return False
        if HOST_MODULE in (layout.host_command(pid) or ()):
            return True
    return False


def _open_paths():
    """Real path to the pids that have it open."""
    found: dict = {}
    for pid in attempt((), processes.pids):
        for link in _of_process("open_links", pid) or ():
            found.setdefault(_real(link), set()).add(pid)
    return found


def _of_process(question, pid, default=None):
    return attempt(default, lambda: getattr(processes, question)(int(pid)))


def _codex_program(pid):
    if _codex_name(_of_process("exe", pid, "")):
        return True
    argv = layout.host_command(int(pid)) or []
    return bool(argv) and (_codex_name(argv[0]) or (
        len(argv) > 1 and Path(argv[0]).name.lower() in CODEX_WRAPPERS and _codex_name(argv[1])))


def _codex_name(program):
    name = Path(str(program)).name.lower()
    return name == "codex" or name.startswith(("codex-", "codex."))


def _written_rollouts(pid, target):
    """The real paths, ``target``'s among them, this process has open for writing: a mere reader holds nothing."""
    found = set()
    for opened in attempt((), lambda: list(_of_process("open_files", pid))):    # it may fail while it is iterated
        path, name = _real(opened.path), Path(str(opened.path)).name
        if path == target or name.startswith(ROLLOUT_PREFIX) and name.endswith(JSONL):
            flags = attempt(0, lambda: processes.open_flags(int(pid), opened.name))
            if flags & (os.O_WRONLY | os.O_RDWR):
                found.add(path)
    return found
