from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ntpath
import os
import re
from typing import Literal
from urllib.parse import unquote_to_bytes as _unquote

from qorqut_system import platform as _platform

Provider = Literal["claude", "codex"]
PROVIDERS = ("claude", "codex")
AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
MAX_ENCODED_CONVERSATION = 128
MAX_PATH_BYTES = 1024
MAX_TOKEN_BYTES = 128
REASON_UNSTABLE = "source_changed_during_observation"
REASON_PARTIAL_TAIL = "partial_tail"
REASONS = (REASON_PARTIAL_TAIL, REASON_UNSTABLE)
INDEX_KINDS = {1: "malformed", 2: "oversized"}


class CaptureError(ValueError):
    def __init__(self, code: str, message: str, *, retryable: bool = False, latest: "CaptureReceipt | None" = None):
        super().__init__(message)
        self.code, self.retryable, self.latest = code, retryable, latest


def text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError(f"{name} must not contain control characters")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid Unicode text") from None
    if size > limit:
        raise ValueError(f"{name} exceeds {limit} bytes; it is refused, never shortened")
    return value


def _windows_parts(path: str) -> list[str]:
    drive, below = ntpath.splitdrive(path)
    return re.split(r"[\\/]", below[1:]) if drive and below[:1] in ("\\", "/") else []


def absolute_path(value: object, name: str) -> str:
    path = text(os.fspath(value) if isinstance(value, os.PathLike) else value, name, MAX_PATH_BYTES)
    if _platform.family() == "windows":
        parts = _windows_parts(path)
    else:
        parts = path.split("/")[1:] if path.startswith("/") and path != "/" else []
    if not parts or {"", ".", ".."} & set(parts):
        raise ValueError(f"{name} must be an exact absolute path without relative, empty or parent components")
    return path


def encode_component(value: str) -> str:
    return re.sub(rb"[^A-Za-z0-9_-]", lambda match: b"%%%02X" % match[0][0], value.encode("utf-8")).decode("ascii")


def decode_component(encoded: str) -> str:
    if not re.fullmatch(r"(?:[A-Za-z0-9_-]|%[0-9A-F]{2})+", encoded or ""):
        raise ValueError("not an encoded archive component")
    value = _unquote(encoded).decode("utf-8")
    if encode_component(value) != encoded:
        raise ValueError("not a canonical archive component")
    return value


def _identity(value):
    if not isinstance(value.agent_id, str) or not AGENT_ID.fullmatch(value.agent_id):
        raise ValueError("agent_id must be a registered agent identifier")
    if value.provider not in PROVIDERS:
        raise ValueError("provider must be 'claude' or 'codex'")
    text(value.conversation_id, "conversation_id", MAX_ENCODED_CONVERSATION)
    if len(encode_component(value.conversation_id)) > MAX_ENCODED_CONVERSATION:
        raise ValueError(f"encoded conversation_id exceeds {MAX_ENCODED_CONVERSATION} characters; "
                         "it is refused, never shortened")
    if type(value.generation) is not int or value.generation < 1:
        raise ValueError("generation must be a positive integer")


@dataclass(frozen=True)
class CaptureBinding:
    agent_id: str
    provider: Provider
    conversation_id: str
    generation: int
    workspace: str
    source_path: str

    def __post_init__(self):
        _identity(self)
        for name in ("workspace", "source_path"):
            object.__setattr__(self, name, absolute_path(getattr(self, name), name))

    @property
    def archive_id(self) -> str:
        return f"{self.provider}:{encode_component(self.conversation_id)}"


@dataclass(frozen=True)
class FinalCaptureEvidence:
    agent_id: str
    provider: Provider
    conversation_id: str
    generation: int
    process_token: str
    exited_at: datetime

    def __post_init__(self):
        _identity(self)
        text(self.process_token, "process_token", MAX_TOKEN_BYTES)
        if not isinstance(self.exited_at, datetime) or self.exited_at.tzinfo is None:
            raise ValueError("exited_at must be a timezone-aware datetime")
        object.__setattr__(self, "exited_at", self.exited_at.astimezone(timezone.utc))


@dataclass(frozen=True)
class CaptureReceipt:
    receipt_id: str
    archive_id: str
    sequence: int
    predecessor_id: str | None
    predecessor_sha256: str | None
    record_sha256: str
    agent_id: str
    provider: str
    conversation_id: str
    generation: int
    workspace: str
    source_path: str
    source_device: int
    source_inode: int
    observed_at: str
    source_size: int
    source_size_end: int
    length: int
    prefix_sha256: str
    appended: int
    complete: bool
    incomplete_reasons: tuple[str, ...]
    final: FinalCaptureEvidence | None
    records: int
    malformed: int
    record_boundary: int
    partial_tail_bytes: int
    index_entries: int
    index_sha256: str


@dataclass(frozen=True)
class RawRange:
    receipt_id: str
    data: bytes
    offset: int
    next_offset: int | None
    boundary: int


@dataclass(frozen=True)
class RawRecord:
    offset: int
    length: int
    kind: str  # json, blank, malformed, oversized or partial (unterminated last line)
    value: dict | None = None

    @property
    def end(self) -> int:
        return self.offset + self.length


@dataclass(frozen=True)
class IndexEntry:
    offset: int
    length: int
    kind: str
