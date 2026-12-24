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
class's message text to the model, and at a start or with a message it says which skills' preferences apply or changed. Any
client started in the folder reads these files, so a session the owner starts there from a terminal gets it too. The
conversations themselves are kept by ``recording.py``, not by a hook.

Words in braces in a class's files are filled in here: ``{work folder}`` is the session's own folder, a ``{...}`` block that
begins "missing tools note" holds the tools the class names and this installation does not have, and one that begins "only
while the session has no name" holds the line that asks the model to name the session. The startup context block the runtime
asks for is not a brace word: it is appended after the filled instructions, one blank line below them.

The skills the class's groups hold reach the session the same way, in ``.claude/skills/<name>/`` for Claude Code and
``.agents/skills/<name>/`` for Codex, and so do the skills of the class's own ``skills/`` folder, which nothing delivered
until now. A skill is written with front matter both clients read (a ``name`` equal to its folder, and a description); one
that has none is not written at all. ``.expert/skills.json`` records the names written, already before the first file is
written or removed, so a skill no longer granted is removed at the next open, also after a write that was cut off, while a
skill the owner or the session put there itself is never touched.
The owner's general preferences are a section of the instruction file, and ``.expert/preferences.md`` holds them as they
are now, for a conversation whose instruction file was written before a change. ``.expert/owner-rules.json`` records their
hash and that of the preferences in each group skill, for the hook's notice. It is written after those files, so a notice
never names a text its file does not hold yet.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import sys

import tomli_w

from qorqut.bootstrap.owner_rules import preferences_hash
from qorqut_agentic.util import split_frontmatter
from qorqut_operations.storage import safe_io
from qorqut_system import programs as _programs
from qorqut_system import private_files

WORK_FOLDER = "{work folder}"
# Every class gets this line: a link written this way is the one the Expert chat opens in the work-folder viewer beside it.
FILE_LINKS = ("When a reply is about a file in your work folder that the owner should look at (a document, page or sheet you "
              "made or changed), link it as [short name](</absolute/path/to/the/file>), one link per file; the owner clicks it to "
              "see the file beside the chat.")
EXPERT_MESSAGING = ("You may message Ordubashy with agents_message_send only when the owner asks you to in this conversation, "
                    "never on your own initiative. Ordubashy's messages arrive directly in the named session "
                    "only after the owner approves them.")
# The core working rules every other agent has in its start file (assets/working-rules.md), as an Expert follows them: it
# asks the owner in its own conversation.
WORKING_RULES = ("Before anything is paid or a card is entered, the owner says here whether to pay and with which card. Ask "
                 "every time: an answer for one payment does not cover the next. Do the work's own steps yourself, including "
                 "uploads, clicks and human checks, and ask only when you are stuck. Before saying a document or an answer is "
                 "missing, look everywhere it could have landed, as far as your tools reach.")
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
# The skills both clients discover in the work folder, one folder per skill, and the record of the ones written here.
SKILL_FOLDERS = (".claude/skills", ".agents/skills")
SKILL_FILE = "SKILL.md"
SKILLS_RECORD = ".expert/skills.json"
RULES_SNAPSHOT = ".expert/owner-rules.json"
PREFERENCES_FILE = ".expert/preferences.md"
# A skill's folder name, which its front matter's ``name`` must equal for both clients.
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SKILL_DESCRIPTION_MOST = 600
HOOK_TIMEOUT = 30
# The client events the session's hook runs for: a start of the conversation and the owner's message.
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit")
HOOK_MODULE = "qorqut.expert_agents.hook"
BASE_ALLOW = ("Read", "Glob", "Grep", "Bash", "Edit", "Write", "mcp__qorqbot__*")
WEB_ALLOW = ("WebSearch", "WebFetch")
DENIED_TOOLS = ("AskUserQuestion", "Workflow")
PRIVATE_FILE_MODE = 0o600
# Passed as ``extension_skills`` when the groups' skills could not be read: what earlier writes left stays.
UNREAD = object()
BLOCK = re.compile(r"^\{[^\n{}]*\}[ \t]*$")


# -- the class's own text, filled in -----------------------------------------------------------------------------------

def fill_instructions(text: str, work_folder, missing=(), startup="", preferences=None) -> str:
    """The class's instruction text with its work folder, the note that lists missing tools, the owner's general preferences
    when there are any and, last, the startup context block when there is one."""
    filled = str(text or "").replace(WORK_FOLDER, str(work_folder))
    note = missing_note(missing)
    filled, found = _replace_block(filled, MISSING_NOTE, note)
    if note and not found:
        filled = filled.rstrip("\n") + "\n\n" + note + "\n"
    prefix = filled.rstrip("\n")
    filled = (prefix + "\n\n" if prefix else "") + "\n\n".join((WORKING_RULES, FILE_LINKS, EXPERT_MESSAGING)) + "\n"
    if preferences:
        # Instructions, so before the startup block, which is evidence; the line under the heading is what the hook reads.
        filled += (f"\n# Preferences\n[source=user-preferences/preferences; hash={preferences_hash(preferences)}]\n"
                   f"{preferences.strip()}\n")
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

def hook_program(session_id: str, instance_root, client: str = "claude-code") -> list:
    """The program a prompt hook runs: this package's hook module for one session, through the installation's stable helper
    when it has one, else through this service's own interpreter (``-I``, as ``bootstrap/preparation.py`` starts its helpers)."""
    arguments = [HOOK_MODULE, "--session", str(session_id), "--instance-root", str(instance_root)]
    if client == "codex":
        arguments += ["--runtime", client]    # after a compaction Codex lacks what Claude Code reads anew (``hook.py``)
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
    return _programs.hook_command(client, hook_program(session_id, instance_root, client))


def web_enabled(class_def) -> bool:
    """Whether this class's own web search and page reading are allowed (``tools.web: full``)."""
    return str(getattr(getattr(class_def, "tools", None), "web", "none")) == "full"


def prepare(work_folder, class_def, *, endpoint: str, session_id: str, instance_root,
            credential: str | None = None, missing=(), startup: str = "", extension_skills=None) -> list:
    """Write the session's client files into ``work_folder`` and return the names written.

    ``credential`` is the bearer the MCP route accepts for this session; when it is None the bearer the folder's own private
    file already holds is used (an open of a session whose host already runs must not revoke the one that client is using).
    That value is written into both client entries as a fixed ``Authorization`` header. ``missing`` names the tools the class
    names and this installation does not have, ``startup`` is the startup context block appended after the instructions, and
    ``extension_skills`` is what the extensions of the class's groups give it (``expert_agents.access.group_skills``), by
    skill name, which reaches the client beside the class's own ``skills/`` folder; ``UNREAD`` when it could not be read.
    The general preferences come with it (``service.build``); without a read of them the folder keeps those it holds.
    """
    folder = Path(work_folder)
    base = _service_url(endpoint)
    bearer = str(credential) if credential is not None else _stored_credential(folder)
    headers = {"Authorization": "Bearer " + bearer} if bearer else None
    written = []
    files = {
        AGENTS_FILE: fill_instructions(getattr(class_def, "instructions", ""), folder, missing, startup,
                                       _preferences(folder, extension_skills)).encode("utf-8"),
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
    written.extend(session_skills(folder, class_def, extension_skills))
    return written


# -- the skills --------------------------------------------------------------------------------------------------------

def session_skills(folder, class_def, extension_skills=None) -> list:
    """Write the skills this class's session is given into the folder's two client folders, and answer the files written.

    What the class's groups give comes first, so a skill of the class's own ``skills/`` folder of the same name wins. A
    skill written at an earlier open and no longer granted is removed; only a name this file wrote is ever removed
    (``.expert/skills.json``), so a skill the owner or the session put there itself is left alone. With ``UNREAD`` the
    grant is not known, so nothing is removed and the earlier names stay recorded."""
    folder = Path(folder)
    unread = extension_skills is UNREAD
    given = {} if unread else extension_skills or {}
    own = class_skills(class_def)
    granted = {}
    for name, files in {**given, **own}.items():
        taken = skill_files(name, files)
        if taken is not None:
            granted[name] = taken
    earlier = _delivered(folder)
    # First, so that wherever this stops the next write knows every name it may have left. A name somebody else's skill
    # already has is not claimed before the write is done.
    _record(folder, {*earlier, *(name for name in granted if not _present(folder, name))})
    kept = {name for name in earlier if name not in granted and (unread or not _remove_skill(folder, name))}
    written = []
    for name, files in granted.items():
        for relative, body in files.items():
            for directory in SKILL_FOLDERS:
                path = Path(directory, name, relative)
                safe_io.atomic_write(folder / path, body, mode=PRIVATE_FILE_MODE)
                written.append(path.as_posix())
    _record(folder, kept | set(granted))
    if granted or kept:
        written.append(SKILLS_RECORD)
    if not unread:
        rules = {name: digest for name, digest in getattr(given, "rules", {}).items()
                 if name in granted and name not in own}
        read = getattr(extension_skills, "preferences", None)    # ``given`` drops it from an answer without skills
        if read is not None:    # before the snapshot, like the skill files
            safe_io.atomic_write(folder / PREFERENCES_FILE, read.encode("utf-8"), mode=PRIVATE_FILE_MODE, enforce_mode=True)
            written.append(PREFERENCES_FILE)
        held = _preferences(folder, extension_skills)
        snapshot = {"rules": rules, **({} if held is None else {"preferences": preferences_hash(held)})}
        safe_io.atomic_write(folder / RULES_SNAPSHOT, _json(snapshot), mode=PRIVATE_FILE_MODE, enforce_mode=True)
        written.append(RULES_SNAPSHOT)
    return written


def _preferences(folder, given) -> str | None:
    """The general preferences ``given`` was read with; without a read of them, those the folder already holds."""
    read = getattr(given, "preferences", None)
    if read is not None:
        return read
    try:
        return (Path(folder) / PREFERENCES_FILE).read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def skill_files(name, files) -> dict | None:
    """One skill's files as both clients take them, or None when this is no skill they would read.

    ``SKILL.md`` keeps its own text and its description, with the front matter naming the folder the skill is written to:
    both clients refuse a skill whose name is not its folder's, and an extension's package names its skills
    ``qorqut-plugin-<id>`` for the agent route. A skill with no front matter block, no description, or a file whose path
    would leave its folder is not written at all."""
    if not isinstance(name, str) or not SKILL_NAME.fullmatch(name) or not isinstance(files, Mapping):
        return None
    kept = {path: body for path, body in files.items() if _inside_skill(path) and isinstance(body, bytes)}
    try:
        text = kept[SKILL_FILE].decode("utf-8") if isinstance(kept.get(SKILL_FILE), bytes) else None
    except UnicodeDecodeError:
        return None
    named = _named_skill(text, name) if text is not None else None
    if named is None:
        return None
    return {**kept, SKILL_FILE: named.encode("utf-8")}


def class_skills(class_def) -> dict:
    """The class's own ``skills/`` folder: one entry per skill folder there, by folder name, with the files below it.

    A skill folder or a file that is a link, and a hidden file, is left out: the class's folder is the owner's own."""
    root = getattr(class_def, "skills_dir", None)
    if root is None:
        return {}
    found = {}
    for folder in _skill_folders(Path(root)):
        files = {}
        for path in sorted(folder.rglob("*")):
            parts = path.relative_to(folder).parts
            if path.is_symlink() or not path.is_file() or any(part.startswith(".") for part in parts):
                continue
            try:
                files["/".join(parts)] = path.read_bytes()
            except OSError:
                continue
        found[folder.name] = files
    return found


def _named_skill(text: str, name: str):
    """The skill's text with its front matter naming ``name``; None when it has no front matter block or no description."""
    fields, problem = split_frontmatter(text)
    if problem is not None or not isinstance(fields, dict):
        return None
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > SKILL_DESCRIPTION_MOST:
        return None
    if fields.get("name") == name:
        return text
    lines = text.splitlines(keepends=True)
    closing = next((index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") in ("---", "...")), None)
    if closing is None:
        return None
    value = "name: " + json.dumps(name, ensure_ascii=False)
    for index in range(1, closing):
        if lines[index].startswith("name:"):
            lines[index] = value + ("\n" if lines[index].endswith("\n") else "")
            return "".join(lines)
    lines.insert(closing, value + "\n")
    return "".join(lines)


def _skill_folders(root: Path) -> list:
    """The skill folders of a class's own ``skills/``: real folders, in name order, named as a skill folder is."""
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return []
    return [entry for entry in entries
            if not entry.is_symlink() and entry.is_dir() and SKILL_NAME.fullmatch(entry.name)]


def _inside_skill(path) -> bool:
    """Whether ``path`` is a plain relative path below a skill's folder."""
    return (isinstance(path, str) and bool(path) and "\\" not in path and not path.startswith("/")
            and all(part not in ("", ".", "..") for part in path.split("/")))


def _delivered(folder) -> tuple:
    """The skill names written at an earlier open, as ``.expert/skills.json`` records them."""
    try:
        document = json.loads((Path(folder) / SKILLS_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    names = document.get("skills") if isinstance(document, dict) else None
    return tuple(name for name in names or () if isinstance(name, str) and SKILL_NAME.fullmatch(name))


def _record(folder, names) -> None:
    """Keep ``names`` in ``.expert/skills.json``; no names, no file."""
    if not names:
        (folder / SKILLS_RECORD).unlink(missing_ok=True)
        return
    record = json.dumps({"skills": sorted(names)}, sort_keys=True).encode("utf-8") + b"\n"
    safe_io.atomic_write(folder / SKILLS_RECORD, record, mode=PRIVATE_FILE_MODE)


def _remove_skill(folder, name) -> bool:
    """Remove one skill's folder from both client folders, and nothing outside them; False when some of it is still
    there."""
    for directory in SKILL_FOLDERS:
        private_files.remove_tree(Path(folder) / directory, name, ignore_errors=True)
    return not _present(folder, name)


def _present(folder, name) -> bool:
    """Whether either client folder holds something under this skill name."""
    return any(os.path.lexists(Path(folder) / directory / name) for directory in SKILL_FOLDERS)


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
