"""The transcript producer of the Trace (``docs/TRACE.md`` section 2, producer ``transcript``).

It reads the records of an archived conversation (Claude Code or Codex) in order and turns them into events: what the owner
said, what the agent replied and thought, every tool call paired with its result, agent messages, Signoffs raised, system
inputs and notices. One parser instance is fed the records of one conversation, in slices; ``state_dump`` is what the next
slice needs (the byte offset after the last complete record, the turn in progress, the tool calls still waiting for a result,
the "conversation started" decision). Nothing here touches a database or the archive: the caller (``indexer.py``) hands in
records, joins and a way to re-read one record.

Classification and pairing cover owner chat versus Telegram versus nudge
versus recovery versus wake and handoff markers, ``queued_command`` attachments, several queued sends merged into one record,
tool_use and tool_result pairing across slices, results Claude Code moved to a file, the specialised tool kinds, and
``session_start`` from a handoff.

Actors: the agent's own records are ``agent:<agent_id>``, the owner's inputs ``owner``, system inputs ``system`` and other
Claude sessions that sent a message ``peer:<name>``.

``event_parts(instance_root, event)`` returns the bodies of one event (its text, a tool call's input and result, a handoff) from
the captured transcript, resolving results that were moved to a file from the archived ``tool-results/`` folder.
"""

from __future__ import annotations

import base64
from collections import Counter
from datetime import datetime
import json
import re
import sqlite3

from qorqut.transcript_provenance import is_compaction
from qorqut.native_chat.compaction import ended_within_cut_window
from qorqut.oncall.actions import unmarked

from . import store

PRODUCER = store.PRODUCER_TRANSCRIPT
# Bump when the rules that decide what is emitted change: the stored state of an older version is dropped and the conversation
# is indexed again from byte 0.
STATE_VERSION = 1

PERSISTED_RE = re.compile(r"Full output saved to: (\S[^\n]*)")
TOO_LARGE_RE = re.compile(r"^Error: result \([^)]*\) exceeds maximum allowed tokens\. Output has been saved to (\S+)")
CROSS_SESSION_RE = re.compile(
    r'<cross-session-message from="([^"]*)"(?: from-name="([^"]*)")?(?: from-mode="([^"]*)")?>\n?(.*?)\n?(?:</cross-session-message>|$)', re.S)
SUMMARY_TAG_RE = re.compile(r"<summary>(.*?)</summary>", re.S)
NOTICE_TAG_RES = {name: re.compile(rf"<{name}>(.*?)</{name}>", re.S) for name in ("task-id", "tool-use-id", "status")}
SYSTEM_INPUT_RE = re.compile(
    r'<qorqut-system-input id="([^"]*)" type="([^"]*)">\n?(.*?)\n?</qorqut-system-input>', re.S)
TG_CORRELATION_RE = re.compile(r"\(correlation ([^)\s]+)\)")
TG_MESSAGE_RE = re.compile(r"\[Telegram message ([^\]\s]+)\]\n?")
TG_REPLY_RE = re.compile(r'^Qorqut owner reply via Telegram on your Signoff "(.*)" \(note ([^)\s]+)\)')
TG_LEAD_RE = re.compile(r"^(\[(?:In reply to|Request )[^\n]*\])\n")
STATUS_RE = re.compile(r'^\{\s*(?:"request_id"\s*:\s*"[^"]*"\s*,\s*)?"status"\s*:\s*"([A-Za-z_]+)"')
ERROR_CODE_RE = re.compile(r'"error"\s*:\s*\{\s*"code"\s*:\s*"([A-Za-z_]+)"')
OUTCOME_PREFIX_RE = re.compile(r'^\{\s*"(operation_statuses|browser_outcome)"\s*:\s*')

# Delivered text that is not an event: slash commands and their output, hook and system reminders, compaction summaries.
SKIP_PREFIXES = ("<command-", "<local-command", "<system-reminder>", "This session is being continued", "[Image")

KEY_ORDER = ("title", "task_id", "signoff_id", "project_id", "to", "recipient", "to_agent_id", "chat_id", "agent_id", "subject",
             "url", "site", "query", "q", "message_id", "event_ids", "action", "path", "file_path", "command", "skill",
             "description", "name", "id", "request_key")
TEXT_KEYS = ("message", "text", "body", "note", "summary")
TARGET_KEYS = ("to", "recipient", "to_agent_id", "chat_id")

# What a tool call is, decided by its name alone, so the id of its event never changes.
AGENT_SEND_TOOLS = frozenset({"agents_message_send", "management_message_send"})
# Section 2: mail-read tools are Fastmail get and Gmail get and search.
EMAIL_READ_TOOLS = frozenset({"fastmail_message_get", "fastmail_thread_get", "gmail_message_get", "gmail_thread_get",
                              "gmail_messages_search"})
BROWSER_TOOLS = frozenset({"browser_turn", "agent_browser_manage", "website_sign_in"})
GMAIL_SERVER = "claude_ai_Gmail"
GMAIL_READ_PREFIXES = ("search_", "get_", "list_", "read_")   # the Gmail connector's read tools
LOCAL_SERVERS = (None, "qorqut", "whatsapp-personal")
IMAGE_PLACEHOLDER = "[image]"

# A conversation opened from a handoff gets that handoff as its start. A file with none gets a plain "conversation started"
# event once it has this many records or its first record is this many seconds old (a handoff arrives within a second of a
# conversation opening, so a young file may still be waiting for it).
START_AFTER_RECORDS = 40
START_GRACE_SECONDS = 120

MERGE_STARTS = ("<qorqut-system-input", "Qorqbot was just updated on")
# The one fixed line Qorqbot types into a terminal-mode session it starts with nothing waiting (``managed_runtime.clients.
# TAKE_UP_WORK``). The opener sends the same line inside ``<qorqut-wake>``. It is a system input, never the owner's words.
TAKE_UP_WORK = "Take up your work: read your Todo and inbox and continue."
INPUT_TYPES = {
    "nudge": ("inbox_nudge",), "bootstrap_recovery": ("bootstrap_recovery",),
    "owner_chat": ("chat", "broadcast", "direct_message"), "owner_telegram": ("telegram",),
    "notice": ("chat",),          # the service's "Qorqbot was just updated" notice goes through the chat path
}
CODEX_NUDGE_PREFIXES = ("New inbox events are available", "Your inbox has pending updates")
CODEX_RECOVERY_PREFIXES = ("The session helper has refreshed",)
CODEX_SKIP_PREFIXES = ("Inbox watcher", "Inbox reminders paused", "Preparation is available again", "Recovery update from Codex",
                       "Sent by Codex", "<in-app-browser-context", "$role")

# Largest piece of a moved-out tool result that is read for status, summary and search text.
PERSISTED_READ_CHARS = 300_000
SEARCH_RESULT_CHARS = 2_000


def special_kind(server, tool) -> str:
    """The Trace kind of a tool call."""
    if tool in AGENT_SEND_TOOLS:
        return "agent_message_sent"
    if tool.startswith("signoffs_") and tool.endswith("_create"):
        return "signoff_raised"
    if tool in EMAIL_READ_TOOLS or (server == GMAIL_SERVER and tool.startswith(GMAIL_READ_PREFIXES)):
        return "email_read"
    if tool in BROWSER_TOOLS or tool.startswith("browser_"):
        return "browser_action"
    return "tool_call"


def full_by_default(kind: str, refs: dict | None = None) -> int:
    """Section 4: the owner's messages, the agents' messages and the owner's interaction are full; the rest is a summary line."""
    if kind in ("owner_message", "owner_interrupt", "agent_message_sent", "signoff_raised"):
        return 1
    return 1 if kind == "assistant_text" and (refs or {}).get("final") else 0


# ----- small helpers --------------------------------------------------------------------------------------------------------

def split_tool_name(name: str):
    """``mcp__qorqut__tasks_get`` -> ``('qorqut', 'tasks_get')``; ``Bash`` -> ``(None, 'Bash')``. The old server name
    ``bazarlyk`` is the same server as ``qorqut``."""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return ("qorqut" if parts[1] == "bazarlyk" else parts[1]), parts[2]
    return None, name


def display_name(server, tool) -> str:
    return tool if server in LOCAL_SERVERS else f"{server}:{tool}"


def fmt_duration(seconds):
    if seconds is None or seconds < 0:
        return ""
    if seconds < 1:
        return f"{round(seconds * 1000)} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    return f"{int(seconds // 60)} m {int(round(seconds % 60))} s"


def _ts(value):
    try:
        return store.norm_ts(value)
    except ValueError:
        return None


def seconds_between(start, end):
    start, end = _ts(start), _ts(end)
    if not start or not end:
        return None
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
    return (datetime.strptime(end, fmt) - datetime.strptime(start, fmt)).total_seconds()


def parse_json(text, limit=300_000):
    if not isinstance(text, str) or len(text) > limit:
        return None
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def scalar_text(value, cut=60):
    if isinstance(value, (list, tuple)):
        items = [str(x) for x in value if isinstance(x, (str, int, float))]
        text = ",".join(items[:8])
        if len(items) > 8:
            text += ",…"
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value)
    else:
        return ""
    text = " ".join(text.split())
    return text if len(text) <= cut else text[:cut - 1] + "…"


def key_args(inp) -> str:
    """The few arguments worth a line: title or id, recipient, subject, url, a snippet of the text."""
    if not isinstance(inp, dict):
        return ""
    parts = []
    for key in KEY_ORDER:
        text = scalar_text(inp.get(key))
        if text:
            parts.append(f'"{text}"' if key == "title" else f"{key}={text}")
        if len(parts) >= 3:
            break
    for key in TEXT_KEYS:
        text = scalar_text(inp.get(key), 70)
        if text:
            parts.append(f'{key}="{text}"')
            break
    operations = inp.get("operations")
    if isinstance(operations, list):
        names = [str(o.get("operation")) for o in operations if isinstance(o, dict) and o.get("operation")]
        if names:
            parts.append("[" + ", ".join(names[:6]) + (", …" if len(names) > 6 else "") + "]")
    return " ".join(parts)


def compose(main: str, tail: str) -> str:
    """Summary line: ``main`` cut so that ``tail`` always survives within 200 characters."""
    return store.one_line(main, max(store.SUMMARY_MAX - len(tail), 20)) + tail


def flatten_blocks(content, image_note=True) -> str:
    """Text of a message or result content: a string, or a list of content blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False)
    parts = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text") or "")
        elif kind == "image":
            media = (block.get("source") or {}).get("media_type", "")
            parts.append(f"[image {media}]".replace(" ]", "]") if image_note else IMAGE_PLACEHOLDER)
        elif kind == "document":
            parts.append("[document]")
        elif kind == "tool_reference":
            parts.append(f"[tool_reference {block.get('tool_name', '')}]".replace(" ]", "]"))
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    return "\n".join(parts)


def classify_input(text: str, origin_kind):
    """What a delivered input is. Returns ``(cls, info)``; ``cls`` is ``None`` for things that are not events (slash commands,
    service notices, relays of other sessions, compaction summaries)."""
    body = text.lstrip()
    if body.startswith("<qorqut-system-input"):
        found = SYSTEM_INPUT_RE.match(body)
        if found and found.group(2) in ("inbox_nudge", "bootstrap_recovery"):
            return ("nudge" if found.group(2) == "inbox_nudge" else "bootstrap_recovery"), {
                "marker": found.group(1), "text": found.group(3)}
        return None, {"label": "qorqut-system-input"}
    if body.startswith("<qorqut-wake>") or body.strip() == TAKE_UP_WORK:
        return "wake", {"text": body}
    if body.startswith("<qorqut-handoff-request>"):
        return "handoff_request", {"text": text}
    if body.startswith("<qorqut-handoff>"):
        return "handoff", {"text": text}
    if body.startswith("Qorqut owner message via Telegram (correlation "):
        correlation = TG_CORRELATION_RE.search(body)
        marker = TG_MESSAGE_RE.search(body)
        info = {"correlation": correlation.group(1) if correlation else None}
        if marker:
            info["telegram_message_id"] = marker.group(1)
            rest = body[marker.end():]
        else:
            rest = body.split("\n\n", 1)[1] if "\n\n" in body else body
        context = []
        while True:
            lead = TG_LEAD_RE.match(rest)
            if not lead:
                break
            context.append(lead.group(1))
            rest = rest[lead.end():]
        if context:
            info["telegram_context"] = context
        info["text"] = rest
        return "owner_telegram", info
    if body.startswith("Qorqut owner reply via Telegram on your Signoff"):
        found = TG_REPLY_RE.match(body.split("\n", 1)[0])
        return "owner_telegram", {"signoff_title": found.group(1) if found else None,
                                  "signoff_note_id": found.group(2) if found else None,
                                  "text": body.split("\n\n", 1)[1] if "\n\n" in body else body}
    if body.startswith("[Request interrupted by user"):
        return "owner_interrupt", {"text": body}
    if body.startswith("<task-notification"):
        return "notice", {"notice": "task_notification", "text": text}
    if body.startswith("Qorqbot was just updated on"):
        return "notice", {"notice": "update", "text": text}
    if body.startswith(("Another Claude session sent a message", "<cross-session")):
        return "notice", {"notice": "peer", "text": text}
    if body.startswith("<qorqut-"):
        return "notice", {"notice": "qorqut_notice", "text": text}
    for prefix in SKIP_PREFIXES:
        if body.startswith(prefix):
            return None, {"label": prefix.strip("<>[ ")}
    if origin_kind == "human":
        return "owner_chat", {"text": text}
    return None, {"label": f"origin={origin_kind}"}


def notice_event(info):
    """``(actor, summary, body, refs)`` of a ``system_notice``; the summary is the first line of the notice. Another Claude
    session that sent a message is the peer ``peer:<name>``."""
    text, kind = info["text"], info["notice"]
    refs = {"notice": kind}
    actor, body = "system", text
    first = None
    if kind == "task_notification":
        for name, regex in NOTICE_TAG_RES.items():
            found = regex.search(text)
            if found:
                refs[name.replace("-", "_")] = found.group(1).strip()
        found = SUMMARY_TAG_RE.search(text)
        first = found.group(1).strip() if found else None
    elif kind == "peer":
        found = CROSS_SESSION_RE.search(text)
        if found:
            refs.update({k: v for k, v in {"peer_socket": found.group(1), "peer_name": found.group(2),
                                           "peer_mode": found.group(3)}.items() if v})
            body = found.group(4)
            name = found.group(2) or found.group(1)
            if name:
                actor = "peer:" + name
    if first is None:
        lines = [line.strip() for line in body.splitlines() if line.strip()]
        first = next((line for line in lines if not (line.startswith("<") and line.endswith(">"))), lines[0] if lines else kind)
    return actor, first, body, refs


def interrupt_summary(text):
    return "interrupted the request (during a tool call)" if "for tool use" in text[:60] else "interrupted the request"


def split_segments(text: str):
    """One delivered record can hold several inputs (Claude Code merges queued sends into one turn): the
    ``<qorqut-system-input>`` blocks and whatever plain text sits around them, in order."""
    # Only a record that starts with a system input (or the service's update notice) is a merge of several inputs; handoffs,
    # handoff requests and the like quote system inputs inside their own text.
    if not text.lstrip().startswith(MERGE_STARTS):
        return [text]
    parts, position = [], 0
    for found in SYSTEM_INPUT_RE.finditer(text):
        before = text[position:found.start()]
        if before.strip():
            parts.append(before.strip())
        parts.append(found.group(0))
        position = found.end()
    tail = text[position:]
    if tail.strip():
        parts.append(tail.strip())
    return parts or [text]


def nudge_summary(info, input_row, attempt):
    source_key = (input_row or {}).get("source_key") or ""
    text = " ".join((info.get("text") or "").split())
    if source_key.startswith("attention:"):
        return "attention reminder: " + text
    if source_key.startswith("extension-timed:"):
        return "extension note: " + text
    pending = len(attempt["event_ids"]) if attempt else 0
    return f"inbox nudge ({pending} pending)" if pending else "inbox nudge"


# ----- joins from the operations database -----------------------------------------------------------------------------------

def _loads(text):
    if not text:
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class Joins:
    """What the operations database knows about one conversation: its ``native_inputs`` (the time an owner or system input was
    queued and its ids), the replies ``native_replies`` marked as final, the agent's ``compactions`` and the nudge attempts.

    ``conn`` is any connection that can read those tables (each table is optional: what is missing is not joined). The rows
    of one conversation are loaded once, and a marker or nudge attempt is looked up when asked for."""

    def __init__(self, conn=None, agent_id=None, provider=None, conversation_id=None, *, directory=None):
        self.conn, self.agent_id, self.provider, self.conv = conn, agent_id, provider, conversation_id
        self.directory = directory or {}  # lower-case agent name -> agent id
        self.inputs: dict[str, dict] = {}      # message uuid -> row
        self._markers: dict[str, dict | None] = {}
        self._attempts: dict[str, dict | None] = {}
        self.replies: dict[str, dict] = {}     # assistant message id -> row
        self.continues: dict[str, dict] = {}   # conversation id -> {prev, compaction_id}
        self.continued_by: dict[str, dict] = {}
        self.requests: dict[str, list] = {}    # conversation id -> [(requested_at, compaction_id, tokens)]
        self.session_ended_at = []
        self.finalized = False
        self.loaded = conn is not None
        if conn is not None:
            self._load()

    def _query(self, sql, params=()):
        try:
            return self.conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return []

    @staticmethod
    def _input(row) -> dict:
        evidence = _loads(row[5])
        return {"id": row[0], "input_type": row[1], "source_key": row[2], "marker": row[3], "metadata": _loads(row[4]),
                "created_at": _ts(row[6]), "state": row[7], "queued": evidence.get("queued"),
                "message_uuid": evidence.get("message_uuid")}

    _INPUT_COLUMNS = "id, input_type, source_key, marker, metadata_json, evidence_json, created_at, state"

    def _load(self):
        ended = self._query(
            "SELECT ended_at FROM native_sessions WHERE agent_id=? AND provider=? AND conversation_id=? AND ended_at IS NOT NULL",
            (self.agent_id, self.provider, self.conv))
        self.session_ended_at = [row[0] for row in ended]
        captures = self._query(
            "SELECT finalized FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?",
            (self.agent_id, self.provider, self.conv))
        self.finalized = bool(captures and captures[0][0])
        for row in self._query(
                f"SELECT {self._INPUT_COLUMNS} FROM native_inputs WHERE agent_id=? AND session_id IN "
                "(SELECT id FROM native_sessions WHERE agent_id=? AND conversation_id=?) ORDER BY created_at",
                (self.agent_id, self.agent_id, self.conv)):
            found = self._input(row)
            if found["message_uuid"]:
                old = self.inputs.get(found["message_uuid"])
                if not (old and old["state"] == "submitted" and found["state"] != "submitted"):
                    self.inputs[found["message_uuid"]] = found
            if found["marker"]:
                self._markers[found["marker"]] = found
        if self.provider == "claude":
            for row in self._query(
                    "SELECT id, identity_key, origin, user_work FROM native_replies "
                    "WHERE agent_id=? AND provider=? AND conversation_id=? AND identity_kind='native_id'",
                    (self.agent_id, self.provider, self.conv)):
                self.replies[row[1]] = {"id": row[0], "origin": row[2], "user_work": row[3]}
        for row in self._query("SELECT id, requested_at, request_json, opened_json FROM compactions WHERE agent_id=?",
                               (self.agent_id,)):
            request, opened = _loads(row[2]), _loads(row[3])
            closed = opened.get("closed") or request.get("session_id")
            new = opened.get("session")
            if new and closed:
                self.continues[new] = {"prev": closed, "compaction_id": row[0]}
                self.continued_by[closed] = {"next": new, "compaction_id": row[0]}
            if request.get("session_id"):
                self.requests.setdefault(request["session_id"], []).append((_ts(row[1]), row[0], request.get("tokens")))

    def by_marker(self, marker):
        if marker not in self._markers:
            rows = self._query(f"SELECT {self._INPUT_COLUMNS} FROM native_inputs WHERE marker=?", (marker,)) if self.conn else []
            self._markers[marker] = self._input(rows[0]) if rows else None
        return self._markers[marker]

    def attempt(self, attempt_id):
        if attempt_id not in self._attempts:
            rows = (self._query("SELECT kind, event_ids_json FROM inbox_nudge_attempts WHERE id=?", (attempt_id,))
                    if self.conn else [])
            ids = _loads_list(rows[0][1]) if rows else []
            self._attempts[attempt_id] = {"event_ids": ids, "kind": rows[0][0]} if rows else None
        return self._attempts[attempt_id]

    def session_cut(self, at):
        """Whether this native conversation ended within the shared cut window after ``at``."""
        return any(ended_within_cut_window(at, ended_at) for ended_at in self.session_ended_at)

    def input_for(self, cls, info, uuids, only_one=True):
        """The ``native_inputs`` row of one delivered input: by the exact marker of a system input, else by the record's uuid,
        source uuid or merged send uuids, preferring a row of the matching input type."""
        row = self.by_marker(info["marker"]) if info.get("marker") else None
        if row:
            return row
        found = [self.inputs[u] for u in uuids if u and u in self.inputs]
        for candidate in found:
            if candidate["input_type"] in INPUT_TYPES.get(cls, ()):
                return candidate
        return found[0] if (found and only_one) else None

    def nearest(self, conv, ts):
        """The compaction request whose time is closest to ``ts`` (within 15 minutes)."""
        best, best_gap = None, 900.0
        for row in self.requests.get(conv) or []:
            gap = seconds_between(row[0], ts)
            if gap is not None and abs(gap) <= best_gap:
                best, best_gap = row, abs(gap)
        return best

    def agent_by_name(self, name):
        return self.directory.get(name.lower()) if isinstance(name, str) else None


def _loads_list(text):
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return [i for i in value if isinstance(i, int)] if isinstance(value, list) else []


# ----- tool call events (Claude and Codex) ----------------------------------------------------------------------------------

def result_status(text, is_error, *, operation=None, parsed=None):
    status = None
    if isinstance(text, str):
        head = text.lstrip()
        if operation in {"operations_batch", "browser_turn"}:
            lead = OUTCOME_PREFIX_RE.match(head[:100])
            if lead:
                # A harness can retain the lead but cut the rest mid-JSON. Decode only the bounded first field
                # and let the existing short status parser inspect the envelope that follows it.
                try:
                    outcomes, end = json.JSONDecoder().raw_decode(head[:6000], lead.end())
                except (ValueError, RecursionError):
                    outcomes = None
                if outcomes is not None:
                    head = "{" + head[end:].lstrip().removeprefix(",")
                    if lead[1] == "browser_outcome" and isinstance(outcomes, dict):
                        status = outcomes.get("status") if outcomes.get("status") in ("failed", "uncertain") else None
                    elif isinstance(outcomes, list):
                        states = [row.get("status") for row in outcomes if isinstance(row, dict)]
                        status = next((state for state in ("uncertain", "failed", "incomplete") if state in states), None)
        found = STATUS_RE.match(head[:300])
        if found:
            envelope = found.group(1)
            if envelope == "error":
                error = parsed.get("error") if isinstance(parsed, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                if not isinstance(code, str):
                    match = ERROR_CODE_RE.search(head[:800])
                    code = match[1] if match else None
                status = f"error: {code}" if isinstance(code, str) and re.fullmatch(r"[A-Za-z_]+", code) else "error"
            elif envelope != "ok" or status is None:
                status = envelope
    if status is None and is_error:
        status = "error"
    return status


def _address(message, address):
    """``Name <addr>`` when the message's addressDisplayNames know the name, else the address."""
    for entry in message.get("addressDisplayNames") or []:
        if isinstance(entry, dict) and entry.get("emailAddress") == address and entry.get("displayName"):
            return f"{entry['displayName']} <{address}>"
    return address or ""


def _mail_text(message):
    head = [f"From: {_address(message, message.get('sender'))}",
            "To: " + ", ".join(_address(message, a) for a in message.get("toRecipients") or [])]
    if message.get("ccRecipients"):
        head.append("Cc: " + ", ".join(_address(message, a) for a in message["ccRecipients"]))
    head += [f"Date: {message.get('date') or ''}", f"Subject: {message.get('subject') or ''}"]
    body = message.get("plaintextBody") or message.get("htmlBody") or message.get("snippet") or ""
    return "\n".join(head) + "\n\n" + body


def gmail_read(tool, inp, data):
    """``(summary text, refs)`` of a Gmail connector read tool."""
    refs = {}
    if tool == "get_thread" and isinstance(data, dict) and isinstance(data.get("messages"), list) and data["messages"]:
        messages = [m for m in data["messages"] if isinstance(m, dict)]
        first = messages[0] if messages else {}
        sender = _address(first, first.get("sender"))
        refs.update({k: v for k, v in {"email_subject": first.get("subject"), "email_from": sender or None,
                                       "email_to": first.get("toRecipients") or None, "email_received_at": first.get("date"),
                                       "email_message_id": first.get("id"),
                                       "email_thread_id": data.get("id") or inp.get("threadId"),
                                       "email_message_count": len(messages)}.items() if v})
        count = f" ({len(messages)} messages)" if len(messages) > 1 else ""
        return (f"read email thread: {first.get('subject') or inp.get('threadId') or '?'}"
                + (f" · from {sender}" if sender else "") + count, refs)
    if tool == "get_message" and isinstance(data, dict):
        refs.update({k: v for k, v in {"email_message_id": data.get("id") or inp.get("messageId"),
                                       "email_thread_id": data.get("threadId")}.items() if v})
        subject = None
        raw = data.get("raw")
        if isinstance(raw, str):
            try:
                mail = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
                found = re.search(r"^Subject: (.*)$", mail, re.M)
                subject = found.group(1).strip() if found else None
            except (ValueError, TypeError):
                subject = None
        if subject:
            refs["email_subject"] = subject
        return f"read email: {subject or inp.get('messageId') or '?'}", refs
    if tool == "search_threads":
        query = inp.get("query")
        if query:
            refs["email_query"] = query
        threads = data.get("threads") if isinstance(data, dict) and isinstance(data.get("threads"), list) else None
        if threads is not None:
            refs["email_count"] = len(threads)
        count = f" → {len(threads)} threads" if threads is not None else ""
        return f"searched mail: {query or ''}{count}".strip(), refs
    return f"gmail {tool} {key_args(inp)}".strip(), refs


def _cmd_text(cmd):
    return " ".join(str(x) for x in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)


def browser_summary(inp):
    commands, single = inp.get("commands"), inp.get("command")
    lines = []
    if isinstance(commands, list):
        lines = [_cmd_text(c) for c in commands]
    elif single:
        lines = [_cmd_text(single)]
    if lines:
        return "; ".join(lines)
    text = f"browser {inp.get('action') or '?'}"
    return text + (f" {inp['handle']}" if inp.get("handle") else "")


def _recipient(inp, payload, joins):
    """``(target, agent id of the recipient or None)`` of an agent message."""
    message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
    agent = next((x for x in (message.get("recipient_id"), inp.get("to_agent_id")) if isinstance(x, str) and x), None)
    name = message.get("recipient_name") or inp.get("to")
    if agent is None and isinstance(name, str):
        agent = joins.agent_by_name(name)
    if agent:
        return "agent:" + agent, agent
    return (f"peer:{name}" if isinstance(name, str) and name else None), None


def tool_event(use, result_text, is_error, ts_end, ctx, *, resolved=True, extra_refs=None, status_override=None):
    """The event fields of one tool call. ``use`` = ``{id, name, input, ts, off, len, turn, made_with}``; ``ctx`` is the parser."""
    server, tool = split_tool_name(use["name"])
    kind = special_kind(server, tool)
    inp = use["input"] if isinstance(use["input"], dict) else {"value": use["input"]}
    seconds = seconds_between(use["ts"], ts_end) if resolved else None
    duration = fmt_duration(seconds)
    data = None
    if resolved and server in ("qorqut", "whatsapp-personal", GMAIL_SERVER):
        data = parse_json(result_text)
    status = (status_override or use.get("status") or result_status(result_text, is_error,
              operation=tool if server == "qorqut" else None, parsed=data)) if resolved else None
    payload = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else {}

    refs = {"tool": tool, "tool_use_id": use["id"], **use["made_with"]}
    if server:
        refs["server"] = server
    refs["status"] = (status or ("ok" if not is_error else "error")).split(":")[0] if resolved else "pending"
    if is_error:
        refs["is_error"] = True
    if seconds is not None:
        refs["duration_ms"] = int(round(seconds * 1000))
    refs.update(extra_refs or {})
    target, agents = None, []

    task_id = inp.get("task_id") or (inp.get("id") if tool.startswith("tasks_") else None)
    source = inp.get("source") if isinstance(inp.get("source"), dict) else {}
    if not task_id and source.get("type") == "task":
        task_id = source.get("id")
    report = inp.get("report_task") if isinstance(inp.get("report_task"), dict) else {}
    task_id = task_id or report.get("id")
    task = payload.get("task") if isinstance(payload.get("task"), dict) else {}
    task_id = task_id or task.get("id")
    if isinstance(task_id, str):
        refs["task_id"] = task_id
    if isinstance(task.get("title"), str):
        refs["task_title"] = task["title"]
    elif isinstance(inp.get("title"), str) and tool.startswith("tasks_"):
        refs["task_title"] = inp["title"]
    project_id = inp.get("project_id") or task.get("project_id")
    if isinstance(project_id, str):
        refs["project_id"] = project_id
    signoff = payload.get("signoff") if isinstance(payload.get("signoff"), dict) else {}
    signoff_id = inp.get("signoff_id") or signoff.get("id")
    if isinstance(signoff_id, str):
        refs["signoff_id"] = signoff_id
    if isinstance(inp.get("idempotency_key"), str):
        refs["idempotency_key"] = inp["idempotency_key"]
    if tool == "inbox_acknowledge" and isinstance(inp.get("event_ids"), list):
        refs["inbox_event_ids"] = [i for i in inp["event_ids"] if isinstance(i, int)][:200]
    if tool == "inbox_list" and isinstance(payload.get("items"), list):
        refs["inbox_event_ids"] = [i["id"] for i in payload["items"] if isinstance(i, dict) and isinstance(i.get("id"), int)][:200]
    if tool == "compaction_handoff_file":
        following = ctx.joins.continued_by.get(ctx.conv)
        if following:
            refs["next_conversation"] = following["next"]
            refs["compaction_id"] = following["compaction_id"]

    tail = ""
    if resolved:
        if status and status != "ok":
            tail += f" → {status}"
        if duration:
            tail += f" · {duration}"
    else:
        tail = " → (no result yet)"

    if kind == "browser_action":
        for holder in (inp, payload):
            if isinstance(holder.get("handle"), str):
                refs["handle"] = holder["handle"]
        refs["browser_action"] = inp.get("action")
        action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
        if action.get("action_id"):
            refs["browser_action_id"] = action["action_id"]
        summary = compose(browser_summary(inp), tail)
    elif kind == "email_read" and server == GMAIL_SERVER:
        main, extra = gmail_read(tool, inp, data if resolved else None)
        refs.update(extra)
        summary = compose(main, tail)
    elif kind == "email_read":
        message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        subject = message.get("subject") or ""
        sender = (message.get("from") or {}).get("emailAddress") or {}
        sender_text = f"{sender.get('name')} <{sender.get('address')}>" if sender.get("name") else sender.get("address") or ""
        refs.update({k: v for k, v in {
            "email_subject": subject or None, "email_from": sender_text or None,
            "email_message_id": inp.get("message_id") or inp.get("messageId") or message.get("id"),
            "email_received_at": message.get("receivedDateTime"),
            "email_to": [((r or {}).get("emailAddress") or {}).get("address")
                         for r in message.get("toRecipients") or []] or None,
            "email_content_type": (message.get("body") or {}).get("contentType"),
            "email_body_truncated": message.get("bodyTruncated") or None}.items() if v})
        main = (f"read email: {subject or inp.get('message_id') or inp.get('messageId') or '?'}" if tool.endswith("_get")
                else f"{tool} {key_args(inp)}".strip())
        summary = compose(main + (f" · from {sender_text}" if sender_text else ""), tail)
    elif tool == "whatsapp_read":
        counts = [f"{len(data[name])} {name}" for name in ("chats", "messages", "changes")
                  if isinstance(data, dict) and isinstance(data.get(name), list)]
        if isinstance(data, dict) and isinstance(data.get("chats"), list):
            names = [c.get("name") for c in data["chats"] if isinstance(c, dict) and c.get("name")]
            if names:
                refs["whatsapp_chats"] = names[:8]
        for key in ("action", "chat_id", "query"):
            if inp.get(key):
                refs[f"whatsapp_{key}"] = inp[key]
        query = scalar_text(inp.get("query"))
        chat = scalar_text(inp.get("chat_id"))
        main = "whatsapp " + " ".join(x for x in (scalar_text(inp.get("action")), query and f'"{query}"',
                                                   chat and f"chat={chat}", ("→ " + ", ".join(counts)) if counts else "") if x)
        summary = compose(main, tail)
    elif kind == "agent_message_sent":
        message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        target, recipient = _recipient(inp, payload, ctx.joins)
        if recipient:
            agents.append(recipient)
            refs["to_agent_id"] = recipient
        for key, name in (("id", "agent_message_id"), ("thread_id", "thread_id"), ("event_id", "inbox_event_id")):
            if message.get(key) is not None:
                refs[name] = message[key]
        if inp.get("reply_to"):
            refs["reply_to"] = inp["reply_to"]
        shown = message.get("recipient_name") or inp.get("to_agent_id") or inp.get("to")
        text = scalar_text(inp.get("message") or inp.get("text") or inp.get("body"), 140)
        summary = compose(f"→ {shown or ('reply' if inp.get('reply_to') else '?')}: {text}", tail)
    elif kind == "signoff_raised":
        form = inp.get("form") if isinstance(inp.get("form"), dict) else {}
        title = form.get("title") or signoff.get("title") or inp.get("title")
        if title:
            refs["signoff_title"] = title
        if form.get("kind") or signoff.get("input_kind"):
            refs["signoff_kind"] = form.get("kind") or signoff.get("input_kind")
        summary = compose(f"Signoff raised: {title or '?'}", tail)
    else:
        label = tool if server in LOCAL_SERVERS else display_name(server, tool)
        extra = ""
        if refs.get("task_title") and tool.startswith("tasks_") and "title" not in inp:
            extra = f' "{store.one_line(refs["task_title"], 60)}"'
        summary = compose(f"{label} {key_args(inp)}{extra}".strip(), tail)
        for key in TARGET_KEYS:
            if isinstance(inp.get(key), str) and "send" in tool:
                target = inp[key]
                break

    search = " ".join(part for part in (summary, _compact_json(use["input"]),
                                        (result_text or "")[:SEARCH_RESULT_CHARS] if resolved else "") if part)
    return {
        "ts": use["ts"], "ts_end": ts_end if resolved else None, "actor": ctx.me, "target": target, "kind": kind,
        "summary": summary, "full": full_by_default(kind), "turn_id": use.get("turn"), "refs": refs, "agents": agents,
        "text": search, "at": (use["off"], use["len"]), "sub": use["id"],
    }


def _compact_json(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)[:store.SEARCH_TEXT_MAX]
    except (TypeError, ValueError):
        return ""


# ----- the parsers ----------------------------------------------------------------------------------------------------------

class State:
    """What an incremental run carries to the next slice, kept as JSON in ``index_state.position``: ``off`` = byte offset after
    the last complete record read; ``turn`` = the turn in progress; ``pending`` = tool calls still waiting for a result
    (tool_use id -> [offset, length of the record, turn id]); ``start`` = while the "conversation started" decision is open,
    [offset, length, time, record count] of the first record; ``last_agent`` = Codex turn id -> [offset, length] of the last
    agent message of the turn; ``seen`` = the length of the capture last examined (nothing to do until it grows); ``run`` = what
    the client's own records last said the model runs with (see ``Parser.made_with``)."""

    def __init__(self, off=0, turn=None, pending=None, start=None, last_agent=None, seen=0, run=None):
        self.off, self.turn, self.pending, self.start = off, turn, pending or {}, start
        self.last_agent, self.seen, self.run = last_agent or {}, seen, run or {}

    def dumps(self):
        data = {"v": STATE_VERSION, "off": self.off, "turn": self.turn, "pending": self.pending, "seen": self.seen}
        if self.start is not None:
            data["start"] = self.start
        if self.last_agent:
            data["last_agent"] = self.last_agent
        if self.run:
            data["run"] = self.run
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def loads(cls, text):
        if text is None:
            return None
        try:
            raw = json.loads(text)
            if isinstance(raw, dict) and raw.get("v") == STATE_VERSION:
                return cls(int(raw["off"]), raw.get("turn"), raw.get("pending") or {}, raw.get("start"),
                           raw.get("last_agent") or {}, int(raw.get("seen") or 0), raw.get("run"))
        except (ValueError, TypeError, KeyError):
            pass
        return None


class Parser:
    """Common part of the two providers. ``fetch(offset, length)`` re-reads one archived record (its parsed value) so that a
    tool call that waited for its result across slices can be rebuilt; ``persisted(name, limit)`` reads a tool result that was
    moved to a file from the archived ``tool-results/`` folder."""

    def __init__(self, agent_id, provider, conv, joins, state, *, fetch=None, persisted=None, now=None, fresh=True):
        self.agent_id, self.provider, self.conv = agent_id, provider, conv
        self.me = f"agent:{agent_id}"
        self.joins = joins or Joins()
        self.fetch, self.persisted = fetch, persisted
        self.now = now or store.now_ts()
        self.turn = state.turn
        self.run = dict(state.run)
        self.rows: list[dict] = []
        self.stats = Counter()

    def source(self, at) -> str:
        return store.archive_source(self.provider, self.conv, at[0], at[1])

    def made_with(self, **found) -> dict:
        """The refs that say what made a model's own event: ``model``, ``effort``, ``provider``, ``account``. ``found`` is what
        the event's own record says; the rest comes from the client's records before it (``run``). What no record says is left out."""
        return {key: value for key, value in {**self.run, **found}.items() if value}

    def add(self, **fields):
        """One event row. ``at`` = (offset, length) of the record the event is read from."""
        at = fields.pop("at")
        fields["ts"] = _ts(fields.get("ts"))
        if fields["ts"] is None:
            self.skip("no_time")
            return
        fields["ts_end"] = _ts(fields.get("ts_end"))
        fields.setdefault("target", None)
        kind = fields["kind"]
        refs = fields.setdefault("refs", {})
        if fields.get("sub"):
            refs.setdefault("sub", fields["sub"])   # which block or segment of the record this event is (``event_parts`` needs it)
        fields.setdefault("full", full_by_default(kind, refs))
        fields.setdefault("actor", self.me)
        self.rows.append({**fields, "agent_id": self.agent_id, "conversation_id": self.conv, "producer": PRODUCER,
                          "source": self.source(at), "turn_id": fields.get("turn_id", self.turn)})
        self.stats[kind] += 1

    def add_tool(self, event):
        self.add(**event)

    def skip(self, label):
        self.stats["skipped:" + label] += 1

    def fail(self, label):
        self.stats["error:" + label] += 1

    def input_row(self, at, text, origin, uuid, source_uuid, ts, queued, merged, sub, rec_extra):
        """One delivered input segment (shared by Claude and Codex)."""
        cls, info = classify_input(text, origin)
        if cls is None:
            self.skip(info.get("label", "other"))
            return None
        if not ts:
            return None
        joins = self.joins
        joinable = cls in INPUT_TYPES and (cls != "notice" or info["notice"] == "update")
        row_in = (joins.input_for(cls, info, [uuid, source_uuid, *merged], only_one=(sub == "")) if joinable else None)
        stamp = _ts(ts)
        if stamp is None:
            return None
        arrival = row_in["created_at"] if row_in and row_in.get("created_at") else stamp
        refs = {"record_uuid": uuid}
        if source_uuid:
            refs["source_uuid"] = source_uuid
        if merged:
            refs["merged_send_uuids"] = list(merged)
        if queued:
            refs["queued_mid_turn"] = True
        if arrival != stamp:
            refs["entered_session_at"] = stamp
        if row_in:
            refs["native_input_id"] = row_in["id"]
            refs["source_key"] = unmarked(row_in["source_key"])
        elif cls in ("owner_chat", "owner_telegram", "nudge", "bootstrap_recovery"):
            self.stats["unjoined:" + cls] += 1
        base = {"at": at, "ts": arrival, "sub": sub, "target": self.me}

        if cls in ("owner_chat", "owner_telegram"):
            body = info["text"]
            if cls == "owner_telegram":
                refs["via"] = "telegram"
                for key in ("telegram_message_id", "correlation", "telegram_context", "signoff_title", "signoff_note_id"):
                    if info.get(key):
                        refs[key] = info[key]
            else:
                refs["via"] = "typed" if not row_in or row_in["input_type"] not in ("chat", "broadcast", "direct_message") \
                    else "chat"
                if rec_extra.get("promptSource"):
                    refs["prompt_source"] = rec_extra["promptSource"]
            self.add(**base, actor="owner", kind="owner_message", summary=store.one_line(body) or "(empty message)",
                     refs=refs, text=body)
        elif cls == "nudge":
            attempt_id = ((row_in or {}).get("metadata") or {}).get("nudge_attempt")
            attempt = joins.attempt(attempt_id) if attempt_id else None
            if attempt_id:
                refs["nudge_attempt_id"] = attempt_id
                if attempt:
                    refs["inbox_event_ids"] = attempt["event_ids"][:200]
                    refs["nudge_kind"] = attempt["kind"]
            refs["marker"] = info["marker"]
            self.add(**base, actor="system", kind="nudge", summary=nudge_summary(info, row_in, attempt), refs=refs,
                     text=info["text"])
        elif cls == "bootstrap_recovery":
            refs["marker"] = info["marker"]
            self.add(**base, actor="system", kind="bootstrap_recovery", summary="instructions refreshed (bootstrap recovery)",
                     refs=refs, text=info["text"])
        elif cls == "wake":
            self.add(**base, actor="system", kind="wake", refs=refs,
                     summary="session resumed: Qorqut started it because input was waiting")
        elif cls == "handoff_request":
            hit = joins.nearest(self.conv, base["ts"])
            following = joins.continued_by.get(self.conv)
            if hit:
                refs["compaction_id"] = hit[1]
                if hit[2]:
                    refs["context_tokens"] = hit[2]
            if following:
                refs["next_conversation"] = following["next"]
                refs["compaction_id"] = refs.get("compaction_id") or following["compaction_id"]
            self.add(**base, actor="system", kind="handoff_request", refs=refs, text=info["text"],
                     summary="context nearly full: Qorqut asked the agent to file a handoff")
        elif cls == "handoff":
            self.handoff_seen = True
            self.add(**self.session_fields(at, ts, handoff=True, uuid=uuid, text=info["text"]))
        elif cls == "owner_interrupt":
            dropped = list(rec_extra.get("droppedPromptUuids") or []) + list(merged)
            ids = [joins.inputs[u]["id"] for u in dropped if u in joins.inputs]
            if dropped:
                refs["dropped_prompt_uuids"] = dropped
            if ids:
                refs["dropped_native_input_ids"] = ids
            if joins.session_cut(base["ts"]):
                self.add(**base, actor="system", kind="session_cut", summary="cut off when Qorqbot ended the session", refs=refs,
                         text=info["text"])
            else:
                self.add(**base, actor="owner", kind="owner_interrupt", summary=interrupt_summary(info["text"]), refs=refs,
                         text=info["text"])
        elif cls == "notice":
            actor, summary, body, extra = notice_event(info)
            refs.update(extra)
            self.add(**base, actor=actor, kind="system_notice", summary=summary, refs=refs, text=body)
        return cls

    handoff_seen = False

    def session_fields(self, at, ts, *, handoff, uuid=None, text=None):
        refs = {}
        if uuid:
            refs["record_uuid"] = uuid
        link = self.joins.continues.get(self.conv)
        following = self.joins.continued_by.get(self.conv)
        if link:
            refs["prev_conversation"] = link["prev"]
            refs["compaction_id"] = link["compaction_id"]
        if following:
            refs["next_conversation"] = following["next"]
        if handoff and link:
            summary = f"new conversation, continuing {link['prev'][:8]} from the agent's handoff"
        elif handoff:
            summary = "new conversation opened from a handoff"
        else:
            summary = "conversation started"
        return {"at": at, "ts": _ts(ts), "actor": "system", "target": self.me, "kind": "session_start", "summary": summary,
                "refs": refs, "text": text or summary, "sub": "handoff" if handoff else "first"}


class ClaudeParser(Parser):
    def __init__(self, agent_id, conv, joins, state, **kwargs):
        super().__init__(agent_id, "claude", conv, joins, state, **kwargs)
        self.start_open = kwargs.get("fresh", True) or state.start is not None   # "conversation started" still to decide
        self.first = list(state.start) if state.start is not None else [None, None, None, 0]  # offset, length, ts, records
        self.pending: dict[str, dict] = {}
        self.next_start = None
        for tid, (off, length, turn) in state.pending.items():
            use = self._reload(tid, off, length, turn)
            if use:
                self.pending[tid] = use

    def _reload(self, tid, off, length, turn):
        value = self.fetch(off, length) if self.fetch else None
        for block in ((value or {}).get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") == tid:
                return {"id": tid, "name": block.get("name") or "?", "input": block.get("input"),
                        "ts": value.get("timestamp"), "off": off, "len": length, "turn": turn,
                        "made_with": self.model_of(value)}
        return None

    def model_of(self, value) -> dict:
        return self.made_with(model=value["message"].get("model"), effort=value.get("effort"))

    def client_record(self, kind, value):
        """Claude Code writes the signed-in account and the request route before the requests they hold for."""
        if kind == "session-owner":
            self.run["account"] = value.get("accountUuid")
        else:
            provider = value.get("provider")
            self.run["provider"] = None if provider == "unrecorded" else provider

    def feed(self, record):
        value = record.value
        if not isinstance(value, dict) or is_compaction(value):
            return
        kind = value.get("type")
        if kind not in ("user", "assistant", "attachment", "session-owner", "api-request-route"):
            return
        session = value.get("sessionId")
        if (session and session != self.conv) or value.get("isSidechain"):
            self.skip("foreign_or_sidechain")
            return
        at = (record.offset, record.length)
        if kind == "user":
            self.user(at, value)
        elif kind == "assistant":
            self.assistant(at, value)
        elif kind != "attachment":
            self.client_record(kind, value)
        else:
            attachment = value.get("attachment")
            if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
                self.queued(at, value, attachment)

    def finish(self):
        """Settle what a slice leaves open; returns the pending tool calls for the next slice's state."""
        for use in self.pending.values():
            self.add_tool(tool_event(use, None, False, None, self, resolved=False))
        self.next_start = None
        if self.start_open:
            if self.handoff_seen or self.conv in self.joins.continues:
                pass                                  # opened from a handoff: that record is the session start
            elif self.first[2] and (self.first[3] >= START_AFTER_RECORDS
                                    or (seconds_between(self.first[2], self.now) or 0) > START_GRACE_SECONDS):
                self.add(**self.session_fields((self.first[0], self.first[1]), self.first[2], handoff=False))
            else:                                     # too young to say there is no handoff: decide on a later slice
                self.next_start = list(self.first)
        return {tid: [use["off"], use["len"], use.get("turn")] for tid, use in self.pending.items()}

    def note_record(self, at, value):
        self.first[3] += 1
        ts = value.get("timestamp")
        if self.first[2] is None and ts:
            self.first[0], self.first[1], self.first[2] = at[0], at[1], ts

    # -- user records
    def user(self, at, value):
        self.note_record(at, value)
        content = (value.get("message") or {}).get("content")
        prompt = value.get("promptId")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            if prompt and prompt != self.turn:
                self.turn = prompt
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.result(at, value, block)
            return
        origin = (value.get("origin") or {}).get("kind")
        if (value.get("isMeta") and origin != "peer") or value.get("isVisibleInTranscriptOnly"):
            self.skip("meta_user")
            return
        text = flatten_blocks(content, image_note=False)
        prompt = prompt or (value.get("uuid") if origin == "human" else None)
        if prompt and prompt != self.turn:
            self.turn = prompt
            self.abandon()                # a new turn began: calls still open can never get a result
        self.input_event(at, value, text, origin, value.get("uuid"), None, value.get("timestamp"), queued=False,
                         merged=tuple(value.get("mergedSendUuids") or ()))

    def queued(self, at, value, attachment):
        self.note_record(at, value)
        prompt = attachment.get("prompt")
        text = prompt if isinstance(prompt, str) else flatten_blocks(prompt, image_note=False)
        origin = (attachment.get("origin") or {}).get("kind")
        self.input_event(at, value, text, origin, value.get("uuid"), attachment.get("source_uuid"),
                         value.get("timestamp") or attachment.get("timestamp"), queued=True,
                         merged=tuple(attachment.get("mergedSendUuids") or value.get("mergedSendUuids") or ()))

    def input_event(self, at, value, text, origin, uuid, source_uuid, ts, queued, merged=()):
        segments = split_segments(text)
        for index, segment in enumerate(segments):
            self.input_row(at, segment, origin, uuid, source_uuid, ts, queued, merged,
                           "" if len(segments) == 1 else f"s{index}", value)

    def abandon(self):
        """Tool calls of an earlier turn that never got a result: reported as calls without a result."""
        for use in self.pending.values():
            self.add_tool(tool_event(use, None, False, None, self, resolved=True, status_override="no_result"))
        self.pending.clear()

    # -- assistant records
    def assistant(self, at, value):
        self.note_record(at, value)
        message = value.get("message") or {}
        content = message.get("content")
        ts = value.get("timestamp")
        if not isinstance(content, list) or not ts:
            return
        if message.get("model") == "<synthetic>":      # Claude Code's own lines, for example "Login expired"
            for index, block in enumerate(content):
                text = block.get("text") if isinstance(block, dict) and block.get("type") == "text" else None
                if text and text.strip():
                    actor, summary, body, refs = notice_event({"notice": "api_error", "text": text})
                    refs.update({k: v for k, v in {"error": value.get("error"), "message_id": message.get("id")}.items() if v})
                    self.add(at=at, ts=ts, actor=actor, target=self.me, kind="system_notice", summary=summary, refs=refs,
                             text=body, sub=f"b{index}")
            return
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                self.assistant_text(at, value, message, index, block, ts)
            elif kind in ("thinking", "redacted_thinking"):
                self.thinking(at, value, message, index, block, ts)
            elif kind == "tool_use" and block.get("id"):
                self.pending[block["id"]] = {"id": block["id"], "name": block.get("name") or "?", "input": block.get("input"),
                                             "ts": ts, "off": at[0], "len": at[1], "turn": self.turn,
                                             "made_with": self.model_of(value)}

    def assistant_text(self, at, value, message, index, block, ts):
        text = block.get("text") or ""
        if not text.strip():
            return
        message_id = message.get("id")
        reply = self.joins.replies.get(message_id) if message_id else None
        final = message.get("stop_reason") in ("end_turn", "stop_sequence") or reply is not None
        refs = {"message_id": message_id, "stop_reason": message.get("stop_reason"), "final": final, **self.model_of(value)}
        if value.get("requestId"):
            refs["request_id"] = value["requestId"]
        if reply:
            refs["native_reply_id"] = reply["id"]
            refs["reply_origin"] = reply["origin"]
        self.add(at=at, ts=ts, kind="assistant_text", summary=store.one_line(text), refs=refs, text=text, sub=f"b{index}")

    def thinking(self, at, value, message, index, block, ts):
        ms = value.get("thinkingDurationMs")
        tokens = ((message.get("usage") or {}).get("output_tokens_details") or {}).get("thinking_tokens")
        bits = ["thinking"]
        if isinstance(ms, (int, float)):
            bits.append(f"{ms / 1000:.1f} s" if ms < 10000 else f"{round(ms / 1000)} s")
        if isinstance(tokens, int):
            bits.append(f"{tokens} tokens")
        refs = {"message_id": message.get("id"), "thinking_ms": ms, "thinking_tokens": tokens, **self.model_of(value)}
        text = block.get("thinking") or ""
        self.add(at=at, ts=ts, kind="thinking", summary=" · ".join(bits), refs=refs, text=text or " · ".join(bits),
                 sub=f"b{index}")

    # -- tool results
    def result(self, at, value, block):
        tid = block.get("tool_use_id")
        use = self.pending.pop(tid, None)
        if use is None:
            self.skip("orphan_tool_result")
            return
        text = flatten_blocks(block.get("content"))
        extra = {"result_source": self.source(at)}
        is_error = bool(block.get("is_error"))
        stub = text.startswith("<persisted-output>")
        too_large = not stub and TOO_LARGE_RE.match(text) is not None
        if stub or too_large:
            full, name = self.resolve_persisted(text)
            if full is not None:
                text = full
                extra["result_persisted"] = name
                if too_large:                 # the call worked; only the size limit of the model's view was hit
                    is_error = False
                    extra["result_too_large_for_model"] = True
            else:
                extra["result_persisted_missing"] = name
        self.add_tool(tool_event(use, text, is_error, value.get("timestamp"), self, extra_refs=extra))

    def resolve_persisted(self, text):
        """``(text, file name)`` of a result moved to a file, or ``(None, path or reason)``."""
        found = PERSISTED_RE.search(text) or TOO_LARGE_RE.match(text)
        if not found:
            return None, "no path in stub"
        path = found.group(1).strip().rstrip(".") if found.re is TOO_LARGE_RE else found.group(1).strip()
        parts = path.replace("\\", "/").split("/")
        if len(parts) < 3 or parts[-2] != "tool-results" or parts[-3] != self.conv or self.persisted is None:
            return None, path
        content = self.persisted(parts[-1], PERSISTED_READ_CHARS)
        if content is None:
            self.stats["persisted_missing"] += 1
            return None, path
        self.stats["persisted_read"] += 1
        if parts[-1].endswith(".json"):
            try:
                blocks = json.loads(content)
                if isinstance(blocks, list):
                    return flatten_blocks(blocks), parts[-1]
            except ValueError:
                pass
        return content, parts[-1]

    def state_after(self, off, seen):
        return State(off, self.turn, {tid: [u["off"], u["len"], u.get("turn")] for tid, u in self.pending.items()},
                     self.next_start, None, seen, self.run)


class CodexParser(Parser):
    """One Codex thread. Tool calls arrive as one completed item each, so there is nothing to pair across records; the state
    carries the current turn and the last agent message of each turn."""

    def __init__(self, agent_id, conv, joins, state, **kwargs):
        super().__init__(agent_id, "codex", conv, joins, state, **kwargs)
        self.last_agent: dict[str, list] = {turn: list(pos) for turn, pos in (state.last_agent or {}).items()}
        self.fresh_rows: dict[str, dict] = {}   # turn id -> the last agent message row emitted in this slice
        self.pending_cut_calls = {}
        self.last_input_offset = None
        for key, value in state.pending.items():
            if key == "codex:last_input" and isinstance(value, list) and value:
                self.last_input_offset = value[0]
            elif key.startswith("codex:call:") and isinstance(value, list) and len(value) >= 5:
                self.pending_cut_calls[key[len("codex:call:"):]] = value

    def finish(self):
        if self.joins.finalized and self.pending_cut_calls:
            call = max(self.pending_cut_calls.values(), key=lambda item: item[0])
            if self.last_input_offset is None or self.last_input_offset < call[0]:
                self.interrupt((call[0], call[1]), call[3], "[Request interrupted by user for tool use]", turn=call[2])
            self.pending_cut_calls.clear()
        return {}

    def state_after(self, off, seen):
        pending = {"codex:call:" + call_id: call for call_id, call in self.pending_cut_calls.items()}
        if self.last_input_offset is not None:
            pending["codex:last_input"] = [self.last_input_offset]
        return State(off, self.turn, pending, None, self.last_agent, seen, self.run)

    def feed(self, record):
        value = record.value
        if not isinstance(value, dict) or is_compaction(value):
            return
        kind, payload = value.get("type"), value.get("payload")
        if not isinstance(payload, dict):
            return
        at = (record.offset, record.length)
        if kind == "turn_context":
            self.run.update(model=payload.get("model"), effort=payload.get("effort"))
            return
        if kind == "session_meta":
            self.run["provider"] = payload.get("model_provider")
            stamp = payload.get("timestamp") or value.get("timestamp")
            if _ts(stamp):
                self.add(at=at, ts=stamp, actor="system", target=self.me, kind="session_start", sub="first",
                         summary=store.one_line(f"Codex session started ({payload.get('model_provider') or 'codex'}, "
                                                f"cli {payload.get('cli_version') or '?'})"),
                         refs={"originator": payload.get("originator"), "cwd": payload.get("cwd")})
            return
        if kind == "event_msg" and payload.get("type") == "turn_aborted":
            self.interrupt(at, payload.get("timestamp") or value.get("timestamp"), "[Request interrupted by user]",
                           turn=payload.get("turn_id"))
            return
        if kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "developer":
            text = _codex_text(payload.get("content")).lstrip()
            if text.startswith("<turn_aborted>"):
                self.interrupt(at, payload.get("timestamp") or value.get("timestamp"), text,
                               turn=payload.get("turn_id"))
            return
        if kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            if classify_input(_codex_text(payload.get("content")), "human")[0] is not None:
                self.last_input_offset = record.offset
            return
        if kind == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
            call_id = payload.get("call_id") or payload.get("id")
            if isinstance(call_id, str) and call_id:
                stamp = payload.get("timestamp") or value.get("timestamp")
                self.pending_cut_calls[call_id] = [record.offset, record.length, self.turn, stamp, payload.get("name")]
            return
        if kind == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
            call_id = payload.get("call_id") or payload.get("id")
            if call_id:
                self.pending_cut_calls.pop(call_id, None)
            return
        if kind != "event_msg":
            return
        inner = payload.get("type")
        if inner == "task_started":
            self.turn = payload.get("turn_id") or self.turn
        elif inner == "task_complete":
            self.task_complete(payload)
        elif inner == "item_completed" and isinstance(payload.get("item"), dict):
            self.item(at, value, payload, payload["item"])

    def interrupt(self, at, ts, text, *, turn=None):
        cut = self.joins.session_cut(ts)
        self.add(at=at, ts=ts, turn_id=turn or self.turn, actor="system" if cut else "owner",
                 kind="session_cut" if cut else "owner_interrupt",
                 summary="cut off when Qorqbot ended the session" if cut else interrupt_summary(text),
                 text=text, refs={"turn_id": turn} if turn else {})
        self.pending_cut_calls = {identity: call for identity, call in self.pending_cut_calls.items() if call[0] > at[0]}

    @staticmethod
    def item_ts(payload, value, which):
        ms = payload.get(which)
        return ms if isinstance(ms, (int, float)) else value.get("timestamp")

    def task_complete(self, payload):
        """The last agent message of the turn, when it is what the turn ended with, is the reply: ``refs.final``."""
        turn = payload.get("turn_id") or self.turn
        last = payload.get("last_agent_message")
        row = self.fresh_rows.pop(turn, None)
        position = self.last_agent.pop(turn, None)
        if not (isinstance(last, str) and last.strip()):
            return
        if row is not None:
            if row["text"] == last:
                row["refs"]["final"] = True
                row["full"] = 1
        elif position and self.fetch:
            found = self.fetch(position[0], position[1])
            item = (((found or {}).get("payload") or {}).get("item")) if isinstance(found, dict) else None
            if isinstance(item, dict) and item.get("type") == "AgentMessage":
                text = "".join((c.get("text") or "") for c in item.get("content") or [] if isinstance(c, dict))
                if text == last:
                    payload2 = found["payload"]
                    self.add(at=(position[0], position[1]), ts=self.item_ts(payload2, found, "completed_at_ms"),
                             kind="assistant_text", summary=store.one_line(text), text=text, sub=item.get("id") or "m",
                             refs={"message_id": item.get("id"), "final": True, **self.made_with()},
                             turn_id=payload2.get("turn_id") or turn)

    def item(self, at, value, payload, item):
        kind = item.get("type")
        turn = payload.get("turn_id") or self.turn
        start = self.item_ts(payload, value, "started_at_ms")
        end = self.item_ts(payload, value, "completed_at_ms")
        if kind == "UserMessage":
            text = "".join((c.get("text") or "") for c in item.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
            self.user_message(at, item, text, end, turn)
        elif kind == "AgentMessage":
            text = "".join((c.get("text") or "") for c in item.get("content") or [] if isinstance(c, dict))
            if not text.strip() or _ts(end) is None:
                return
            self.add(at=at, ts=end, kind="assistant_text", summary=store.one_line(text), text=text, sub=item.get("id") or "m",
                     refs={"message_id": item.get("id"), "final": False, **self.made_with()}, turn_id=turn)
            self.fresh_rows[turn] = self.rows[-1]
            self.last_agent[turn] = [at[0], at[1]]
        elif kind == "McpToolCall":
            server = "qorqut" if item.get("server") == "bazarlyk" else item.get("server")
            result = item.get("result")
            if isinstance(result, dict):
                text = flatten_blocks(result.get("content"))
                is_error = bool(result.get("isError")) or item.get("status") == "failed"
            else:
                error = item.get("error")
                text = (error.get("message") if isinstance(error, dict) else error) or (result if isinstance(result, str) else "")
                is_error = item.get("status") == "failed" or bool(error)
            use = {"id": item.get("id"), "name": f"mcp__{server}__{item.get('tool')}", "input": item.get("arguments"),
                   "ts": start, "off": at[0], "len": at[1], "turn": turn}
            self._tool(use, text, is_error, end)
        elif kind == "CommandExecution":
            command = item.get("command")
            shown = command[-1] if isinstance(command, list) and command else command
            code = item.get("exit_code")
            use = {"id": item.get("id"), "name": "shell", "input": {"command": shown, "cwd": item.get("cwd")},
                   "ts": start, "off": at[0], "len": at[1], "turn": turn,
                   "status": "ok" if code in (0, None) else f"exit {code}"}
            self._tool(use, item.get("aggregated_output") or "", code not in (0, None), end)
        elif kind == "FileChange":
            changes = item.get("changes") if isinstance(item.get("changes"), dict) else {}
            use = {"id": item.get("id"), "name": "file_change", "input": {"path": ", ".join(changes) or None, "changes": changes},
                   "ts": start, "off": at[0], "len": at[1], "turn": turn}
            self._tool(use, "", False, end)
        elif kind == "Reasoning":
            text = "\n".join(str(x) for x in (item.get("summary_text") or []) + (item.get("raw_content") or []))
            if text.strip() and _ts(end):
                self.add(at=at, ts=end, kind="thinking", summary="thinking", text=text, sub=item.get("id") or "r",
                         refs={"message_id": item.get("id"), **self.made_with()}, turn_id=turn)
        else:
            self.skip(f"codex:{kind}")

    def _tool(self, use, text, is_error, end):
        if not use["id"] or _ts(use["ts"] or end) is None:
            return
        use = {**use, "ts": use["ts"] or end, "made_with": self.made_with()}
        self.add_tool(tool_event(use, text, is_error, end, self))

    def user_message(self, at, item, text, ts, turn):
        body = text.lstrip()
        if _ts(ts) is None:
            return
        if body.startswith(CODEX_NUDGE_PREFIXES):
            cls, info = "nudge", {"text": text, "marker": item.get("id")}
        elif body.startswith(CODEX_RECOVERY_PREFIXES):
            cls, info = "bootstrap_recovery", {"text": text, "marker": item.get("id")}
        elif body.startswith(CODEX_SKIP_PREFIXES):
            self.skip("codex:notice")
            return
        else:
            cls, info = classify_input(text, "human")
        if cls is None:
            self.skip(info.get("label", "other"))
            return
        if cls in ("owner_chat", "owner_telegram", "nudge", "bootstrap_recovery", "wake", "handoff_request"):
            self.last_input_offset = at[0]
        # A Codex notice or recovery has no application marker to join on; the typed text stands for it.
        self.input_row_codex(at, item, cls, info, text, ts, turn)

    def input_row_codex(self, at, item, cls, info, text, ts, turn):
        stamp = _ts(ts)
        refs = {"record_uuid": item.get("id"), "client_id": item.get("client_id")}
        base = {"at": at, "ts": stamp, "target": self.me, "sub": item.get("id") or "u", "turn_id": turn}
        if cls in ("owner_chat", "owner_telegram"):
            if cls == "owner_telegram":
                refs["via"] = "telegram"
                for key in ("telegram_message_id", "correlation", "telegram_context", "signoff_title", "signoff_note_id"):
                    if info.get(key):
                        refs[key] = info[key]
            else:
                refs["via"] = "chat"
            self.add(**base, actor="owner", kind="owner_message", summary=store.one_line(info["text"]) or "(empty message)",
                     refs=refs, text=info["text"])
        elif cls == "nudge":
            self.add(**base, actor="system", kind="nudge", summary="inbox nudge", refs=refs, text=info["text"])
        elif cls == "bootstrap_recovery":
            self.add(**base, actor="system", kind="bootstrap_recovery", summary="instructions refreshed (bootstrap recovery)",
                     refs=refs, text=info["text"])
        elif cls == "wake":
            self.add(**base, actor="system", kind="wake", refs=refs,
                     summary="session resumed: Qorqut started it because input was waiting")
        elif cls == "handoff_request":
            self.add(**base, actor="system", kind="handoff_request", refs=refs, text=info["text"],
                     summary="context nearly full: Qorqut asked the agent to file a handoff")
        elif cls == "owner_interrupt":
            if self.joins.session_cut(stamp):
                self.add(**base, actor="system", kind="session_cut", summary="cut off when Qorqbot ended the session", refs=refs,
                         text=info["text"])
            else:
                self.add(**base, actor="owner", kind="owner_interrupt", summary=interrupt_summary(info["text"]), refs=refs,
                         text=info["text"])
        elif cls == "notice":
            actor, summary, body, extra = notice_event(info)
            refs.update(extra)
            self.add(**base, actor=actor, kind="system_notice", summary=summary, refs=refs, text=body)


def new_parser(provider, agent_id, conv, joins, state, **kwargs):
    """The parser of one conversation, ready for the slice that starts at ``state.off``."""
    kwargs.setdefault("fresh", state.off == 0)
    cls = ClaudeParser if provider == "claude" else CodexParser
    if provider != "claude":
        kwargs.pop("fresh", None)
    return cls(agent_id, conv, joins, state, **kwargs)


# ----- bodies ---------------------------------------------------------------------------------------------------------------

def _tool_block(value, tool_use_id):
    for block in ((value or {}).get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") == tool_use_id:
            return block
    return None


def _result_block(value, tool_use_id):
    for block in ((value or {}).get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") == tool_use_id:
            return block
    return None


def event_parts(instance_root, event, *, agent_id=None) -> dict:
    """The bodies of one transcript event, read from the captured transcript by the event's ``source``: ``{"text": …}`` for a
    message, a notice, a nudge or a thinking block (when it has text); ``{"input": …, "result": …}`` for a tool call;
    ``{"handoff": …}`` for a ``session_start`` opened from a handoff. A part that cannot be read is left out. ``event`` is an
    ``events`` row (or a mapping with ``source``, ``kind``, ``refs_json`` or ``refs``)."""
    source = event["source"]
    refs = event.get("refs") if isinstance(event, dict) and isinstance(event.get("refs"), dict) else None
    if refs is None:
        try:
            refs = json.loads(event["refs_json"] or "{}")
        except (KeyError, TypeError, ValueError):
            refs = {}
    kind = event["kind"]
    try:
        _, provider, conv, _, _ = store.parse_source(source)
    except ValueError:
        return {}
    line = store.read_body(instance_root, source, agent_id=agent_id)
    value = parse_json(line, limit=store.MAX_BODY_BYTES) if isinstance(line, str) else None
    if not isinstance(value, dict):
        return {}
    parts: dict[str, str] = {}
    if kind in ("tool_call", "agent_message_sent", "signoff_raised", "email_read", "browser_action"):
        tid = refs.get("tool_use_id")
        if provider == "claude":
            block = _tool_block(value, tid)
            if block is not None:
                parts["input"] = json.dumps(block.get("input"), ensure_ascii=False, indent=1)
            result_source = refs.get("result_source")
            holder = value
            if result_source:
                other = store.read_body(instance_root, result_source, agent_id=agent_id)
                holder = parse_json(other, limit=store.MAX_BODY_BYTES) if isinstance(other, str) else None
            block = _result_block(holder, tid) if holder else None
            if block is not None:
                text = flatten_blocks(block.get("content"))
                name = refs.get("result_persisted")
                if name:
                    full = store.read_body(instance_root, source, persisted=name, agent_id=agent_id)
                    text = full if full is not None else text
                parts["result"] = text
        else:
            item = ((value.get("payload") or {}).get("item")) or {}
            parts["input"] = json.dumps(item.get("arguments", item.get("command", item.get("changes"))), ensure_ascii=False,
                                        indent=1)
            result = item.get("result")
            parts["result"] = (flatten_blocks(result.get("content")) if isinstance(result, dict)
                               else str(item.get("aggregated_output") or result or ""))
        return parts
    if provider == "claude":
        message = value.get("message") or {}
        content = message.get("content")
        sub = refs.get("sub")
        if kind in ("assistant_text", "thinking") and isinstance(content, list):
            for index, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") in ("text", "thinking") and f"b{index}" == sub:
                    text = block.get("text") if block.get("type") == "text" else block.get("thinking")
                    if text:
                        parts["text"] = text
            if "text" not in parts:
                texts = [b.get("text") or b.get("thinking") or "" for b in content if isinstance(b, dict)]
                if any(texts):
                    parts["text"] = "\n".join(t for t in texts if t)
        elif kind == "system_notice" and isinstance(content, list):
            parts["text"] = flatten_blocks(content)
        elif value.get("type") == "attachment":
            prompt = (value.get("attachment") or {}).get("prompt")
            text = prompt if isinstance(prompt, str) else flatten_blocks(prompt, image_note=False)
            parts.update(_input_part(kind, text, sub))
        elif value.get("type") == "user":
            parts.update(_input_part(kind, flatten_blocks(content, image_note=False), sub))
    else:
        item = ((value.get("payload") or {}).get("item")) or {}
        if item.get("type") in ("UserMessage", "AgentMessage"):
            parts["text"] = "".join((c.get("text") or "") for c in item.get("content") or [] if isinstance(c, dict))
        elif item.get("type") == "Reasoning":
            parts["text"] = "\n".join(str(x) for x in (item.get("summary_text") or []) + (item.get("raw_content") or []))
    return {k: v for k, v in parts.items() if v}


def _input_part(kind, text, sub):
    """The text of one delivered input segment (owner message, nudge, handoff, notice …); ``sub`` names the segment of a merge."""
    segments = split_segments(text)
    if sub and sub.startswith("s") and sub[1:].isdigit() and int(sub[1:]) < len(segments):
        text = segments[int(sub[1:])]
    cls, info = classify_input(text, "human")
    if kind == "session_start":
        return {"handoff": text}
    return {"text": info.get("text", text)} if cls is not None or kind in ("wake",) else {"text": text}
