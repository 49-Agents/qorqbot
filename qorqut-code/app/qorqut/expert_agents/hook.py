from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from qorqut.bootstrap.owner_rules import held_preferences, preferences_hash, preferences_notice
from qorqut.managed_runtime import state as layout

from .classes import LOADED_CLASSES, MESSAGE_HOOK
from .common import attempt, parsed, words
from .prepare import PREFERENCES_FILE, RULES_SNAPSHOT, SKILL_FILE, SKILL_FOLDERS, SKILL_NAME, fill_message_hook
from .store import INDEX_FILE, WORK_DIRECTORY

EVENT = "UserPromptSubmit"
START = "SessionStart"
MAX_INPUT = 4 * 1024 * 1024
INDEX_LIMIT = 8 * 1024 * 1024
MESSAGE_HOOK_LIMIT = 256 * 1024
RULES_LIMIT = 256 * 1024
NOTICE_LIMIT = 400
# Claude Code shows the model only the start of a longer hook output (``bootstrap/claude_session.py``).
HOOK_LIMIT = 9_500
PREFERENCES_LIMIT = 64 * 1024
RULE_HASH = re.compile(r"sha256:[0-9a-f]{64}")
# What each conversation of the folder was last told, one file per conversation id.
DELIVERED_DIRECTORY = ".expert/owner-rules-delivered"


def text(hook, session_id: str, instance_root) -> str:
    if not isinstance(hook, dict) or hook.get("hook_event_name") != EVENT:
        return ""
    root = _root(instance_root)
    row = _row(root, session_id)
    class_id = str(row.get("class") or "")
    if not _plain(class_id):
        return ""
    path = root / LOADED_CLASSES / class_id / MESSAGE_HOOK
    found = attempt("", lambda: path.read_text(encoding="utf-8") if path.stat().st_size <= MESSAGE_HOOK_LIMIT else "")
    return fill_message_hook(found, named=bool(str(row.get("name") or "").strip())).strip() if found.strip() else ""


def answer(hook, session_id: str, instance_root) -> dict:
    return _reply(hook, session_id, instance_root)[0]


def _reply(hook, session_id, instance_root, runtime="claude-code"):
    """``(answer, record)``: the answer, and the call that records its notice as delivered once the answer is out."""
    message = attempt("", text, hook, session_id, instance_root)
    line, record = attempt(("", None), owner_rules, hook, session_id, instance_root,
                           room=HOOK_LIMIT - (len(message) + 2 if message else 0), runtime=runtime)
    context = "\n\n".join(filter(None, (message, line)))
    if not context:
        return {}, record
    return {"hookSpecificOutput": {"hookEventName": hook["hook_event_name"], "additionalContext": context}}, record


def owner_rules(hook, session_id: str, instance_root, *, room: int = HOOK_LIMIT, runtime: str = "claude-code"):
    """What this event says of the owner's preferences and the call that records it as given (None when the record stands).

    Skills: a conversation's first start lists those that have preferences. A resume or a compaction that finds a change
    says so; any other start only lists, and so leaves a change for the next message to tell. A message says what changed.
    General preferences: they are given when what the conversation holds (``held_preferences``) is not the current text."""
    nothing = "", None
    event = hook.get("hook_event_name") if isinstance(hook, dict) else None
    if event not in (START, EVENT):
        return nothing
    conversation = words(hook.get("session_id"))
    if conversation is None:
        return nothing
    root = _root(instance_root)
    row = _row(root, session_id)
    names = [str(row.get(field) or "") for field in ("class", "id")]
    if not all(map(_plain, names)):
        return nothing
    folder = root.joinpath(WORK_DIRECTORY, *names)
    snapshot = _delivery(folder / RULES_SNAPSHOT)
    if snapshot is None:
        return nothing
    current, preferences = snapshot
    record = folder / DELIVERED_DIRECTORY / (hashlib.sha256(conversation.encode()).hexdigest() + ".json")
    previous, told = _delivery(record) or (None, None)
    differs = previous != current
    start = event == START
    if start and (previous is None or not differs or hook.get("source") not in ("resume", "compact")):
        line, delivered = notice(current, start=True), previous is None
    else:
        before = previous or {}
        changed = [name for name in before.keys() | current.keys() if before.get(name) != current.get(name)
                   and (folder / SKILL_FOLDERS[0] / name / SKILL_FILE).is_file()]
        line, delivered = notice(changed, start=False), differs
    rules = current if delivered else previous
    general, holds = "", told
    if preferences is not None:
        holds = held_preferences(folder, told, preferences, at_start=start, resumed=hook.get("source") == "resume",
                                 codex_compaction=runtime == "codex" and hook.get("source") == "compact")
        if holds != preferences:
            path = folder / PREFERENCES_FILE
            body = _preferences_text(path)
            if body is not None and preferences_hash(body) != preferences:
                body = None    # written again since the snapshot: name the file, which holds the newer text
            general = preferences_notice(body, str(path), limit=room - (len(line) + 2 if line else 0))
            if general:
                holds = preferences

    def save():
        layout.private_directory(record.parent)
        layout.write_json_private(record, {"rules": rules, **({"preferences": holds} if holds else {})})

    return "\n\n".join(filter(None, (line, general))), save if delivered or holds != told else None


def notice(names, *, start: bool) -> str:
    names = sorted(names)
    before, after = (("Preferences apply in these skills: ", ". Open the skill before working in its area.") if start else
                     ("Preferences changed in: ", ". Open that skill again before acting in its area."))
    for left in range(len(names) + 1 if names else 0):
        shown = names[:len(names) - left] + ([f"+{left} more"] if left else [])
        line = before + ", ".join(shown) + after
        if len(line) <= NOTICE_LIMIT:
            return line
    return ""


def run(stream=sys.stdin, *, session_id: str, instance_root, out=sys.stdout, runtime: str = "claude-code") -> int:
    """Always 0: a hook that cannot work answers {} and never holds the owner's message."""
    try:
        raw = stream.read(MAX_INPUT + 1)
        hook = json.loads(raw) if len(raw) <= MAX_INPUT else None
    except (OSError, ValueError, RecursionError):
        hook = None
    body, record = _reply(hook, session_id, instance_root, runtime)
    out.write(json.dumps(body, separators=(",", ":")) + "\n")
    out.flush()
    if record is not None:
        attempt(None, record)    # an unrecorded notice is told once more
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Expert session message hook")
    parser.add_argument("--session", required=True)
    parser.add_argument("--instance-root", required=True, type=Path)
    parser.add_argument("--runtime", default="claude-code")    # the client, named by the Codex hook
    options = parser.parse_args(argv)
    return run(sys.stdin, session_id=options.session, instance_root=options.instance_root, runtime=options.runtime)


def _root(instance_root):
    return Path(instance_root) / "operations" / "expert-agents"


def _row(root, session_id):
    path = root / INDEX_FILE
    data = attempt(None, layout.read_private, path, INDEX_LIMIT) or attempt(b"", path.read_bytes)
    rows = parsed(data).get("sessions") if len(data) <= INDEX_LIMIT else None
    return next((row for row in (rows if isinstance(rows, list) else ())
                 if isinstance(row, dict) and row.get("id") == session_id), {})


def _plain(name: str):
    """One folder's own name, safe to join to a path."""
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".")


def _delivery(path):
    """``({skill name: rule hash}, general preferences hash or None)`` of a private record, its bad entries left out; None
    when there is no usable record."""
    value = parsed(attempt(b"", layout.read_private, path, RULES_LIMIT))
    rules, preferences = value.get("rules"), value.get("preferences")
    if not isinstance(rules, dict):
        return None
    return ({name: digest for name, digest in rules.items() if SKILL_NAME.fullmatch(name)
             and isinstance(digest, str) and RULE_HASH.fullmatch(digest)},
            preferences if isinstance(preferences, str) and RULE_HASH.fullmatch(preferences) else None)


def _preferences_text(path):
    """The general preferences the folder holds, or None when they cannot be read or are too long to matter here."""
    try:
        return layout.read_private(path, PREFERENCES_LIMIT).decode("utf-8")
    except (OSError, ValueError):
        return None


if __name__ == "__main__":
    raise SystemExit(main())
