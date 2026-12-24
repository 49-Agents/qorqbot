"""One expert session's conversation, read from the client's own transcript file.

The agent chat's projection (``qorqut.native_chat.projection``) is reused unchanged: it consumes framed records, not the
capture archive, so the client's file is framed with the archive's own scanner and fed to it here. Nothing is stored and
nothing is written: the session's ``index.json`` holds no transcript, no reply marks and no completion index.

Where the file is comes from the host's own public record: ``<runtime root>/<session uuid>/host.json``
(``managed_runtime/state.py``) carries the session's ``client``, its ``session_id`` (the native conversation id) and
``transcript_path``. The folder is the row's internal ``uuid``, because the launcher names a host's state folder by the
identity it is given; the session id the owner sees names nothing on disk. Until the client has written a turn the named
file does not exist yet, and every read answers an empty page.

A page is cut at record boundaries, exactly as the archive reader cuts it (``native_chat/reader.py``): the cursor for
the page before a page is the first record's byte offset, a record is never split, and a window that does not reach the
start of the file reports that more history exists. Providers only append to these files, so an offset stays a position.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path

from qorqut.native_archive import RawRecord
from qorqut.native_archive._providers import FrameScanner
from qorqut.native_chat.projection import SPEAKER_AGENT, Projector, ProjectorState
from qorqut.managed_runtime import state as layout

HOST_FILE = "host.json"
FIRST_WINDOW = 1 << 20          # the window a page read starts with, grown backwards while it holds too few entries
MAX_WINDOW = 32 << 20           # the most one read parses, as the archive reader's own bound
READ_BYTES = 1 << 20
PAGE_LIMIT = 100
DEFAULT_PAGE = 30


def location(runtime_root, session_id) -> dict:
    """Where the client wrote this session's transcript: ``{client, conversation_id, path}``, each ``None`` when the host
    has not recorded it (no session opened yet, or a record that cannot be read). Only the host's private record is
    trusted for the path; nothing here discovers a client home or a conversation."""
    folder = Path(runtime_root) / str(session_id)
    record = layout.read_json(folder / HOST_FILE)
    if record is None:
        return {"client": None, "conversation_id": None, "path": None}
    client = record.get("client") if record.get("client") in ("claude", "codex") else None
    conversation = record.get("session_id") if isinstance(record.get("session_id"), str) else None
    path = record.get("transcript_path") if isinstance(record.get("transcript_path"), str) and record["transcript_path"] else None
    return {"client": client, "conversation_id": conversation, "path": path}


def read(client, conversation_id, path, *, before=None, limit=DEFAULT_PAGE) -> dict:
    """One page of the conversation in the client's file: ``{entries, older}``.

    ``entries`` are in conversation order, each an owner-view dict (``_view``), and ``older`` is the cursor for the page
    before them (``None`` when they reach the start of the file). ``before`` is such a cursor, or ``None`` for the newest
    page. A missing, unreadable, empty or not-yet-written file answers an empty page, never an error: a session whose
    client has not written its first turn has no history to show."""
    limit = max(1, min(int(limit), PAGE_LIMIT))
    if not isinstance(conversation_id, str) or not conversation_id or client not in ("claude", "codex"):
        return {"entries": [], "older": None}
    try:
        size = os.stat(path).st_size
    except OSError:
        return {"entries": [], "older": None}
    end = size if before is None else min(int(before), size)
    try:
        page, older = _page(Path(path), client, conversation_id, end, limit)
    except OSError:
        return {"entries": [], "older": None}
    return {"entries": [_view(entry, client, conversation_id) for entry in page], "older": older}


# ----- one page ---------------------------------------------------------------------------------------------------------

def _page(path, client, conversation_id, end, limit) -> tuple[list, int | None]:
    size, begin, entries, completed = FIRST_WINDOW, 0, [], frozenset()
    while True:
        start = max(0, end - size)
        begin = 0 if start == 0 else _align(path, start, end)
        entries, completed = ([], frozenset()) if begin is None else _project(path, client, conversation_id, begin, end)
        if start == 0 or len(entries) >= limit or size >= MAX_WINDOW:
            break
        size *= 4
    first = max(0, len(entries) - limit)
    # One record can yield several entries (a request card, a send receipt); a page never splits a record, because the
    # cursor for the page before it is the record's offset.
    while 0 < first < len(entries) and entries[first - 1].offset == entries[first].offset:
        first -= 1
    page = [_completed(entry, completed) for entry in entries[first:]]
    more = first > 0 or (begin is not None and begin > 0)
    return page, (page[0].offset if page and more else None)


def _completed(entry, completed: frozenset):
    """An agent entry whose own record ended a turn is a complete reply, whatever the provider wrote on the record.

    The agent chat takes that from its durable completion index (``native_chat/reader.py`` ``bound_completion``); an
    expert session has no such index, and the same projection names the record that completed the turn, so it is applied
    here instead. Every other agent entry is a mid-work line and says so (``partial``)."""
    if entry.speaker == SPEAKER_AGENT and entry.offset in completed and entry.partial is not False:
        return replace(entry, partial=False)
    return entry


def _align(path, start, end) -> int | None:
    """The first record boundary at or after ``start``: the byte after the first newline in the window."""
    position = start
    with open(path, "rb") as stream:
        stream.seek(start)
        while position < end:
            chunk = stream.read(min(READ_BYTES, end - position))
            if not chunk:
                return None
            index = chunk.find(b"\n")
            if index >= 0:
                return position + index + 1
            position += len(chunk)
    return None


def _project(path, client, conversation_id, begin, end) -> tuple[list, frozenset]:
    """The entries of the records in ``[begin, end)`` and the offsets of the records that ended a turn, projected by the
    agent chat's own ``Projector``.

    The window may begin in the middle of the conversation, so the projection starts bound: the file belongs to this
    conversation (the host recorded both the path and the id), and only its ``session_meta`` line, which is behind the
    window, would say so for Codex. The unterminated final line is not a record and yields nothing."""
    projector = Projector(client, conversation_id, ProjectorState(bound=True))
    projector.bound = True
    scanner, entries, completed, position = FrameScanner(begin), [], set(), begin
    with open(path, "rb") as stream:
        stream.seek(begin)
        while position < end:
            chunk = stream.read(min(READ_BYTES, end - position))
            if not chunk:
                break
            position += len(chunk)
            for frame in scanner.feed(chunk):
                if frame.offset + frame.length > end:
                    return entries, frozenset(completed)
                result = projector.feed(RawRecord(frame.offset, frame.length, frame.kind, frame.value))
                if result.completion is not None:
                    completed.add(result.completion.offset)
                entries.extend(result.entries)
    return entries, frozenset(completed)


def _view(entry, client, conversation_id) -> dict:
    """One entry as the shared chat view reads it; the key is stable across pages and reads of the same conversation.
    ``partial`` is the projection's own: ``False`` on the reply that ends a turn, ``True`` on a mid-work line."""
    return {"key": _key(client, conversation_id, entry), "kind": "message", "speaker": entry.speaker,
            "text": entry.text, "timestamp": entry.timestamp, "position": entry.offset,
            "identity": entry.identity_kind, "partial": entry.partial}


def _key(client, conversation_id, entry) -> str:
    scope = json.dumps(["expert-entry", client, conversation_id, entry.identity_kind, entry.key], separators=(",", ":"))
    return hashlib.sha256(scope.encode()).hexdigest()


__all__ = ["DEFAULT_PAGE", "PAGE_LIMIT", "location", "read"]