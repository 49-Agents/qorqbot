from __future__ import annotations

from collections import OrderedDict
import threading

from qorqut.native_archive import CaptureError, MAX_READ_BYTES

from .contracts import STATE_SUBMITTED, STATE_SUBMITTING, STATE_UNCERTAIN
from .projection import Entry, Lineage, Projector, ProjectorState, SPEAKER_AGENT, SPEAKER_NOTICE, unwrap_marker
from .references import unavailable

FIRST_WINDOW = 1 << 20
MAX_WINDOW = 32 << 20
PAGE_LIMIT = 100
BATCH_BYTES = 16 << 20

# An input in any other state was never typed, so a notice with its marker is somebody else's text.
DELIVERED_STATES = frozenset({STATE_SUBMITTING, STATE_SUBMITTED, STATE_UNCERTAIN})


def whole_records(archive, receipt, boundary, *, most=None, **span):
    """The complete records that end by ``boundary``, at most ``most`` or ``BATCH_BYTES`` of them. ``span``: the ``offset`` and
    optional ``end`` that ``iter_records`` reads."""
    with archive.iter_records(receipt, **span) as records:
        for count, record in enumerate(records, 1):
            if record.kind == "partial" or record.end > boundary:
                return
            yield record
            if most is not None and (count >= most or record.end - span["offset"] >= BATCH_BYTES):
                return


class Window:
    """``older`` is the ``before`` of the next older page; ``boundary`` the end of the committed records."""

    def __init__(self, entries: list[Entry], older: int | None, boundary: int):
        self.entries, self.older, self.boundary = entries, older, boundary


class ConversationReader:
    def __init__(self, *, cache_size: int = 64):
        self._cache: OrderedDict = OrderedDict()
        self._size, self._guard = cache_size, threading.Lock()

    def window(self, archive, receipt, provider: str, conversation_id: str, *, before: int | None = None,
               limit: int = 50, indexed_offset: int | None = None, hidden_from: int | None = None,
               hidden_until: int | None = None) -> Window:
        if (provider, conversation_id) != (receipt.provider, receipt.conversation_id):
            raise CaptureError("receipt_mismatch", "The receipt names another provider or conversation")
        limit, boundary = max(1, min(int(limit), PAGE_LIMIT)), receipt.record_boundary
        end = boundary if before is None else min(before, boundary)
        cursors = {"indexed_offset": indexed_offset, "hidden_from": hidden_from, "hidden_until": hidden_until}
        # A receipt id repeats across agents and archives, so the key holds the receipt's whole identity.
        key = (receipt.agent_id, receipt.archive_id, receipt.receipt_id, receipt.record_sha256, provider, conversation_id,
               end, limit, *cursors.values())
        with self._guard:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        size = FIRST_WINDOW
        while True:
            start = max(0, end - size)
            begin = _next_record(archive, receipt, start, end) if start else 0
            entries = [] if begin is None else self._project(archive, receipt, provider, conversation_id, begin, end, **cursors)
            if not start or len(entries) >= limit or size >= MAX_WINDOW:
                break
            size *= 4
        first = max(0, len(entries) - limit)
        # The older page starts at a record's offset, so a record with several entries is never split.
        while first and entries[first - 1].offset == entries[first].offset:
            first -= 1
        page = entries[first:]
        found = Window(page, page[0].offset if page and (first or begin) else None, boundary)
        with self._guard:
            self._cache[key] = found
            while len(self._cache) > self._size:
                self._cache.popitem(last=False)
        return found

    @staticmethod
    def _project(archive, receipt, provider, conversation_id, begin, end, *, bounded: bool = False,
                 indexed_offset: int | None = None, hidden_from: int | None = None,
                 hidden_until: int | None = None) -> list[Entry]:
        """The index decided what a handoff hides before ``indexed_offset``; a second projector goes on from there.
        ``bounded`` reads no byte after ``end``."""
        handoff = hidden_from is not None
        indexed = Projector(provider, conversation_id, hide_handoff=False)
        tail = Projector(provider, conversation_id, ProjectorState(bound=True, handoff_seen=handoff,
                                                                   handoff_hidden=handoff and hidden_until is None))
        indexed.bound = True  # the archive verified the conversation; a window may begin after its ``session_meta``
        if indexed_offset is not None and 0 < begin - indexed_offset <= MAX_WINDOW:
            for record in whole_records(archive, receipt, begin, offset=indexed_offset, end=begin):
                tail.feed(record)
        entries = []
        for record in whole_records(archive, receipt, end, offset=begin, **({"end": end} if bounded else {})):
            if indexed_offset is not None and record.offset >= indexed_offset:
                entries += tail.feed(record).entries
                continue
            hidden = handoff and hidden_from < record.offset and (hidden_until is None or record.offset < hidden_until)
            entries += [entry for entry in indexed.feed(record).entries
                        if not hidden or entry.speaker != SPEAKER_AGENT or entry.references is not None]
        return entries


def _next_record(archive, receipt, position, end) -> int | None:
    """The offset after the first newline in ``[position, end)``."""
    while position < end:
        data = archive.read_raw(receipt, offset=position, limit=min(MAX_READ_BYTES, 1 << 20, end - position)).data
        newline = data.find(b"\n")
        if newline >= 0:
            return position + newline + 1
        if not data:
            break
        position += len(data)
    return None


def proven_type(row: dict | None, declared: str | None) -> str | None:
    """None unless the marker's stored input was delivered and is of the ``declared`` type."""
    return declared if row is not None and row["input_type"] == declared and row["state"] in DELIVERED_STATES else None


def _provenance(entry: Entry, row: dict | None) -> dict:
    if proven_type(row, entry.marker_type):
        return {"input_id": row["id"], "input_type": row["input_type"], "verified": True}
    reason = ("no_matching_input" if row is None else "type_mismatch" if entry.marker_type != row["input_type"]
              else "not_delivered")
    return {"input_id": None, "input_type": entry.marker_type, "verified": False, "reason": reason}


def bound_completion(entry: Entry, replies: dict) -> dict | None:
    """``replies`` maps record offsets to stored completions."""
    row = replies.get(entry.offset)
    if row is None or row["raw_length"] != entry.length:
        return None
    named = (row["identity_kind"], row["identity_key"]) == (entry.identity_kind, entry.key)
    return row if named or not entry.turn_end else None


def visible(entries: list[Entry], replies: dict, sends: dict | None = None) -> list[tuple[Entry, dict | None]]:
    """Each shown entry with its completion. A turn-end entry needs one: a window that starts mid-turn cannot know whether it
    repeats a shown message."""
    bound = ((entry, bound_completion(entry, replies)) for entry in entries)
    return [(entry, row) for entry, row in bound if (row is not None or not entry.turn_end)
            and (not entry.receipts or any(identity in (sends or {}) for identity in entry.receipts))]


def _agent_message(entry: Entry, sends: dict) -> dict:
    found = [identity for identity in entry.receipts if identity in sends]
    return {"message_ids": found, "recipients": list({sends[identity]["agent_id"]: sends[identity] for identity in found}.values())}


def entry_view(entry: Entry, lineage: Lineage, inputs: dict, completion: dict | None, sends: dict | None = None,
               references: dict | None = None) -> dict:
    """``inputs`` maps marker ids to stored system inputs, ``sends`` message ids to recipients, ``references`` keys to cards."""
    view = {"id": entry.public_id(lineage), "kind": "message", "speaker": entry.speaker, "text": entry.text,
            "timestamp": entry.timestamp, "position": entry.offset, "partial": entry.partial,
            "identity": entry.identity_kind, "system": None, "completion_sequence": None, "completion_id": None}
    if entry.receipts:
        view["agent_message"] = _agent_message(entry, sends or {})
    elif entry.references is not None:
        view["references"] = [(references or {}).get(key) or unavailable(*key) for key in entry.references]
    elif entry.speaker == SPEAKER_NOTICE:
        view.update(text=unwrap_marker(entry.text), system=_provenance(entry, inputs.get(entry.marker)))
    elif completion is not None and entry.speaker == SPEAKER_AGENT:
        view.update(completion_sequence=completion["completion_sequence"], completion_id=completion["id"])
    return view
