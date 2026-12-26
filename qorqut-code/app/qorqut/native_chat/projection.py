"""What each archived provider record means for Chat. Identities are the provider's native id, or the record's raw offset,
within one ``Lineage``."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import re
from typing import Any, Callable

from qorqut.transcript_provenance import is_compaction

from . import references as user_input
from .contracts import TYPE_NUDGE

SPEAKER_USER, SPEAKER_AGENT, SPEAKER_NOTICE = "user", "agent", "notice"
# Who started a turn; ``unknown`` when its start was not seen.
ORIGIN_USER, ORIGIN_NUDGE, ORIGIN_SYSTEM, ORIGIN_UNKNOWN = "user", "nudge", "system", "unknown"
KIND_NATIVE, KIND_RAW = "native_id", "raw_range"
# (marker id, declared type) -> the stored type of that delivered system input, or None when nothing proves the marker.
MarkerResolver = Callable[[str, str | None], str | None]

MARKER_TAG = "qorqut-system-input"
HANDOFF_REQUEST = "<qorqut-handoff-request>"
_MARKER = re.compile(rf'<{MARKER_TAG}\s+id="([A-Za-z0-9_-]{{8,120}})"(?:\s+type="([a-z_]{{1,40}})")?\s*>')
_LEADING_SPACE = " \t\n\r\x0b\x0c"
_OPENING_TAG = re.compile(r"<[A-Za-z].*>", re.S)
_PASTE = re.compile(r'\s*<pasted_content id="([0-9a-fA-F]+)">\n(.*?)\n</pasted_content id="\1">\s*', re.S)
_COMMAND_RECORD = re.compile(r"<command-name>\s*(/?[^<\s]{1,200})\s*</command-name>.*?(?:<command-args>(.*?)</command-args>|$)", re.S)
_INTERRUPT_RECORD = re.compile(r"\[Request interrupted by user(?: for tool use)?\]")
MAX_ENTRY_CHARS = 200_000
SERVERS = frozenset({"qorqut", "bazarlyk"})
INPUT_TOOL = "request_user_input"
INPUT_ANSWER = frozenset({"user_input", "tabs", "cards", "next"})  # all that tool answers with
MAX_INPUTS = 20  # presentations one result can show: as many as one batch has calls
MAX_RECEIPTS = 20
MAX_RECEIPT_CHARS = 100_000
PROVENANCE_VERSION = 1


def digest(value) -> str:
    """Stored, so the serialisation is fixed."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def marker_text(marker: str, input_type: str, body: str) -> str:
    return f'<{MARKER_TAG} id="{marker}" type="{input_type}">\n{body}\n</{MARKER_TAG}>'


def leading_marker(text: Any) -> tuple[str, str | None] | None:
    """Marker id and declared type; they prove nothing by themselves."""
    match = _MARKER.match(text.lstrip(_LEADING_SPACE)) if isinstance(text, str) else None
    return match and match.groups()


def unwrap_marker(text: str) -> str:
    stripped = text.strip()
    match = _MARKER.match(stripped)
    return stripped[match.end():].removesuffix(f"</{MARKER_TAG}>").strip("\n") if match else text


def internal_notification(body: Any) -> bool:
    return isinstance(body, str) and _OPENING_TAG.match(body.lstrip(_LEADING_SPACE)) is not None


def unwrap_claude_paste(text):
    match = _PASTE.fullmatch(text)
    return match.group(2) if match else text


def _texts(content: Any, kinds=("text",)) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [block["text"] for block in content if isinstance(block, dict) and block.get("type") in kinds
            and isinstance(block.get("text"), str)] if isinstance(content, list) else []


def text_blocks(content: Any) -> str:
    return "\n".join(_texts(content, {"text", "input_text", "output_text"}))


def _envelope(text: Any, field: str) -> dict:
    """``data`` of a successful tool result; ``field`` is a cheap test before parsing."""
    if not isinstance(text, str) or len(text) > MAX_RECEIPT_CHARS or f'"{field}"' not in text:
        return {}
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    data = value.get("data") if isinstance(value, dict) and value.get("status") == "ok" else None
    return data if isinstance(data, dict) else {}


def _send_receipt(text: Any) -> str | None:
    message = _envelope(text, "recipient_id").get("message")
    if isinstance(message, dict) and type(message.get("event_id")) is int and all(
            isinstance(message.get(name), str) and message[name] for name in ("id", "thread_id", "created_at", "recipient_id")):
        return message["id"]
    return None


def _user_inputs(text: Any, *, failed: bool = False) -> list[dict]:
    """The presentations one tool result holds. Only a text that is itself the JSON envelope counts, never quoted or embedded
    JSON: the envelope of one call, or of ``operations_batch`` with one result per call. A batch fails as a whole when one of
    its calls does, so of a ``failed`` result only the calls of a batch count, each by its own status."""
    if not isinstance(text, str) or len(text) > MAX_RECEIPT_CHARS or '"user_input"' not in text:
        return []  # the cheap tests first: nearly every tool result is some other output
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return []
    data = value.get("data") if isinstance(value, dict) else None
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        rows = [] if failed else [{"result": value}]
    return [found for row in rows if isinstance(row, dict)
            for found in [_user_input(row.get("result"), row.get("operation"))] if found]


def _user_input(result: Any, operation: str | None = None) -> dict | None:
    """The presentation in the envelope of one call that succeeded or raised a card, or ``None``: the whole answer of
    ``request_user_input``, or the line over the one card a call raised. What stands beside ``user_input`` in ``data`` is for the
    agent only and never shown. ``operation`` is the call's name where the result says it."""
    data = result.get("data") if isinstance(result, dict) and result.get("status") in ("ok", "signoff_required") else None
    shown = user_input.presentation(data.get("user_input")) if isinstance(data, dict) else None
    if shown is None or (set(data) <= INPUT_ANSWER and operation in (None, INPUT_TOOL)):
        return shown
    return shown if [reference["type"] for reference in shown["references"]] == [user_input.TYPE_SIGNOFF] else None


def _result_inputs(content: Any, *, failed: bool = False) -> list[dict]:
    """The presentations of one tool result, as many as one batch has calls."""
    return [found for text in _texts(content) for found in _user_inputs(text, failed=failed)][:MAX_INPUTS]


def _receipts(contents) -> tuple[str, ...]:
    found = (_send_receipt(text) for content in contents for text in _texts(content))
    return tuple(dict.fromkeys(filter(None, found)))[:MAX_RECEIPTS]


def _failed_block(block: dict) -> bool:
    return bool(block.get("is_error") or block.get("isError"))


def _claude_results(content: Any) -> list[dict]:
    return [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"
            ] if isinstance(content, list) else []


def _claude_receipts(content: Any) -> tuple[str, ...]:
    return _receipts(block.get("content") for block in _claude_results(content) if not _failed_block(block))


def _claude_inputs(content: Any) -> tuple[dict, ...]:
    return tuple(found for block in _claude_results(content)
                 for found in _result_inputs(block.get("content"), failed=_failed_block(block)))


def _codex_result(item: dict, tool: str) -> Any:
    result = item.get("result")
    succeeded = (item.get("server") in SERVERS and item.get("tool") == tool and item.get("status") == "completed"
                 and not item.get("error") and isinstance(result, dict) and not result.get("isError"))
    return result.get("content") if succeeded else None


def _codex_inputs(item: dict) -> tuple[dict, ...]:
    result = item.get("result")
    if item.get("server") not in SERVERS or not isinstance(result, dict):
        return ()
    failed = item.get("status") != "completed" or bool(item.get("error") or result.get("isError"))
    return tuple(_result_inputs(result.get("content"), failed=failed))


@dataclass(frozen=True)
class Lineage:
    agent_id: str
    provider: str
    conversation_id: str
    archive_id: str

    def identity(self, domain: str, kind: str, key: str) -> str:
        return digest([domain, self.agent_id, self.provider, self.conversation_id, self.archive_id, kind, key])

    def entry_id(self, kind: str, key: str) -> str:
        return self.identity("native-entry", kind, key)

    def reply_id(self, kind: str, key: str) -> str:
        return self.identity("native-reply", kind, key)

    def turn_id(self, kind: str, key: str) -> str:
        return self.identity("native-owner-turn", kind, key)


@dataclass(frozen=True)
class Entry:
    identity_kind: str
    key: str
    speaker: str
    text: str
    offset: int  # of the record in the archive payload, bytes
    length: int
    timestamp: str | None
    partial: bool | None = None
    marker: str | None = None
    marker_type: str | None = None
    turn_end: bool = False  # the reply was named only by the Codex turn end; shown only with its indexed completion
    receipts: tuple[str, ...] = ()  # message ids of successful sends; such a notice has no text
    references: tuple[user_input.Key, ...] | None = None  # None: no presentation; (): one without references
    command: bool = False

    def public_id(self, lineage: Lineage) -> str:
        return lineage.entry_id(self.identity_kind, self.key)


@dataclass(frozen=True)
class Completion:
    identity_kind: str
    key: str
    offset: int
    length: int
    timestamp: str | None
    preview: str
    origin: str = ORIGIN_UNKNOWN
    user_work: bool = False  # a person's input took part, whoever started the turn


@dataclass
class ProjectorState:
    turn_open: bool = False
    turn_done: bool = False
    candidate: dict | None = None
    origin: str | None = None
    work: bool = False
    bound: bool = False  # Codex: the rollout's ``session_meta`` named this conversation
    handoff_seen: bool = False
    handoff_hidden: bool = False
    silent: str | None = None  # Claude: time ("" if none) of an empty final record, reported at the next input
    ended: dict | None = None  # Claude: the turn that record ended, restored when more of the same message follows

    def dump(self) -> dict:
        return {**vars(self), "provenance_version": PROVENANCE_VERSION}

    def end_turn(self) -> tuple[str, bool]:
        ended = self.origin or ORIGIN_UNKNOWN, self.work
        self.origin, self.work = None, False
        return ended

    def take_back(self, message: str | None) -> None:
        """Claude writes one message as several records, and an early one may already say that the turn ended."""
        if self.ended is not None and self.ended["id"] == message:
            self.origin, self.work = self.ended["origin"], self.ended["work"]
        self.ended = None

    @classmethod
    def load(cls, value: Any) -> "ProjectorState":
        if not isinstance(value, dict):
            return cls()
        origins = {ORIGIN_USER, ORIGIN_NUDGE, ORIGIN_SYSTEM}
        candidate, origin, silent, ended = map(value.get, ("candidate", "origin", "silent", "ended"))
        whole = (isinstance(ended, dict) and isinstance(ended.get("id"), str) and isinstance(ended.get("work"), bool)
                 and ended.get("origin") in {*origins, None})
        flags = "turn_open", "turn_done", "work", "bound", "handoff_seen", "handoff_hidden"
        return cls(**{name: bool(value.get(name)) for name in flags}, candidate=candidate if isinstance(candidate, dict) else None,
                   origin=origin if origin in origins else None, silent=silent if isinstance(silent, str) else None,
                   ended=ended if whole else None)


@dataclass
class Result:
    entry: Entry | None = None
    completion: Completion | None = None
    hidden: bool = False
    extra: tuple[Entry, ...] = ()
    handoff_start: bool = False
    handoff_end: bool = False
    silent_end: bool = False  # the turn ended without a visible reply, at ``silent_at`` when the record says
    silent_at: str | None = None

    @property
    def entries(self) -> tuple[Entry, ...]:
        return (() if self.entry is None else (self.entry,)) + self.extra


def _timestamp(value: dict) -> str | None:
    stamp = value.get("timestamp")
    return stamp if isinstance(stamp, str) else None


def _native(value: dict, name: str) -> tuple[str, str] | None:
    found = value.get(name)
    return (KIND_NATIVE, found) if found and isinstance(found, str) else None


def _identity(value: dict, name: str, record) -> tuple[str, str]:
    return _native(value, name) or (KIND_RAW, f"{record.offset}#0")


def _entry(identity, speaker, text, value, record, **more) -> Entry:
    return Entry(*identity, speaker, text[:MAX_ENTRY_CHARS], record.offset, record.length, _timestamp(value), **more)


def _completion(identity, text, value, record, origin, work) -> Completion:
    return Completion(*identity, record.offset, record.length, _timestamp(value), text.strip(), origin, work)


def _tool_entries(identity, receipts, inputs, value, record) -> Result:
    found = [_entry(identity, SPEAKER_NOTICE, "", value, record, receipts=receipts)] if receipts else []
    for index, shown in enumerate(inputs):
        found.append(_entry((identity[0], f"{identity[1]}#input{index}"), SPEAKER_AGENT, shown["message"], value, record,
                            partial=False, references=tuple(map(user_input.key, shown["references"]))))
    return Result(entry=found[0], extra=tuple(found[1:])) if found else Result()


class Projector:
    """Feed records in order. Without a ``resolver`` a leading marker shows as a notice but proves no system input."""

    def __init__(self, provider: str, conversation_id: str, state: ProjectorState | None = None,
                 resolver: MarkerResolver | None = None, *, hide_handoff: bool = True):
        self.provider, self.conversation_id, self.resolver = provider, conversation_id, resolver
        self.hide_handoff, self.state = hide_handoff, state or ProjectorState()
        self.bound = provider != "codex" or self.state.bound or self.state.turn_open or self.state.candidate is not None

    def feed(self, record) -> Result:
        value = record.value if record.kind == "json" else None
        if not isinstance(value, dict):
            return Result()
        if is_compaction(value):
            return Result(hidden=True)
        return (self._claude if self.provider == "claude" else self._codex)(value, record)

    @property
    def _in_handoff(self) -> bool:
        return self.hide_handoff and self.state.handoff_hidden

    def _claude(self, value: dict, record) -> Result:
        if value.get("sessionId") != self.conversation_id or value.get("isSidechain") or value.get("isMeta"):
            return Result()
        kind, identity = value.get("type"), _identity(value, "uuid", record)
        if kind == "attachment":
            queued = value.get("attachment")
            typed = (isinstance(queued, dict) and queued.get("type") == "queued_command" and isinstance(queued.get("origin"), dict)
                     and queued["origin"].get("kind") == "human" and queued.get("commandMode") == "prompt" and not queued.get("isMeta"))
            return self._user(identity, unwrap_claude_paste(text_blocks(queued.get("prompt"))), value, record) if typed else Result()
        message = value.get("message")
        if kind not in {"user", "assistant"} or not isinstance(message, dict):
            return Result()
        content = message.get("content")
        text = text_blocks(content)
        if kind == "assistant":
            return self._claude_reply(identity, message, text, value, record)
        result = self._user(identity, unwrap_claude_paste(text), value, record)
        if result.entry is None:
            tools = _tool_entries(identity, _claude_receipts(content), _claude_inputs(content), value, record)
            return tools if tools.entry else result
        return result

    def _claude_reply(self, identity, message, text, value, record) -> Result:
        state = self.state
        # Claude's own filler after a stopped turn; other synthetic records explain a missing answer and are shown.
        if message.get("model") == "<synthetic>" and text.strip() == "No response requested.":
            return Result(hidden=True)
        reply = _native(message, "id")
        state.take_back(reply and reply[1])
        final = message.get("stop_reason") in {"end_turn", "stop_sequence"}
        if not text.strip():
            if final:
                if reply:
                    state.ended = {"id": reply[1], "origin": state.origin, "work": state.work}
                state.end_turn()
                state.silent = _timestamp(value) or ""
            return Result()
        hidden = internal_notification(text) or self._in_handoff
        turn = state.end_turn() if final else None
        if hidden:
            return Result(hidden=True)
        if turn:
            state.silent = None
        return Result(_entry(identity, SPEAKER_AGENT, text, value, record, partial=not final),
                      _completion(reply or identity, text, value, record, *turn) if turn else None)

    def _user(self, identity, text, value, record) -> Result:
        if not text.strip():
            return Result()
        state, stripped = self.state, text.lstrip(_LEADING_SPACE)
        if self.hide_handoff and stripped.startswith(HANDOFF_REQUEST):
            first = not state.handoff_seen
            if first:
                state.handoff_seen = state.handoff_hidden = True
                state.candidate = None
            state.ended = None
            return Result(hidden=True, handoff_start=first)
        if _INTERRUPT_RECORD.fullmatch(text.strip()):
            state.end_turn()
            state.silent = state.ended = None
            return Result(hidden=True, silent_end=True, silent_at=_timestamp(value))
        command = _COMMAND_RECORD.match(stripped)
        if command:
            name, arguments = command.groups()
            text = f"/{name.removeprefix('/')} {(arguments or '').strip()}".strip()
        elif stripped.startswith(("<command-name>", "<local-command-", "<system-reminder>")):
            return Result(hidden=True)
        marker = leading_marker(text)
        if marker:
            entry = _entry(identity, SPEAKER_NOTICE, text, value, record, marker=marker[0], marker_type=marker[1])
        elif not command and internal_notification(text):
            return Result(hidden=True)
        else:
            entry = _entry(identity, SPEAKER_USER, text, value, record)
        ended = self._in_handoff and not marker
        if ended:
            state.handoff_hidden = False
        state.ended = None
        if command:  # shown, but no turn: /compact or /clear gets no reply
            return Result(replace(entry, command=True), handoff_end=ended)
        system = self.resolver(*marker) if marker and self.resolver else None
        if system is None:
            state.work = True
        if state.origin is None:
            state.origin = ORIGIN_USER if system is None else ORIGIN_NUDGE if system == TYPE_NUDGE else ORIGIN_SYSTEM
        silent, state.silent = state.silent, None
        return Result(entry, handoff_end=ended, silent_end=silent is not None, silent_at=silent or None)

    def _turn(self, is_open: bool) -> None:
        self.state.turn_open, self.state.turn_done, self.state.candidate = is_open, False, None

    def _codex(self, value: dict, record) -> Result:
        payload, kind, state = value.get("payload"), value.get("type"), self.state
        if not isinstance(payload, dict):
            return Result()
        if kind == "session_meta":
            self.bound = state.bound = payload.get("id") == self.conversation_id
        if not self.bound:
            return Result()
        inner = payload.get("type")
        if kind == "response_item" and inner == "message" and payload.get("role") == "assistant":
            return self._codex_reply(payload, value, record)
        if kind != "event_msg":
            return Result()
        if inner in {"task_started", "turn_started"}:
            if not state.turn_open:
                state.end_turn()
            self._turn(True)
        elif inner == "user_message":
            self._turn(True)
            return self._user((KIND_RAW, f"{record.offset}#0"), payload.get("message") or "", value, record)
        elif inner == "item_completed" and isinstance(payload.get("item"), dict):
            item = payload["item"]
            identity = _identity(item, "id", record)
            if item.get("type") == "UserMessage":
                self._turn(True)
                return self._user(identity, text_blocks(item.get("content")), value, record)
            if item.get("type") == "McpToolCall" and payload.get("thread_id") in (None, self.conversation_id):
                receipts = _receipts([_codex_result(item, "agents_message_send")])
                return _tool_entries(identity, receipts, _codex_inputs(item), value, record)
        elif inner == "turn_aborted":
            self._turn(False)
            state.end_turn()
            return Result(silent_end=True, silent_at=_timestamp(value))
        elif inner in {"task_complete", "turn_complete"}:
            return self._codex_turn_end(payload, value, record)
        return Result()

    def _codex_reply(self, payload, value, record) -> Result:
        state, channel = self.state, payload.get("channel")
        if channel == "analysis":
            return Result()
        text = text_blocks(payload.get("content"))
        if self._in_handoff:
            state.candidate = None
        if self._in_handoff or not text.strip() or internal_notification(text):
            return Result(hidden=bool(text.strip()))
        identity = _identity(payload, "id", record)
        final = payload.get("phase") == "final_answer" or channel == "final"
        result = Result(_entry(identity, SPEAKER_AGENT, text, value, record, partial=False if final else None))
        if state.turn_done:
            return result
        if final:
            state.turn_done, state.candidate = True, None
            result.completion = _completion(identity, text, value, record, state.origin or ORIGIN_UNKNOWN, state.work)
        else:
            state.candidate = {"kind": identity[0], "key": identity[1], "offset": record.offset, "length": record.length,
                               "timestamp": _timestamp(value), "preview": text.strip()[:240]}
        return result

    def _codex_turn_end(self, payload, value, record) -> Result:
        candidate, done, turn = self.state.candidate, self.state.turn_done, self.state.end_turn()
        self._turn(False)
        if self._in_handoff:
            return Result(hidden=True)
        if done:
            return Result()
        if candidate:
            return Result(completion=Completion(candidate["kind"], candidate["key"], candidate["offset"], candidate["length"],
                                                candidate.get("timestamp"), candidate.get("preview", ""), *turn))
        last = payload.get("last_agent_message")
        if isinstance(last, str) and last.strip() and not internal_notification(last):
            identity = KIND_RAW, f"{record.offset}#end"
            return Result(_entry(identity, SPEAKER_AGENT, last, value, record, partial=False, turn_end=True),
                          _completion(identity, last, value, record, *turn))
        return Result(silent_end=True, silent_at=_timestamp(value))
