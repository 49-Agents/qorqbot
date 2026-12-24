"""The hook of one expert session: the class's message text and naming prompt.

The client runs this with the hook JSON on stdin. For ``UserPromptSubmit`` the answer is the class's ``message-hook.md`` as
``additionalContext``, plus the line that asks the model to name the session while the session has no name. The conversation
itself is not touched here: every conversation started in the folder or below it is recorded by ``recording.py`` as it grows,
however it was started (the Expert chat, a terminal, the Claude app) and whether its turn ended or not. Nothing else is read:
the session's row from ``index.json`` and the class's ``message-hook.md``; no network, no credential, no transcript. Any fault
answers with nothing, so a hook that cannot work never holds or blocks the owner's message.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from qorqut.managed_runtime import state as layout

from . import prepare as prepare_module

EVENT = "UserPromptSubmit"
INDEX_FILE = "index.json"
CLASSES_DIRECTORY = "loaded-classes"
MESSAGE_HOOK = "message-hook.md"
INDEX_LIMIT = 8 * 1024 * 1024
MESSAGE_HOOK_LIMIT = 256 * 1024
MAX_INPUT = 4 * 1024 * 1024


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
    try:
        found = text(hook, session_id, instance_root)
    except Exception:  # noqa: BLE001 - a hook that cannot read its files must not hold the message
        return {}
    if not found:
        return {}
    return {"hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": found}}


def run(stream=sys.stdin, *, session_id: str, instance_root, out=sys.stdout) -> int:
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
    out.write(json.dumps(answer(hook, session_id, instance_root), separators=(",", ":")) + "\n")
    out.flush()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Expert session message hook")
    parser.add_argument("--session", required=True)
    parser.add_argument("--instance-root", required=True, type=Path)
    arguments = parser.parse_args(argv)
    return run(sys.stdin, session_id=arguments.session, instance_root=arguments.instance_root)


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


def _message_hook(root: Path, class_id) -> str:
    name = str(class_id or "")
    if not name or "/" in name or "\\" in name or name.startswith("."):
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
