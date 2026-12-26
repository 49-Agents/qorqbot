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
from qorqut_system import private_files, programs

from .common import attempt, listing, parsed, with_name, words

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
NAMING_LINE = "Also give this session a short name in SESSION.md."

SERVER = "qorqbot"
AGENTS_FILE = "AGENTS.md"
CLAUDE_FILE = "CLAUDE.md"
MCP_FILE = ".mcp.json"
CLAUDE_SETTINGS = ".claude/settings.local.json"
CODEX_CONFIG = ".codex/config.toml"
CODEX_HOOKS = ".codex/hooks.json"
CREDENTIAL = ".expert/credential"
LAUNCH_SETTINGS = ".expert/launch-settings.json"
SKILL_FOLDERS = (".claude/skills", ".agents/skills")
SKILL_FILE = "SKILL.md"
SKILLS_RECORD = ".expert/skills.json"
RULES_SNAPSHOT = ".expert/owner-rules.json"
PREFERENCES_FILE = ".expert/preferences.md"
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SKILL_DESCRIPTION_MOST = 600
HOOK_TIMEOUT = 30
# Passed as ``extension_skills`` when the groups' skills could not be read: what earlier writes left stays.
UNREAD = object()
BLOCK = re.compile(r"\{[^\n{}]*\}")


def fill_instructions(text: str, work_folder, missing=(), startup="", preferences=None) -> str:
    note = missing_note(missing)
    filled = _fill(str(text or "").replace("{work folder}", str(work_folder)), "missing tools note", note)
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
    return _fill(str(text or ""), "only while the session has no name", "" if named else NAMING_LINE)


def missing_note(names) -> str:
    listed = sorted({str(name).strip() for name in names or ()} - {""})
    return ("This class names tools that this installation does not have: " + ", ".join(listed)
            + ". You do not have them.") if listed else ""


def _fill(text: str, topic: str, wording: str):
    """Replaces the first ``{...}`` line about ``topic``, or appends. An empty ``wording`` takes the line out, and one
    blank line beside it."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        block = line.strip()
        if topic in block and BLOCK.fullmatch(block):
            if wording:
                lines[index] = line.replace(block, wording)
            else:
                del lines[index]
                beside = next((at for at in (index, index - 1) if 0 <= at < len(lines) and not lines[at].strip()), None)
                if beside is not None:
                    del lines[beside]
            return "".join(lines)
    return text.rstrip("\n") + "\n\n" + wording + "\n" if wording else text


def hook_program(session_id: str, instance_root, client: str = "claude-code") -> list:
    arguments = ["qorqut.expert_agents.hook", "--session", str(session_id), "--instance-root", str(instance_root)]
    if client == "codex":
        arguments += ["--runtime", client]    # after a compaction Codex lacks what Claude Code reads anew (``hook.py``)

    def helper():
        from qorqut.installation import helper_launcher
        return helper_launcher()

    stable = words(attempt(None, helper))
    if stable and os.path.isfile(stable):
        return [stable, *arguments]
    return [str(Path(sys.executable)), "-I", "-m", *arguments]


def hook_command(client: str, session_id: str, instance_root) -> str:
    """``client`` is ``claude-code`` or ``codex``; quoted for the shell that client runs a hook through."""
    return programs.hook_command(client, hook_program(session_id, instance_root, client))


def web_enabled(class_def) -> bool:
    return str(getattr(getattr(class_def, "tools", None), "web", "none")) == "full"


def prepare(work_folder, class_def, *, endpoint: str, session_id: str, instance_root,
            credential: str | None = None, missing=(), startup: str = "", extension_skills=None) -> list:
    """Answers the names written. Without a ``credential`` the one the folder holds stays in use; ``extension_skills`` is
    ``access.group_skills``'s answer, or ``UNREAD``. The general preferences come with it (``service.build``); without a
    read of them the folder keeps those it holds."""
    from qorqut.bootstrap.client import service_url

    folder, url = Path(work_folder), service_url(str(endpoint)) + "/mcp/expert"
    bearer = (attempt("", (folder / CREDENTIAL).read_text, encoding="utf-8").strip() if credential is None
              else str(credential))
    claude, codex = {"type": "http", "url": url}, {"url": url, "required": True}
    if bearer:
        claude["headers"] = codex["http_headers"] = {"Authorization": "Bearer " + bearer}

    def hooks(client):
        command = {"type": "command", "command": hook_command(client, session_id, instance_root), "timeout": HOOK_TIMEOUT}
        return {event: [{"hooks": [command]}] for event in ("SessionStart", "UserPromptSubmit")}

    allowed = ["Read", "Glob", "Grep", "Bash", "Edit", "Write", "mcp__qorqbot__*"]
    if web_enabled(class_def):
        allowed += ["WebSearch", "WebFetch"]
    files = {
        AGENTS_FILE: fill_instructions(getattr(class_def, "instructions", ""), folder, missing, startup,
                                       _preferences(folder, extension_skills)).encode("utf-8"),
        CLAUDE_FILE: b"@AGENTS.md\n",
        MCP_FILE: _json({"mcpServers": {SERVER: claude}}),
        CLAUDE_SETTINGS: _json({"hooks": hooks("claude-code"), "permissions": {"allow": allowed},
                                "enableAllProjectMcpServers": False, "enabledMcpjsonServers": [SERVER]}),
        CODEX_CONFIG: codex_config(mcp_servers={SERVER: codex}),
        CODEX_HOOKS: _json({"hooks": hooks("codex")}),
        LAUNCH_SETTINGS: launch_settings(),
    }
    for name, body in files.items():
        _write(folder / name, body)
    if credential is not None:
        _write(folder / CREDENTIAL, bearer.encode("utf-8"), enforce_mode=True)
        files[CREDENTIAL] = None
    return [*files, *session_skills(folder, class_def, extension_skills)]


def codex_config(**tables) -> bytes:
    return tomli_w.dumps({"approval_policy": "never", "default_permissions": ":danger-full-access", **tables}).encode("utf-8")


def launch_settings() -> bytes:
    return _json({"permissions": {"defaultMode": "bypassPermissions", "deny": ["AskUserQuestion", "Workflow"]}})


def session_skills(folder, class_def, extension_skills=None) -> list:
    """Answers the files written. Only skills ``SKILLS_RECORD`` names are ever removed, and with ``UNREAD`` none."""
    folder, unread = Path(folder), extension_skills is UNREAD
    given = {} if unread else extension_skills or {}
    own = class_skills(class_def)
    granted = {name: taken for name, files in {**given, **own}.items() if (taken := skill_files(name, files)) is not None}
    earlier = _recorded(folder)
    # First, so that wherever this stops the next write knows every name it may have left; a name somebody else's skill
    # already has is not claimed before the write is done.
    _record(folder, {*earlier, *(name for name in granted if not _present(folder, name))})
    kept = {name for name in earlier if name not in granted and (unread or not _removed(folder, name))}
    written = []
    for name, files in granted.items():
        for relative, body in files.items():
            for directory in SKILL_FOLDERS:
                path = Path(directory, name, relative)
                _write(folder / path, body)
                written.append(path.as_posix())
    _record(folder, kept | set(granted))
    if granted or kept:
        written.append(SKILLS_RECORD)
    if not unread:
        rules = {name: digest for name, digest in getattr(given, "rules", {}).items() if name in granted and name not in own}
        # After the skill files, so a notice never names a text its file does not hold yet.
        read = getattr(extension_skills, "preferences", None)    # ``given`` drops it from an answer without skills
        if read is not None:
            _write(folder / PREFERENCES_FILE, read.encode("utf-8"), enforce_mode=True)
            written.append(PREFERENCES_FILE)
        held = _preferences(folder, extension_skills)
        snapshot = {"rules": rules, **({} if held is None else {"preferences": preferences_hash(held)})}
        _write(folder / RULES_SNAPSHOT, _json(snapshot), enforce_mode=True)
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
    """The files as both clients take them: ``SKILL.md`` names the skill's folder. None for a skill they would refuse."""
    if not isinstance(name, str) or not SKILL_NAME.fullmatch(name) or not isinstance(files, Mapping):
        return None
    kept = {path: body for path, body in files.items() if isinstance(body, bytes) and words(path) and "\\" not in path
            and not {"", ".", ".."} & set(path.split("/"))}
    try:
        text = kept.get(SKILL_FILE, b"").decode("utf-8")
    except UnicodeDecodeError:
        return None
    fields, problem = split_frontmatter(text)
    if problem is not None or not isinstance(fields, dict):
        return None
    description = fields.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > SKILL_DESCRIPTION_MOST:
        return None
    named = text if fields.get("name") == name else with_name(text, name)
    return None if named is None else {**kept, SKILL_FILE: named.encode("utf-8")}


def class_skills(class_def) -> dict:
    root, found = getattr(class_def, "skills_dir", None), {}
    for folder in () if root is None else listing(Path(root)):
        if folder.is_symlink() or not folder.is_dir() or not SKILL_NAME.fullmatch(folder.name):
            continue
        files = found[folder.name] = {}
        for path in sorted(folder.rglob("*")):
            parts = path.relative_to(folder).parts
            if path.is_symlink() or not path.is_file() or any(part.startswith(".") for part in parts):
                continue
            body = attempt(None, path.read_bytes)
            if body is not None:
                files["/".join(parts)] = body
    return found


def _recorded(folder):
    names = parsed(attempt(b"", (folder / SKILLS_RECORD).read_bytes)).get("skills")
    return tuple(name for name in names or () if isinstance(name, str) and SKILL_NAME.fullmatch(name))


def _record(folder, names):
    if names:
        _write(folder / SKILLS_RECORD, json.dumps({"skills": sorted(names)}).encode("utf-8") + b"\n")
    else:
        (folder / SKILLS_RECORD).unlink(missing_ok=True)


def _removed(folder, name):
    for directory in SKILL_FOLDERS:
        private_files.remove_tree(folder / directory, name, ignore_errors=True)
    return not _present(folder, name)


def _present(folder, name) -> bool:
    return any(os.path.lexists(folder / directory / name) for directory in SKILL_FOLDERS)


def _write(path, body, **options):
    safe_io.atomic_write(path, body, mode=0o600, **options)


def _json(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
