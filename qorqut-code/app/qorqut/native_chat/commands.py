"""The slash commands Chat offers. ``where``: ``chat`` is sent to the session, ``qorqbot`` is done by Qorqbot itself, ``terminal`` is
finished by the owner in the agent's terminal, and ``unavailable`` needs a terminal that a managed session does not have."""

from __future__ import annotations

from pathlib import Path
import re

import yaml

from .contracts import managed_menu_command

MAX_CUSTOM = 200
MAX_DESCRIPTION = 160
MAX_FILE_BYTES = 256 * 1024
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")

_OWN = (
    ("/compact", "Compact the conversation: the agent files its handoff and continues in a fresh conversation. Add a note to say "
                 "what matters.", "qorqbot"),
    ("/clear", "Start a fresh conversation. Nothing from this one is carried over.", "qorqbot"))
_EXIT = ("/exit", "End this session. Sending a message starts a new one.", "chat")
BUILT_IN = {
    "claude": (
        *_OWN,
        ("/init", "Write a CLAUDE.md with notes about this folder.", "chat"),
        ("/review", "Review the changes in this folder.", "chat"),
        ("/security-review", "Check the pending changes for security problems.", "chat"),
        *((name, description, "unavailable") for name, description in (
            ("/model", "Switch model. Add a name (for example /model sonnet)."),
            ("/cost", "Show what this session has used."),
            ("/usage", "Show your plan's usage limits."),
            ("/status", "Show the version, model, account and connections."),
            ("/context", "Show how full the context is."),
            ("/resume", "Pick an earlier conversation to continue."),
            ("/permissions", "Review which tools are allowed."),
            ("/mcp", "Manage connected servers and connectors."),
            ("/memory", "Edit Claude's memory files."),
            ("/agents", "Manage subagents."),
            ("/config", "Open Claude Code's settings."),
            ("/doctor", "Check the Claude Code installation."),
            ("/help", "List every command."))),
        _EXIT),
    "codex": (
        *_OWN,
        ("/new", "Start a new conversation in this session.", "unavailable"),
        ("/init", "Write an AGENTS.md with notes about this folder.", "unavailable"),
        ("/review", "Review changes.", "unavailable"),
        ("/model", "Switch model and reasoning effort: /model name [effort].", "chat"),
        ("/permissions", "Choose what Codex may do without asking.", "unavailable"),
        ("/status", "Show the session's model, folder and limits.", "unavailable"),
        ("/diff", "Show the changes in this folder.", "unavailable"),
        ("/mcp", "List connected servers.", "unavailable"),
        _EXIT),
}
_IN_TERMINAL = {
    "/compact": "Summarize the conversation so far to free up context. Add instructions to say what to keep.",
    "/clear": "Start a new conversation in this session.",
    "/model": "Switch model. Add a name (for example /model sonnet), or pick one in Terminal.",
    "/exit": "End this session. Start the agent again to continue."}
BUILT_IN_TERMINAL = {"claude": tuple(
    (name, _IN_TERMINAL.get(name, description), "terminal" if where == "unavailable" else "chat")
    for name, description, where in BUILT_IN["claude"])}


def _read(path: Path) -> str | None:
    try:
        usable = not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_FILE_BYTES
        return path.read_text(encoding="utf-8") if usable else None
    except (OSError, UnicodeError):
        return None


def _parsed(text: str) -> tuple[dict, str]:
    """The front matter and the body."""
    head = text.split("---", 2)
    if head[0] or len(head) < 3:
        return {}, text
    try:
        meta = yaml.safe_load(head[1])
    except yaml.YAMLError:
        meta = None
    return meta if isinstance(meta, dict) else {}, head[2]


def _files(folder, pattern):
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.glob(pattern)):
            text = _read(path)
            if text is not None:
                yield path, *_parsed(text)


def _described(meta: dict, body: str) -> str:
    text = meta.get("description")
    if not isinstance(text, str) or not text.strip():
        text = next((line.strip().lstrip("#") for line in body.splitlines() if line.strip()), "")
    text = " ".join(text.split())
    return text if len(text) <= MAX_DESCRIPTION else text[:MAX_DESCRIPTION - 1] + "…"


def _custom(roots) -> list[dict]:
    found = {}

    def add(name, meta, body, otherwise, source):
        found.setdefault(name, {"name": name, "description": _described(meta, body) or otherwise, "where": "chat", "source": source})
    for root, source in roots:
        for path, meta, body in _files(root / "commands", "**/*.md"):
            add("/" + ":".join(path.relative_to(root / "commands").with_suffix("").parts), meta, body, "Your command", source)
        for path, meta, body in _files(root / "skills", "*/SKILL.md"):
            skill = meta["name"] if isinstance(meta.get("name"), str) else path.parent.name
            if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", skill) and not skill.startswith(("qorqut-", "bazarlyk-")):
                add("/" + skill, meta, body, "Your skill", "skill")
        if len(found) >= MAX_CUSTOM:
            break
    return list(found.values())[:MAX_CUSTOM]


def catalog(client: str, *, home=None, claude_home=None, workspace=None, managed: bool = True) -> dict:
    """``claude_home`` is the folder the client is started with; without it the owner's own commands are in ``home/.claude``."""
    table = BUILT_IN if managed else BUILT_IN_TERMINAL
    if client not in tuple(table):
        return {"client": None, "commands": []}
    listed = [dict(zip(("name", "description", "where", "source"), (*row, "built-in"))) for row in table[client]]
    if client == "claude":
        roots = [(Path(workspace) / ".claude", "agent")] if workspace else []
        if claude_home or home:
            roots.append((Path(claude_home) if claude_home else Path(home) / ".claude", "yours"))
        taken = {row[0] for row in table[client]}
        listed.extend(item for item in _custom(roots) if item["name"] not in taken)
    return {"client": client, "commands": listed}


def _first_word(text: str) -> str:
    return next(iter(text.split(None, 1)), "").lower()


def codex_builtin(text: str) -> str | None:
    word = _first_word(text)
    return word if any(word == name for name, _, _ in BUILT_IN["codex"]) else None


def session_command(text: str) -> str | None:
    word = _first_word(text) if isinstance(text, str) else None
    return word if word in ("/compact", "/clear") else None


def codex_command(text: str):
    """``("model", {"model", "effort"})`` for ``/model NAME [EFFORT]`` and ``/model EFFORT``, which Codex takes only through its
    own interface; None for a text it takes as a message."""
    name, effort = (*text.split()[1:3], "", "")[:2]
    if not name or codex_builtin(text) != "/model":
        return None
    if not effort and name.lower() in EFFORTS:
        name, effort = None, name
    return "model", {"model": name, "effort": effort.lower() if effort.lower() in EFFORTS else None}


def unrunnable(provider: str | None, text: str) -> str | None:
    """The command in ``text`` that a managed session cannot carry out."""
    if session_command(text) is not None:
        return None
    if provider != "codex":
        return managed_menu_command(text)
    command = None if codex_command(text) else codex_builtin(text)
    return None if command == "/exit" else command


def delivery_text(text: str) -> str:
    """A bare command gets one trailing space, which closes the client's completion menu, so that Enter runs that command."""
    return text + " " if re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9:_-]{0,80}", text) else text
