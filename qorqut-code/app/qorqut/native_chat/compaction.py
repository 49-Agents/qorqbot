"""Qorqut's own compaction of every agent's conversation, in place of the client's.

When an agent's conversation reaches the limit (``limit``: 520,000 tokens for Ordubashy and 400,000 for every other agent
and session, or less for a model whose own window is small), or its last turn failed on a full context (``context_full``),
the agent is told to stop and file its handoff (``domains/compaction_handoff.py``). Once it is
filed, the conversation is closed and a fresh one is opened. The fresh session's start file gives the agent its
instructions again; its first message is the opening: the owner's messages in their exact words with where each stands by the
filing, where the agent stopped, and the last messages of the closed conversation word for word. No model summarises anything
and no instruction is carried over by this code.

``step`` runs on every pass of the native Chat backend. It never waits and never raises: it reads the state of each agent that
has a running session, moves each flow one stage, and gives the only slow part (closing the host and opening the next
conversation) to a thread of its own.

    watching -> asked -> filed, or asked once more, or given up -> replacing -> opened

Each agent has its own flow, and one's failure or delay never touches another's. The row of ``compactions`` that waits to be
opened is the whole durable state; its ``request_json`` holds what the flow's limits count from. A flow is dropped as soon as
the conversation it belongs to is no longer the one the host runs (a restart of the service, an idle close, a crash, the owner
ending the session); when that same conversation is seen running again, the flow continues from its row. A filed handoff
is kept and replaced without a host: the client ends its session with the turn that filed it, so the conversation goes
away while the replacement is still owed (``_agent``).

The Watcher's conversations are left alone (``_left_alone``), and so is that of a finished Watcher run: they get no notice and
no request, and no successor is opened for them. The Watcher may not file a handoff; the driver of its runs replaces a full
conversation of a running run and closes that of a finished one (``native_chat/fresh_runs.py``).

What the two messages are to the client: plain user messages handed to the host directly, like the wake notice
(``opener.WAKE_TEXT``). Both start with an opening tag, so Chat does not show them as something the owner said and the index of
the owner's own turns never holds them.

``QORQUT_OWN_COMPACTION`` in the service's environment says how this runs (``mode_by_environment``): ``0`` turns it off;
``1`` leaves the client's own compaction in place behind it; unset or ``only``, the default, has every agent's
session started with the client's automatic compaction switched off (``replaces_client``, which the managed
runtime asks at each start). The conversation of any agent with a running session is compacted, and only when its client
reports what the context holds (``usage`` in the host's status) or says it is full (``last_turn``).

Context-size compaction runs for both clients the managed runtime drives (``managed_runtime.clients.compacted_here``); an owner
request resumes the same flow without needing a usage reading. Claude Code's own compaction is switched off by a variable. Codex
has no such switch: its context window setting is raised above any model's maximum
(``clients.CODEX_OWN_COMPACTION``), so its own compaction point is out of reach and only ``limit`` fires; on a model whose window
cannot be raised Codex still compacts by itself, and that is only recorded (a warning line here, ``_client_compacted``). The last
messages are read from the client's own file: a Claude Code transcript (``_events``) or a Codex rollout (``_codex_events``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from qorqut_operations.contracts import DomainError

from qorqut.agents.global_scope import active_role_holders
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.bootstrap import compaction_opening
from qorqut.native_chat import background_left
from qorqut.native_chat import briefing as startup_briefing
from qorqut.agents import unreachable
from qorqut.composition.compactions import BLOCK_EXIT, TABLE, block_of
from qorqut.composition.locations import agent_workspace_of
from qorqut.domains.compaction_handoff import stamp
from qorqut.managed_runtime import account_errors, session_models
from qorqut.managed_runtime import clients as table
from qorqut.management.identity import configured_ordubashy
from qorqut.sessions import store as sessions
from qorqut_operations.storage.database import labelled

from . import store

LOG = logging.getLogger(__name__)

ENVIRONMENT = "QORQUT_OWN_COMPACTION"
LIMIT_TOKENS = table.HANDOFF_TOKENS
ORDUBASHY_LIMIT_TOKENS = table.ORDUBASHY_HANDOFF_TOKENS
FULL_PERCENT = 70
LEFT_TOKENS = 45_000
REASON = "context"
REASONS = ("context", "owner")
CHECK_SECONDS = 5.0            # how often the host is read while nothing is going on
MAX_ASKS = 2                   # the request, and once more in a turn of its own when the first turn ended without a filing
ASK_SECONDS = 15 * 60.0        # a request that is neither filed nor finished after this long is given up on
STOP_SECONDS = 120.0           # how long the agent has to end its turn once the handoff is filed (or given up on)
CLOSE_SECONDS = 45.0
OPENING_RECEIPT_SECONDS = 75.0
OPEN_TRIES = 3
RETRY_SECONDS = 30.0
ABANDON_SECONDS = 30 * 60.0
REARM_SECONDS = 30 * 60.0      # a paused opening that was not delivered is tried again, once, after this long
EXPIRE_SECONDS = 24 * 3600.0   # a filed handoff that is still unopened this long after its first ask is closed
REQUEST_TAG, OPENING_TAG = "qorqut-handoff-request", "qorqut-handoff"
BRIEFING_TAG, BRIEFING_CHARACTERS, BRIEFING_POINTER = startup_briefing.TAG, startup_briefing.CHARACTERS, startup_briefing.POINTER
BACKGROUND_TAG = "qorqut-background-work"
RESUME_NOTE_CHARACTERS = 1_000     # the start hook leaves out a longer note (``bootstrap/claude_session.py``)
AGAIN = ("Your turn ended and no handoff was filed. File it now with compaction_handoff_file, before anything else: this "
         "conversation is closed after this turn whether or not it is filed.\n\n")
TAIL_EVENTS, TAIL_RESULT, TAIL_CALL, TAIL_CAP, TAIL_BYTES = 12, 1_000, 300, 8_000, 1 << 20
CUT_WINDOW = timedelta(seconds=15)
TAIL_LABELS = {"owner": "OWNER", "agent": "YOU", "call": "TOOL CALL", "result": "TOOL RESULT"}
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")
_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|passcode|cvv|cvc)\b(\s*(?:is|:|=|-)?\s*)\S+")
_OPENING_TAG = re.compile(r"\s*<[A-Za-z]")
# User records that are the client's own notes, not something said to the agent.
_CLIENT_NOTES = ("[Request interrupted", "Caveat:", "This session is being continued", "[Your previous response")
# The client's own text for a tool call that was stopped while it ran ("STOP what you are doing and wait for the user"). Its
# stops come from Qorqut closing the conversation as often as from the owner, and the client cannot tell them apart; carried
# word for word into the next conversation it would freeze the agent there, so the tail says what it means instead.
_STOPPED_CALL = "The user doesn't want to proceed with this tool use"
STOPPED_CALL_NOTE = ("[this call was cut off when the conversation was closed; it may have run in part or in full, so check "
                     "before repeating it. A stop does not carry into a new conversation: carry on with your work unless the "
                     "owner has told you in words to stop]")
RESUME_CUT_NOTE = ("Your last turn was cut off at {time} UTC when Qorqbot restarted your session{tool_clause}. The owner did "
                   "not stop you: any text about that turn being interrupted, or about stopping and waiting for the user, came "
                   "from the restart. Anything that was running may have run in part or in full, so check before repeating it. "
                   "Carry on with your work unless the owner has told you in words to stop.")
# The parts of a Codex rollout message that carry text, and the speakers whose messages are never the owner's or the agent's.
_CODEX_TEXT = ("input_text", "output_text", "text")
# User messages of a Codex rollout that are the client's own notes: the instruction file it writes in (seen in Codex 0.170.0).
_CODEX_NOTES = ("# AGENTS.md instructions for ",)
_CODEX_HOOK_PREFIXES = ("Inbox watcher", "Inbox reminders paused", "Preparation is available again", "Recovery update from Codex",
                        "Sent by Codex", "<in-app-browser-context", "$role")


OFF, ON, ONLY = "off", "on", "only"


def mode_by_environment() -> str:
    """``only`` (the default: the client's own compaction is switched off), ``on`` (``1``: it stays behind this one) or
    ``off`` (``0``: nothing here runs)."""
    value = os.environ.get(ENVIRONMENT, "").strip().lower()
    return OFF if value in ("0", "false", "no", "off") else ON if value in ("1", "true", "yes", "on") else ONLY


def limit(window=None, *, ordubashy=False) -> int:
    """How many tokens the context may hold before the handoff is asked for: ``LIMIT_TOKENS`` (``ORDUBASHY_LIMIT_TOKENS``
    for Ordubashy), or less for a model whose own window (``window``, when the client has reported it) is small: the earlier
    of 70% of it and 45,000 tokens before its end."""
    cap = ORDUBASHY_LIMIT_TOKENS if ordubashy else LIMIT_TOKENS
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        return cap
    return max(1, min(cap, window * FULL_PERCENT // 100, window - LEFT_TOKENS))


def wrapped(tag: str, text: str) -> str:
    return f"<{tag}>\n{text}\n</{tag}>"


def scrub(text: str) -> str:
    """Long digit runs (card numbers) and values that follow a password word never travel into the next conversation."""
    return _SECRET.sub(r"\1\2[removed]", _CARD.sub("[number removed]", text))


def _said(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


def _events(record: dict):
    """The events of one Claude Code transcript record: ``(kind, text)`` with kind owner, agent, call, result or request (the
    handoff request itself). Subagent records, the client's own notes and tagged notices give none."""
    kind = record.get("type")
    if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
        return
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    if kind == "attachment":                 # a message taken up while a turn was running
        attachment = record.get("attachment") if isinstance(record.get("attachment"), dict) else {}
        if attachment.get("type") != "queued_command":
            return
        kind, message = "user", {"content": attachment.get("prompt")}
    if kind == "user":
        content = message.get("content")
        results = [part for part in content if isinstance(part, dict) and part.get("type") == "tool_result"] \
            if isinstance(content, list) else []
        for part in results:
            body = part.get("content")
            body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            if '"type": "image"' in body or '"type":"image"' in body:
                body = "[image]"
            elif _STOPPED_CALL in body:
                yield "result", STOPPED_CALL_NOTE
                continue
            yield "result", ("ERROR " if part.get("is_error") else "") + body
        if results:
            return
        text = _said(content).strip()
        if "<" + REQUEST_TAG in text[:200]:
            yield "request", ""
        elif text and not _OPENING_TAG.match(text) and not text.startswith(_CLIENT_NOTES):
            yield "owner", text
    elif kind == "assistant":
        for part in message.get("content") or ():
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" and str(part.get("text") or "").strip():
                yield "agent", part["text"].strip()
            elif part.get("type") == "tool_use":
                call = json.dumps(part.get("input"), ensure_ascii=False)
                yield "call", f"{part.get('name')} {call if len(call) <= TAIL_CALL else call[:TAIL_CALL] + ' …[cut]'}"


def _user_events(text):
    """A user message's text as the tail sees it: the handoff request, the owner's words, or nothing (a tagged notice, the
    client's own note)."""
    text = text.strip()
    if "<" + REQUEST_TAG in text[:200]:
        yield "request", ""
    elif text and not _OPENING_TAG.match(text) and not text.startswith(_CLIENT_NOTES):
        yield "owner", text


def _call_text(name, arguments) -> str:
    return f"{name} {arguments if len(arguments) <= TAIL_CALL else arguments[:TAIL_CALL] + ' …[cut]'}"


def _codex_output(output) -> str:
    """A Codex tool call's output: a string as it is, a list of parts by their text (an image says so)."""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        if any(isinstance(part, dict) and "image" in str(part.get("type")) for part in output):
            return "[image]"
        return "\n".join(str(part.get("text")) for part in output if isinstance(part, dict) and part.get("type") in _CODEX_TEXT
                         and part.get("text") is not None)
    return json.dumps(output, ensure_ascii=False)


def _codex_events(record: dict):
    """The events of one Codex rollout record, the same as ``_events`` gives for Claude Code. Only ``response_item`` records
    count: an owner's or the agent's message (a user message that starts with a tag, such as ``<environment_context>`` or a
    system input, and every developer message are not the owner's), a tool call and its output. The ``event_msg`` copies of the
    same messages, the client's own records (``session_meta``, ``turn_context``, ``compacted``, ...) and reasoning give none."""
    payload = record.get("payload")
    if record.get("type") != "response_item" or not isinstance(payload, dict):
        return
    kind = payload.get("type")
    if kind == "message":
        content = payload.get("content")
        parts = [part for part in content if isinstance(part, dict)] if isinstance(content, list) else []
        text = "\n".join(str(part.get("text")) for part in parts if part.get("type") in _CODEX_TEXT and part.get("text") is not None)
        if payload.get("role") == "user":
            if not text.lstrip().startswith(_CODEX_NOTES):
                yield from _user_events(text)          # not the client's own note
        elif payload.get("role") == "assistant" and payload.get("channel") != "analysis" and text.strip():
            yield "agent", text.strip()
    elif kind in ("custom_tool_call", "function_call"):
        arguments = payload.get("input" if kind == "custom_tool_call" else "arguments")
        yield "call", _call_text(payload.get("name"), arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False))
    elif kind in ("custom_tool_call_output", "function_call_output"):
        yield "result", _codex_output(payload.get("output"))


def _opening_seen(status, text):
    """Recognize the exact admitted opening in the verified host's native transcript."""
    if not status or not status.get("transcript_path"):
        return False
    try:
        with open(status["transcript_path"], "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 4 * TAIL_BYTES))
            lines = stream.read().splitlines()
    except (OSError, TypeError, ValueError):
        return False
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(record, dict):
            continue
        if status.get("client") == table.CODEX:
            payload = record.get("payload")
            if (record.get("type") == "response_item" and isinstance(payload, dict)
                    and payload.get("type") == "message" and payload.get("role") == "user"):
                if any(isinstance(part, dict) and part.get("text") == text for part in payload.get("content") or ()):
                    return True
        elif record.get("type") == "user" and not record.get("isSidechain") and not record.get("isMeta"):
            message = record.get("message")
            if isinstance(message, dict) and _said(message.get("content")) == text:
                return True
    return False


def transcript_tail(path, client=None) -> str:
    """The last messages of a conversation before its handoff was asked for, word for word: the owner's and the agent's text,
    the tool calls and their results, the last ``TAIL_EVENTS`` of them, bounded. Read from the end of the client's own file: a
    Claude Code transcript (``client`` None or ``claude``) or a Codex rollout (``codex``); "" when there is none or it is not
    that client's. No model writes this."""
    reader = _codex_events if client == table.CODEX else _events
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - TAIL_BYTES))
            lines = stream.read().split(b"\n")
    except (OSError, TypeError, ValueError):
        return ""
    if size > TAIL_BYTES:
        lines = lines[1:]                    # the first line of the window starts in the middle of a record
    found = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        try:
            events = list(reader(record))
        except (TypeError, ValueError, AttributeError):
            continue                         # a record of a shape this does not know says nothing
        if any(kind == "request" for kind, _ in events):
            break                            # what follows is the filing itself, which the opening already holds
        found.extend(events)
    shown = []
    for kind, text in found[-TAIL_EVENTS:]:
        text = scrub(text)
        if kind == "result" and len(text) > TAIL_RESULT:
            text = text[:TAIL_RESULT] + " …[cut]"
        shown.append(f"{TAIL_LABELS[kind]}: {text}")
    return "\n".join(shown)[-TAIL_CAP:]


def _timestamp(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def ended_within_cut_window(recorded_at, ended_at) -> bool:
    """Whether a native process ended no earlier than, and within ``CUT_WINDOW`` after, a transcript record."""
    recorded, ended = _timestamp(recorded_at), _timestamp(ended_at)
    return recorded is not None and ended is not None and timedelta(0) <= ended - recorded <= CUT_WINDOW


def _claude_said(record) -> bool:
    """Whether a Claude record is an owner prompt or system input rather than client or hook text."""
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isCompactSummary"):
        return False
    origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
    content = (record.get("message") or {}).get("content") if isinstance(record.get("message"), dict) else None
    if isinstance(content, str):
        text = content
    else:
        values = content if isinstance(content, list) else []
        text = "\n".join(str(part.get("text") or "") for part in values
                         if isinstance(part, dict) and part.get("type") == "text")
    text = text.strip()
    if not text or text.startswith(_CLIENT_NOTES):
        return False
    if text.lstrip().startswith("<qorqut-system-input"):
        return True
    if record.get("isMeta") or record.get("isVisibleInTranscriptOnly"):
        return False
    if _OPENING_TAG.match(text):
        return origin.get("kind") == "human"
    return True


def _codex_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict)
                     and part.get("type") in _CODEX_TEXT) if isinstance(content, list) else ""


def _codex_said(record):
    """Whether a Codex record is an owner prompt or system input rather than client or hook text."""
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    if record.get("type") == "event_msg" and payload.get("type") == "user_message":
        text = payload.get("message")
    elif (record.get("type") == "response_item" and payload.get("type") == "message"
          and payload.get("role") == "user"):
        text = _codex_text(payload.get("content"))
    else:
        return False
    text = text.strip() if isinstance(text, str) else ""
    if not text or text.startswith(_CLIENT_NOTES):
        return False
    if text.lstrip().startswith("<qorqut-system-input"):
        return True
    if text.startswith(_CODEX_NOTES) or text.startswith(_CODEX_HOOK_PREFIXES) or _OPENING_TAG.match(text):
        return False
    return True


def _transcript_records(path):
    """Read only the bounded tail of one Claude transcript or Codex rollout."""
    if not isinstance(path, str) or not path:
        return []
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - TAIL_BYTES))
            lines = stream.read().split(b"\n")
    except (OSError, TypeError, ValueError):
        return []
    if size > TAIL_BYTES:
        lines = lines[1:]
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _characters(value) -> int:
    """How much text a message holds; pictures and signatures are no text."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_characters(item) for key, item in value.items()
                   if key not in ("data", "image_url", "signature", "encrypted_content"))
    return sum(map(_characters, value)) if isinstance(value, list) else 0


def transcript_tokens(path) -> int | None:
    """How many tokens the conversation at ``path`` holds: what its last answer recorded there, or, when no answer recorded
    anything, one for every four characters said since the client last compacted it. None without a transcript."""
    for record in reversed(_transcript_records(path)):
        message, payload = record.get("message"), record.get("payload")
        if record.get("type") == "assistant" and not record.get("isSidechain") and isinstance(message, dict):
            usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
            counts = [usage.get(key) for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")]
        elif isinstance(payload, dict) and payload.get("type") == "token_count":
            counts = [((payload.get("info") or {}).get("last_token_usage") or {}).get("total_tokens")]
        else:
            continue
        found = sum(item for item in counts if type(item) is int)
        if found:
            return found
    characters = 0
    try:
        with open(path, "rb") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(record, dict) or record.get("isSidechain"):
                    continue
                if record.get("type") == "compacted" or record.get("subtype") == "compact_boundary":
                    characters = 0
                elif record.get("type") in ("user", "assistant") and isinstance(record.get("message"), dict):
                    characters += _characters(record["message"].get("content"))
                elif record.get("type") == "response_item":
                    characters += _characters(record.get("payload"))
    except (OSError, TypeError, ValueError):
        return None
    return characters // 4


def _claude_cut(records):
    calls = {}
    pending = []
    stopped_tool = None
    cut = None
    for record_index, record in enumerate(records):
        if record.get("isSidechain") or record.get("isCompactSummary"):
            continue
        if record.get("type") == "assistant":
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            for part in message.get("content") or ():
                if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id"):
                    calls[part["id"]] = part.get("name")
                    pending.append(part["id"])
        elif record.get("type") == "user":
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            content = message.get("content")
            text = _said(content).strip()
            for part in content if isinstance(content, list) else ():
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    body = part.get("content")
                    body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                    tool_use_id = part.get("tool_use_id")
                    if _STOPPED_CALL in body:
                        stopped_tool = calls.get(tool_use_id) or stopped_tool
                    elif tool_use_id in pending:
                        pending.remove(tool_use_id)
            if text.startswith("[Request interrupted by user"):
                tool = stopped_tool
                if tool is None and "for tool use" in text[:80] and pending:
                    tool = calls.get(pending[-1])
                cut = (record_index, record.get("timestamp"), tool)
                stopped_tool = None
            elif _claude_said(record):
                pending.clear()
                stopped_tool = None
    return cut


def _codex_cut(records):
    calls = []
    outputs = set()
    aborts = []
    running = {}
    for index, record in enumerate(records):
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        kind = record.get("type")
        stamp = payload.get("timestamp") or record.get("timestamp")
        if _codex_said(record):
            running.clear()
        if kind == "event_msg" and payload.get("type") == "turn_aborted":
            latest = max(running.values(), default=None, key=lambda item: item[0])
            aborts.append((index, stamp, latest[2] if latest else None))
        elif kind == "response_item":
            item_kind = payload.get("type")
            if item_kind in ("function_call", "custom_tool_call"):
                call = (index, stamp, payload.get("name"), payload.get("call_id") or payload.get("id"))
                calls.append(call)
                if call[3]:
                    running[call[3]] = call
            elif item_kind in ("function_call_output", "custom_tool_call_output"):
                call_id = payload.get("call_id") or payload.get("id")
                if call_id:
                    outputs.add(call_id)
                    running.pop(call_id, None)
            elif item_kind == "message" and payload.get("role") == "developer":
                text = _codex_text(payload.get("content")).lstrip()
                if text.startswith("<turn_aborted>"):
                    latest = max(running.values(), default=None, key=lambda item: item[0])
                    aborts.append((index, stamp, latest[2] if latest else None))
    abort = max(aborts, default=None, key=lambda item: item[0])
    final_call = calls[-1] if calls else None
    if final_call and (not final_call[3] or final_call[3] in outputs):
        final_call = None
    if final_call and (abort is None or final_call[0] > abort[0]):
        return final_call[0], final_call[1], final_call[2]
    if abort is None:
        return None
    index, stamp, tool = abort
    return index, stamp, tool


def _resume_cut_note(path, ended_at, provider):
    """The bounded transcript rule for one already-selected ended native session."""
    if provider not in {"claude", "codex"}:
        return None
    records = _transcript_records(path)
    if not records:
        return None
    reader, cut = (_claude_said, _claude_cut(records)) if provider == "claude" else (_codex_said, _codex_cut(records))
    if cut is None:
        return None
    record_index, recorded_at, tool = cut
    if not ended_within_cut_window(recorded_at, ended_at) or any(reader(record) for record in records[record_index + 1:]):
        return None
    time = _timestamp(recorded_at)
    if time is None:
        return None
    tool_clause = f", during the call {tool.strip()}" if isinstance(tool, str) and tool.strip() else ""
    return RESUME_CUT_NOTE.format(tool_clause=tool_clause, time=time.strftime("%H:%M"))


def resume_cut_note(database, agent_id: str, conversation_id: str) -> str | None:
    """Find the latest ended native binding of this conversation and explain what its process end cut off: a turn, and
    background work whose end it never heard of (``background_left``).

    For the turn only the bounded tail of the transcript is read. An absent row, unreadable transcript, or any malformed
    evidence means no note, so this check cannot prevent a session from starting.
    """
    try:
        with database.read() as uow:
            row = uow.connection.execute(
                "SELECT provider,transcript_path,ended_at FROM native_sessions WHERE agent_id=? "
                "AND conversation_id=? AND ended_at IS NOT NULL ORDER BY generation DESC LIMIT 1",
                (agent_id, conversation_id)).fetchone()
            if row is None:
                return None
            session = dict(row)
            path = session.get("transcript_path")
            if not path:
                capture = uow.connection.execute(
                    "SELECT transcript_path FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?",
                    (agent_id, session["provider"], conversation_id)).fetchone()
                path = capture["transcript_path"] if capture else None
    except Exception:
        return None
    try:
        cut = _resume_cut_note(path, session.get("ended_at"), session.get("provider"))
    except Exception:
        cut = None
    room = RESUME_NOTE_CHARACTERS - (len(cut) + 2 if cut else 0)
    left = background_left.note(path, room=room, clean=scrub)
    return "\n\n".join(filter(None, (cut, left))) or None


class CompactionController:
    def __init__(self, runtime, *, mode=None, clock=time.monotonic, spawn=None):
        self.runtime = runtime
        self.mode = mode_by_environment() if mode is None else mode
        self._clock = clock
        self._spawn = spawn or self._thread
        self._flows: dict[str, dict] = {}
        self._measured: dict[str, tuple] = {}      # agent -> (transcript, its size, tokens) where the host has no numbers
        self._compacted: dict[str, tuple] = {}     # agent -> (conversation, count) of the client's own compactions reported
        self._held: dict[str, tuple] = {}          # agent -> (conversation, when its first notice was held)
        self._exits: dict[str, threading.Lock] = {}  # agent -> one exit from its block at a time
        self._checked = float("-inf")

    # ----- what it works with -----------------------------------------------------------------------------------------

    @property
    def database(self):
        return self.runtime.database

    @property
    def handoff(self):
        return getattr(self.runtime, "compaction_handoff", None)

    @property
    def chat(self):
        return getattr(self.runtime, "native_chat", None)

    @property
    def managed(self):
        return getattr(self.chat, "managed", None)

    @staticmethod
    def _thread(target, *args) -> None:
        threading.Thread(target=target, args=args, name="compaction-replace", daemon=True).start()

    def _context(self, agent_id, uow):
        """The agent's own context, as the handoff's host side asks for it."""
        return self.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)

    def _profile(self, agent_id, uow):
        return store.active_profile(uow.connection, agent_id, self.runtime.paths)

    def _write(self):
        return self.database.transaction(operation="native_chat.compaction")

    def _host(self, agent_id):
        """``(host, status)`` of the agent's verified running session, or ``(None, None)``."""
        try:
            host = self.managed.handle(agent_id)
            if host is None or host.client is None:
                return None, None
            status = host.client.status()
        except Exception:  # noqa: BLE001 - a host that cannot be read now is read again on a later pass
            LOG.debug("The session of %s could not be read for compaction", agent_id, exc_info=True)
            return None, None
        if not isinstance(status, dict) or status.get("status") != "ok" or not status.get("session_id"):
            return None, None
        return host, status

    @staticmethod
    def _message_uuid(row_id, asks) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-compaction:{row_id}:{asks}"))

    def _gone(self, agent_id) -> bool:
        """Whether the agent's session is verifiably over (no host runs). A host that cannot be read is not gone: it may still
        be running the turn that filed the handoff."""
        try:
            return self.managed.handle(agent_id) is None
        except Exception:  # noqa: BLE001 - not proven, so it is read again on a later pass
            LOG.debug("The session of %s could not be read to see whether it ended", agent_id, exc_info=True)
            return False

    # ----- what a later pick-up counts from ---------------------------------------------------------------------------

    def _wall(self) -> datetime:
        now = self.handoff.clock()
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def _since(self, moment):
        """A wall-clock time a row holds, as a time of this controller's clock; None when the row holds none. A wall clock
        that moved back counts as no time passed, so no wait is longer than its normal period."""
        try:
            then = datetime.fromisoformat(moment.replace("Z", "+00:00"))
            if then.tzinfo is None:
                then = then.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError, AttributeError):
            return None
        return self._clock() - max(0.0, (self._wall() - then).total_seconds())

    def _keep(self, flow, **values) -> None:
        """Put ``values`` on the flow's waiting row, in ``request_json``."""
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            row = uow.repository(TABLE).get(flow["row"])
            if row is not None and not row["opened_at"]:
                uow.repository(TABLE).update(row["id"], {"request_json": {**(row["request_json"] or {}), **values}})

    def _accepted(self, flow) -> None:
        """The host has the current ask: ``ASK_SECONDS`` count from the first time it took it."""
        if flow["accepted_at"] is None:
            flow["asked_at"], flow["accepted_at"] = self._clock(), stamp(self._wall())
            self._keep(flow, accepted_at=flow["accepted_at"])

    def _stop(self, flow, now) -> None:
        flow["stopping"] = now
        self._keep(flow, stopping_at=stamp(self._wall()))

    # ----- one pass ---------------------------------------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.mode in (ON, ONLY)

    def replaces_client(self, agent_id) -> bool:
        """Whether this agent's session is to be started with the client's own automatic compaction switched off: the mode
        is ``only`` and the agent is an active agent. Never raises; when it cannot tell, the client's stays on."""
        if self.mode != ONLY or self.handoff is None:
            return False
        try:
            with labelled(self.database, 'native_chat.compaction.replaces_client'), self.database.read() as uow:
                principal = uow.repository("principals").get(agent_id)
            return principal is not None and principal["kind"] == "agent" and bool(principal["active"])
        except Exception:  # noqa: BLE001 - asked while a session starts: that start must not fail here
            LOG.debug("The agent %s could not be read for compaction", agent_id, exc_info=True)
            return False

    def replacing(self, agent_id) -> bool:
        """Whether this agent's conversation is being replaced now because its handoff was filed (or given up on): an ordinary
        open must not resume it, or the close of the replacement stops the turn that open started. Answered from the passes'
        own state, so a flow that gave up lifts it by itself. Never raises; an open must not fail because this was asked."""
        try:
            flow = self._flows.get(agent_id)
            return flow is not None and flow.get("stopping") is not None
        except Exception:  # noqa: BLE001 - asked while a session starts: that start must not fail here
            LOG.debug("The flow of %s could not be read for compaction", agent_id, exc_info=True)
            return False

    def under_way(self, agent_id) -> bool:
        """Whether this agent's conversation is being replaced, from the ask for a handoff until the fresh one has its opening."""
        return agent_id in self._flows

    def holds_notices(self, agent_id) -> bool:
        """Whether the application's own notices wait for the fresh conversation: one sent now would start one more turn in the
        conversation that is closed. For ``ASK_SECONDS`` from the first one held in a conversation and no longer, so a
        replacement that does not come to an end never keeps an agent without notices."""
        flow = self._flows.get(agent_id)
        if flow is None:
            return False
        conversation, since = self._held.get(agent_id, (None, None))
        if conversation != flow["session"]:
            since = self._clock()
            self._held[agent_id] = (flow["session"], since)
        return self._clock() - since < ASK_SECONDS

    # ----- blocked: a fresh conversation failed on a full context too ---------------------------------------------------

    def _block_of(self, agent_id) -> dict | None:
        with labelled(self.database, 'native_chat.compaction.block'), self.database.read() as uow:
            return block_of(uow.connection, agent_id)

    def blocked(self, agent_id) -> bool:
        """Whether nothing but the owner, or Ordubashy's start and restart, may open this agent. Read from its stored row."""
        return self.handoff is not None and self._block_of(agent_id) is not None

    def exit_block(self, profile, *, note=None, wait=True) -> bool:
        """End a block with its one attempt: a recovery that asks for nothing and opens a fresh conversation with the bounded
        opening. The block is released when that conversation has the opening, so an attempt that never starts leaves the
        agent blocked. ``wait``: replace it here (``DomainError`` when it cannot), otherwise on a thread. False when the
        agent is not blocked or a replacement already runs."""
        agent_id = profile["agent_id"]
        with self._exits.setdefault(agent_id, threading.Lock()):
            current = self._flows.get(agent_id)
            block = self._block_of(agent_id) if current is None or current["stage"] != "replacing" else None
            if block is None:
                return False
            # Registered before the row is written, so a pass in between does not take the row up as well.
            flow = {"agent_id": agent_id, "session": block["conversation"], "stage": "replacing", "row": None,
                    "reason": REASON, "note": note, "profile": profile, "transcript": block.get("transcript"),
                    "client": block.get("client"), "tries": 1, "outcome": None, "started": self._clock(),
                    "queued_at": self._clock(), "stopping": self._clock(),
                    "inline": wait}                  # the caller reads the outcome itself, so no pass acts on it first
            self._flows[agent_id] = flow
            try:
                with self._write() as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    context = {"session_id": block["conversation"], "cause": BLOCK_EXIT, "tries": 1}
                    if note is not None:
                        context["note"] = note
                    flow["row"], _ = self.handoff.ask(self._context(agent_id, uow), uow, reason=REASON, context=context)
                    held = {key: value for key, value in block.items() if key != "row"}
                    # An owner item made before this attempt does not end a later block, or this one twice.
                    self.handoff.mark(uow, block["row"], blocked={**held, "after": stamp(self._wall())})
                    store.bump(uow.connection, agent_id)
            except Exception:
                self._flows.pop(agent_id, None)
                raise
            if not wait:
                self._spawn(self._replacing, flow)
                return True
            self._replacing(flow)
            if flow["outcome"][0] == "failed":
                workspace = agent_workspace_of(self.runtime.paths, agent_id)
                self._end_opening(flow, compaction_opening.staged(workspace, flow["row"]))
                raise DomainError(flow["outcome"][1], "The session could not be started", retryable=True)
            flow["inline"] = False
            return True

    def new_conversation_started(self, agent_id, conversation) -> None:
        """The owner's New conversation opened ``conversation`` for a blocked agent: the block ends and that is its attempt.
        The row an attempt that never started left waiting is closed, so nothing shows as compacting; the messages it left
        without a status are listed again."""
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            waiting, _ = self.handoff.rows(uow, agent_id)
            if waiting is not None and (waiting["request_json"] or {}).get("cause") == BLOCK_EXIT:
                unanswered = self.handoff.opening(self._context(agent_id, uow), uow)["unanswered"]
                compaction_opening.abandon(agent_workspace_of(self.runtime.paths, agent_id), waiting["id"])
                self.handoff.opened(uow, waiting["id"], unanswered, closed=None, session=None)
            row = self.handoff.release(uow, agent_id)
            if row is not None:
                self.handoff.mark(uow, row, attempt={"session": conversation})
                store.bump(uow.connection, agent_id)

    def _settle(self, agent_id, status) -> bool:
        """Read the last turn of a conversation that is a recovery's one attempt: a completed turn resets the count, a full
        context blocks the agent. True when it was blocked now."""
        last = status.get("last_turn")
        if not isinstance(last, dict):
            return False
        completed = last.get("status") == "completed"
        label = None if completed else account_errors.label_of(last, status.get("client") or table.CLAUDE)
        if not completed and (label is None or label["kind"] != account_errors.CONTEXT_FULL):
            return False
        session = status["session_id"]
        with labelled(self.database, 'native_chat.compaction.settle'), self.database.read() as uow:
            row = self.handoff.attempt_of(uow.connection, agent_id, session)
            if row is None or block_of(uow.connection, agent_id) is not None:
                return False
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            if completed:
                self.handoff.mark(uow, row, completed=session)
                return False
            self._block(uow, agent_id, row, status)
        self._flows.pop(agent_id, None)
        LOG.warning("%s is blocked: its input is too large for its context", agent_id)
        return True

    def _block(self, uow, agent_id, row, status) -> None:
        """Block the agent in ``row`` because the running conversation failed, with its one notice."""
        now = stamp(self._wall())
        self.handoff.mark(uow, row, released=None, attempt=None, blocked={
            "at": now, "after": now, "conversation": status["session_id"], "transcript": status.get("transcript_path"),
            "client": status.get("client") or table.CLAUDE})
        unreachable.context_blocked(uow, agent_id)
        store.bump(uow.connection, agent_id)

    def _close_blocked(self, agent_id) -> None:
        """A running session takes notices without any wake, so the failed one is closed; on and off stay as they are."""
        try:
            self.managed.close(agent_id, "graceful")
        except Exception:  # noqa: BLE001 - tried again on the next pass
            LOG.debug("The blocked session of %s could not be closed", agent_id, exc_info=True)

    def _owner_item(self, agent_id, block) -> bool:
        """Start the attempt for a comment, private message or Signoff answer the owner wrote to this agent after it was
        blocked, told from the event's stored author and time. The item stays in the inbox, delivered by its own claim."""
        with labelled(self.database, 'native_chat.compaction.owner_item'), self.database.read() as uow:
            found = uow.connection.execute(
                "SELECT 1 FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
                "JOIN installation i ON i.id='service' AND i.owner_principal_id=e.actor_id "
                "WHERE d.agent_id=? AND e.created_at>? "
                "AND (e.event_type='private_message' OR instr(','||e.event_type||',', ',note_added,')>0 "
                "OR instr(','||e.event_type||',', ',response_submitted,')>0) LIMIT 1",
                (agent_id, block["after"])).fetchone()
            profile = self._profile(agent_id, uow) if found else None
        if profile is None or not self.chat.opener.wakeable(agent_id, owner=True):
            return False
        return self.exit_block(profile, wait=False)

    def step(self) -> None:
        if self.handoff is None or self.managed is None:
            return
        try:
            self._step()
        except DomainError:
            LOG.debug("Compaction deferred", exc_info=True)           # writes are closed
        except Exception:  # noqa: BLE001 - nothing here may stop the backend's pass
            LOG.warning("Compaction step failed", exc_info=True)

    def _step(self) -> None:
        """Every agent with a flow is moved on every pass; the agents with a running session and no flow are looked at once in
        ``CHECK_SECONDS``. One agent's failure leaves the others' flows as they were."""
        now = self._clock()
        agents = list(self._flows)
        if now - self._checked >= CHECK_SECONDS:
            self._checked = now
            with labelled(self.database, 'native_chat.compaction.step'), self.database.read() as uow:
                staged_agents = uow.connection.execute(
                    f"SELECT DISTINCT agent_id FROM {TABLE} WHERE (reason IN (?,?) AND opened_at IS NULL) OR "
                    "(json_type(opened_json,'$.blocked')='object' AND json_type(opened_json,'$.released') IS NULL)",
                    REASONS).fetchall()
            running = self._running() if self.enabled else []
            agents += [agent_id for agent_id in dict.fromkeys(
                running + [row[0] for row in staged_agents]) if agent_id not in self._flows]
        for agent_id in agents:
            try:
                self._agent(agent_id)
            except DomainError:
                LOG.debug("Compaction of %s deferred", agent_id, exc_info=True)       # writes are closed, or the agent cannot act now
            except Exception:  # noqa: BLE001 - this agent's flow is tried again on the next pass
                LOG.warning("Compaction step of %s failed", agent_id, exc_info=True)

    def _running(self) -> list:
        """The ids of the agents whose sessions run, from the state folders alone: nothing is started, woken or opened."""
        try:
            return [item["agent_id"] for item in self.managed.running_hosts()]
        except Exception:  # noqa: BLE001 - read again on a later pass
            LOG.debug("The running sessions could not be listed for compaction", exc_info=True)
            return []

    def _agent(self, agent_id) -> None:
        flow = self._flows.get(agent_id)
        if flow is not None and flow["stage"] == "replacing":
            self._replaced(flow)
            return
        host, status = self._host(agent_id)
        if status is not None:
            self._client_compacted(agent_id, status)
            status = {**status, "usage": self._usage(agent_id, status)}
        current = flow["session"] if flow is not None else status["session_id"] if status is not None else None
        if self._left_alone(agent_id, current):
            self._flows.pop(agent_id, None)
            return
        if status is not None and self.enabled and (flow is None or status["session_id"] == flow["session"]):
            if self._settle(agent_id, status):
                self._close_blocked(agent_id)
                return
            if flow is None and self._end_unconfirmed(agent_id, status):
                return
        block = self._block_of(agent_id) if flow is None else None
        if block is not None:
            # Nothing is asked or watched while blocked. An opening already under way is still finished.
            if status is not None and status["session_id"] == block["conversation"]:
                self._close_blocked(agent_id)
            elif not self._owner_item(agent_id, block):
                self._resume_opening(agent_id, status)
            return
        if flow is None:
            if self._abandon_owner(agent_id) or self._expire(agent_id, status):
                return
            if self._resume_opening(agent_id, status):
                return
            if status is not None and self.enabled:
                self._watch(agent_id, host, status)
        elif status is not None and status["session_id"] != flow["session"]:
            self._flows.pop(agent_id, None)      # another conversation runs now; its row keeps where the flow stood
        elif status is None:
            if flow.get("stopping") is None:
                self._flows.pop(agent_id, None)  # that conversation is not running now; its row keeps where the flow stood
            elif self._gone(agent_id):
                # The client ends a conversation with the turn that filed the handoff, so once that turn is over the host is
                # gone: nothing is left to wait for. Replacing it now keeps a waiting input from opening that conversation
                # again, whose turn the close of the replacement would then stop.
                flow["ended"] = True
                self._stopping(flow, host, {}, self._clock())
            else:
                # The host could not be read this pass (busy, starting, unverifiable): its turn may still run. Waiting is
                # bounded by ``_stopping``'s own timeout, so a host that never reads again is replaced as before.
                self._stopping(flow, host, {"phase": "working"}, self._clock())
        else:
            flow.update(transcript=status.get("transcript_path") or flow.get("transcript"),
                        client=status.get("client") or flow.get("client") or table.CLAUDE)
            self._asked(flow, host, status)

    def _left_alone(self, agent_id, conversation) -> bool:
        """Whether nothing is to be asked of ``conversation`` and nothing opened after it: the agent is the Watcher, or the
        conversation is that of a finished Watcher run. A compaction still waiting for such a conversation is closed without
        a successor, so that nothing later opens one for it."""
        runs = getattr(getattr(self.runtime, "watcher", None), "runs", None)
        with labelled(self.database, 'native_chat.compaction.finished_watch'), self.database.read() as uow:
            watcher = agent_id in active_role_holders(uow.connection, WATCHER_ROLE)
            if runs is None and not watcher:
                return False
            waiting, _ = self.handoff.rows(uow, agent_id)
            if waiting is not None and waiting["reason"] not in REASONS:
                waiting = None
            asked = (waiting["request_json"] or {}).get("session_id") if waiting else None
            owed = waiting is not None and (watcher or bool(asked) and runs.finished_conversation(uow.connection, agent_id, asked))
            left = watcher or bool(conversation) and runs.finished_conversation(uow.connection, agent_id, conversation)
        if owed:
            with self._write() as uow:
                self.runtime.application.ensure_writes_open(uow)
                self.handoff.opened(uow, waiting["id"], (), closed=None, session=None)
                store.bump(uow.connection, agent_id)
            compaction_opening.abandon(agent_workspace_of(self.runtime.paths, agent_id), waiting["id"])
        return left

    def _resume_opening(self, agent_id, status) -> bool:
        """Pick up a durable staged opening after the service or a successor process stopped."""
        with labelled(self.database, 'native_chat.compaction.resume_opening'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, agent_id)
            profile = self._profile(agent_id, uow) if waiting and waiting["reason"] in REASONS else None
        if profile is None:
            return False
        marker = compaction_opening.staged(agent_workspace_of(self.runtime.paths, agent_id), waiting["id"])
        if marker is None:
            return False
        if marker.get("paused") and not marker.get("published"):
            if not self._delivered(marker, status):
                if waiting["reason"] == "owner" and self._owner_expired(waiting):
                    return False
                rearmed = None if marker.get("received") else self._rearm(agent_id, waiting["id"], marker)
                if rearmed is None:
                    return True
                marker = rearmed
        request = waiting["request_json"] or {}
        tries = self._tries(request)
        flow = {"agent_id": agent_id, "session": marker["closed"], "stage": "replacing", "row": waiting["id"],
                "reason": waiting["reason"], "note": request.get("note"),
                "profile": profile, "opening_text": marker["text"], "unanswered": marker["unanswered"],
                "tries": tries, "outcome": None, "started": self._clock(), "queued_at": self._clock()}
        if not marker.get("received"):
            if tries >= OPEN_TRIES:          # the service stopped during the last attempt: there is no further one
                LOG.warning("The conversation of %s was not replaced: every attempt was used", agent_id)
                self._end_opening(flow, marker)
                return True
            flow["tries"] = tries + 1
            self._keep(flow, tries=flow["tries"])
        self._flows[agent_id] = flow
        if marker.get("received"):
            # A hook received it before the process or service stopped. Do not replay the same turn.
            flow["outcome"] = ("opened", marker["received"])
        else:
            self._spawn(self._replacing, flow)
        return True

    @staticmethod
    def _delivered(marker, status) -> bool:
        """Whether the running conversation is the one that received the opening and its transcript holds it."""
        received = marker.get("received")
        return bool(received and status and status["session_id"] == received and _opening_seen(status, marker["text"]))

    def _rearm(self, agent_id, row_id, marker):
        """A paused opening that was certainly not delivered gets one automatic retry ``REARM_SECONDS`` after the pause, unless
        the agent is off or paused. The marker to deliver, or None while it stays paused."""
        workspace = agent_workspace_of(self.runtime.paths, agent_id)
        since = self._since(marker.get("paused_at"))
        if since is None:                    # paused before the time was stored: its wait starts now
            compaction_opening.date_pause(workspace, row_id, stamp(self._wall()))
            return None
        if marker.get("auto_rearmed") or self._clock() - since < REARM_SECONDS or not self.chat.opener.wakeable(agent_id):
            return None
        return compaction_opening.rearm_once(workspace, row_id)

    def _overdue(self, row) -> bool:
        """A filed handoff that was asked for and is still unopened ``EXPIRE_SECONDS`` after the first ask."""
        if row is None or row["reason"] not in REASONS or not row["filed_at"]:
            return False
        since = self._since((row["request_json"] or {}).get("first_asked_at") or row["requested_at"])
        return since is not None and self._clock() - since >= EXPIRE_SECONDS

    def _expire(self, agent_id, status) -> bool:
        """Close an overdue filed handoff as not opened, without a conversation link, and remove its staged opening. Its Task
        notes stay, and the next handoff lists what it left open. An opening that may still be confirmed is left to that."""
        with labelled(self.database, 'native_chat.compaction.expire'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, agent_id)
        if not self._overdue(waiting):
            return False
        workspace = agent_workspace_of(self.runtime.paths, agent_id)
        marker = compaction_opening.staged(workspace, waiting["id"])
        if marker and (marker.get("published") or marker.get("received") and not marker.get("paused")
                       or self._delivered(marker, status)):
            return False
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            current, _ = self.handoff.rows(uow, agent_id)
            if current is None or current["id"] != waiting["id"] or not self._overdue(current):
                return False
            self._close_expired(uow, agent_id, workspace, current)
        LOG.warning("The handoff of %s was not opened within 24 hours and has expired", agent_id)
        return True

    def _end_unconfirmed(self, agent_id, status) -> bool:
        """Stop waiting for the receipt of an opening when the conversation that may hold it is itself full: its handoff expires
        now, so the next one lists its open messages and all that came after it was asked for. At the handoff limit the
        conversation is then watched as any other; a hard context error was a recovery's second attempt, so it blocks the
        agent. The opening is never sent again. True when the wait was ended."""
        if status.get("state") != "ready" or status.get("phase") in ("starting", "closing"):
            return False
        client = status.get("client") or table.CLAUDE
        usage = status.get("usage") if isinstance(status.get("usage"), dict) else {}
        label = account_errors.label_of(status.get("last_turn"), client)
        failed = label is not None and label["kind"] == account_errors.CONTEXT_FULL
        tokens = usage.get("tokens")
        if not failed and not (table.compacted_here(client) and isinstance(tokens, int) and tokens >= limit(usage.get("window"))):
            return False
        with labelled(self.database, 'native_chat.compaction.end_unconfirmed'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, agent_id)
            ordubashy = configured_ordubashy(uow) == agent_id
        if not failed and tokens < limit(usage.get("window"), ordubashy=ordubashy):
            return False
        if waiting is None or waiting["reason"] not in REASONS:
            return False
        workspace = agent_workspace_of(self.runtime.paths, agent_id)
        marker = compaction_opening.staged(workspace, waiting["id"])
        if (not marker or not marker.get("paused") or marker.get("published") or marker.get("received") != status["session_id"]
                or self._delivered(marker, status)):
            return False
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            current, _ = self.handoff.rows(uow, agent_id)
            if current is None or current["id"] != waiting["id"]:
                return False
            self._close_expired(uow, agent_id, workspace, current)
            # The attempt of a block exit: that block ended with it, and a failure below is a block of its own.
            self.handoff.release(uow, agent_id)
            if failed:
                self._block(uow, agent_id, current["id"], status)
        LOG.warning("The unconfirmed opening of %s has expired: the conversation that may hold it is full", agent_id)
        if failed:
            self._close_blocked(agent_id)
        return True

    def _close_expired(self, uow, agent_id, workspace, row) -> None:
        """Close ``row`` as not opened and remove its staged opening."""
        unanswered = self.handoff.opening(self._context(agent_id, uow), uow)["unanswered"]
        compaction_opening.abandon(workspace, row["id"])     # first: a marker left behind would block every open
        self.handoff.opened(uow, row["id"], unanswered, closed=None, session=None, expired=True)
        store.bump(uow.connection, agent_id)

    @staticmethod
    def _tries(request) -> int:
        """How many times an opening was started for this row."""
        tries = request.get("tries")
        return tries if isinstance(tries, int) and not isinstance(tries, bool) and tries > 0 else 0

    def _owner_expired(self, row) -> bool:
        """An owner ask with no filing cannot hold the composer open indefinitely."""
        if row is None or row["reason"] != "owner" or (row["filed_at"] and row["filed_at"] >= row["requested_at"]):
            return False
        try:
            requested = datetime.fromisoformat(row["requested_at"].replace("Z", "+00:00"))
            if requested.tzinfo is None:
                requested = requested.replace(tzinfo=timezone.utc)
            now = self.handoff.clock()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            return (now.astimezone(timezone.utc) - requested.astimezone(timezone.utc)).total_seconds() > ABANDON_SECONDS
        except (TypeError, ValueError, AttributeError):
            return False

    def _abandon_owner(self, agent_id) -> bool:
        """Close an old, unfiled owner row without a conversation link once no in-memory flow owns it."""
        with labelled(self.database, 'native_chat.compaction.abandon'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, agent_id)
        if not self._owner_expired(waiting):
            return False
        abandoned = False
        with self._write() as uow:
            self.runtime.application.ensure_writes_open(uow)
            current, _ = self.handoff.rows(uow, agent_id)
            if current is not None and current["id"] == waiting["id"] and self._owner_expired(current):
                self.handoff.opened(uow, current["id"], (), closed=None, session=None)
                store.bump(uow.connection, agent_id)
                abandoned = True
        if abandoned:
            compaction_opening.abandon(agent_workspace_of(self.runtime.paths, agent_id), waiting["id"])
            LOG.warning("Owner-requested compaction of %s was abandoned after 30 minutes without a handoff", agent_id)
        return abandoned

    def _watch(self, agent_id, host, status) -> None:
        """No flow: continue the one this conversation's row holds, or start one when the context has reached the limit or the
        last turn failed because it is full."""
        if status.get("state") != "ready" or status.get("phase") in ("starting", "closing"):
            return
        if not table.compacted_here(status.get("client") or table.CLAUDE):
            return                           # a client this does not know keeps its own compaction
        with labelled(self.database, 'native_chat.compaction.watch'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, agent_id)
            ordubashy = configured_ordubashy(uow) == agent_id
        request = (waiting["request_json"] or {}) if waiting else {}
        flow = {"agent_id": agent_id, "session": status["session_id"], "stage": "asked", "row": None, "reason": REASON,
                "note": None, "asks": 1, "text": None, "sent": False, "asked_at": self._clock(), "accepted_at": None,
                "stopping": None, "tries": 0, "interrupted": False, "filed": False, "cause": None,
                "transcript": status.get("transcript_path"), "client": status.get("client") or table.CLAUDE}
        if waiting is not None and waiting["reason"] == "owner" and request.get("session_id") != flow["session"]:
            with self._write() as uow:
                self.runtime.application.ensure_writes_open(uow)
                current = uow.repository(TABLE).get(waiting["id"])
                if current is not None and not current["opened_at"] and current["reason"] == "owner":
                    # Another conversation gets an ask of its own: only the first-ask time goes with the row.
                    request = {key: value for key, value in (current["request_json"] or {}).items()
                               if key not in ("accepted_at", "stopping_at", "tries")}
                    request.update(session_id=flow["session"],
                                   first_asked_at=request.get("first_asked_at") or current["requested_at"])
                    uow.repository(TABLE).update(current["id"], {"request_json": request})
                    waiting = uow.repository(TABLE).get(current["id"])
                else:
                    waiting = None
        if waiting is not None and waiting["reason"] in REASONS and request.get("session_id") == flow["session"]:
            asks = request.get("asks")
            flow.update(row=waiting["id"], reason=waiting["reason"], note=request.get("note"), cause=request.get("cause"),
                        asks=asks if isinstance(asks, int) and 1 <= asks <= MAX_ASKS else 1, tries=self._tries(request))
            accepted = self._since(request.get("accepted_at"))
            if accepted is not None:
                flow.update(asked_at=accepted, accepted_at=request["accepted_at"])
            flow["stopping"] = self._since(request.get("stopping_at"))
            self._flows[agent_id] = flow
            return
        usage = status.get("usage") if isinstance(status.get("usage"), dict) else {}
        tokens = usage.get("tokens")
        # A turn that died on a full context often leaves no reading. A later turn replaces ``last_turn``, and a fresh
        # conversation has a host of its own, so one error is acted on once.
        label = account_errors.label_of(status.get("last_turn"), flow["client"])
        full = label is not None and label["kind"] == account_errors.CONTEXT_FULL
        if full:
            flow["cause"] = account_errors.CONTEXT_FULL
        if isinstance(tokens, int):
            # No notice goes out before the limit: a "conversation is getting full, start no new long work" notice would make
            # agents put off owner requests until the handoff, and an agent that stops working stops filling its context, so
            # the handoff it waits for would come much later.
            maximum = limit(usage.get("window"), ordubashy=ordubashy)
            if tokens < maximum and not full:
                return
            flow["usage"] = {"tokens": tokens, "window": usage.get("window"), "limit": maximum}
        elif not full:
            return
        self._flows[agent_id] = flow
        self._send(flow, host)

    def _usage(self, agent_id, status) -> dict:
        """The host's reading (``tokens``, ``window``), completed for the size guard: a provider whose live stream carries no
        numbers is measured by its transcript, and a session's model may state a smaller context than its client reports."""
        usage = dict(status["usage"]) if isinstance(status.get("usage"), dict) else {}
        if not isinstance(usage.get("tokens"), int):
            path = status.get("transcript_path")
            try:
                size = os.path.getsize(path)
            except (OSError, TypeError, ValueError):
                size = None
            if size is not None:
                if self._measured.get(agent_id, ())[:2] != (path, size):
                    self._measured[agent_id] = (path, size, transcript_tokens(path))
                usage["tokens"] = self._measured[agent_id][2]
        try:
            with labelled(self.database, 'native_chat.compaction.model'), self.database.read() as uow:
                row = sessions.get(uow.connection, agent_id)
            own = session_models.entry_for_row(self.runtime.paths, row).get("context_tokens") if row else None
        except (DomainError, sqlite3.Error):
            own = None
        if own and not (isinstance(usage.get("window"), int) and 0 < usage["window"] < own):
            usage["window"] = own
        return usage

    def _client_compacted(self, agent_id, status) -> None:
        """One warning line each time the host says the client compacted this conversation by itself (``client_compacted`` in
        its status: Codex on a model whose window could not be raised past its own compaction point). Nothing is stored."""
        found = status.get("client_compacted")
        count = found.get("count") if isinstance(found, dict) else None
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return
        seen = (status["session_id"], count)
        if self._compacted.get(agent_id) == seen:
            return
        self._compacted[agent_id] = seen
        LOG.warning("The client of %s compacted its conversation %s by itself (%s time(s) in this session, last at %s)",
                    agent_id, status["session_id"], count, str(found.get("at"))[:40])

    # ----- asked: wait for the filing ---------------------------------------------------------------------------------

    def _asked(self, flow, host, status) -> None:
        now = self._clock()
        if flow["cause"] is None:
            label = account_errors.label_of(status.get("last_turn"), flow["client"])
            if label is not None and label["kind"] == account_errors.CONTEXT_FULL:
                # Asked for another reason, and the conversation is full all the same: its replacement is a recovery from that.
                flow["cause"] = account_errors.CONTEXT_FULL
                if flow["row"] is not None:
                    self._keep(flow, cause=flow["cause"])
        if flow["row"] is not None:
            with labelled(self.database, 'native_chat.compaction.asked'), self.database.read() as uow:
                row = uow.repository(TABLE).get(flow["row"])
            if row is None or row["opened_at"]:
                self._flows.pop(flow["agent_id"], None)
                return
            flow["filed"] = bool(row["filed_at"]) and row["filed_at"] >= row["requested_at"]
        if flow["filed"] and flow["stopping"] is None:
            self._stop(flow, now)
        if flow["stopping"] is not None:
            self._stopping(flow, host, status, now)
            return
        overdue = flow["accepted_at"] is not None and now - flow["asked_at"] > ASK_SECONDS
        if not flow["sent"]:
            if flow["row"] is not None and flow["text"] is None and self._seen(host, flow).get("seen"):
                flow["sent"] = True          # a flow continued from its row: this host already has the request
                self._accepted(flow)
            elif overdue:
                self._give_up(flow, now)     # the time ran out while no flow was kept: this host is not asked again
            else:
                self._send(flow, host)
            return
        seen = self._seen(host, flow)
        if not seen:
            return                           # the host did not answer; ask it again on the next pass
        if not seen.get("seen"):
            flow["sent"] = False             # another host of the same conversation: it never got the request
            return
        finished = bool(seen.get("finished"))
        if finished and flow["asks"] < MAX_ASKS:
            flow.update(asks=flow["asks"] + 1, text=None, sent=False, accepted_at=None)     # once more, in its own turn
            self._send(flow, host)
        elif finished or now - flow["asked_at"] > ASK_SECONDS:
            self._give_up(flow, now)

    def _give_up(self, flow, now) -> None:
        LOG.warning("No handoff was filed by %s; its conversation is closed without one", flow["agent_id"])
        self._stop(flow, now)

    def _seen(self, host, flow) -> dict:
        try:
            reply = host.client.lookup(self._message_uuid(flow["row"], flow["asks"]))
        except Exception:  # noqa: BLE001
            return {}
        return reply if isinstance(reply, dict) and reply.get("status") == "ok" else {}

    def _send(self, flow, host) -> None:
        """Ask for the handoff: fix what it answers for (the row), then hand the request to the host. A request the host does not
        take now is sent again on the next pass with the same id, so it is taken once."""
        if flow["text"] is None:
            context = {**flow.get("usage", {}), "session_id": flow["session"], "asks": flow["asks"]}
            if flow.get("note") is not None:
                context["note"] = flow["note"]
            if flow.get("cause") is not None:
                context["cause"] = flow["cause"]
            if flow["accepted_at"] is not None:
                context["accepted_at"] = flow["accepted_at"]      # the same ask, handed to another host
            with self._write() as uow:
                self.runtime.application.ensure_writes_open(uow)
                flow["row"], request = self.handoff.ask(self._context(flow["agent_id"], uow), uow,
                                                        reason=flow.get("reason", REASON), context=context,
                                                        ends_turn=flow["client"] == table.CLAUDE)
            flow["text"] = wrapped(REQUEST_TAG, (AGAIN if flow["asks"] > 1 else "") + request)
        try:
            reply = host.client.send(flow["text"], self._message_uuid(flow["row"], flow["asks"]), True)
        except Exception:  # noqa: BLE001 - unanswered: the same id is sent again
            LOG.debug("The handoff request did not reach the session of %s", flow["agent_id"], exc_info=True)
            return
        if isinstance(reply, dict) and reply.get("status") == "ok":
            flow["sent"] = True
            self._accepted(flow)

    def _stopping(self, flow, host, status, now) -> None:
        """The handoff is filed (or given up on): the conversation is replaced once its turn has ended, and with it the turn of
        an input that waited in the client meanwhile: closed before that, its text would reach nobody. A turn that goes on is
        interrupted after ``STOP_SECONDS``, and replaced shortly after whatever it does. A conversation that is over
        (``ended``) is replaced at once: nothing is left to wait for, and nothing is stopped."""
        waited = now - flow["stopping"]
        if status.get("phase") != "idle" and not flow.get("ended") and waited <= STOP_SECONDS + CLOSE_SECONDS:
            if waited > STOP_SECONDS and not flow["interrupted"] and host is not None:
                flow["interrupted"] = True
                try:
                    host.client.interrupt()
                except Exception:  # noqa: BLE001 - closing the session ends the turn as well
                    LOG.debug("The turn of %s could not be interrupted", flow["agent_id"], exc_info=True)
            return
        self._replace(flow, status)

    # ----- replacing: close, then open the next conversation ----------------------------------------------------------

    def _replace(self, flow, status) -> None:
        with labelled(self.database, 'native_chat.compaction.replace'), self.database.read() as uow:
            waiting, _ = self.handoff.rows(uow, flow["agent_id"])
            profile = self._profile(flow["agent_id"], uow)
        if waiting is None or waiting["id"] != flow["row"] or waiting["reason"] not in REASONS or profile is None:
            self._flows.pop(flow["agent_id"], None)
            return
        if flow["tries"] >= OPEN_TRIES:
            LOG.warning("The conversation of %s was not replaced: every attempt was used", flow["agent_id"])
            workspace = agent_workspace_of(self.runtime.paths, flow["agent_id"])
            self._end_opening(flow, compaction_opening.staged(workspace, flow["row"]))
            return
        tries = flow["tries"] + 1
        self._keep(flow, tries=tries)
        flow.update(stage="replacing", transcript=status.get("transcript_path") or flow.get("transcript"),
                    client=status.get("client") or flow.get("client") or table.CLAUDE,
                    profile=profile, tries=tries, outcome=None, started=self._clock())
        self._spawn(self._replacing, flow)

    def _replacing(self, flow) -> None:
        """On a thread of its own: the opener closes the conversation and opens a fresh one with the opening, all under the
        agent's flight (``SessionOpener.replace``). ``flow["outcome"]`` says how it went; the backend's pass records it."""
        try:
            workspace = agent_workspace_of(self.runtime.paths, flow["agent_id"])
            marker = compaction_opening.staged(workspace, flow["row"])
            session = marker.get("received") if marker else None
            if session is None:
                session = self.chat.opener.replace(flow["profile"], flow["session"], lambda: self._opening(flow),
                                                   "compaction:" + flow["row"], close_seconds=CLOSE_SECONDS, handoff=True)
            flow["queued_at"] = self._clock()
            flow["outcome"] = ("opened", session)
        except Exception as error:  # noqa: BLE001 - reported to the pass, which decides whether to try again
            LOG.info("Replacing the conversation of %s failed", flow["agent_id"], exc_info=True)
            flow["outcome"] = ("failed", str(getattr(error, "code", None) or type(error).__name__))

    def _opening(self, flow) -> str:
        """The opening, composed once the closed conversation can take nothing more: an owner's message that reached it while
        it was closing is in it, and so is the agent's current startup briefing, composed now, because AGENTS.md no longer
        holds it."""
        if "opening_text" in flow:
            return flow["opening_text"]

        briefing = startup_briefing.compose(self.runtime, flow["agent_id"])
        tail = transcript_tail(flow["transcript"], flow.get("client"))
        with labelled(self.database, 'native_chat.compaction.opening'), self.database.read() as uow:
            context = self._context(flow["agent_id"], uow)
            opening = self.handoff.opening(context, uow, tail=tail)
            waiting, _ = self.handoff.rows(uow, flow["agent_id"])
        if opening is None or opening["id"] != flow["row"]:
            raise DomainError("no_handoff", "The handoff this conversation was closed for is no longer waiting")
        predecessor = flow.get("session") or (waiting["request_json"] or {}).get("session_id")
        if not predecessor:
            raise DomainError("no_handoff", "The compaction has no previous conversation")
        # The closed process took its background work with it, and the handoff may still count on it.
        left = background_left.note(flow["transcript"], clean=scrub)
        parts = (wrapped(OPENING_TAG, opening["text"]), wrapped(BACKGROUND_TAG, left) if left else "",
                 wrapped(BRIEFING_TAG, briefing))
        text = "\n\n".join(filter(None, parts))
        compaction_opening.stage(agent_workspace_of(self.runtime.paths, flow["agent_id"]), flow["row"], predecessor,
                                 text, opening["unanswered"])
        flow.update(opening=opening, opening_text=text, unanswered=opening["unanswered"])
        return text

    def _end_opening(self, flow, marker) -> None:
        """Give up on the automatic attempts: pause the staged opening, if there is one, and clear the count and the time
        stopping began, so that a later input or owner retry has ``OPEN_TRIES`` and a stop wait of its own."""
        if marker:
            compaction_opening.pause(agent_workspace_of(self.runtime.paths, flow["agent_id"]), flow["row"],
                                     stamp(self._wall()))
        self._keep(flow, tries=0, stopping_at=None)
        self._flows.pop(flow["agent_id"], None)

    def _replaced(self, flow) -> None:
        outcome = flow["outcome"]
        if outcome is None or flow.get("inline"):
            return
        workspace = agent_workspace_of(self.runtime.paths, flow["agent_id"])
        marker = compaction_opening.staged(workspace, flow["row"])
        received = marker.get("received") if marker else None
        if received and outcome != ("opened", received):
            flow["queued_at"] = self._clock()
            flow["outcome"] = outcome = ("opened", received)
        if outcome[0] == "opened":
            if marker and marker.get("received") == outcome[1]:
                if not marker.get("published"):
                    _, status = self._host(flow["agent_id"])
                    seen = bool(status and status["session_id"] == outcome[1] and _opening_seen(status, marker["text"]))
                    if not seen:
                        if self._clock() - flow["queued_at"] >= OPENING_RECEIPT_SECONDS:
                            LOG.warning("Could not confirm publication of %s's compaction opening", flow["agent_id"])
                            self._end_opening(flow, marker)
                        return
                    compaction_opening.publish(workspace, flow["row"], outcome[1])
                with self._write() as uow:
                    self.runtime.application.ensure_writes_open(uow)
                    self.handoff.opened(uow, flow["row"], flow["unanswered"], closed=flow["session"], session=outcome[1])
                    if self.handoff.release(uow, flow["agent_id"]):
                        store.bump(uow.connection, flow["agent_id"])
                compaction_opening.abandon(workspace, flow["row"])
                LOG.info("The conversation of %s was replaced by %s", flow["agent_id"], outcome[1])
                self._flows.pop(flow["agent_id"], None)
                return
            _, status = self._host(flow["agent_id"])
            if status and status["session_id"] == outcome[1]:
                if self._clock() - flow["queued_at"] < OPENING_RECEIPT_SECONDS:
                    return
                self.managed.close(flow["agent_id"], "graceful")
            flow["outcome"] = outcome = ("failed", "opening_not_received")
        if outcome[1] in ("agent_off", "no_handoff") or flow["tries"] >= OPEN_TRIES:
            LOG.warning("The conversation of %s was not replaced: %s", flow["agent_id"], outcome[1])
            self._end_opening(flow, marker)
        elif self._clock() - flow["started"] >= RETRY_SECONDS:
            self._keep(flow, tries=flow["tries"] + 1)
            flow.update(tries=flow["tries"] + 1, outcome=None, started=self._clock())
            self._spawn(self._replacing, flow)


__all__ = ["CompactionController", "limit", "transcript_tail"]
