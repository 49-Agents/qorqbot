from __future__ import annotations

from dataclasses import dataclass
import json
import struct

from ._types import INDEX_KINDS, CaptureError

MAX_RECORD_BYTES = 32 * 1024 * 1024
ENTRY = struct.Struct("<QQII8x")
ENTRY_SIZE = ENTRY.size
_KIND_CODES = {kind: code for code, kind in INDEX_KINDS.items()}


@dataclass(frozen=True)
class Frame:
    offset: int
    length: int  # includes the newline
    kind: str
    value: dict | None


def pack_entry(frame):
    return ENTRY.pack(frame.offset, frame.length, _KIND_CODES[frame.kind], 0)


def unpack_entries(data):
    return [(offset, length, INDEX_KINDS[code]) for offset, length, code, _ in ENTRY.iter_unpack(data)]


def _classify(line):
    if not line.strip():
        return "blank", None
    try:
        record = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        record = None
    if isinstance(record, dict) and isinstance(record.get("type"), str):
        return "json", record
    return "malformed", None


class FrameScanner:
    """``start`` must be a record boundary; a line over ``max_record`` bytes is neither buffered nor parsed."""

    def __init__(self, start: int, *, max_record: int | None = None):
        self._cap = MAX_RECORD_BYTES if max_record is None else max_record
        self._start, self._length, self._line = start, 0, bytearray()

    def _extend(self, piece):
        self._length += len(piece)
        if self._length > self._cap:
            self._line.clear()
        else:
            self._line += piece

    def feed(self, data: bytes) -> list[Frame]:
        *lines, rest = data.split(b"\n")
        frames = []
        for line in lines:
            self._extend(line)
            kind, value = ("oversized", None) if self._length > self._cap else _classify(self._line)
            frames.append(Frame(self._start, self._length + 1, kind, value))
            self._start += self._length + 1
            self._length = 0
            self._line.clear()
        self._extend(rest)
        return frames

    def pending(self) -> tuple[int, int]:
        return self._start, self._length


def identify(binding, record, bound):
    """Whether the binding is established after ``record``; raises for a contradicting record."""
    def refuse(message):
        raise CaptureError("session_mismatch", message)

    conversation, kind = binding.conversation_id, record["type"]
    if binding.provider == "claude":
        session = record.get("sessionId")
        if "sessionId" in record and session != conversation:
            refuse("Transcript contains a different Claude session")
        if session == conversation and record.get("cwd") == binding.workspace and not record.get("isSidechain"):
            bound = True
        if kind in ("user", "assistant") and session != conversation:
            refuse("Claude message lacks the bound session identity")
    elif kind == "session_meta":
        payload = record.get("payload")
        if (not isinstance(payload, dict) or payload.get("id") != conversation
                or payload.get("cwd") != binding.workspace):
            refuse("Codex metadata does not match the bound session/workspace")
        bound = True
    elif kind in ("response_item", "event_msg", "turn_context") and not bound:
        refuse("Codex record precedes bound session metadata")
    return bound
