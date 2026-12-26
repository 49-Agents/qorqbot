"""Background commands and helpers a Claude Code conversation started and never heard the end of.

They run inside the client's process and stop with it (a hand-over, an idle close, a restart, a stop), so the conversation
that goes on is told once: the fresh one after a hand-over, or the resumed one. Read from the client's own transcript: what
was started, and which end reached the model."""
from __future__ import annotations

import json
import logging
import os
import re

LOG = logging.getLogger(__name__)

SHOWN = 5                   # named; the older ones are counted
NAME_CHARACTERS = 80        # of the command's own description, else its first words
MARK = "never heard the end of"
HEADING = f"Background work you started and {MARK} (the process that ran it has closed):"
CHECK = "Check what it did before you run it again."
_ENDED = {"completed": "finished successfully", "failed": "failed"}      # anything else: stopped without an end
# Only a line holding one of these can matter; the others are not even parsed.
_LINES = (b'"tool_use"', b'"backgroundTaskId"', b'"isAsync"', b"task-notification", MARK.encode())
_NOTICE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
_TASK = re.compile(r"<task-id>\s*(.*?)\s*</task-id>", re.S)
_STATUS = re.compile(r"<status>\s*(.*?)\s*</status>", re.S)
_WRITTEN = re.compile(r"written to: (\S+?\.output)")


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return " ".join(part if isinstance(part, str) else str(part.get("text") or "") for part in content
                    if isinstance(part, (str, dict)))


def _ends(text):
    """``(task id, status)`` of each notice in ``text`` that says how a task ended; one without a status says no end."""
    for block in _NOTICE.findall(text):
        task, status = _TASK.search(block), _STATUS.search(block)
        if task and status:
            yield task.group(1), status.group(1)


def _heard(text, heard) -> None:
    """A notice the model was given: the text starts with it (a quoted one does not)."""
    if text.lstrip().startswith("<task-notification>"):
        heard.update(task for task, _ in _ends(text))


def _records(path):
    with open(path, "rb") as stream:
        for line in stream:
            # The client's copies of its own requests are large and record nothing that happened.
            if line.startswith(b'{"type":"api-request') or not any(mark in line for mark in _LINES):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and not record.get("isSidechain"):
                yield record


def lost(path) -> list[dict]:
    """The launches whose end never reached the conversation at ``path``, oldest first: ``{id, name, at, end, output}``.
    ``end`` is the status of a notice the client queued and never delivered, else None."""
    calls, launched, queued, heard = {}, {}, {}, set()
    for record in _records(path):
        kind, message = record.get("type"), record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        if kind == "assistant":
            for block in blocks:
                if block.get("type") != "tool_use" or not isinstance(block.get("input"), dict):
                    continue
                if block.get("name") in ("TaskStop", "KillShell"):            # it stopped this one itself
                    heard.add(block["input"].get("task_id") or block["input"].get("shell_id"))
                else:
                    calls[block.get("id")] = block["input"]
        elif kind == "user":
            result = record.get("toolUseResult") if isinstance(record.get("toolUseResult"), dict) else {}
            identity = result.get("backgroundTaskId") or (result.get("isAsync") and result.get("agentId"))
            if not identity:
                _heard(_text(content), heard)                                 # a notice that was a turn of its own
                continue
            answer = next((block for block in blocks if block.get("type") == "tool_result"), {})
            call = calls.get(answer.get("tool_use_id"), {})
            written = _WRITTEN.search(_text(answer.get("content")))
            launched[identity] = {
                "id": identity, "at": str(record.get("timestamp") or ""),
                "name": str(call.get("description") or result.get("description") or call.get("command")
                            or call.get("prompt") or "no description"),
                "output": result.get("backgroundOutputPath") or result.get("outputFile") or (written and written.group(1))}
        elif kind == "attachment" and isinstance(record.get("attachment"), dict):
            attachment = record["attachment"]
            if attachment.get("type") == "queued_command":                    # a notice given between two steps
                _heard(_text(attachment.get("prompt")), heard)
            elif attachment.get("type") == "hook_additional_context" and MARK in _text(attachment.get("content")):
                heard.update(launched)                                        # told when this conversation was resumed
        elif kind == "queue-operation" and record.get("operation") == "enqueue":
            queued.update(_ends(str(record.get("content") or "")))
    return [{**item, "end": queued.get(identity)} for identity, item in launched.items() if identity not in heard]


def _render(items, older, path, clean) -> str:
    files = {item["id"]: item["output"] for item in items
             if isinstance(item["output"], str) and os.path.isfile(item["output"])}
    folders = {os.path.dirname(output) for output in files.values()}
    folder = next(iter(folders)) if len(folders) == 1 else None
    lines = [HEADING]
    for item in items:
        name = " ".join(clean(item["name"]).split())
        if len(name) > NAME_CHARACTERS:
            name = name[:NAME_CHARACTERS - 1].rstrip() + "…"
        at = item["at"]
        line = f'- "{name}" ({item["id"]}), started {at[:10]} {at[11:16]} UTC: {_ENDED.get(item["end"], "stopped without an end")}'
        if item["id"] in files:
            line += "; output: " + (os.path.basename(files[item["id"]]) if folder else files[item["id"]])
        lines.append(line)
    if older:
        count = f"- and {older} started earlier" if items else f"- {older} commands or helpers"
        lines.append(count + ("; their output files are in the same folder" if folder else f"; their starts are in {path}"))
    if folder:
        lines.append(f"Output files are in {folder}")
    lines.append(CHECK)
    return "\n".join(lines)


def note(path, *, room=None, clean=lambda text: text) -> str:
    """What the conversation that goes on is told, or "" when nothing was lost or ``path`` cannot be read. ``room``: the most
    characters it may take; fewer are then named. ``clean``: applied to each command's words."""
    if not isinstance(path, str) or not path:
        return ""
    try:
        found = lost(path)
        if not found:
            return ""
        for shown in range(min(SHOWN, len(found)), -1, -1):
            text = _render(found[len(found) - shown:], len(found) - shown, path, clean)
            if room is None or len(text) <= room:
                return text
    except OSError:
        pass                                     # no transcript, so nothing to say
    except Exception:  # noqa: BLE001 - this note must never stop a hand-over or a start
        LOG.warning("The background work of a closed conversation could not be read", exc_info=True)
    return ""
