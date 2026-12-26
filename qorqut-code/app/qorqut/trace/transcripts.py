from __future__ import annotations

import base64
from collections import Counter
from datetime import datetime
import json
import re
import sqlite3

from qorqut.transcript_provenance import is_compaction
from qorqut.native_chat.compaction import _codex_said, ended_within_cut_window
from qorqut.oncall.actions import unmarked

from . import store
from .store import loads, loads_dict, one_line, part

# Raise it when the rules below change: a stored state of another version is dropped and its conversation indexed again.
STATE_VERSION = 1

PERSISTED_RE = re.compile(r"Full output saved to: (\S[^\n]*)")
TOO_LARGE_RE = re.compile(r"Error: result \([^)]*\) exceeds maximum allowed tokens\. Output has been saved to (\S+)")
CROSS_SESSION_RE = re.compile(
    r'<cross-session-message from="([^"]*)"(?: from-name="([^"]*)")?(?: from-mode="([^"]*)")?>\n?(.*?)\n?(?:</cross-session-message>|$)', re.S)
SYSTEM_INPUT_RE = re.compile(r'<qorqut-system-input id="([^"]*)" type="([^"]*)">\n?(.*?)\n?</qorqut-system-input>', re.S)
SEGMENT_RE = re.compile(f"({SYSTEM_INPUT_RE.pattern})", re.S)
TELEGRAM_REPLY_RE = re.compile(r'Qorqut owner reply via Telegram on your Signoff "(.*)" \(note ([^)\s]+)\)')
TELEGRAM_LEAD_RE = re.compile(r"(\[(?:In reply to|Request )[^\n]*\])\n")
STATUS_RE = re.compile(r'\{\s*(?:"request_id"\s*:\s*"[^"]*"\s*,\s*)?"status"\s*:\s*"([A-Za-z_]+)"')
ERROR_CODE_RE = re.compile(r'"error"\s*:\s*\{\s*"code"\s*:\s*"([A-Za-z_]+)"')
OUTCOME_PREFIX_RE = re.compile(r'^\{\s*"(operation_statuses|browser_outcome)"\s*:\s*')

KEY_ORDER = ("title", "task_id", "signoff_id", "project_id", "to", "recipient", "to_agent_id", "chat_id", "agent_id", "subject",
             "url", "site", "query", "q", "message_id", "event_ids", "action", "path", "file_path", "command", "skill",
             "description", "name", "id", "request_key")
EMAIL_READ_TOOLS = ("fastmail_message_get", "fastmail_thread_get", "gmail_message_get", "gmail_thread_get", "gmail_messages_search")
GMAIL_SERVER = "claude_ai_Gmail"
LOCAL_SERVERS = (None, "qorqut", "whatsapp-personal")

# A conversation without a handoff gets a plain "conversation started" once it has this many records or its first one is this
# old; before that a handoff may still arrive.
START_AFTER_RECORDS = 40
START_GRACE_SECONDS = 120

# What Qorqbot types into a terminal session that it starts with nothing waiting; a system input, not the owner's words.
TAKE_UP_WORK = "Take up your work: read your Todo and inbox and continue."
UPDATED = "Qorqbot was just updated on"
CHAT_TYPES = ("chat", "broadcast", "direct_message")
INPUT_TYPES = {"nudge": ("inbox_nudge",), "bootstrap_recovery": ("bootstrap_recovery",), "owner_chat": CHAT_TYPES,
               "owner_telegram": ("telegram",), "notice": ("chat",)}
# First words of an input -> its class and, for a notice, which one; the first match counts.
INPUT_PREFIXES = (
    ("<qorqut-handoff-request>", "handoff_request", None), ("<qorqut-handoff>", "handoff", None),
    ("[Request interrupted by user", "owner_interrupt", None), ("<task-notification", "notice", "task_notification"),
    (UPDATED, "notice", "update"), ("Another Claude session sent a message", "notice", "peer"),
    ("<cross-session", "notice", "peer"), ("<qorqut-", "notice", "qorqut_notice"))
SKIP_PREFIXES = ("<command-", "<local-command", "<system-reminder>", "This session is being continued", "[Image")
INPUT_SUMMARIES = {"bootstrap_recovery": "instructions refreshed (bootstrap recovery)",
                   "wake": "session resumed: Qorqut started it because input was waiting",
                   "handoff_request": "context nearly full: Qorqut asked the agent to file a handoff"}
CODEX_NUDGE_PREFIXES = ("New inbox events are available", "Your inbox has pending updates")
CODEX_RECOVERY_PREFIXES = ("The session helper has refreshed",)
CODEX_SKIP_PREFIXES = ("Inbox watcher", "Inbox reminders paused", "Preparation is available again", "Recovery update from Codex",
                       "Sent by Codex", "<in-app-browser-context", "$role")

PERSISTED_READ_CHARS = 300_000
SEARCH_RESULT_CHARS = 2_000
TOOL_KINDS = ("tool_call", "agent_message_sent", "signoff_raised", "email_read", "browser_action")


def special_kind(server, tool) -> str:
    if tool in ("agents_message_send", "management_message_send"):
        return "agent_message_sent"
    if tool.startswith("signoffs_") and tool.endswith("_create"):
        return "signoff_raised"
    if tool in EMAIL_READ_TOOLS or server == GMAIL_SERVER and tool.startswith(("search_", "get_", "list_", "read_")):
        return "email_read"
    return "browser_action" if tool.startswith("browser_") or tool in ("agent_browser_manage", "website_sign_in") else "tool_call"


def present(**refs) -> dict:
    return {key: value for key, value in refs.items() if value}


def split_tool_name(name: str):
    """``mcp__<server>__<tool>`` -> (server, tool), any other name -> (None, name)."""
    prefix, _, rest = name.partition("__")
    server, found, tool = rest.partition("__")
    if prefix != "mcp" or not found:
        return None, name
    return "qorqut" if server == "bazarlyk" else server, tool


def duration_text(seconds) -> str:
    if seconds is None or seconds < 0:
        return ""
    if seconds < 1:
        return f"{round(seconds * 1000)} ms"
    return f"{seconds:.1f} s" if seconds < 60 else f"{int(seconds // 60)} m {int(round(seconds % 60))} s"


def valid_ts(value):
    try:
        return store.norm_ts(value)
    except ValueError:
        return None


def seconds_between(start, end):
    start, end = valid_ts(start), valid_ts(end)
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() if start and end else None


def parse_json(text, limit=300_000):
    return loads(text) if isinstance(text, str) and len(text) <= limit and text.lstrip()[:1] in ("{", "[") else None


def scalar_text(value, cut=60) -> str:
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value if isinstance(item, (str, int, float))]
        value = ",".join(items[:8] + ["…"] * (len(items) > 8))
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""
    text = " ".join(str(value).split())
    return text if len(text) <= cut else text[:cut - 1] + "…"


def key_args(inp) -> str:
    if not isinstance(inp, dict):
        return ""
    shown = [(key, text) for key in KEY_ORDER if (text := scalar_text(inp.get(key)))][:3]
    parts = [f'"{text}"' if key == "title" else f"{key}={text}" for key, text in shown]
    words = ((key, scalar_text(inp.get(key), 70)) for key in ("message", "text", "body", "note", "summary"))
    parts += [f'{key}="{text}"' for key, text in words if text][:1]
    if isinstance(inp.get("operations"), list):
        names = [str(o["operation"]) for o in inp["operations"] if isinstance(o, dict) and o.get("operation")]
        if names:
            parts.append(f"[{', '.join(names[:6] + ['…'] * (len(names) > 6))}]")
    return " ".join(parts)


def flatten_blocks(content, image_note=True) -> str:
    if content is None or isinstance(content, str):
        return content or ""
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False)

    def shown(block):
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            return block.get("text") or ""
        if kind == "image":
            return f"[image {(block.get('source') or {}).get('media_type', '')}]".replace(" ]", "]") if image_note else "[image]"
        if kind == "document":
            return "[document]"
        if kind == "tool_reference":
            return f"[tool_reference {block.get('tool_name', '')}]".replace(" ]", "]")
        return json.dumps(block, ensure_ascii=False) if isinstance(block, dict) else str(block)

    return "\n".join(map(shown, content))


def joined_text(item, *kinds) -> str:
    """The text of a Codex item, of its content blocks of all types when none is named."""
    return "".join(block.get("text") or "" for block in item.get("content") or []
                   if isinstance(block, dict) and (not kinds or block.get("type") in kinds))


def reasoning_text(item) -> str:
    return "\n".join(map(str, (item.get("summary_text") or []) + (item.get("raw_content") or [])))


def classify_input(text: str, origin_kind):
    """``(class, info)`` of a delivered input; the class is ``None`` for text that is no event, and ``info`` then names it."""
    body = text.lstrip()
    if body.startswith("<qorqut-system-input"):
        found = SYSTEM_INPUT_RE.match(body)
        cls = {"inbox_nudge": "nudge", "bootstrap_recovery": "bootstrap_recovery"}.get(found[2]) if found else None
        return cls, {"marker": found[1], "text": found[3]} if cls else {"label": "qorqut-system-input"}
    if body.startswith("<qorqut-wake>") or body.strip() == TAKE_UP_WORK:
        return "wake", {"text": body}
    after_head = body.partition("\n\n")[2] if "\n\n" in body else body
    if body.startswith("Qorqut owner message via Telegram (correlation "):
        correlation = re.search(r"\(correlation ([^)\s]+)\)", body)
        info = {"correlation": correlation and correlation[1]}
        marker = re.search(r"\[Telegram message ([^\]\s]+)\]\n?", body)
        if marker:
            info["telegram_message_id"], after_head = marker[1], body[marker.end():]
        context = []
        while lead := TELEGRAM_LEAD_RE.match(after_head):
            context.append(lead[1])
            after_head = after_head[lead.end():]
        return "owner_telegram", {**info, **present(telegram_context=context), "text": after_head}
    if body.startswith("Qorqut owner reply via Telegram on your Signoff"):
        found = TELEGRAM_REPLY_RE.match(body.split("\n", 1)[0])
        title, note = found.groups() if found else (None, None)
        return "owner_telegram", {"signoff_title": title, "signoff_note_id": note, "text": after_head}
    for prefix, cls, notice in INPUT_PREFIXES:
        if body.startswith(prefix):
            return cls, {**present(notice=notice), "text": body if cls == "owner_interrupt" else text}
    label = next((prefix.strip("<>[ ") for prefix in SKIP_PREFIXES if body.startswith(prefix)), None)
    if label is None and origin_kind == "human":
        return "owner_chat", {"text": text}
    return None, {"label": label or f"origin={origin_kind}"}


def notice_event(notice, text):
    """``(actor, summary, text, refs)`` of a ``system_notice``."""
    actor, refs, first = "system", {"notice": notice}, None
    if notice == "task_notification":
        tags = {name: found[1].strip() for name in ("task-id", "tool-use-id", "status", "summary")
                if (found := re.search(rf"<{name}>(.*?)</{name}>", text, re.S))}
        first = tags.pop("summary", None)
        refs.update((name.replace("-", "_"), value) for name, value in tags.items())
    elif notice == "peer" and (found := CROSS_SESSION_RE.search(text)):
        socket, name, mode, text = found.groups()
        refs.update(present(peer_socket=socket, peer_name=name, peer_mode=mode))
        if name or socket:
            actor = f"peer:{name or socket}"
    if first is None:
        lines = [line for line in map(str.strip, text.splitlines()) if line]
        words = [line for line in lines if not (line.startswith("<") and line.endswith(">"))]
        first = (words or lines or [notice])[0]
    return actor, first, text, refs


def split_segments(text: str):
    """Claude Code merges queued sends into one record, so system inputs and plain text may alternate in it."""
    if not text.lstrip().startswith(("<qorqut-system-input", UPDATED)):
        return [text]  # other inputs may quote a system input inside their own text
    pieces = SEGMENT_RE.split(text)  # the text between, the whole system input and its three groups, in turns
    return [piece.strip() for index, piece in enumerate(pieces) if index % 5 < 2 and piece.strip()] or [text]


def nudge_summary(text, row, attempt) -> str:
    key = (row or {}).get("source_key") or ""
    for prefix, label in (("attention:", "attention reminder: "), ("extension-timed:", "extension note: ")):
        if key.startswith(prefix):
            return label + " ".join((text or "").split())
    pending = len(attempt["event_ids"]) if attempt else 0
    return f"inbox nudge ({pending} pending)" if pending else "inbox nudge"


class Joins:
    """What the operations database knows about one conversation; what ``conn`` cannot read is not joined. ``directory``:
    lower-case agent name -> agent id."""

    def __init__(self, conn=None, agent_id=None, provider=None, conversation_id=None, *, directory=None):
        self.conn, self.agent_id, self.provider, self.conv = conn, agent_id, provider, conversation_id
        self.directory = directory or {}
        self.inputs: dict[str, dict] = {}        # by message uuid
        self.replies: dict[str, dict] = {}       # by assistant message id
        self.continues: dict[str, dict] = {}     # conversation -> {prev, compaction_id}
        self.continued_by: dict[str, dict] = {}  # conversation -> {next, compaction_id}
        self.requests: dict[str, list] = {}      # conversation -> [(requested at, compaction id, tokens)]
        self._markers, self._attempts = {}, {}
        mine = (agent_id, provider, conversation_id)
        self.session_ended_at = [row[0] for row in self._query(
            "SELECT ended_at FROM native_sessions WHERE agent_id=? AND provider=? AND conversation_id=? AND ended_at IS NOT NULL", mine)]
        self.finalized = any(row[0] for row in self._query(
            "SELECT finalized FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?", mine)[:1])
        for row in self._inputs("agent_id=? AND session_id IN (SELECT id FROM native_sessions WHERE agent_id=? AND "
                                "conversation_id=?) ORDER BY created_at", (agent_id, agent_id, conversation_id)):
            uuid = row["message_uuid"]
            if uuid and (row["state"] == "submitted" or self.inputs.get(uuid, row)["state"] != "submitted"):
                self.inputs[uuid] = row
            if row["marker"]:
                self._markers[row["marker"]] = row
        if provider == "claude":
            for ident, key, origin, user_work in self._query(
                    "SELECT id, identity_key, origin, user_work FROM native_replies WHERE agent_id=? AND provider=? "
                    "AND conversation_id=? AND identity_kind='native_id'", mine):
                self.replies[key] = {"id": ident, "origin": origin, "user_work": user_work}
        for ident, at, request, opened in self._query(
                "SELECT id, requested_at, request_json, opened_json FROM compactions WHERE agent_id=?", (agent_id,)):
            request, opened = loads_dict(request), loads_dict(opened)
            old, new = opened.get("closed") or request.get("session_id"), opened.get("session")
            if new and old:
                self.continues[new] = {"prev": old, "compaction_id": ident}
                self.continued_by[old] = {"next": new, "compaction_id": ident}
            if request.get("session_id"):
                self.requests.setdefault(request["session_id"], []).append((valid_ts(at), ident, request.get("tokens")))

    def _query(self, sql, params):
        try:
            return self.conn.execute(sql, params).fetchall() if self.conn else []
        except sqlite3.Error:
            return []

    def _inputs(self, where, params) -> list[dict]:
        found = []
        for ident, kind, key, marker, state, at, metadata, evidence in self._query(
                "SELECT id, input_type, source_key, marker, state, created_at, metadata_json, evidence_json FROM native_inputs "
                f"WHERE {where}", params):
            evidence = loads_dict(evidence)
            found.append({"id": ident, "input_type": kind, "source_key": key, "marker": marker, "metadata": loads_dict(metadata),
                          "created_at": valid_ts(at), "state": state, "queued": evidence.get("queued"),
                          "message_uuid": evidence.get("message_uuid")})
        return found

    def by_marker(self, marker):
        if marker not in self._markers:
            self._markers[marker] = next(iter(self._inputs("marker=?", (marker,))), None)
        return self._markers[marker]

    def attempt(self, attempt_id):
        if attempt_id not in self._attempts:
            found = None
            for kind, text in self._query("SELECT kind, event_ids_json FROM inbox_nudge_attempts WHERE id=?", (attempt_id,))[:1]:
                ids = loads(text)
                found = {"event_ids": [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else [], "kind": kind}
            self._attempts[attempt_id] = found
        return self._attempts[attempt_id]

    def session_cut(self, at):
        return any(ended_within_cut_window(at, ended_at) for ended_at in self.session_ended_at)

    def input_for(self, cls, info, uuids, only_one=True):
        """The input's row by its marker, else by a uuid; without ``only_one`` only a row of a type that fits the class."""
        if info.get("marker") and (row := self.by_marker(info["marker"])):
            return row
        found = [self.inputs[uuid] for uuid in uuids if uuid and uuid in self.inputs]
        fitting = [row for row in found if row["input_type"] in INPUT_TYPES.get(cls, ())]
        return next(iter(fitting or (found if only_one else ())), None)

    def nearest(self, conv, ts):
        """The compaction request closest to ``ts``, at most 15 minutes away."""
        gaps = [(abs(gap), -index, row) for index, row in enumerate(self.requests.get(conv) or [])
                if (gap := seconds_between(row[0], ts)) is not None and abs(gap) <= 900]
        return min(gaps)[2] if gaps else None

    def agent_by_name(self, name):
        return self.directory.get(name.lower()) if isinstance(name, str) else None


# ----- tool calls

def result_status(text, is_error, operation, parsed):
    """The status a tool result states about itself, ``error`` for another failed one, else ``None``."""
    status, head = None, text.lstrip() if isinstance(text, str) else ""
    lead = OUTCOME_PREFIX_RE.match(head[:100]) if operation in ("operations_batch", "browser_turn") else None
    if lead:
        try:  # the result may be cut in the middle of its JSON, so only its first field is decoded
            outcomes, end = json.JSONDecoder().raw_decode(head[:6000], lead.end())
        except (ValueError, RecursionError):
            outcomes = None
        if outcomes is not None:
            head = "{" + head[end:].lstrip().removeprefix(",")
        if isinstance(outcomes, list):
            states = [row.get("status") for row in outcomes if isinstance(row, dict)]
            status = next((state for state in ("uncertain", "failed", "incomplete") if state in states), None)
        elif lead[1] == "browser_outcome" and isinstance(outcomes, dict):
            status = next((state for state in ("uncertain", "failed") if state == outcomes.get("status")), None)
    envelope = STATUS_RE.match(head[:300])
    if envelope and envelope[1] == "error":
        code = part(parsed, "error").get("code")
        if not isinstance(code, str):
            found = ERROR_CODE_RE.search(head[:800])
            code = found[1] if found else ""
        return f"error: {code}" if re.fullmatch(r"[A-Za-z_]+", code) else "error"
    if envelope and (envelope[1] != "ok" or status is None):
        return envelope[1]
    return status or ("error" if is_error else None)


def _address(message, address) -> str:
    for entry in message.get("addressDisplayNames") or []:
        if isinstance(entry, dict) and entry.get("emailAddress") == address and entry.get("displayName"):
            return f"{entry['displayName']} <{address}>"
    return address or ""


def gmail_read(tool, inp, data, refs) -> str:
    """Returns the summary and adds what was read to ``refs``, like the other readers below."""
    found = data if isinstance(data, dict) else {}
    messages, threads = found.get("messages"), found.get("threads")
    if tool == "get_thread" and messages and isinstance(messages, list):
        messages = [message for message in messages if isinstance(message, dict)]
        first = messages[0] if messages else {}
        sender, subject = _address(first, first.get("sender")), first.get("subject")
        refs.update(present(email_subject=subject, email_from=sender, email_to=first.get("toRecipients"),
                            email_received_at=first.get("date"), email_message_id=first.get("id"),
                            email_thread_id=found.get("id") or inp.get("threadId"), email_message_count=len(messages)))
        return (f"read email thread: {subject or inp.get('threadId') or '?'}" + (f" · from {sender}" if sender else "")
                + (f" ({len(messages)} messages)" if len(messages) > 1 else ""))
    if tool == "get_message" and isinstance(data, dict):
        subject = None
        if isinstance(raw := data.get("raw"), str):
            try:
                mail = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
            except ValueError:
                mail = ""
            subject = (line := re.search(r"^Subject: (.*)$", mail, re.M)) and line[1].strip()
        refs.update(present(email_message_id=data.get("id") or inp.get("messageId"), email_thread_id=data.get("threadId"),
                            email_subject=subject))
        return f"read email: {subject or inp.get('messageId') or '?'}"
    if tool == "search_threads":
        refs.update(present(email_query=inp.get("query")))
        main = f"searched mail: {inp.get('query') or ''}"
        if isinstance(threads, list):
            refs["email_count"] = len(threads)
            main += f" → {len(threads)} threads"
        return main
    return f"gmail {tool} {key_args(inp)}"


def mail_read(tool, inp, payload, refs) -> str:
    message = part(payload, "message")
    ident, subject = inp.get("message_id") or inp.get("messageId"), message.get("subject")
    sender = (message.get("from") or {}).get("emailAddress") or {}
    shown = f"{sender['name']} <{sender.get('address')}>" if sender.get("name") else sender.get("address")
    refs.update(present(
        email_subject=subject, email_from=shown, email_message_id=ident or message.get("id"),
        email_received_at=message.get("receivedDateTime"),
        email_to=[((to or {}).get("emailAddress") or {}).get("address") for to in message.get("toRecipients") or []],
        email_content_type=(message.get("body") or {}).get("contentType"), email_body_truncated=message.get("bodyTruncated")))
    main = f"read email: {subject or ident or '?'}" if tool.endswith("_get") else f"{tool} {key_args(inp)}"
    return main + (f" · from {shown}" if shown else "")


def chat_read(service, inp, data, refs) -> str:
    data = data if isinstance(data, dict) else {}
    counts = [f"{len(data[name])} {name}" for name in ("chats", "messages", "changes") if isinstance(data.get(name), list)]
    if isinstance(data.get("chats"), list):
        names = [chat["name"] for chat in data["chats"] if isinstance(chat, dict) and chat.get("name")]
        refs.update(present(**{f"{service}_chats": names[:8]}))
    refs.update(present(**{f"{service}_{key}": inp.get(key) for key in ("action", "chat_id", "query")}))
    action, chat, query = (scalar_text(inp.get(key)) for key in ("action", "chat_id", "query"))
    return " ".join(filter(None, (service, action, query and f'"{query}"', chat and f"chat={chat}",
                                  counts and "→ " + ", ".join(counts))))


def browser_summary(inp) -> str:
    commands, single = inp.get("commands"), inp.get("command")
    if not isinstance(commands, list):
        commands = [single] if single else []
    shown = [" ".join(map(str, command)) if isinstance(command, (list, tuple)) else str(command) for command in commands]
    if shown:
        return "; ".join(shown)
    return f"browser {inp.get('action') or '?'}" + (f" {inp['handle']}" if inp.get("handle") else "")


# ----- the parsers

class State:
    """What the next slice of a conversation needs, kept as JSON text in ``index_state``.

    ``off``: the byte after the last record read; ``pending``: open calls, id -> [offset, length, turn]; ``start``: [offset,
    length, time, record count] while it is open whether the conversation began without a handoff; ``last_agent``: Codex turn ->
    [offset, length] of its last agent message; ``seen``: the capture length last examined; ``run``: see ``made_with``."""

    def __init__(self, off=0, turn=None, pending=None, start=None, last_agent=None, seen=0, run=None):
        self.off, self.turn, self.pending, self.start = off, turn, pending or {}, start
        self.last_agent, self.seen, self.run = last_agent or {}, seen, run or {}

    def dumps(self):
        return json.dumps({"v": STATE_VERSION, "off": self.off, "turn": self.turn, "pending": self.pending, "seen": self.seen,
                           **present(start=self.start, last_agent=self.last_agent, run=self.run)}, separators=(",", ":"))

    @classmethod
    def loads(cls, text):
        raw = loads_dict(text)
        try:
            return cls(int(raw["off"]), raw.get("turn"), raw.get("pending"), raw.get("start"), raw.get("last_agent"),
                       int(raw.get("seen") or 0), raw.get("run")) if raw.get("v") == STATE_VERSION else None
        except (ValueError, TypeError, KeyError):
            return None


class Parser:
    """``fetch(offset, length)`` reads one archived record's value again; ``persisted(name, limit)`` reads a file of the
    archived ``tool-results`` folder. The events are in ``rows``, counts per kind and per ``skipped:``, ``error:`` ... in ``stats``."""

    def __init__(self, agent_id, provider, conv, joins, state, *, fetch=None, persisted=None, now=None):
        self.agent_id, self.provider, self.conv, self.me = agent_id, provider, conv, f"agent:{agent_id}"
        self.joins, self.fetch, self.persisted = joins or Joins(), fetch, persisted
        self.now, self.turn, self.run = now or store.now_ts(), state.turn, dict(state.run)
        self.pending, self.handoff_seen = {}, False
        self.rows: list[dict] = []
        self.stats = Counter()

    def source(self, at) -> str:
        return store.archive_source(self.provider, self.conv, *at)

    def made_with(self, **found) -> dict:
        """The refs model, effort, provider and account of a model's own event: ``found`` in its record, else in ``run``, what
        the client's earlier records said."""
        return present(**{**self.run, **found})

    def add(self, **fields):
        """Adds one event; ``at`` is the (offset, length) of its record."""
        at, ts, kind = fields.pop("at"), valid_ts(fields.get("ts")), fields["kind"]
        if ts is None:
            self.skip("no_time")
            return
        refs = fields.setdefault("refs", {})
        if fields.get("sub"):
            refs.setdefault("sub", fields["sub"])  # event_parts finds the block or segment by it
        full = kind in ("owner_message", "owner_interrupt", "agent_message_sent", "signoff_raised") or (
            kind == "assistant_text" and refs.get("final"))
        self.rows.append({"target": None, "actor": self.me, "turn_id": self.turn, "full": int(bool(full)), **fields, "ts": ts,
                          "ts_end": valid_ts(fields.get("ts_end")), "agent_id": self.agent_id, "conversation_id": self.conv,
                          "producer": store.PRODUCER_TRANSCRIPT, "source": self.source(at)})
        self.stats[kind] += 1

    def add_tool(self, event):
        self.add(**event)

    def skip(self, label):
        self.stats["skipped:" + label] += 1

    def fail(self, label):
        self.stats["error:" + label] += 1

    def interrupted(self, ts, text) -> dict:
        if self.joins.session_cut(ts):
            return {"actor": "system", "kind": "session_cut", "summary": "cut off when Qorqbot ended the session", "text": text}
        during = " (during a tool call)" if "for tool use" in text[:60] else ""
        return {"actor": "owner", "kind": "owner_interrupt", "summary": "interrupted the request" + during, "text": text}

    def deliver(self, cls, info, refs, summary=None, **place):
        """``place`` holds at, ts, sub and, for Codex, turn_id."""
        text = info["text"]
        event = {"actor": "system", "kind": cls, "summary": summary or INPUT_SUMMARIES.get(cls), "text": text}
        if cls in ("owner_chat", "owner_telegram"):
            event.update(actor="owner", kind="owner_message", summary=one_line(text) or "(empty message)")
            if cls == "owner_telegram":
                refs.update(present(via="telegram", **{key: info.get(key) for key in (
                    "telegram_message_id", "correlation", "telegram_context", "signoff_title", "signoff_note_id")}))
        elif cls == "owner_interrupt":
            event = self.interrupted(place["ts"], text)
        elif cls == "notice":
            event["kind"] = "system_notice"
            event["actor"], event["summary"], event["text"], extra = notice_event(info["notice"], text)
            refs.update(extra)
        elif cls == "wake":
            del event["text"]
        self.add(**place, **event, target=self.me, refs=refs)

    def input_row(self, at, text, origin, uuid, source_uuid, ts, queued, merged, sub, rec_extra):
        """The event's time is that of the native_inputs row, when there is one: the input was sent then."""
        cls, info = classify_input(text, origin)
        if cls is None:
            self.skip(info["label"])
            return None
        stamp = valid_ts(ts)
        if stamp is None:
            return None
        joins, row = self.joins, None
        if cls in INPUT_TYPES and info.get("notice") in (None, "update"):
            row = joins.input_for(cls, info, [uuid, source_uuid, *merged], only_one=sub == "")
            if row is None and cls != "notice":
                self.stats["unjoined:" + cls] += 1
        arrival = row and row.get("created_at") or stamp
        refs = {"record_uuid": uuid, **present(source_uuid=source_uuid, merged_send_uuids=list(merged), queued_mid_turn=bool(queued))}
        if arrival != stamp:
            refs["entered_session_at"] = stamp
        if row:
            refs.update(native_input_id=row["id"], source_key=unmarked(row["source_key"]))
        if "marker" in info:
            refs["marker"] = info["marker"]
        summary, following = None, joins.continued_by.get(self.conv)
        if cls == "owner_chat":
            refs["via"] = "chat" if row and row["input_type"] in CHAT_TYPES else "typed"
            refs.update(present(prompt_source=rec_extra.get("promptSource")))
        elif cls == "nudge":
            attempt_id = row and (row.get("metadata") or {}).get("nudge_attempt")
            attempt = joins.attempt(attempt_id) if attempt_id else None
            if attempt_id:
                refs["nudge_attempt_id"] = attempt_id
            if attempt:
                refs.update(inbox_event_ids=attempt["event_ids"][:200], nudge_kind=attempt["kind"])
            summary = nudge_summary(info["text"], row, attempt)
        elif cls == "handoff_request":
            if following:
                refs.update(next_conversation=following["next"], compaction_id=following["compaction_id"])
            if request := joins.nearest(self.conv, arrival):
                refs.update(present(context_tokens=request[2]), compaction_id=request[1] or refs.get("compaction_id"))
        elif cls == "handoff":
            self.handoff_seen = True
            self.add(**self.session_fields(at, ts, handoff=True, uuid=uuid, text=info["text"]))
            return cls
        elif cls == "owner_interrupt":
            dropped = [*(rec_extra.get("droppedPromptUuids") or ()), *merged]
            refs.update(present(dropped_prompt_uuids=dropped, dropped_native_input_ids=[
                joins.inputs[uuid]["id"] for uuid in dropped if uuid in joins.inputs]))
        self.deliver(cls, info, refs, summary, at=at, ts=arrival, sub=sub)
        return cls

    def session_fields(self, at, ts, *, handoff, uuid=None, text=None):
        refs, summary = present(record_uuid=uuid), "conversation started"
        link, following = self.joins.continues.get(self.conv), self.joins.continued_by.get(self.conv)
        if handoff:
            summary = "new conversation opened from a handoff"
        if link:
            refs.update(prev_conversation=link["prev"], compaction_id=link["compaction_id"])
            if handoff:
                summary = f"new conversation, continuing {link['prev'][:8]} from the agent's handoff"
        if following:
            refs["next_conversation"] = following["next"]
        return {"at": at, "ts": valid_ts(ts), "actor": "system", "target": self.me, "kind": "session_start", "summary": summary,
                "refs": refs, "text": text or summary, "sub": "handoff" if handoff else "first"}

    def tool_event(self, use, text, is_error, ts_end, *, resolved=True, refs=None, status=None) -> dict:
        """The fields of one tool call. ``use`` holds its id, name, input, ts, off, len, turn and made_with."""
        server, tool = split_tool_name(use["name"])
        kind, text = special_kind(server, tool), text or ""
        inp = use["input"] if isinstance(use["input"], dict) else {"value": use["input"]}
        about, data = {"tool": tool, "tool_use_id": use["id"], **use["made_with"], **present(server=server)}, None
        tail = " → (no result yet)"
        if resolved:
            if server in ("qorqut", "whatsapp-personal", GMAIL_SERVER):
                data = parse_json(text)
            status = status or result_status(text, is_error, tool if server == "qorqut" else None, data)
            seconds = seconds_between(use["ts"], ts_end)
            if seconds is not None:
                about["duration_ms"] = int(round(seconds * 1000))
            shown = duration_text(seconds)
            tail = (f" → {status}" if status and status != "ok" else "") + (f" · {shown}" if shown else "")
        about["status"] = (status or "ok").split(":")[0] if resolved else "pending"
        refs = {**about, **present(is_error=is_error), **(refs or {})}

        payload, tasks = part(data, "data"), tool.startswith("tasks_")
        task, signoff, message, source = part(payload, "task"), part(payload, "signoff"), part(payload, "message"), part(inp, "source")
        title = task.get("title")
        named = {
            "task_id": inp.get("task_id") or tasks and inp.get("id") or source.get("type") == "task" and source.get("id")
            or part(inp, "report_task").get("id") or task.get("id"),
            "task_title": inp.get("title") if tasks and not isinstance(title, str) else title,
            "project_id": inp.get("project_id") or task.get("project_id"),
            "signoff_id": inp.get("signoff_id") or signoff.get("id"), "idempotency_key": inp.get("idempotency_key")}
        refs.update((key, value) for key, value in named.items() if isinstance(value, str))
        events = inp.get("event_ids") if tool == "inbox_acknowledge" else None
        if tool == "inbox_list" and isinstance(payload.get("items"), list):
            events = [item.get("id") for item in payload["items"] if isinstance(item, dict)]
        if isinstance(events, list):
            refs["inbox_event_ids"] = [ident for ident in events if isinstance(ident, int)][:200]
        if tool == "compaction_handoff_file" and (following := self.joins.continued_by.get(self.conv)):
            refs.update(next_conversation=following["next"], compaction_id=following["compaction_id"])

        target, agents = None, []
        if kind == "browser_action":
            for holder in (inp, payload):
                if isinstance(holder.get("handle"), str):
                    refs["handle"] = holder["handle"]
            refs.update(browser_action=inp.get("action"), **present(browser_action_id=part(payload, "action").get("action_id")))
            main = browser_summary(inp)
        elif kind == "email_read":
            main = gmail_read(tool, inp, data, refs) if server == GMAIL_SERVER else mail_read(tool, inp, payload, refs)
        elif tool in ("whatsapp_read", "imessage_read"):
            main = chat_read(tool.removesuffix("_read"), inp, data, refs)
        elif kind == "agent_message_sent":
            name = message.get("recipient_name") or inp.get("to")
            ids = [ident for ident in (message.get("recipient_id"), inp.get("to_agent_id")) if ident and isinstance(ident, str)]
            recipient = ids[0] if ids else self.joins.agent_by_name(name)
            if recipient:
                target, refs["to_agent_id"] = f"agent:{recipient}", recipient
                agents.append(recipient)
            elif name and isinstance(name, str):
                target = f"peer:{name}"
            for key, ref in (("id", "agent_message_id"), ("thread_id", "thread_id"), ("event_id", "inbox_event_id")):
                if message.get(key) is not None:
                    refs[ref] = message[key]
            refs.update(present(reply_to=inp.get("reply_to")))
            shown = message.get("recipient_name") or inp.get("to_agent_id") or inp.get("to") or (
                "reply" if inp.get("reply_to") else "?")
            main = f"→ {shown}: {scalar_text(inp.get('message') or inp.get('text') or inp.get('body'), 140)}"
        elif kind == "signoff_raised":
            form = part(inp, "form")
            title = form.get("title") or signoff.get("title") or inp.get("title")
            refs.update(present(signoff_title=title, signoff_kind=form.get("kind") or signoff.get("input_kind")))
            main = f"Signoff raised: {title or '?'}"
        else:
            main = f"{tool if server in LOCAL_SERVERS else f'{server}:{tool}'} {key_args(inp)}"
            if tasks and refs.get("task_title") and "title" not in inp:
                main += f' "{one_line(refs["task_title"], 60)}"'
            if "send" in tool:
                target = next((inp[key] for key in ("to", "recipient", "to_agent_id", "chat_id") if isinstance(inp.get(key), str)), None)
        summary = one_line(main, max(store.SUMMARY_MAX - len(tail), 20)) + tail
        try:
            asked = json.dumps(use["input"], ensure_ascii=False, separators=(",", ":"), default=str)[:store.SEARCH_TEXT_MAX]
        except (TypeError, ValueError):
            asked = ""
        return {"at": (use["off"], use["len"]), "ts": use["ts"], "ts_end": ts_end if resolved else None, "target": target,
                "kind": kind, "summary": summary, "turn_id": use["turn"], "refs": refs, "agents": agents, "sub": use["id"],
                "text": " ".join(filter(None, (summary, asked, text[:SEARCH_RESULT_CHARS] if resolved else "")))}


def find_block(value, kind, key, ident):
    for block in ((value or {}).get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == kind and block.get(key) == ident:
            return block
    return None


class ClaudeParser(Parser):
    def __init__(self, agent_id, conv, joins, state, **kwargs):
        super().__init__(agent_id, "claude", conv, joins, state, **kwargs)
        self.start_open = state.off == 0 or state.start is not None
        self.first = list(state.start or (None, None, None, 0))  # as State.start
        self.next_start = None
        for ident, (off, length, turn) in state.pending.items():
            value = self.fetch(off, length) if self.fetch else None
            block = find_block(value, "tool_use", "id", ident)
            if block:
                self.pending[ident] = self.call((off, length), value, block, turn)

    def call(self, at, value, block, turn) -> dict:
        return {"id": block["id"], "name": block.get("name") or "?", "input": block.get("input"), "ts": value.get("timestamp"),
                "off": at[0], "len": at[1], "turn": turn, "made_with": self.model_of(value)}

    def model_of(self, value) -> dict:
        return self.made_with(model=value["message"].get("model"), effort=value.get("effort"))

    def client_record(self, kind, value):
        if kind == "session-owner":
            self.run["account"] = value.get("accountUuid")
        else:
            provider = value.get("provider")
            self.run["provider"] = None if provider == "unrecorded" else provider

    def feed(self, record):
        value = record.value
        if not isinstance(value, dict) or is_compaction(value):
            return
        kind, at = value.get("type"), (record.offset, record.length)
        if kind not in ("user", "assistant", "attachment", "session-owner", "api-request-route"):
            return
        if value.get("sessionId") not in (None, "", self.conv) or value.get("isSidechain"):
            self.skip("foreign_or_sidechain")
        elif kind == "user":
            self.user(at, value)
        elif kind == "assistant":
            self.assistant(at, value)
        elif kind != "attachment":
            self.client_record(kind, value)
        elif part(value, "attachment").get("type") == "queued_command":
            self.queued(at, value, value["attachment"])

    def finish(self):
        """Adds what the slice leaves open."""
        for use in self.pending.values():
            self.add_tool(self.tool_event(use, None, False, None, resolved=False))
        self.next_start = None
        off, length, ts, records = self.first
        if self.start_open and not self.handoff_seen and self.conv not in self.joins.continues:
            if ts and (records >= START_AFTER_RECORDS or (seconds_between(ts, self.now) or 0) > START_GRACE_SECONDS):
                self.add(**self.session_fields((off, length), ts, handoff=False))
            else:
                self.next_start = list(self.first)

    def state_after(self, off, seen):
        pending = {ident: [use["off"], use["len"], use["turn"]] for ident, use in self.pending.items()}
        return State(off, self.turn, pending, self.next_start, None, seen, self.run)

    def note_record(self, at, value):
        self.first[3] += 1
        if self.first[2] is None and value.get("timestamp"):
            self.first[:3] = *at, value["timestamp"]

    def user(self, at, value):
        self.note_record(at, value)
        content, prompt = (value.get("message") or {}).get("content"), value.get("promptId")
        blocks = content if isinstance(content, list) else ()
        results = [block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_result"]
        if results:
            self.turn = prompt or self.turn
            for block in results:
                self.result(at, value, block)
            return
        origin, uuid = (value.get("origin") or {}).get("kind"), value.get("uuid")
        if value.get("isMeta") and origin != "peer" or value.get("isVisibleInTranscriptOnly"):
            self.skip("meta_user")
            return
        text = flatten_blocks(content, image_note=False)
        prompt = prompt or (uuid if origin == "human" else None)
        if prompt and prompt != self.turn:
            self.turn = prompt
            self.abandon()
        self.input_event(at, value, text, origin, uuid, None, value.get("timestamp"), queued=False,
                         merged=tuple(value.get("mergedSendUuids") or ()))

    def queued(self, at, value, attachment):
        self.note_record(at, value)
        self.input_event(at, value, flatten_blocks(attachment.get("prompt"), image_note=False),
                         (attachment.get("origin") or {}).get("kind"), value.get("uuid"), attachment.get("source_uuid"),
                         value.get("timestamp") or attachment.get("timestamp"), queued=True,
                         merged=tuple(attachment.get("mergedSendUuids") or value.get("mergedSendUuids") or ()))

    def input_event(self, at, value, text, origin, uuid, source_uuid, ts, queued, merged=()):
        segments = split_segments(text)
        for index, segment in enumerate(segments):
            self.input_row(at, segment, origin, uuid, source_uuid, ts, queued, merged, f"s{index}" if len(segments) > 1 else "", value)

    def abandon(self):
        """A new turn began, so the calls still open get no result any more."""
        for use in self.pending.values():
            self.add_tool(self.tool_event(use, None, False, None, status="no_result"))
        self.pending.clear()

    def assistant(self, at, value):
        self.note_record(at, value)
        message, ts = value.get("message") or {}, value.get("timestamp")
        content = message.get("content")
        if not isinstance(content, list) or not ts:
            return
        synthetic = message.get("model") == "<synthetic>"  # a line of Claude Code itself, "Login expired" for example
        for index, block in enumerate(content):
            kind = block.get("type") if isinstance(block, dict) else None
            if synthetic:
                text = block.get("text") if kind == "text" else None
                if text and text.strip():
                    _, summary, text, refs = notice_event("api_error", text)
                    refs.update(present(error=value.get("error"), message_id=message.get("id")))
                    self.add(at=at, ts=ts, actor="system", target=self.me, kind="system_notice", summary=summary, refs=refs,
                             text=text, sub=f"b{index}")
            elif kind == "text":
                self.assistant_text(at, value, message, index, block, ts)
            elif kind in ("thinking", "redacted_thinking"):
                self.thinking(at, value, message, index, block, ts)
            elif kind == "tool_use" and block.get("id"):
                self.pending[block["id"]] = self.call(at, value, block, self.turn)

    def assistant_text(self, at, value, message, index, block, ts):
        text, ident, stop = block.get("text") or "", message.get("id"), message.get("stop_reason")
        if not text.strip():
            return
        reply = self.joins.replies.get(ident) if ident else None
        refs = {"message_id": ident, "stop_reason": stop, "final": stop in ("end_turn", "stop_sequence") or reply is not None,
                **self.model_of(value), **present(request_id=value.get("requestId"))}
        if reply:
            refs.update(native_reply_id=reply["id"], reply_origin=reply["origin"])
        self.add(at=at, ts=ts, kind="assistant_text", summary=one_line(text), refs=refs, text=text, sub=f"b{index}")

    def thinking(self, at, value, message, index, block, ts):
        ms = value.get("thinkingDurationMs")
        tokens = ((message.get("usage") or {}).get("output_tokens_details") or {}).get("thinking_tokens")
        summary = "thinking"
        if isinstance(ms, (int, float)):
            summary += f" · {ms / 1000:.1f} s" if ms < 10000 else f" · {round(ms / 1000)} s"
        if isinstance(tokens, int):
            summary += f" · {tokens} tokens"
        self.add(at=at, ts=ts, kind="thinking", summary=summary, text=block.get("thinking") or summary, sub=f"b{index}",
                 refs={"message_id": message.get("id"), "thinking_ms": ms, "thinking_tokens": tokens, **self.model_of(value)})

    def result(self, at, value, block):
        use = self.pending.pop(block.get("tool_use_id"), None)
        if use is None:
            self.skip("orphan_tool_result")
            return
        text, is_error = flatten_blocks(block.get("content")), bool(block.get("is_error"))
        refs, too_large = {"result_source": self.source(at)}, TOO_LARGE_RE.match(text)
        if too_large or text.startswith("<persisted-output>"):
            full, name = self.resolve_persisted(text)
            refs["result_persisted_missing" if full is None else "result_persisted"] = name
            if full is not None:
                text = full
                if too_large:  # the call itself worked, its result was only too long for the model
                    is_error = False
                    refs["result_too_large_for_model"] = True
        self.add_tool(self.tool_event(use, text, is_error, value.get("timestamp"), refs=refs))

    def resolve_persisted(self, text):
        """``(text, file name)`` of a result moved to a file, or ``(None, path or reason)``."""
        found = PERSISTED_RE.search(text) or TOO_LARGE_RE.match(text)
        if not found:
            return None, "no path in stub"
        path = found[1].strip()
        if found.re is TOO_LARGE_RE:
            path = path.rstrip(".")
        parts = path.replace("\\", "/").split("/")
        if parts[-3:-1] != [self.conv, "tool-results"] or self.persisted is None:
            return None, path
        content = self.persisted(parts[-1], PERSISTED_READ_CHARS)
        self.stats["persisted_missing" if content is None else "persisted_read"] += 1
        if content is None:
            return None, path
        blocks = loads(content) if parts[-1].endswith(".json") else None
        return flatten_blocks(blocks) if isinstance(blocks, list) else content, parts[-1]


class CodexParser(Parser):
    """A Codex tool call arrives as one completed item; ``pending`` holds only the calls begun and not answered, id -> [offset,
    length, turn, time, name], for a session that is cut off in the middle of one."""

    def __init__(self, agent_id, conv, joins, state, **kwargs):
        super().__init__(agent_id, "codex", conv, joins, state, **kwargs)
        self.last_agent = {turn: list(at) for turn, at in state.last_agent.items()}
        self.fresh_rows: dict[str, dict] = {}  # turn -> its last agent message when this slice made it
        self.last_input_offset = None
        self.abort_offset = None  # the abort message whose own ``turn_aborted`` event has not come yet
        for key, value in state.pending.items():
            if isinstance(value, list) and value:
                if key == "codex:last_input":
                    self.last_input_offset = value[0]
                elif key == "codex:abort":
                    self.abort_offset = value[0]
                elif key.startswith("codex:call:") and len(value) >= 5:
                    self.pending[key.removeprefix("codex:call:")] = value

    def finish(self):
        if self.joins.finalized and self.pending:
            off, length, turn, ts, *_ = max(self.pending.values(), key=lambda call: call[0])
            if self.last_input_offset is None or self.last_input_offset < off:
                self.interrupt((off, length), ts, "[Request interrupted by user for tool use]", turn=turn)
            self.pending.clear()

    def state_after(self, off, seen):
        pending = {f"codex:call:{ident}": call for ident, call in self.pending.items()}
        if self.last_input_offset is not None:
            pending["codex:last_input"] = [self.last_input_offset]
        if self.abort_offset is not None:
            pending["codex:abort"] = [self.abort_offset]
        return State(off, self.turn, pending, None, self.last_agent, seen, self.run)

    def feed(self, record):
        value = record.value
        if not isinstance(value, dict) or is_compaction(value) or not isinstance(value.get("payload"), dict):
            return
        payload, at = value["payload"], (record.offset, record.length)
        kind, inner = value.get("type"), payload.get("type")
        ts = payload.get("timestamp") or value.get("timestamp")
        if kind == "turn_context":
            self.run.update(model=payload.get("model"), effort=payload.get("effort"))
        elif kind == "session_meta":
            provider = payload.get("model_provider")
            self.run["provider"] = provider
            if valid_ts(ts):
                self.add(at=at, ts=ts, actor="system", target=self.me, kind="session_start", sub="first",
                         summary=one_line(f"Codex session started ({provider or 'codex'}, cli {payload.get('cli_version') or '?'})"),
                         refs={"originator": payload.get("originator"), "cwd": payload.get("cwd")})
        elif kind == "response_item" and inner == "message":
            if payload.get("role") == "developer":
                text = _codex_said(payload.get("content")).lstrip()
                if text.startswith("<turn_aborted>"):
                    self.interrupt(at, ts, text, turn=payload.get("turn_id"))
                    self.abort_offset = record.offset
            elif payload.get("role") == "user" and classify_input(_codex_said(payload.get("content")), "human")[0] is not None:
                self.last_input_offset = record.offset
        elif kind == "response_item":
            ident = payload.get("call_id") or payload.get("id")
            if inner in ("function_call", "custom_tool_call") and ident and isinstance(ident, str):
                self.pending[ident] = [*at, self.turn, ts, payload.get("name")]
            elif inner in ("function_call_output", "custom_tool_call_output"):
                self.pending.pop(ident, None)
        elif kind == "event_msg":
            if inner == "turn_aborted":
                # Codex writes one abort twice, first as a developer message: that one is the event.
                if self.abort_offset is None:
                    self.interrupt(at, ts, "[Request interrupted by user]", turn=payload.get("turn_id"))
                self.abort_offset = None
            elif inner == "task_started":
                self.turn = payload.get("turn_id") or self.turn
                self.abort_offset = None
            elif inner == "task_complete":
                self.task_complete(payload)
            elif inner == "item_completed" and isinstance(payload.get("item"), dict):
                self.item(at, value, payload["item"])

    def interrupt(self, at, ts, text, *, turn=None):
        self.add(at=at, ts=ts, turn_id=turn or self.turn, refs=present(turn_id=turn), **self.interrupted(ts, text))
        self.pending = {ident: call for ident, call in self.pending.items() if call[0] > at[0]}

    @staticmethod
    def item_ts(value, which):
        ms = value["payload"].get(which)
        return ms if isinstance(ms, (int, float)) else value.get("timestamp")

    def agent_message(self, at, value, item, turn, final):
        text, ident = joined_text(item), item.get("id")
        self.add(at=at, ts=self.item_ts(value, "completed_at_ms"), kind="assistant_text", summary=one_line(text), text=text,
                 sub=ident or "m", refs={"message_id": ident, "final": final, **self.made_with()}, turn_id=turn)

    def task_complete(self, payload):
        """Marks the turn's last agent message final when the turn ended with it."""
        turn, last = payload.get("turn_id") or self.turn, payload.get("last_agent_message")
        row, at = self.fresh_rows.pop(turn, None), self.last_agent.pop(turn, None)
        if not isinstance(last, str) or not last.strip():
            return
        if row is not None:
            if row["text"] == last:
                row["refs"]["final"], row["full"] = True, 1
        elif at and self.fetch:
            value = self.fetch(*at)
            item = (value.get("payload") or {}).get("item") if isinstance(value, dict) else None
            if isinstance(item, dict) and item.get("type") == "AgentMessage" and joined_text(item) == last:
                self.agent_message(tuple(at), value, item, value["payload"].get("turn_id") or turn, True)

    def item(self, at, value, item):
        kind, ident, turn = item.get("type"), item.get("id"), value["payload"].get("turn_id") or self.turn
        start, end = self.item_ts(value, "started_at_ms"), self.item_ts(value, "completed_at_ms")

        def tool(name, inp, text, is_error=False, status=None):
            if ident and valid_ts(start or end):
                use = {"id": ident, "name": name, "input": inp, "ts": start or end, "off": at[0], "len": at[1], "turn": turn,
                       "made_with": self.made_with()}
                self.add_tool(self.tool_event(use, text, is_error, end, status=status))

        if kind == "UserMessage":
            self.user_message(at, item, joined_text(item, "text"), end, turn)
        elif kind == "AgentMessage":
            if joined_text(item).strip() and valid_ts(end):
                self.agent_message(at, value, item, turn, False)
                self.fresh_rows[turn], self.last_agent[turn] = self.rows[-1], list(at)
        elif kind == "McpToolCall":
            result, error, is_error = item.get("result"), item.get("error"), item.get("status") == "failed"
            if isinstance(result, dict):
                text, is_error = flatten_blocks(result.get("content")), is_error or bool(result.get("isError"))
            else:
                text = (error.get("message") if isinstance(error, dict) else error) or (result if isinstance(result, str) else "")
                is_error = is_error or bool(error)
            tool(f"mcp__{item.get('server')}__{item.get('tool')}", item.get("arguments"), text, is_error)
        elif kind == "CommandExecution":
            command, code = item.get("command"), item.get("exit_code")
            tool("shell", {"command": command[-1] if isinstance(command, list) and command else command, "cwd": item.get("cwd")},
                 item.get("aggregated_output"), code not in (0, None), f"exit {code}" if code else "ok")
        elif kind == "FileChange":
            changes = part(item, "changes")
            tool("file_change", {"path": ", ".join(changes) or None, "changes": changes}, "")
        elif kind == "Reasoning":
            text = reasoning_text(item)
            if text.strip() and valid_ts(end):
                self.add(at=at, ts=end, kind="thinking", summary="thinking", text=text, sub=ident or "r",
                         refs={"message_id": ident, **self.made_with()}, turn_id=turn)
        else:
            self.skip(f"codex:{kind}")

    def user_message(self, at, item, text, ts, turn):
        body, stamp, info = text.lstrip(), valid_ts(ts), {"text": text}
        if stamp is None:
            return
        if body.startswith(CODEX_NUDGE_PREFIXES):
            cls = "nudge"
        elif body.startswith(CODEX_RECOVERY_PREFIXES):
            cls = "bootstrap_recovery"
        elif body.startswith(CODEX_SKIP_PREFIXES):
            self.skip("codex:notice")
            return
        else:
            cls, info = classify_input(text, "human")
        if cls is None:
            self.skip(info["label"])
            return
        if cls not in ("owner_interrupt", "notice", "handoff"):
            self.last_input_offset = at[0]
        if cls != "handoff":
            refs = {"record_uuid": item.get("id"), "client_id": item.get("client_id"), **present(via=cls == "owner_chat" and "chat")}
            self.deliver(cls, info, refs, "inbox nudge" if cls == "nudge" else None, at=at, ts=stamp, sub=item.get("id") or "u",
                         turn_id=turn)


def new_parser(provider, agent_id, conv, joins, state, **kwargs):
    cls = ClaudeParser if provider == "claude" else CodexParser
    return cls(agent_id, conv, joins, state, **kwargs)


# ----- bodies

def event_parts(instance_root, event, *, agent_id=None) -> dict:
    """The bodies of a transcript event (an ``events`` row or a mapping with ``refs``) read from the archive: ``input`` and
    ``result`` of a tool call, ``handoff`` of a session start, ``text`` of the rest. What cannot be read is left out."""
    source, kind = event["source"], event["kind"]
    refs = part(event, "refs") or loads_dict(event["refs_json"] if "refs_json" in event.keys() else None)

    def record(source) -> dict:
        value = parse_json(store.read_body(instance_root, source, agent_id=agent_id), store.MAX_BODY_BYTES)
        return value if isinstance(value, dict) else {}

    try:
        _, provider, _, _, _ = store.parse_source(source)
    except ValueError:
        return {}
    value = record(source)
    if not value:
        return {}
    item, parts = (value.get("payload") or {}).get("item") or {}, {}
    if kind in TOOL_KINDS:
        if provider == "codex":
            result = item.get("result")
            asked = item.get("arguments", item.get("command", item.get("changes")))
            return {"input": json.dumps(asked, ensure_ascii=False, indent=1),
                    "result": flatten_blocks(result.get("content")) if isinstance(result, dict)
                    else str(item.get("aggregated_output") or result or "")}
        ident = refs.get("tool_use_id")
        block = find_block(value, "tool_use", "id", ident)
        if block:
            parts["input"] = json.dumps(block.get("input"), ensure_ascii=False, indent=1)
        answer = record(refs["result_source"]) if refs.get("result_source") else value
        block = find_block(answer, "tool_result", "tool_use_id", ident)
        if block:
            name = refs.get("result_persisted")
            full = store.read_body(instance_root, source, persisted=name, agent_id=agent_id) if name else None
            parts["result"] = flatten_blocks(block.get("content")) if full is None else full
        return parts
    if provider == "codex":
        if item.get("type") in ("UserMessage", "AgentMessage"):
            parts["text"] = joined_text(item)
        elif item.get("type") == "Reasoning":
            parts["text"] = reasoning_text(item)
    else:
        content, sub = (value.get("message") or {}).get("content"), refs.get("sub")
        if kind in ("assistant_text", "thinking") and isinstance(content, list):
            texts = {f"b{index}": block.get("text") or block.get("thinking") for index, block in enumerate(content)
                     if isinstance(block, dict)}
            parts["text"] = texts.get(sub) or "\n".join(filter(None, texts.values()))
        elif kind == "system_notice" and isinstance(content, list):
            parts["text"] = flatten_blocks(content)
        elif value.get("type") in ("attachment", "user"):
            if value["type"] == "attachment":
                content = (value.get("attachment") or {}).get("prompt")
            text = flatten_blocks(content, image_note=False)
            segments, index = split_segments(text), re.fullmatch(r"s(\d+)", sub or "")
            if index and int(index[1]) < len(segments):
                text = segments[int(index[1])]
            if kind == "session_start":
                parts["handoff"] = text
            else:
                parts["text"] = classify_input(text, "human")[1].get("text", text)
    return {name: text for name, text in parts.items() if text}
