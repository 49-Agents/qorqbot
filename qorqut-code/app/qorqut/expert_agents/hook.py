"""The hook of one expert session: the class's message text, the naming prompt and the notice of the owner's preferences.

The client runs this with the hook JSON on stdin. For ``UserPromptSubmit`` the answer is the class's ``message-hook.md`` as
``additionalContext``, plus the line that asks the model to name the session while the session has no name. The conversation
itself is not touched here: every conversation started in the folder or below it is recorded by ``recording.py`` as it grows,
however it was started (the Expert chat, a terminal, the Claude app) and whether its turn ended or not.

For ``SessionStart`` and ``UserPromptSubmit`` the answer also holds one line about the owner's preferences in the group skills:
at a start the skills that have one, and afterwards those where they changed. It holds the general preferences too when the
conversation does not have the current ones: their text when it is short, else the file to read. The service writes the skill
files and ``.expert/preferences.md`` and then ``.expert/owner-rules.json``; this hook only reads them and the folder's
instruction file, and keeps what each conversation was last told beside them.

Nothing else is read: the session's row from ``index.json``, the class's ``message-hook.md`` and those records; no network,
no credential, no transcript. Any fault answers with nothing, so a hook that cannot work never holds or blocks the owner's
message, and a notice that cannot be made leaves the message text as it is.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from qorqut.bootstrap.owner_rules import held_preferences, preferences_hash, preferences_notice
from qorqut.managed_runtime import state as layout

from . import prepare as prepare_module
from .store import WORK_DIRECTORY

EVENT = "UserPromptSubmit"
START = "SessionStart"
INDEX_FILE = "index.json"
CLASSES_DIRECTORY = "loaded-classes"
MESSAGE_HOOK = "message-hook.md"
INDEX_LIMIT = 8 * 1024 * 1024
MESSAGE_HOOK_LIMIT = 256 * 1024
MAX_INPUT = 4 * 1024 * 1024
RULES_LIMIT = 256 * 1024
NOTICE_LIMIT = 400
# Claude Code shows the model only the start of a longer hook output (``bootstrap/claude_session.py``).
HOOK_LIMIT = 9_500
PREFERENCES_LIMIT = 64 * 1024
RULE_HASH = re.compile(r"sha256:[0-9a-f]{64}")
# What each conversation of the folder was last told, one file per conversation id.
DELIVERED_DIRECTORY = ".expert/owner-rules-delivered"


def text(hook, session_id: str, instance_root) -> str:
    """The text to give the model for this hook event, or ``""`` when there is none (another event, no session, no class)."""
    if not isinstance(hook, dict) or hook.get("hook_event_name") != EVENT:
        return ""
    root = Path(instance_root) / "operations" / "expert-agents"
    row = _row(root, session_id)
    if row is None:
        return ""
    message_hook = _message_hook(root, row.get("class"))
    named = bool(str(row.get("name") or "").strip())
    return prepare_module.fill_message_hook(message_hook, named=named).strip() if message_hook.strip() else ""


def answer(hook, session_id: str, instance_root) -> dict:
    """The hook's own answer: ``additionalContext`` when there is text, an empty object otherwise."""
    return _reply(hook, session_id, instance_root)[0]


def _reply(hook, session_id: str, instance_root, runtime: str = "claude-code"):
    """``(answer, record)``: the answer, and the call that records its notice as delivered once the answer is out."""
    try:
        message = text(hook, session_id, instance_root)
    except Exception:  # noqa: BLE001 - a hook that cannot read its files must not hold the message
        message = ""
    try:
        line, record = owner_rules(hook, session_id, instance_root,
                                   room=HOOK_LIMIT - (len(message) + 2 if message else 0), runtime=runtime)
    except Exception:  # noqa: BLE001 - the notice never costs the message its text
        line, record = "", None
    found = "\n\n".join(part for part in (message, line) if part)
    if not found:
        return {}, record
    return {"hookSpecificOutput": {"hookEventName": hook["hook_event_name"], "additionalContext": found}}, record


def owner_rules(hook, session_id: str, instance_root, *, room: int = HOOK_LIMIT, runtime: str = "claude-code"):
    """What this event says of the owner's preferences and the call that records it as given (None when the record stands).

    Skills: a conversation's first start lists those that have preferences. A resume or a compaction that finds a change
    says so; any other start only lists, and so leaves a change for the next message to tell. A message says what changed.
    General preferences: they are given when what the conversation holds (``held_preferences``) is not the current text."""
    if not isinstance(hook, dict) or hook.get("hook_event_name") not in (START, EVENT):
        return "", None
    conversation = hook.get("session_id")
    if not isinstance(conversation, str) or not conversation:
        return "", None
    root = Path(instance_root) / "operations" / "expert-agents"
    folder = _work_folder(root, _row(root, session_id))
    if folder is None:
        return "", None
    snapshot = _delivery(folder / prepare_module.RULES_SNAPSHOT)
    if snapshot is None:
        return "", None
    current, preferences = snapshot
    record = folder / DELIVERED_DIRECTORY / (hashlib.sha256(conversation.encode()).hexdigest() + ".json")
    previous, told = _delivery(record) or (None, None)
    differs = previous != current
    start = hook["hook_event_name"] == START
    if start and (previous is None or not differs or hook.get("source") not in ("resume", "compact")):
        line, delivered = notice(current, start=True), previous is None
    else:
        line, delivered = notice(_changed(folder, previous or {}, current), start=False), differs
    rules = current if delivered else previous
    text, holds = "", told
    if preferences is not None:
        holds = held_preferences(folder, told, preferences, at_start=start, resumed=hook.get("source") == "resume",
                                 codex_compaction=runtime == "codex" and hook.get("source") == "compact")
        if holds != preferences:
            path = folder / prepare_module.PREFERENCES_FILE
            body = _preferences_text(path)
            if body is not None and preferences_hash(body) != preferences:
                body = None    # written again since the snapshot: name the file, which holds the newer text
            text = preferences_notice(body, str(path), limit=room - (len(line) + 2 if line else 0))
            if text:
                holds = preferences

    def save():
        layout.private_directory(record.parent)
        layout.write_json_private(record, {"rules": rules, **({"preferences": holds} if holds else {})})

    return "\n\n".join(filter(None, (line, text))), save if delivered or holds != told else None


def notice(names, *, start: bool) -> str:
    """One line of at most ``NOTICE_LIMIT`` characters naming the skills, the rest counted; "" for no names."""
    names = sorted(names)
    if not names:
        return ""
    prefix = "Preferences apply in these skills: " if start else "Preferences changed in: "
    suffix = (". Open the skill before working in its area." if start
              else ". Open that skill again before acting in its area.")
    for count in range(len(names), -1, -1):
        listed = names[:count] + ([f"+{len(names) - count} more"] if count < len(names) else [])
        line = prefix + ", ".join(listed) + suffix
        if len(line) <= NOTICE_LIMIT:
            return line
    return ""


def run(stream=sys.stdin, *, session_id: str, instance_root, out=sys.stdout, runtime: str = "claude-code") -> int:
    """Answer one hook invocation: read the hook JSON from ``stream`` and write the answer to ``out``. Always 0."""
    hook = None
    try:
        raw = stream.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("hook input exceeds its limit")
        hook = json.loads(raw)
        if not isinstance(hook, dict):
            raise ValueError("hook input must be an object")
    except (OSError, ValueError):
        hook = None
    body, record = _reply(hook, session_id, instance_root, runtime)
    out.write(json.dumps(body, separators=(",", ":")) + "\n")
    out.flush()
    if record is not None:
        try:
            record()
        except Exception:  # noqa: BLE001 - an unrecorded notice is told once more
            pass
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Expert session message hook")
    parser.add_argument("--session", required=True)
    parser.add_argument("--instance-root", required=True, type=Path)
    parser.add_argument("--runtime", default="claude-code")    # the client, named by the Codex hook
    arguments = parser.parse_args(argv)
    return run(sys.stdin, session_id=arguments.session, instance_root=arguments.instance_root, runtime=arguments.runtime)


# -- what it reads -----------------------------------------------------------------------------------------------------

def _row(root: Path, session_id: str):
    index = _index(root)
    sessions = index.get("sessions") if isinstance(index, dict) else None
    if not isinstance(sessions, list):
        return None
    for row in sessions:
        if isinstance(row, dict) and row.get("id") == session_id:
            return row
    return None


def _index(root: Path):
    path = root / INDEX_FILE
    try:
        data = layout.read_private(path, INDEX_LIMIT)
    except (OSError, ValueError):
        try:
            data = path.read_bytes()[: INDEX_LIMIT + 1]
        except OSError:
            return None
        if len(data) > INDEX_LIMIT:
            return None
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _plain(name: str) -> bool:
    """Whether ``name`` is one folder's own name."""
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".")


def _work_folder(root: Path, row):
    """The session's prepared work folder, or None when its row names none."""
    name, session = str((row or {}).get("class") or ""), str((row or {}).get("id") or "")
    return root / WORK_DIRECTORY / name / session if _plain(name) and _plain(session) else None


def _delivery(path: Path):
    """``({skill name: rule hash}, general preferences hash or None)`` of a private record, its bad entries left out; None
    when there is no usable record."""
    try:
        value = json.loads(layout.read_private(path, RULES_LIMIT))
    except (OSError, ValueError, RecursionError):
        return None
    rules = value.get("rules") if isinstance(value, dict) else None
    if not isinstance(rules, dict):
        return None
    preferences = value.get("preferences")
    return ({name: digest for name, digest in rules.items()
             if prepare_module.SKILL_NAME.fullmatch(name) and isinstance(digest, str) and RULE_HASH.fullmatch(digest)},
            preferences if isinstance(preferences, str) and RULE_HASH.fullmatch(preferences) else None)


def _preferences_text(path: Path):
    """The general preferences the folder holds, or None when they cannot be read or are too long to matter here."""
    try:
        return layout.read_private(path, PREFERENCES_LIMIT).decode("utf-8")
    except (OSError, ValueError):
        return None


def _changed(folder: Path, previous: dict, current: dict) -> list:
    """The skills whose preferences differ and that the folder still holds: one no longer granted is not one to open."""
    return [name for name in previous.keys() | current.keys()
            if previous.get(name) != current.get(name)
            and (folder / prepare_module.SKILL_FOLDERS[0] / name / prepare_module.SKILL_FILE).is_file()]


def _message_hook(root: Path, class_id) -> str:
    name = str(class_id or "")
    if not _plain(name):
        return ""
    path = root / CLASSES_DIRECTORY / name / MESSAGE_HOOK
    try:
        if path.stat().st_size > MESSAGE_HOOK_LIMIT:
            return ""
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


if __name__ == "__main__":
    raise SystemExit(main())
