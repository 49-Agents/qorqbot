"""Everything an expert session's work folder holds before its client starts.

One work folder per session is the client's working directory: the client reads its instruction file, its MCP server entry and
its prompt hook from there, the way an agent's own folder works. ``prepare`` writes only the files the session needs and
leaves every other file in the folder alone, so the session's own work survives each open. It runs on every open, so a class
that changed reaches the next session that starts.

Two files are private exactly as the owner-session preparation writes them: ``.expert/credential`` (0600) and
``.expert/launch-settings.json``. The credential is also the bearer both client entries carry as a fixed ``Authorization``
header: a managed client runs headless in a folder it was never asked to trust, so it does not run a header helper there.
``.expert/launch-settings.json`` carries the permission mode the host answers the client's permission requests with, and
``.claude/settings.local.json`` and ``.codex/hooks.json`` carry the session's hook: with each owner message it gives the
class's message text to the model, and at the end of each turn and of the session it copies the conversation into the
folder's ``transcripts/``. Any client started in the folder reads these files, so a session the owner starts there from a
terminal is kept the same way as one the Expert chat opens.

Words in braces in a class's files are filled in here: ``{work folder}`` is the session's own folder, a ``{...}`` block that
begins "missing tools note" holds the tools the class names and this installation does not have, and one that begins "only
while the session has no name" holds the line that asks the model to name the session. The startup context block the runtime
asks for is not a brace word: it is appended after the filled instructions, one blank line below them.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import tomli_w

from qorqut_operations.storage import safe_io
from qorqut_system import programs as _programs

WORK_FOLDER = "{work folder}"
# Every class gets this line: a link written this way is the one the Expert chat opens in the work-folder viewer beside it.
FILE_LINKS = ("When a reply is about a file in your work folder that the owner should look at (a document, page or sheet you "
              "made or changed), link it as [short name](</absolute/path/to/the/file>), one link per file; the owner clicks it to "
              "see the file beside the chat.")
EXPERT_MESSAGING = ("You may message Ordubashy with agents_message_send only when the owner asks you to in this conversation, "
                    "never on your own initiative. Ordubashy's answers reach you only after the owner approves them, "
                    "with a later owner message.")
MISSING_NOTE = "missing tools note"
NAMING_NOTE = "only while the session has no name"
NAMING_LINE = "Also give this session a short name in SESSION.md."

SERVER = "qorqbot"
ROUTE = "/mcp/expert"
AGENTS_FILE = "AGENTS.md"
CLAUDE_FILE = "CLAUDE.md"
MCP_FILE = ".mcp.json"
CLAUDE_SETTINGS = ".claude/settings.local.json"
CODEX_CONFIG = ".codex/config.toml"
CODEX_HOOKS = ".codex/hooks.json"
STATE_DIRECTORY = ".expert"
CREDENTIAL = ".expert/credential"
LAUNCH_SETTINGS = ".expert/launch-settings.json"
HOOK_TIMEOUT = 30
# The client events the session's hook runs for: the owner's message, and the end of a turn and of the session.
HOOK_EVENTS = ("UserPromptSubmit", "Stop", "SessionEnd")
HOOK_MODULE = "qorqut.expert_agents.hook"
BASE_ALLOW = ("Read", "Glob", "Grep", "Bash", "Edit", "Write", "mcp__qorqbot__*")
WEB_ALLOW = ("WebSearch", "WebFetch")
DENIED_TOOLS = ("AskUserQuestion", "Workflow")
PRIVATE_FILE_MODE = 0o600
BLOCK = re.compile(r"^\{[^\n{}]*\}[ \t]*$")


# -- the class's own text, filled in -----------------------------------------------------------------------------------

def fill_instructions(text: str, work_folder, missing=(), startup="") -> str:
    """The class's instruction text with its work folder, the note that lists missing tools and, last, the startup context
    block when there is one."""
    filled = str(text or "").replace(WORK_FOLDER, str(work_folder))
    note = missing_note(missing)
    filled, found = _replace_block(filled, MISSING_NOTE, note)
    if note and not found:
        filled = filled.rstrip("\n") + "\n\n" + note + "\n"
    prefix = filled.rstrip("\n")
    filled = (prefix + "\n\n" if prefix else "") + FILE_LINKS + "\n\n" + EXPERT_MESSAGING + "\n"
    if startup:
        prefix = filled.rstrip("\n")
        filled = (prefix + "\n\n" if prefix else "") + str(startup).strip() + "\n"
    return filled


def fill_message_hook(text: str, *, named: bool) -> str:
    """The class's message-hook text: the naming line stays in it exactly while the session has no name."""
    filled, found = _replace_block(str(text or ""), NAMING_NOTE, "" if named else NAMING_LINE)
    if not named and not found:
        filled = filled.rstrip("\n") + "\n\n" + NAMING_LINE + "\n"
    return filled


def missing_note(names) -> str:
    """The sentence that tells the model which tools its class names and this installation does not have."""
    listed = sorted({str(name).strip() for name in (names or ()) if str(name).strip()})
    if not listed:
        return ""
    return ("This class names tools that this installation does not have: " + ", ".join(listed)
            + ". You do not have them.")


def _replace_block(text: str, prefix: str, replacement: str):
    """Replace (or drop) the whole line holding a ``{...}`` app-instruction block whose text starts with ``prefix``.

    A dropped line takes one of the two blank lines around it with it, so no gap is left where the block stood. Any other
    ``{...}`` block is left as the class wrote it. ``(text, found)``."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        body = line.strip()
        if body in (WORK_FOLDER,) or not BLOCK.match(body) or prefix not in body:
            continue
        if replacement:
            lines[index] = line.replace(body, replacement)
        else:
            del lines[index]
            if index < len(lines) and not lines[index].strip():
                del lines[index]
            elif index > 0 and not lines[index - 1].strip():
                del lines[index - 1]
        return "".join(lines), True
    return "".join(lines), False


# -- the files --------------------------------------------------------------------------------------------------------

def hook_program(session_id: str, instance_root) -> list:
    """The program a prompt hook runs: this package's hook module for one session, through the installation's stable helper
    when it has one, else through this service's own interpreter (``-I``, as ``bootstrap/preparation.py`` starts its helpers)."""
    arguments = [HOOK_MODULE, "--session", str(session_id), "--instance-root", str(instance_root)]
    stable = None
    try:
        from qorqut.installation import helper_launcher
        stable = helper_launcher()
    except Exception:  # noqa: BLE001 - no installation configuration is no stable helper
        stable = None
    if isinstance(stable, str) and stable and os.path.isfile(stable):
        return [stable, *arguments]
    return [str(Path(sys.executable)), "-I", "-m", *arguments]


def hook_command(client: str, session_id: str, instance_root) -> str:
    """The command string the client is given for its prompt hook, quoted for the shell that client runs it through."""
    return _programs.hook_command(client, hook_program(session_id, instance_root))


def web_enabled(class_def) -> bool:
    """Whether this class's own web search and page reading are allowed (``tools.web: full``)."""
    return str(getattr(getattr(class_def, "tools", None), "web", "none")) == "full"


def prepare(work_folder, class_def, *, endpoint: str, session_id: str, instance_root,
            credential: str | None = None, missing=(), startup: str = "") -> list:
    """Write the session's client files into ``work_folder`` and return the names written.

    ``credential`` is the bearer the MCP route accepts for this session; when it is None the bearer the folder's own private
    file already holds is used (an open of a session whose host already runs must not revoke the one that client is using).
    That value is written into both client entries as a fixed ``Authorization`` header. ``missing`` names the tools the class
    names and this installation does not have, and ``startup`` is the startup context block appended after the instructions.
    """
    folder = Path(work_folder)
    base = _service_url(endpoint)
    bearer = str(credential) if credential is not None else _stored_credential(folder)
    headers = {"Authorization": "Bearer " + bearer} if bearer else None
    written = []
    files = {
        AGENTS_FILE: fill_instructions(getattr(class_def, "instructions", ""), folder, missing, startup).encode("utf-8"),
        CLAUDE_FILE: b"@AGENTS.md\n",
        MCP_FILE: _json({"mcpServers": {SERVER: _claude_server(base, headers)}}),
        CLAUDE_SETTINGS: _json(_claude_settings(class_def, hook_command("claude-code", session_id, instance_root))),
        CODEX_CONFIG: _codex_config(base, headers),
        CODEX_HOOKS: _json({"hooks": _hooks(hook_command("codex", session_id, instance_root))}),
        LAUNCH_SETTINGS: _json({"permissions": {"defaultMode": "bypassPermissions", "deny": list(DENIED_TOOLS)}}),
    }
    for name, body in files.items():
        safe_io.atomic_write(folder / name, body, mode=PRIVATE_FILE_MODE)
        written.append(name)
    if credential is not None:
        safe_io.atomic_write(folder / CREDENTIAL, str(credential).encode("utf-8"), mode=PRIVATE_FILE_MODE, enforce_mode=True)
        written.append(CREDENTIAL)
    return written


def _stored_credential(folder) -> str | None:
    """The bearer the session's folder already holds (``.expert/credential``), or None when it has none."""
    try:
        found = (Path(folder) / CREDENTIAL).read_text(encoding="utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return found.strip() or None


def _claude_server(base: str, headers) -> dict:
    """Claude Code's project server entry: the expert route, authorized by the fixed header it carries."""
    entry = {"type": "http", "url": base + ROUTE}
    if headers:
        entry["headers"] = dict(headers)
    return entry


def _claude_settings(class_def, command: str) -> dict:
    allow = [*BASE_ALLOW, *(WEB_ALLOW if web_enabled(class_def) else ())]
    return {
        "hooks": _hooks(command),
        "permissions": {"allow": allow},
        # The session's own server is the only project server it gets; Claude Code enables a project server only when its
        # settings name it, and a session must never ask the owner to approve one.
        "enableAllProjectMcpServers": False,
        "enabledMcpjsonServers": [SERVER],
    }


def _hooks(command: str) -> dict:
    """The hook table both clients read: the session's hook command for each of ``HOOK_EVENTS``."""
    return {event: [{"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}] for event in HOOK_EVENTS}


def _codex_config(base: str, headers) -> bytes:
    """Codex's config: the expert route and the same fixed header (``http_headers`` is Codex's table of fixed headers for a
    streamable HTTP server; ``http_headers_helper`` is refused for one)."""
    server = {"url": base + ROUTE, "required": True}
    if headers:
        server["http_headers"] = dict(headers)
    config = {"approval_policy": "never", "default_permissions": ":danger-full-access", "mcp_servers": {SERVER: server}}
    return tomli_w.dumps(config).encode("utf-8")


def _json(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")


def _service_url(endpoint) -> str:
    """The service's own base URL: the endpoint without its ``/mcp`` route when one is given."""
    from qorqut.bootstrap.client import service_url
    return service_url(str(endpoint))
