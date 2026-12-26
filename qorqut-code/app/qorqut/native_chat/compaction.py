"""The host's own compaction. A conversation that reaches ``limit``, or fails on a full context, is asked to file its handoff, closed,
and replaced by a fresh one that starts with the opening. The waiting row of ``compactions`` is the whole durable state: a flow is
dropped when its conversation no longer runs and continues from the row when it does. Nothing here is summarised by a model."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid

from qorqut_operations.contracts import DomainError

from qorqut.agents import unreachable
from qorqut.agents.global_scope import active_role_holders
from qorqut.agents.roles import WATCHER_ROLE
from qorqut.bootstrap import compaction_opening
from qorqut.composition.compactions import BLOCK_EXIT, TABLE, block_of
from qorqut.composition.locations import agent_workspace_of
from qorqut.domains.compaction_handoff import stamp
from qorqut.managed_runtime import account_errors, clients as table, session_models
from qorqut.management.identity import configured_ordubashy
from qorqut.sessions import store as sessions

from . import background_left, briefing as startup_briefing, store
from .contracts import aware_time, parse_time
from .store import reads, writes

LOG = logging.getLogger(__name__)
ENVIRONMENT = "QORQUT_OWN_COMPACTION"
OFF, ON, ONLY = "off", "on", "only"  # ``only``: the client's own compaction is switched off as well
FULL_PERCENT, LEFT_TOKENS = 70, 45_000
REASON = "context"
REASONS = (REASON, "owner")
CHECK_SECONDS = 5.0
MAX_ASKS = 2
ASK_SECONDS = 15 * 60.0
STOP_SECONDS = 120.0  # for the agent to end its turn once the handoff is filed or given up
CLOSE_SECONDS = 45.0
OPENING_RECEIPT_SECONDS = 75.0
OPEN_TRIES = 3
RETRY_SECONDS = 30.0
ABANDON_SECONDS = 30 * 60.0
REARM_SECONDS = 30 * 60.0
EXPIRE_SECONDS = 24 * 3600.0
BRIEFING_CHARACTERS, BRIEFING_POINTER = startup_briefing.CHARACTERS, startup_briefing.POINTER
REQUEST_TAG, OPENING_TAG = "qorqut-handoff-request", "qorqut-handoff"
BACKGROUND_TAG = "qorqut-background-work"
RESUME_NOTE_CHARACTERS = 1_000     # the start hook leaves out a longer note (``bootstrap/claude_session.py``)
AGAIN = ("Your turn ended and no handoff was filed. File it now with compaction_handoff_file, before anything else: this "
         "conversation is closed after this turn whether or not it is filed.\n\n")
TAIL_EVENTS, TAIL_RESULT, TAIL_CALL, TAIL_CAP, TAIL_BYTES = 12, 1_000, 300, 8_000, 1 << 20
CUT_WINDOW = timedelta(seconds=15)
TAIL_LABELS = {"owner": "OWNER", "agent": "YOU", "call": "TOOL CALL", "result": "TOOL RESULT"}
# The client's text for a stopped call reads as an order of the owner, and would freeze the agent in its next conversation.
_STOPPED_CALL = "The user doesn't want to proceed with this tool use"
STOPPED_CALL_NOTE = ("[this call was cut off when the conversation was closed; it may have run in part or in full, so check "
                     "before repeating it. A stop does not carry into a new conversation: carry on with your work unless the "
                     "owner has told you in words to stop]")
RESUME_CUT_NOTE = ("Your last turn was cut off at {time} UTC when Qorqbot restarted your session{tool_clause}. The owner did "
                   "not stop you: any text about that turn being interrupted, or about stopping and waiting for the user, came "
                   "from the restart. Anything that was running may have run in part or in full, so check before repeating it. "
                   "Carry on with your work unless the owner has told you in words to stop.")
_CARD = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")
_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|passcode|cvv|cvc)\b(\s*(?:is|:|=|-)?\s*)\S+")
_TAGGED = re.compile(r"\s*<[A-Za-z]")
# How texts begin that the client or its hooks write in the user's name.
_CLIENT_NOTES = ("[Request interrupted", "Caveat:", "This session is being continued", "[Your previous response")
_CODEX_NOTES = ("# AGENTS.md instructions for ",)
_CODEX_HOOKS = ("Inbox watcher", "Inbox reminders paused", "Preparation is available again", "Recovery update from Codex",
                "Sent by Codex", "<in-app-browser-context", "$role")
_CODEX_TEXT = ("input_text", "output_text", "text")
_CODEX_CALLS = {"custom_tool_call": "input", "function_call": "arguments"}
_CODEX_OUTPUTS = ("custom_tool_call_output", "function_call_output")


def mode_by_environment() -> str:
    value = os.environ.get(ENVIRONMENT, "").strip().lower()
    return OFF if value in ("0", "false", "no", "off") else ON if value in ("1", "true", "yes", "on") else ONLY


def limit(window=None, *, ordubashy=False) -> int:
    """How many tokens a conversation may hold before its handoff is asked for; ``window`` is the model's own."""
    cap = table.ORDUBASHY_HANDOFF_TOKENS if ordubashy else table.HANDOFF_TOKENS
    if type(window) is not int or window <= 0:
        return cap
    return max(1, min(cap, window * FULL_PERCENT // 100, window - LEFT_TOKENS))


def wrapped(tag: str, text: str) -> str:
    return f"<{tag}>\n{text}\n</{tag}>"


def scrub(text: str) -> str:
    """Card numbers and passwords never travel into the next conversation."""
    return _SECRET.sub(r"\1\2[removed]", _CARD.sub("[number removed]", text))


# ----- transcripts: a Claude Code transcript or a Codex rollout, one JSON record a line

def _parsed(lines):
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def _records(path, size=TAIL_BYTES):
    """Those in the last ``size`` bytes; none when the file cannot be read."""
    try:
        with open(path, "rb") as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - size)
            stream.seek(start)
            lines = stream.read().split(b"\n")
    except (OSError, TypeError, ValueError):
        return
    yield from _parsed(lines[1:] if start else lines)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> list[dict]:
    return [part for part in value if isinstance(part, dict)] if isinstance(value, list) else []


def _said(content, kinds=("text",), joint=" ") -> str:
    if isinstance(content, str):
        return content
    return joint.join(str(part["text"]) for part in _dicts(content) if part.get("type") in kinds and part.get("text") is not None)


def _codex_said(content) -> str:
    return _said(content, _CODEX_TEXT, "\n")


def _dumped(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _user_events(text):
    text = text.strip()
    if "<" + REQUEST_TAG in text[:200]:
        yield "request", ""
    elif text and not _TAGGED.match(text) and not text.startswith(_CLIENT_NOTES):
        yield "owner", text


def _call(name, arguments):
    text = _dumped(arguments)
    return "call", f"{name} {text if len(text) <= TAIL_CALL else text[:TAIL_CALL] + ' …[cut]'}"


def _claude_events(record: dict):
    """``(kind, text)``: owner, agent, call, result, or request for the handoff request itself."""
    kind, content = record.get("type"), _dict(record.get("message")).get("content")
    if record.get("isSidechain") or record.get("isMeta") or record.get("isCompactSummary"):
        return
    attachment = _dict(record.get("attachment"))
    if kind == "attachment" and attachment.get("type") == "queued_command":  # taken up while a turn was running
        kind, content = "user", attachment.get("prompt")
    if kind == "user":
        results = [part for part in _dicts(content) if part.get("type") == "tool_result"]
        for part in results:
            body = _dumped(part.get("content"))
            if '"type": "image"' in body or '"type":"image"' in body:
                body = "[image]"
            elif _STOPPED_CALL in body:
                yield "result", STOPPED_CALL_NOTE
                continue
            yield "result", ("ERROR " if part.get("is_error") else "") + body
        if not results:
            yield from _user_events(_said(content))
    elif kind == "assistant":
        for part in _dicts(content):
            if part.get("type") == "text" and str(part.get("text") or "").strip():
                yield "agent", part["text"].strip()
            elif part.get("type") == "tool_use":
                yield _call(part.get("name"), json.dumps(part.get("input"), ensure_ascii=False))


def _codex_events(record: dict):
    """The same from ``response_item`` records; the ``event_msg`` copies of them are left out."""
    payload = _dict(record.get("payload"))
    kind = payload.get("type") if record.get("type") == "response_item" else None
    if kind == "message":
        text = _codex_said(_dicts(payload.get("content")))
        if payload.get("role") == "user" and not text.lstrip().startswith(_CODEX_NOTES):
            yield from _user_events(text)
        elif payload.get("role") == "assistant" and payload.get("channel") != "analysis" and text.strip():
            yield "agent", text.strip()
    elif kind in _CODEX_CALLS:
        yield _call(payload.get("name"), payload.get(_CODEX_CALLS[kind]))
    elif kind in _CODEX_OUTPUTS:
        output = payload.get("output")
        if any("image" in str(part.get("type")) for part in _dicts(output)):
            output = "[image]"
        yield "result", _codex_said(output) if isinstance(output, list) else _dumped(output)


def transcript_tail(path, client=None) -> str:
    """The last messages before the handoff was asked for, word for word and bounded; "" when there are none."""
    read, found = _codex_events if client == table.CODEX else _claude_events, []
    for record in _records(path):
        try:
            events = list(read(record))
        except (TypeError, ValueError, AttributeError):  # a record of an unknown shape says nothing
            continue
        if ("request", "") in events:
            break
        found += events
    shown = []
    for kind, text in found[-TAIL_EVENTS:]:
        text = scrub(text)
        if kind == "result" and len(text) > TAIL_RESULT:
            text = text[:TAIL_RESULT] + " …[cut]"
        shown.append(f"{TAIL_LABELS[kind]}: {text}")
    return "\n".join(shown)[-TAIL_CAP:]


def _opening_seen(status, text) -> bool:
    """Whether the session's transcript holds exactly this opening as a message to the agent."""
    if not status or not status.get("transcript_path"):
        return False
    for record in _records(status["transcript_path"], 4 * TAIL_BYTES):
        if status.get("client") == table.CODEX:
            payload = _dict(record.get("payload"))
            if ((record.get("type"), payload.get("type"), payload.get("role")) == ("response_item", "message", "user")
                    and any(part.get("text") == text for part in _dicts(payload.get("content")))):
                return True
        elif (record.get("type") == "user" and not record.get("isSidechain") and not record.get("isMeta")
              and _said(_dict(record.get("message")).get("content")) == text):
            return True
    return False


def _characters(value) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):  # pictures and signatures are no text
        value = [item for key, item in value.items() if key not in ("data", "image_url", "signature", "encrypted_content")]
    return sum(map(_characters, value)) if isinstance(value, list) else 0


def transcript_tokens(path) -> int | None:
    """What the last answer recorded, else a quarter of the characters since the client's own last compaction."""
    for record in reversed(list(_records(path))):
        message, payload, counts = record.get("message"), _dict(record.get("payload")), ()
        if record.get("type") == "assistant" and not record.get("isSidechain"):
            usage = _dict(_dict(message).get("usage"))
            counts = [usage.get(f"{name}_tokens") for name in ("input", "cache_creation_input", "cache_read_input", "output")]
        elif payload.get("type") == "token_count":
            counts = [((payload.get("info") or {}).get("last_token_usage") or {}).get("total_tokens")]
        found = sum(count for count in counts if type(count) is int)
        if found:
            return found
    characters = 0
    try:
        with open(path, "rb") as stream:
            for record in _parsed(stream):
                if record.get("isSidechain"):
                    continue
                if record.get("type") == "compacted" or record.get("subtype") == "compact_boundary":
                    characters = 0
                elif record.get("type") in ("user", "assistant"):
                    characters += _characters(_dict(record.get("message")).get("content"))
                elif record.get("type") == "response_item":
                    characters += _characters(record.get("payload"))
    except (OSError, TypeError, ValueError):
        return None
    return characters // 4


# ----- a turn that a restart of the session cut off

def _moment(value) -> datetime | None:
    found = value if isinstance(value, datetime) else aware_time(value)
    return found.astimezone(timezone.utc) if found and found.utcoffset() is not None else None


def ended_within_cut_window(recorded_at, ended_at) -> bool:
    """Whether the process ended at most ``CUT_WINDOW`` after the transcript record."""
    recorded, ended = _moment(recorded_at), _moment(ended_at)
    return None not in (recorded, ended) and timedelta(0) <= ended - recorded <= CUT_WINDOW


def _is_input(text, hidden, tagged=False) -> bool:
    """Whether ``text`` in the user's name is an owner prompt or a system input, not the client's. ``hidden``: the client marks it as
    its own; ``tagged``: a leading tag is the owner's."""
    if not text or text.startswith(_CLIENT_NOTES):
        return False
    return text.startswith("<qorqut-system-input") or not hidden and (tagged or not _TAGGED.match(text))


def _claude_input(record) -> bool:
    if record.get("type") != "user" or record.get("isSidechain") or record.get("isCompactSummary"):
        return False
    hidden = record.get("isMeta") or record.get("isVisibleInTranscriptOnly")
    text = _said(_dict(record.get("message")).get("content")).strip()
    return _is_input(text, hidden, _dict(record.get("origin")).get("kind") == "human")


def _codex_input(record) -> bool:
    payload = _dict(record.get("payload"))
    kind, text = (record.get("type"), payload.get("type")), None
    if kind == ("event_msg", "user_message"):
        text = payload.get("message")
    elif kind == ("response_item", "message") and payload.get("role") == "user":
        text = _codex_said(payload.get("content"))
    text = text.strip() if isinstance(text, str) else ""
    return _is_input(text, text.startswith(_CODEX_NOTES + _CODEX_HOOKS))


def _claude_cut(records):
    """``(index, time, tool)`` of the last interruption, None without one; ``tool`` is the call it stopped, if any."""
    names, pending, stopped, cut = {}, [], None, None
    for index, record in enumerate(records):
        if record.get("isSidechain") or record.get("isCompactSummary"):
            continue
        content = _dict(record.get("message")).get("content")
        if record.get("type") == "assistant":
            for part in _dicts(content):
                if part.get("type") == "tool_use" and part.get("id"):
                    names[part["id"]] = part.get("name")
                    pending.append(part["id"])
        elif record.get("type") == "user":
            for part in _dicts(content):
                if part.get("type") == "tool_result":
                    call = part.get("tool_use_id")
                    if _STOPPED_CALL in _dumped(part.get("content")):
                        stopped = names.get(call) or stopped
                    elif call in pending:
                        pending.remove(call)
            text = _said(content).strip()
            if text.startswith("[Request interrupted by user"):
                if stopped is None and pending and "for tool use" in text[:80]:
                    stopped = names[pending[-1]]
                cut, stopped = (index, record.get("timestamp"), stopped), None
            elif _claude_input(record):
                pending, stopped = [], None
    return cut


def _codex_cut(records):
    """The same: the last call when it was never answered, else the last aborted turn."""
    running, answered, call, cut = {}, set(), None, None  # a call: (index, time, name, id)
    for index, record in enumerate(records):
        payload = _dict(record.get("payload"))
        kind, item = record.get("type"), payload.get("type")
        call_id, at = payload.get("call_id") or payload.get("id"), payload.get("timestamp") or record.get("timestamp")
        if _codex_input(record):
            running.clear()
        if kind == "response_item" and item in _CODEX_CALLS:
            call = index, at, payload.get("name"), call_id
            if call_id:
                running[call_id] = call
        elif kind == "response_item" and item in _CODEX_OUTPUTS:
            answered.add(call_id)
            running.pop(call_id, None)
        elif (kind, item) == ("event_msg", "turn_aborted") or (
                (kind, item, payload.get("role")) == ("response_item", "message", "developer")
                and _codex_said(payload.get("content")).lstrip().startswith("<turn_aborted>")):
            cut = index, at, max(running.values(), key=lambda found: found[0])[2] if running else None
    if call and call[3] and call[3] not in answered and (cut is None or call[0] > cut[0]):
        return call[:3]
    return cut


def _turn_cut(path, provider, ended_at) -> str | None:
    """The note of a turn that the end of its process cut off, or None."""
    find, is_input = {"claude": (_claude_cut, _claude_input), "codex": (_codex_cut, _codex_input)}[provider]
    records = list(_records(path))
    index, at, tool = find(records)
    if not ended_within_cut_window(at, ended_at) or any(map(is_input, records[index + 1:])):
        return None
    tool = tool.strip() if isinstance(tool, str) else ""
    return RESUME_CUT_NOTE.format(time=f"{_moment(at):%H:%M}", tool_clause=tool and f", during the call {tool}")


def resume_cut_note(database, agent_id: str, conversation_id: str) -> str | None:
    """What a resumed conversation is told the end of its process cut off: its last turn, and background work whose end it
    never heard of (``background_left``). Never raises."""
    try:
        with database.read() as uow:
            conn = uow.connection
            session = conn.execute("SELECT provider,transcript_path,ended_at FROM native_sessions WHERE agent_id=? "
                                   "AND conversation_id=? AND ended_at IS NOT NULL ORDER BY generation DESC LIMIT 1",
                                   (agent_id, conversation_id)).fetchone()
            path = session["transcript_path"]
            if not path:
                path = conn.execute("SELECT transcript_path FROM native_captures WHERE agent_id=? AND provider=? AND conversation_id=?",
                                    (agent_id, session["provider"], conversation_id)).fetchone()["transcript_path"]
    except Exception:  # no ended session, or no transcript known
        return None
    try:
        cut = _turn_cut(path, session["provider"], session["ended_at"])
    except Exception:  # nothing cut, or no evidence that can be read
        cut = None
    left = background_left.note(path, room=RESUME_NOTE_CHARACTERS - (len(cut) + 2 if cut else 0), clean=scrub)
    return "\n\n".join(filter(None, (cut, left))) or None


# ----- the controller

def _client(status) -> str:
    return status.get("client") or table.CLAUDE


def _full(status, client) -> bool:
    label = account_errors.label_of(status.get("last_turn"), client)
    return label is not None and label["kind"] == account_errors.CONTEXT_FULL


def _ready(status) -> bool:
    return status.get("state") == "ready" and status.get("phase") not in ("starting", "closing")


def _ours(row) -> bool:
    return row is not None and row["reason"] in REASONS


def _request(row) -> dict:
    return row["request_json"] or {}


def _tries(request) -> int:
    tries = request.get("tries")
    return tries if type(tries) is int and tries > 0 else 0


class CompactionController:
    """A flow (one per agent, in ``_flows``): ``stage`` is ``asked`` or, while a thread closes and opens, ``replacing``; ``row`` its
    row's id; ``stopping`` the clock time since when its turn should end; ``outcome`` how the thread ended."""

    def __init__(self, runtime, *, mode=None, clock=time.monotonic, spawn=None):
        self.runtime, self.mode = runtime, mode_by_environment() if mode is None else mode
        self._clock, self._spawn, self._checked = clock, spawn or self._thread, float("-inf")
        self._flows: dict[str, dict] = {}
        self._exits: dict[str, threading.Lock] = {}
        self._held: dict[str, tuple] = {}  # agent id: (conversation, when its first notice was held)
        self._measured: dict[str, tuple] = {}  # agent id: (transcript, its size, tokens)
        self._compacted: dict[str, tuple] = {}  # agent id: (conversation, count) of the client's own compactions told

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

    @property
    def enabled(self) -> bool:
        return self.mode in (ON, ONLY)

    @staticmethod
    def _thread(target, *args) -> None:
        threading.Thread(target=target, args=args, name="compaction-replace", daemon=True).start()

    def _context(self, agent_id, uow):
        return self.runtime.application.policy.context_for(agent_id, project_id=None, review_project_id=None, uow=uow)

    def _profile(self, agent_id, uow):
        return store.active_profile(uow.connection, agent_id, self.runtime.paths)

    def _reads(self, part):
        return reads(self.database, "compaction." + part)

    def _writes(self):
        return writes(self.runtime, "native_chat.compaction")

    def _workspace(self, agent_id):
        return agent_workspace_of(self.runtime.paths, agent_id)

    def _staged(self, agent_id, row_id):
        """The opening that waits on disk for its conversation, or None."""
        return compaction_opening.staged(self._workspace(agent_id), row_id)

    def _waiting(self, uow, agent_id, only=None):
        """The row that waits to be opened; with ``only``, when it still is that one."""
        row, _ = self.handoff.rows(uow, agent_id)
        return row if only is None or row is not None and row["id"] == only["id"] else None

    def _host(self, agent_id):
        """``(host, status)`` of the verified running session, or two Nones."""
        try:
            host = self.managed.handle(agent_id)
            status = None if host is None or host.client is None else host.client.status()
        except Exception:
            LOG.debug("The session of %s could not be read for compaction", agent_id, exc_info=True)
            return None, None
        usable = isinstance(status, dict) and status.get("status") == "ok" and status.get("session_id")
        return (host, status) if usable else (None, None)

    def _gone(self, agent_id) -> bool:
        """Only when no host runs: one that cannot be read may still be in the turn that filed the handoff."""
        try:
            return self.managed.handle(agent_id) is None
        except Exception:
            LOG.debug("The session of %s could not be read to see whether it ended", agent_id, exc_info=True)
            return False

    # ----- times: rows keep wall-clock texts, flows the controller's clock

    def _wall(self) -> datetime:
        now = self.handoff.clock()
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def _waited(self, text) -> float | None:
        """Seconds since a stored time; a wall clock that moved back counts as none."""
        then = parse_time(text)
        if then is None:
            return None
        return max(0.0, (self._wall() - (then if then.tzinfo is not None else then.replace(tzinfo=timezone.utc))).total_seconds())

    def _since(self, text) -> float | None:
        waited = self._waited(text)
        return None if waited is None else self._clock() - waited

    def _keep(self, flow, **values) -> None:
        with self._writes() as uow:
            rows = uow.repository(TABLE)
            row = rows.get(flow["row"])
            if row is not None and not row["opened_at"]:
                rows.update(row["id"], {"request_json": {**_request(row), **values}})

    def _stop(self, flow) -> None:
        flow["stopping"] = self._clock()
        self._keep(flow, stopping_at=stamp(self._wall()))

    def _drop(self, agent_id) -> None:
        self._flows.pop(agent_id, None)

    def _flow(self, agent_id, session, stage, **values) -> dict:
        now = self._clock()
        return {"agent_id": agent_id, "session": session, "stage": stage, "row": None, "reason": REASON, "note": None, "cause": None,
                "asks": 1, "text": None, "sent": False, "asked_at": now, "accepted_at": None, "usage": {},
                "stopping": None, "interrupted": False, "ended": False, "tries": 0, "outcome": None, "started": now, "queued_at": now,
                "inline": False, "profile": None, "transcript": None, "client": None, "opening_text": None, "unanswered": (), **values}

    # ----- what others ask

    def replaces_client(self, agent_id) -> bool:
        """Whether this agent's session starts with the client's own compaction switched off. Never raises."""
        if self.mode != ONLY or self.handoff is None:
            return False
        try:
            with self._reads("replaces_client") as uow:
                principal = uow.repository("principals").get(agent_id)
            return principal is not None and principal["kind"] == "agent" and bool(principal["active"])
        except Exception:
            LOG.debug("The agent %s could not be read for compaction", agent_id, exc_info=True)
            return False

    def replacing(self, agent_id) -> bool:
        """Whether the conversation is about to be closed, so that an ordinary open must not resume it. Never raises."""
        try:
            return (self._flows.get(agent_id) or {}).get("stopping") is not None
        except Exception:
            LOG.debug("The flow of %s could not be read for compaction", agent_id, exc_info=True)
            return False

    def under_way(self, agent_id) -> bool:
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

    # ----- blocked: the fresh conversation of a recovery failed on a full context too

    def _block_of(self, agent_id) -> dict | None:
        with self._reads("block") as uow:
            return block_of(uow.connection, agent_id)

    def blocked(self, agent_id) -> bool:
        """Only the owner, or Ordubashy's start and restart, may open a blocked agent."""
        return self.handoff is not None and self._block_of(agent_id) is not None

    def exit_block(self, profile, *, note=None, wait=True) -> bool:
        """The one attempt that ends a block: a fresh conversation with the opening, and no handoff is asked for. The block is released
        only when that conversation has the opening. ``wait`` replaces it here and raises when that fails. False when the agent is not
        blocked or is being replaced already."""
        agent_id = profile["agent_id"]
        with self._exits.setdefault(agent_id, threading.Lock()):
            if self._flows.get(agent_id, {}).get("stage") == "replacing":
                return False
            block = self._block_of(agent_id)
            if block is None:
                return False
            # Known before its row is written, so that no pass takes the row up; ``inline`` keeps passes off the outcome.
            flow = self._flows[agent_id] = self._flow(
                agent_id, block["conversation"], "replacing", note=note, profile=profile, transcript=block.get("transcript"),
                client=block.get("client"), tries=1, stopping=self._clock(), inline=wait)
            try:
                with self._writes() as uow:
                    request = {"session_id": block["conversation"], "cause": BLOCK_EXIT, "tries": 1}
                    if note is not None:
                        request["note"] = note
                    flow["row"], _ = self.handoff.ask(self._context(agent_id, uow), uow, reason=REASON, context=request)
                    # An owner's item from before this attempt does not end a later block.
                    kept = {name: value for name, value in block.items() if name != "row"}
                    self.handoff.mark(uow, block["row"], blocked={**kept, "after": stamp(self._wall())})
                    store.bump(uow.connection, agent_id)
            except Exception:
                self._drop(agent_id)
                raise
            if not wait:
                self._spawn(self._replacing, flow)
                return True
            self._replacing(flow)
            how, detail = flow["outcome"]
            if how == "failed":
                self._end_opening(flow, self._staged(agent_id, flow["row"]))
                raise DomainError(detail, "The session could not be started", retryable=True)
            flow["inline"] = False
            return True

    def new_conversation_started(self, agent_id, conversation) -> None:
        """The owner's New conversation is the block's attempt. The row of an attempt that never started is closed, and the messages it
        left open are listed again by the next handoff."""
        with self._writes() as uow:
            waiting = self._waiting(uow, agent_id)
            if waiting is not None and _request(waiting).get("cause") == BLOCK_EXIT:
                self._close_row(uow, agent_id, waiting)
            released = self.handoff.release(uow, agent_id)
            if released is not None:
                self.handoff.mark(uow, released, attempt={"session": conversation})
                store.bump(uow.connection, agent_id)

    def _close_row(self, uow, agent_id, row, **how) -> None:
        """Close ``row`` without a conversation. The staged opening goes first: left behind, it would hold back every open."""
        unanswered = self.handoff.opening(self._context(agent_id, uow), uow)["unanswered"]
        compaction_opening.abandon(self._workspace(agent_id), row["id"])
        self.handoff.opened(uow, row["id"], unanswered, closed=None, session=None, **how)

    def _settle(self, agent_id, status) -> bool:
        """Judge a recovery's one attempt by its last turn. True when the agent was blocked now."""
        last, session = status.get("last_turn"), status["session_id"]
        if not isinstance(last, dict):
            return False
        completed = last.get("status") == "completed"
        if not completed and not _full(status, _client(status)):
            return False
        with self._reads("settle") as uow:
            row = self.handoff.attempt_of(uow.connection, agent_id, session)
            if row is None or block_of(uow.connection, agent_id) is not None:
                return False
        with self._writes() as uow:
            if completed:
                self.handoff.mark(uow, row, completed=session)
                return False
            self._block(uow, agent_id, row, status)
        self._drop(agent_id)
        LOG.warning("%s is blocked: its input is too large for its context", agent_id)
        return True

    def _block(self, uow, agent_id, row, status) -> None:
        now = stamp(self._wall())
        self.handoff.mark(uow, row, released=None, attempt=None, blocked={
            "at": now, "after": now, "conversation": status["session_id"], "transcript": status.get("transcript_path"),
            "client": _client(status)})
        unreachable.context_blocked(uow, agent_id)
        store.bump(uow.connection, agent_id)

    def _close_blocked(self, agent_id) -> None:
        """A running session takes notices without any wake."""
        try:
            self.managed.close(agent_id, "graceful")
        except Exception:
            LOG.debug("The blocked session of %s could not be closed", agent_id, exc_info=True)

    def _owner_item(self, agent_id, block) -> bool:
        """Start the attempt for something the owner wrote to this agent after it was blocked. The item stays in the inbox."""
        with self._reads("owner_item") as uow:
            found = uow.connection.execute(
                "SELECT 1 FROM inbox_deliveries d JOIN inbox_events e ON e.id=d.event_id "
                "JOIN installation i ON i.id='service' AND i.owner_principal_id=e.actor_id "
                "WHERE d.agent_id=? AND e.created_at>? "
                "AND (e.event_type='private_message' OR instr(','||e.event_type||',', ',note_added,')>0 "
                "OR instr(','||e.event_type||',', ',response_submitted,')>0) LIMIT 1", (agent_id, block["after"])).fetchone()
            profile = self._profile(agent_id, uow) if found else None
        return (profile is not None and self.chat.opener.wakeable(agent_id, owner=True)
                and self.exit_block(profile, wait=False))

    # ----- one pass

    def step(self) -> None:
        if self.handoff is not None and self.managed is not None:
            self._guarded(self._step, (), "Compaction deferred", "Compaction step failed")

    @staticmethod
    def _guarded(work, args, deferred, failed) -> None:
        """One agent's failure leaves the others' flows as they were."""
        try:
            work(*args)
        except DomainError:  # writes are closed, or the agent cannot act now
            LOG.debug(deferred, *args, exc_info=True)
        except Exception:
            LOG.warning(failed, *args, exc_info=True)

    def _step(self) -> None:
        """Flows move on every pass; the other agents are looked at every ``CHECK_SECONDS``."""
        now, agents = self._clock(), dict.fromkeys(self._flows)
        if now - self._checked >= CHECK_SECONDS:
            self._checked = now
            with self._reads("step") as uow:
                owed = uow.connection.execute(
                    f"SELECT DISTINCT agent_id FROM {TABLE} WHERE (reason IN (?,?) AND opened_at IS NULL) OR "
                    "(json_type(opened_json,'$.blocked')='object' AND json_type(opened_json,'$.released') IS NULL)", REASONS).fetchall()
            agents.update(dict.fromkeys([*(self._running() if self.enabled else ()), *(row[0] for row in owed)]))
        for agent_id in agents:
            self._guarded(self._agent, (agent_id,), "Compaction of %s deferred", "Compaction step of %s failed")

    def _running(self) -> list:
        try:
            return [item["agent_id"] for item in self.managed.running_hosts()]
        except Exception:
            LOG.debug("The running sessions could not be listed for compaction", exc_info=True)
            return []

    def _agent(self, agent_id) -> None:
        flow = self._flows.get(agent_id)
        if flow is not None and flow["stage"] == "replacing":
            self._replaced(flow)
            return
        host, status = self._host(agent_id)
        running = None
        if status is not None:
            self._client_compacted(agent_id, status)
            running, status = status["session_id"], {**status, "usage": self._usage(agent_id, status)}
        same = flow is not None and running == flow["session"]
        if self._left_alone(agent_id, running if flow is None else flow["session"]):
            self._drop(agent_id)
            return
        if status is not None and self.enabled and (flow is None or same):
            if self._settle(agent_id, status):
                self._close_blocked(agent_id)
                return
            if flow is None and self._end_unconfirmed(agent_id, status):
                return
        if flow is None:
            self._without_flow(agent_id, host, status)
        elif same:
            flow.update(transcript=status.get("transcript_path") or flow["transcript"],
                        client=status.get("client") or flow["client"] or table.CLAUDE)
            self._asked(flow, host, status)
        elif status is not None or flow["stopping"] is None:
            self._drop(agent_id)  # its conversation does not run now; the row keeps where the flow stood
        else:
            # The client ends a conversation with the turn that filed the handoff. Replaced at once, no waiting input can open it
            # again; while the host is merely unreadable its turn may still run.
            flow["ended"] = flow["ended"] or self._gone(agent_id)
            self._stopping(flow, host, {"phase": "working"})

    def _without_flow(self, agent_id, host, status) -> None:
        block = self._block_of(agent_id)
        if block is not None:  # nothing is asked, but an opening that is under way is finished
            if status is not None and status["session_id"] == block["conversation"]:
                self._close_blocked(agent_id)
            elif not self._owner_item(agent_id, block):
                self._resume_opening(agent_id, status)
        elif not (self._abandon_owner(agent_id) or self._expire(agent_id, status) or self._resume_opening(agent_id, status)):
            if status is not None and self.enabled:
                self._watch(agent_id, host, status)

    def _left_alone(self, agent_id, conversation) -> bool:
        """The Watcher, and the conversation of a finished Watcher run, are asked nothing and get no successor; what still waits for
        such a conversation is closed."""
        runs = getattr(getattr(self.runtime, "watcher", None), "runs", None)
        with self._reads("finished_watch") as uow:
            watcher = agent_id in active_role_holders(uow.connection, WATCHER_ROLE)
            if runs is None and not watcher:
                return False

            def finished(session):
                return watcher or bool(session) and runs.finished_conversation(uow.connection, agent_id, session)
            waiting = self._waiting(uow, agent_id)
            owed = _ours(waiting) and finished(_request(waiting).get("session_id"))
            left = finished(conversation)
        if owed:
            self._close_empty(agent_id, waiting)
        return left

    def _close_empty(self, agent_id, row, still=lambda row: True) -> bool:
        """Close a row that no conversation follows, when it is ``still`` to be closed in the write."""
        with self._writes() as uow:
            current = self._waiting(uow, agent_id, row)
            if current is None or not still(current):
                return False
            self.handoff.opened(uow, row["id"], (), closed=None, session=None)
            store.bump(uow.connection, agent_id)
        compaction_opening.abandon(self._workspace(agent_id), row["id"])
        return True

    # ----- rows that no flow moves

    def _resume_opening(self, agent_id, status) -> bool:
        """Take up a staged opening after the service or the fresh conversation's process stopped."""
        with self._reads("resume_opening") as uow:
            waiting = self._waiting(uow, agent_id)
            profile = self._profile(agent_id, uow) if _ours(waiting) else None
        marker = None if profile is None else self._staged(agent_id, waiting["id"])
        if marker is None:
            return False
        if marker.get("paused") and not marker.get("published") and not self._delivered(marker, status):
            if self._owner_expired(waiting):
                return False
            marker = None if marker.get("received") else self._rearm(agent_id, waiting["id"], marker)
            if marker is None:
                return True
        request, received = _request(waiting), marker.get("received")
        flow = self._flow(agent_id, marker["closed"], "replacing", row=waiting["id"], reason=waiting["reason"], note=request.get("note"),
                          profile=profile, opening_text=marker["text"], unanswered=marker["unanswered"], tries=_tries(request))
        if received:  # it has the opening: the turn is not sent again
            flow["outcome"] = "opened", received
            self._flows[agent_id] = flow
        elif flow["tries"] >= OPEN_TRIES:  # the service stopped during the last attempt
            self._exhausted(flow, marker)
        else:
            flow["tries"] += 1
            self._keep(flow, tries=flow["tries"])
            self._flows[agent_id] = flow
            self._spawn(self._replacing, flow)
        return True

    @staticmethod
    def _delivered(marker, status) -> bool:
        """Whether the running conversation is the one that received the opening and its transcript holds it."""
        received = marker.get("received")
        return bool(received and status and status["session_id"] == received) and _opening_seen(status, marker["text"])

    def _rearm(self, agent_id, row_id, marker):
        """The marker for the one automatic retry of a paused opening that was not delivered, or None while it stays paused."""
        waited = self._waited(marker.get("paused_at"))
        if waited is None:  # paused before the time was stored
            compaction_opening.date_pause(self._workspace(agent_id), row_id, stamp(self._wall()))
        elif not marker.get("auto_rearmed") and waited >= REARM_SECONDS and self.chat.opener.wakeable(agent_id):
            return compaction_opening.rearm_once(self._workspace(agent_id), row_id)
        return None

    def _overdue(self, row) -> bool:
        if not _ours(row) or not row["filed_at"]:
            return False
        waited = self._waited(_request(row).get("first_asked_at") or row["requested_at"])
        return waited is not None and waited >= EXPIRE_SECONDS

    def _expire(self, agent_id, status) -> bool:
        """Close a filed handoff that nobody opened. One whose opening may still be confirmed is left to that."""
        with self._reads("expire") as uow:
            waiting = self._waiting(uow, agent_id)
        if not self._overdue(waiting):
            return False
        marker = self._staged(agent_id, waiting["id"])
        if marker and (marker.get("published") or marker.get("received") and not marker.get("paused")
                       or self._delivered(marker, status)):
            return False
        with self._writes() as uow:
            current = self._waiting(uow, agent_id, waiting)
            if not self._overdue(current):
                return False
            self._close_expired(uow, agent_id, current)
        LOG.warning("The handoff of %s was not opened within 24 hours and has expired", agent_id)
        return True

    def _close_expired(self, uow, agent_id, row) -> None:
        self._close_row(uow, agent_id, row, expired=True)
        store.bump(uow.connection, agent_id)

    def _end_unconfirmed(self, agent_id, status) -> bool:
        """The conversation that may hold a paused opening is itself full: stop waiting for the receipt and expire that handoff. After a
        hard context error, which was a recovery's second attempt, the agent is blocked."""
        client, usage = _client(status), status["usage"]
        tokens, window, failed = usage.get("tokens"), usage.get("window"), _full(status, client)
        measured = table.compacted_here(client) and isinstance(tokens, int)
        if not _ready(status) or not failed and not (measured and tokens >= limit(window)):
            return False
        with self._reads("end_unconfirmed") as uow:
            waiting, ordubashy = self._waiting(uow, agent_id), configured_ordubashy(uow) == agent_id
        if not _ours(waiting) or not failed and tokens < limit(window, ordubashy=ordubashy):
            return False
        marker = self._staged(agent_id, waiting["id"])
        if (not marker or not marker.get("paused") or marker.get("published") or marker.get("received") != status["session_id"]
                or self._delivered(marker, status)):
            return False
        with self._writes() as uow:
            if self._waiting(uow, agent_id, waiting) is None:
                return False
            self._close_expired(uow, agent_id, waiting)
            self.handoff.release(uow, agent_id)  # a block that this attempt was to end is over; a failure is a new one
            if failed:
                self._block(uow, agent_id, waiting["id"], status)
        LOG.warning("The unconfirmed opening of %s has expired: the conversation that may hold it is full", agent_id)
        if failed:
            self._close_blocked(agent_id)
        return True

    def _owner_expired(self, row) -> bool:
        """An owner's request without a filing does not hold the composer for ever."""
        if row is None or row["reason"] != "owner" or row["filed_at"] and row["filed_at"] >= row["requested_at"]:
            return False
        waited = self._waited(row["requested_at"])
        return waited is not None and waited > ABANDON_SECONDS

    def _abandon_owner(self, agent_id) -> bool:
        with self._reads("abandon") as uow:
            waiting = self._waiting(uow, agent_id)
        if not self._owner_expired(waiting) or not self._close_empty(agent_id, waiting, self._owner_expired):
            return False
        LOG.warning("Owner-requested compaction of %s was abandoned after 30 minutes without a handoff", agent_id)
        return True

    # ----- watching

    def _watch(self, agent_id, host, status) -> None:
        """Continue the flow this conversation's row holds, or start one when it is full."""
        client, session = _client(status), status["session_id"]
        if not _ready(status) or not table.compacted_here(client):
            return
        with self._reads("watch") as uow:
            waiting, ordubashy = self._waiting(uow, agent_id), configured_ordubashy(uow) == agent_id
        flow = self._flow(agent_id, session, "asked", transcript=status.get("transcript_path"), client=client)
        if waiting is not None and waiting["reason"] == "owner" and _request(waiting).get("session_id") != session:
            waiting = self._ask_here(waiting["id"], session)
        if _ours(waiting) and _request(waiting).get("session_id") == session:
            request = _request(waiting)
            asks, accepted = request.get("asks"), self._since(request.get("accepted_at"))
            flow.update(row=waiting["id"], reason=waiting["reason"], note=request.get("note"), cause=request.get("cause"),
                        asks=asks if isinstance(asks, int) and 1 <= asks <= MAX_ASKS else 1, tries=_tries(request),
                        stopping=self._since(request.get("stopping_at")))
            if accepted is not None:
                flow.update(asked_at=accepted, accepted_at=request["accepted_at"])
            self._flows[agent_id] = flow
            return
        tokens, window = status["usage"].get("tokens"), status["usage"].get("window")
        maximum = limit(window, ordubashy=ordubashy)
        if _full(status, client):  # such a turn often leaves no reading
            flow["cause"] = account_errors.CONTEXT_FULL
        elif not isinstance(tokens, int) or tokens < maximum:
            return
        if isinstance(tokens, int):
            flow["usage"] = {"tokens": tokens, "window": window, "limit": maximum}
        self._flows[agent_id] = flow
        self._send(flow, host)

    def _ask_here(self, row_id, session):
        """Move the owner's request to the conversation that runs now, which gets an ask of its own; the row, or None."""
        with self._writes() as uow:
            rows = uow.repository(TABLE)
            row = rows.get(row_id)
            if row is None or row["opened_at"] or row["reason"] != "owner":
                return None
            request = {name: value for name, value in _request(row).items() if name not in ("accepted_at", "stopping_at", "tries")}
            request.update(session_id=session, first_asked_at=request.get("first_asked_at") or row["requested_at"])
            rows.update(row_id, {"request_json": request})
            return rows.get(row_id)

    def _usage(self, agent_id, status) -> dict:
        """``tokens`` measured from the transcript when the host has none; ``window`` the smaller one of the model and the client."""
        usage, path = dict(_dict(status.get("usage"))), status.get("transcript_path")
        if not isinstance(usage.get("tokens"), int):
            try:
                size = os.path.getsize(path)
            except (OSError, TypeError, ValueError):
                size = None
            if size is not None:
                if self._measured.get(agent_id, ())[:2] != (path, size):
                    self._measured[agent_id] = path, size, transcript_tokens(path)
                usage["tokens"] = self._measured[agent_id][2]
        try:
            with self._reads("model") as uow:
                row = sessions.get(uow.connection, agent_id)
            own = session_models.entry_for_row(self.runtime.paths, row).get("context_tokens") if row else None
        except (DomainError, sqlite3.Error):
            own = None
        window = usage.get("window")
        if own and not (isinstance(window, int) and 0 < window < own):
            usage["window"] = own
        return usage

    def _client_compacted(self, agent_id, status) -> None:
        """Codex on some models still compacts by itself; that is only logged, once each time."""
        found = _dict(status.get("client_compacted"))
        count, session = found.get("count"), status["session_id"]
        if type(count) is int and count > 0 and self._compacted.get(agent_id) != (session, count):
            self._compacted[agent_id] = session, count
            LOG.warning("The client of %s compacted its conversation %s by itself (%s time(s) in this session, last at %s)",
                        agent_id, session, count, str(found.get("at"))[:40])

    # ----- asked: wait for the filing

    def _asked(self, flow, host, status) -> None:
        filed = False
        if flow["cause"] is None and _full(status, flow["client"]):
            flow["cause"] = account_errors.CONTEXT_FULL
            if flow["row"] is not None:
                self._keep(flow, cause=flow["cause"])
        if flow["row"] is not None:
            with self._reads("asked") as uow:
                row = uow.repository(TABLE).get(flow["row"])
            if row is None or row["opened_at"]:
                self._drop(flow["agent_id"])
                return
            filed = row["filed_at"] and row["filed_at"] >= row["requested_at"]
        if filed and flow["stopping"] is None:
            self._stop(flow)
        if flow["stopping"] is not None:
            self._stopping(flow, host, status)
            return
        late = self._clock() - flow["asked_at"] > ASK_SECONDS
        if not flow["sent"]:
            if flow["row"] is not None and flow["text"] is None and self._lookup(host, flow).get("seen"):
                flow["sent"] = True  # continued from its row: this host has the request already
                self._accepted(flow)
            elif late and flow["accepted_at"] is not None:  # the time ran out while no flow was kept
                self._give_up(flow)
            else:
                self._send(flow, host)
            return
        found = self._lookup(host, flow)
        if not found:  # no answer
            return
        if not found.get("seen"):
            flow["sent"] = False  # another host of the same conversation never got it
        elif found.get("finished") and flow["asks"] < MAX_ASKS:
            flow.update(asks=flow["asks"] + 1, text=None, sent=False, accepted_at=None)
            self._send(flow, host)
        elif found.get("finished") or late:
            self._give_up(flow)

    def _give_up(self, flow) -> None:
        LOG.warning("No handoff was filed by %s; its conversation is closed without one", flow["agent_id"])
        self._stop(flow)

    @staticmethod
    def _message_uuid(flow) -> str:
        """The host takes one ask once, however often it is sent."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"qorqut-compaction:{flow['row']}:{flow['asks']}"))

    def _lookup(self, host, flow) -> dict:
        try:
            reply = _dict(host.client.lookup(self._message_uuid(flow)))
        except Exception:
            return {}
        return reply if reply.get("status") == "ok" else {}

    def _accepted(self, flow) -> None:
        """``ASK_SECONDS`` count from the first time a host took the ask."""
        if flow["accepted_at"] is None:
            flow.update(asked_at=self._clock(), accepted_at=stamp(self._wall()))
            self._keep(flow, accepted_at=flow["accepted_at"])

    def _send(self, flow, host) -> None:
        if flow["text"] is None:
            request = {**flow["usage"], "session_id": flow["session"], "asks": flow["asks"]}
            request.update((name, flow[name]) for name in ("note", "cause", "accepted_at") if flow[name] is not None)
            with self._writes() as uow:
                flow["row"], text = self.handoff.ask(self._context(flow["agent_id"], uow), uow, reason=flow["reason"], context=request,
                                                      ends_turn=flow["client"] == table.CLAUDE)
            flow["text"] = wrapped(REQUEST_TAG, (AGAIN if flow["asks"] > 1 else "") + text)
        try:
            reply = _dict(host.client.send(flow["text"], self._message_uuid(flow), True))
        except Exception:  # sent again on the next pass
            LOG.debug("The handoff request did not reach the session of %s", flow["agent_id"], exc_info=True)
            return
        if reply.get("status") == "ok":
            flow["sent"] = True
            self._accepted(flow)

    def _stopping(self, flow, host, status) -> None:
        """Replace the conversation once its turn has ended, and with it the turn of an input that waited in the client meanwhile:
        closed before that, its text would reach nobody. One that goes on is interrupted, and then replaced whatever it does."""
        waited = self._clock() - flow["stopping"]
        if status.get("phase") == "idle" or flow["ended"] or waited > STOP_SECONDS + CLOSE_SECONDS:
            self._replace(flow, status)
        elif waited > STOP_SECONDS and not flow["interrupted"] and host is not None:
            flow["interrupted"] = True
            try:
                host.client.interrupt()
            except Exception:  # closing the session ends the turn as well
                LOG.debug("The turn of %s could not be interrupted", flow["agent_id"], exc_info=True)

    # ----- replacing: close, then open the next conversation

    def _replace(self, flow, status) -> None:
        agent_id = flow["agent_id"]
        with self._reads("replace") as uow:
            waiting, profile = self._waiting(uow, agent_id), self._profile(agent_id, uow)
        if not _ours(waiting) or waiting["id"] != flow["row"] or profile is None:
            self._drop(agent_id)
        elif flow["tries"] >= OPEN_TRIES:
            self._exhausted(flow, self._staged(agent_id, flow["row"]))
        else:
            self._try(flow, stage="replacing", profile=profile, transcript=status.get("transcript_path") or flow["transcript"],
                      client=status.get("client") or flow["client"] or table.CLAUDE)

    def _try(self, flow, **values) -> None:
        self._keep(flow, tries=flow["tries"] + 1)  # first: refused writes must leave the flow as it was
        flow.update(values, tries=flow["tries"] + 1, outcome=None, started=self._clock())
        self._spawn(self._replacing, flow)

    def _replacing(self, flow) -> None:
        """On a thread of its own; a later pass records the outcome."""
        try:
            session = (self._staged(flow["agent_id"], flow["row"]) or {}).get("received")
            if session is None:
                session = self.chat.opener.replace(flow["profile"], flow["session"], lambda: self._opening(flow),
                                                   "compaction:" + flow["row"], close_seconds=CLOSE_SECONDS, handoff=True)
            flow["queued_at"] = self._clock()
            flow["outcome"] = "opened", session
        except Exception as error:
            LOG.info("Replacing the conversation of %s failed", flow["agent_id"], exc_info=True)
            flow["outcome"] = "failed", str(getattr(error, "code", None) or type(error).__name__)

    def _opening(self, flow) -> str:
        """Composed once the closed conversation can take nothing more, so that a message which reached it while it closed is in it."""
        if flow["opening_text"] is None:
            agent_id = flow["agent_id"]
            briefing, tail = startup_briefing.compose(self.runtime, agent_id), transcript_tail(flow["transcript"], flow["client"])
            with self._reads("opening") as uow:
                opening = self.handoff.opening(self._context(agent_id, uow), uow, tail=tail)
                waiting = self._waiting(uow, agent_id)
            if opening is None or opening["id"] != flow["row"]:
                raise DomainError("no_handoff", "The handoff this conversation was closed for is no longer waiting")
            predecessor = flow["session"] or _request(waiting).get("session_id")
            if not predecessor:
                raise DomainError("no_handoff", "The compaction has no previous conversation")
            # The closed process took its background work with it, and the handoff may still count on it.
            left = background_left.note(flow["transcript"], clean=scrub)
            parts = (wrapped(OPENING_TAG, opening["text"]), wrapped(BACKGROUND_TAG, left) if left else "",
                     startup_briefing.wrap(briefing))
            text = "\n\n".join(filter(None, parts))
            compaction_opening.stage(self._workspace(agent_id), flow["row"], predecessor, text, opening["unanswered"])
            flow.update(opening_text=text, unanswered=opening["unanswered"])
        return flow["opening_text"]

    def _exhausted(self, flow, marker) -> None:
        LOG.warning("The conversation of %s was not replaced: every attempt was used", flow["agent_id"])
        self._end_opening(flow, marker)

    def _end_opening(self, flow, marker) -> None:
        """Pause the staged opening; a later input or the owner's retry has every attempt and a stop wait of its own again."""
        if marker:
            compaction_opening.pause(self._workspace(flow["agent_id"]), flow["row"], stamp(self._wall()))
        self._keep(flow, tries=0, stopping_at=None)
        self._drop(flow["agent_id"])

    def _replaced(self, flow) -> None:
        if flow["outcome"] is None or flow["inline"]:
            return
        agent_id, marker = flow["agent_id"], self._staged(flow["agent_id"], flow["row"])
        received = marker.get("received") if marker else None
        if received and flow["outcome"] != ("opened", received):
            flow.update(queued_at=self._clock(), outcome=("opened", received))
        how, detail = flow["outcome"]
        if how == "opened":
            _, status = (None, None) if received and marker.get("published") else self._host(agent_id)
            early = self._clock() - flow["queued_at"] < OPENING_RECEIPT_SECONDS
            if received:
                if marker.get("published") or self._delivered(marker, status):
                    self._finish(flow, marker, received)
                elif not early:
                    LOG.warning("Could not confirm publication of %s's compaction opening", agent_id)
                    self._end_opening(flow, marker)
                return
            if status and status["session_id"] == detail:
                if early:
                    return
                self.managed.close(agent_id, "graceful")
            detail = "opening_not_received"
            flow["outcome"] = "failed", detail
        if detail in ("agent_off", "no_handoff") or flow["tries"] >= OPEN_TRIES:
            LOG.warning("The conversation of %s was not replaced: %s", agent_id, detail)
            self._end_opening(flow, marker)
        elif self._clock() - flow["started"] >= RETRY_SECONDS:
            self._try(flow)

    def _finish(self, flow, marker, session) -> None:
        agent_id, workspace = flow["agent_id"], self._workspace(flow["agent_id"])
        if not marker.get("published"):
            compaction_opening.publish(workspace, flow["row"], session)
        with self._writes() as uow:
            self.handoff.opened(uow, flow["row"], flow["unanswered"], closed=flow["session"], session=session)
            if self.handoff.release(uow, agent_id):
                store.bump(uow.connection, agent_id)
        compaction_opening.abandon(workspace, flow["row"])
        LOG.info("The conversation of %s was replaced by %s", agent_id, session)
        self._drop(agent_id)
