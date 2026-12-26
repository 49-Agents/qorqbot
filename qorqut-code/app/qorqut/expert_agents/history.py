from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path

from qorqut.managed_runtime import state as layout
from qorqut.native_archive import RawRecord
from qorqut.native_archive._providers import FrameScanner
from qorqut.native_chat.projection import SPEAKER_AGENT, Projector, ProjectorState

from .common import words

CLIENTS = ("claude", "codex")
FIRST_WINDOW = 1 << 20    # bytes, grown fourfold backwards while it holds too few entries
MAX_WINDOW = 32 << 20
READ_BYTES = 1 << 20
PAGE_LIMIT = 100
DEFAULT_PAGE = 30


def location(runtime_root, session_id) -> dict:
    """As the host recorded it. ``session_id`` is the row's ``uuid``, which names the host's folder."""
    record = layout.read_json(Path(runtime_root) / str(session_id) / "host.json") or {}
    client, conversation = record.get("client"), record.get("session_id")
    return {"client": client if client in CLIENTS else None,
            "conversation_id": conversation if isinstance(conversation, str) else None,
            "path": words(record.get("transcript_path"))}


def read(client, conversation_id, path, *, before=None, limit=DEFAULT_PAGE) -> dict:
    """The page that ends at the byte offset ``before``; ``older`` is the ``before`` of the page ahead of it."""
    empty = {"entries": [], "older": None}
    limit = max(1, min(int(limit), PAGE_LIMIT))
    if client not in CLIENTS or not words(conversation_id):
        return empty
    try:
        size = os.stat(path).st_size
        entries, older = _page(Path(path), client, conversation_id, size if before is None else min(int(before), size),
                               limit)
    except OSError:
        return empty
    return {"entries": [{"key": _key(client, conversation_id, entry), "kind": "message", "speaker": entry.speaker,
                         "text": entry.text, "timestamp": entry.timestamp, "position": entry.offset,
                         "identity": entry.identity_kind, "partial": entry.partial} for entry in entries],
            "older": older}


def _page(path, client, conversation_id, end, limit):
    size = FIRST_WINDOW
    while True:
        start = max(0, end - size)
        begin = _record_start(path, start, end) if start else 0
        entries, completed = ([], ()) if begin is None else _project(path, client, conversation_id, begin, end)
        if not start or len(entries) >= limit or size >= MAX_WINDOW:
            break
        size *= 4
    first = max(0, len(entries) - limit)
    # One record can hold several entries, and a page never splits a record: ``older`` is a record's offset.
    while 0 < first < len(entries) and entries[first - 1].offset == entries[first].offset:
        first -= 1
    # An expert session has no completion index: the reply of a record that ended a turn is marked whole here.
    page = [replace(entry, partial=False) if entry.speaker == SPEAKER_AGENT and entry.offset in completed
            and entry.partial is not False else entry for entry in entries[first:]]
    return page, page[0].offset if page and (first or begin) else None


def _chunks(path, position, end):
    with open(path, "rb") as stream:
        stream.seek(position)
        while position < end and (chunk := stream.read(min(READ_BYTES, end - position))):
            yield position, chunk
            position += len(chunk)


def _record_start(path, start, end) -> int | None:
    return next((position + chunk.index(b"\n") + 1 for position, chunk in _chunks(path, start, end) if b"\n" in chunk), None)


def _project(path, client, conversation_id, begin, end):
    """The entries of the records in ``[begin, end)`` and the offsets of the records that ended a turn."""
    # Bound from the start: the ``session_meta`` line that would say whose file this is may lie before the window.
    projector = Projector(client, conversation_id, ProjectorState(bound=True))
    projector.bound = True
    scanner, entries, completed = FrameScanner(begin), [], set()
    for _, chunk in _chunks(path, begin, end):
        for frame in scanner.feed(chunk):
            if frame.offset + frame.length > end:
                return entries, frozenset(completed)
            result = projector.feed(RawRecord(frame.offset, frame.length, frame.kind, frame.value))
            if result.completion is not None:
                completed.add(result.completion.offset)
            entries += result.entries
    return entries, frozenset(completed)


def _key(client, conversation_id, entry):
    scope = ["expert-entry", client, conversation_id, entry.identity_kind, entry.key]
    return hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
