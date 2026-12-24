"""The hook of one expert session: the class's message text with each owner message, and a copy of the conversation.

The client runs this with the hook JSON on stdin. For ``UserPromptSubmit`` the answer is the class's ``message-hook.md`` as
``additionalContext``, plus approved messages for its class and the line that asks the model to name the session while the session has no name. For ``Stop`` and
``SessionEnd`` the client's own transcript file is copied into the session's work folder as ``transcripts/<its file name>``,
so every conversation held in that folder is kept there, whichever client ran it and however it was started (the Expert
chat or a terminal). Nothing else is read: the session's row from ``index.json``, the class folder and the transcript the
client names, and the class's approved message files; no network, no credential. Any fault answers with nothing, so a hook that cannot work never holds or blocks
the owner's message or the end of a turn.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

from qorqut.managed_runtime import state as layout
from qorqut_system import locks, private_files

from . import prepare as prepare_module

EVENT = "UserPromptSubmit"
# The events at which the conversation is copied: the end of each turn, and the end of the session.
KEEP_EVENTS = frozenset({"Stop", "SessionEnd"})
WORK_DIRECTORY = "work"
TRANSCRIPTS = "transcripts"
TRANSCRIPT_LIMIT = 1 << 30
UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
SESSION_ID = re.compile(UUID)
PRIVATE_FILE_MODE = 0o600
PRIVATE_FOLDER_MODE = 0o700
INDEX_FILE = "index.json"
CLASSES_DIRECTORY = "loaded-classes"
MESSAGE_HOOK = "message-hook.md"
INDEX_LIMIT = 8 * 1024 * 1024
MESSAGE_HOOK_LIMIT = 256 * 1024
APPROVED_MESSAGE_LIMIT = 128 * 1024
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
    base = prepare_module.fill_message_hook(message_hook, named=named).strip() if message_hook.strip() else ""
    messages = _deliver_messages(root, row.get("class"), session_id)
    return "\n\n".join(part for part in (base, *messages) if part)


def _deliver_messages(root: Path, class_id, session_id: str) -> list[str]:
    """Move each private pending message once before including it in this owner's prompt."""
    if (not isinstance(class_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", class_id)
            or not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session_id)):
        return []
    pending = root / "messages" / class_id
    if not pending.is_dir() or pending.is_symlink():
        return []
    try:
        delivered = layout.private_directory(pending / "delivered")
        with locks.lock(pending, "delivery.lock"):
            return _move_messages(pending, delivered, session_id)
    except (OSError, ValueError):
        return []


def _move_messages(pending, delivered, session_id):
    found = []
    for path in sorted(pending.glob("*.json")):
        try:
            data = json.loads(layout.read_private(path, APPROVED_MESSAGE_LIMIT))
            message = data.get("message") if isinstance(data, dict) else None
            if not isinstance(message, str) or not message.strip():
                continue
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            destination = delivered / f"{path.stem}.{session_id}.{stamp}.json"
            os.rename(path, destination)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        found.append("Message from Ordubashy, approved by the owner:\n" + message)
    return found


def answer(hook, session_id: str, instance_root) -> dict:
    """The hook's own answer: ``additionalContext`` when there is text, an empty object otherwise. At the end of a turn or
    of the session the conversation is copied first; that answer is always the empty object."""
    if isinstance(hook, dict) and hook.get("hook_event_name") in KEEP_EVENTS:
        try:
            keep_transcript(hook, session_id, instance_root)
        except Exception:  # noqa: BLE001 - a copy that cannot be made must not hold the end of a turn
            pass
        return {}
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


def keep_transcript(hook, session_id: str, instance_root):
    """Copy the client's transcript into the session's work folder as ``transcripts/<its file name>``; the path of the copy,
    or ``None`` when nothing was copied (another event, no session row, no work folder, a path that is not the client's own
    transcript of this conversation, a file over the limit).

    The copy is replaced whole (written beside it, then renamed) and only when the client's file changed since the last
    copy, so a turn's end costs nothing when the conversation did not move. A client only appends to its file, so a later
    copy always holds an earlier one."""
    if not isinstance(hook, dict) or hook.get("hook_event_name") not in KEEP_EVENTS:
        return None
    source = _transcript(hook)
    if source is None:
        return None
    root = Path(instance_root) / "operations" / "expert-agents"
    folder = _work_folder(root, _row(root, session_id))
    if folder is None or not folder.is_dir():
        return None
    found = os.stat(source)
    if not stat.S_ISREG(found.st_mode) or found.st_size > TRANSCRIPT_LIMIT:
        return None
    target = folder / TRANSCRIPTS / source.name
    try:
        kept = os.stat(target)
        if kept.st_size == found.st_size and kept.st_mtime_ns == found.st_mtime_ns:
            return target
    except FileNotFoundError:
        pass
    target.parent.mkdir(mode=PRIVATE_FOLDER_MODE, exist_ok=True)
    temporary = target.with_name(".%s.%d.tmp" % (target.name, os.getpid()))
    try:
        shutil.copyfile(source, temporary)
        private_files.set_private(temporary, mode=PRIVATE_FILE_MODE)
        os.utime(temporary, ns=(found.st_atime_ns, found.st_mtime_ns))
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _transcript(hook):
    """The transcript the hook names, when it is this conversation's own file: Claude Code's ``<session id>.jsonl``, or a
    Codex rollout named after the session (``rollout-<time>-<session id>[_<uuid>].jsonl``). Anything else is ``None``."""
    session, raw = hook.get("session_id"), hook.get("transcript_path")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session) or not isinstance(raw, str) or not raw:
        return None
    source = Path(raw)
    if not source.is_absolute() or ".." in source.parts:
        return None
    codex = re.compile(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-" + re.escape(session) + r"(?:_" + UUID + r")?\.jsonl")
    if source.name == session + ".jsonl" or codex.fullmatch(source.name):
        return source
    return None


def _work_folder(root: Path, row):
    """The session's work folder, ``work/<class>/<id>``, from its row; ``None`` for a row that names no safe folder."""
    if not isinstance(row, dict):
        return None
    parts = [str(row.get("class") or ""), str(row.get("id") or "")]
    if not all(parts) or any("/" in part or "\\" in part or part.startswith(".") for part in parts):
        return None
    return root / WORK_DIRECTORY / parts[0] / parts[1]


# -- the two things it reads ------------------------------------------------------------------------------------------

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
