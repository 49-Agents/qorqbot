"""``history_search`` and ``history_read``: Ordubashy's transcript, through the Trace reader (``trace/read.py``).

Both read only events Ordubashy was part of. Search uses the full-text index first, as ``read.search_page`` does, and every
page is bounded by the reader's own size limit with a cursor for the rest. Nothing is written.
"""

from __future__ import annotations

from contextlib import contextmanager

from qorqut_operations.contracts import DomainError

from qorqut.management.identity import configured_ordubashy
from qorqut.trace import read
from qorqut.trace.tools import Trace

from .ports import Tool

WHEN = "Times are ISO, a date or HH:MM, in the owner's time zone when no offset is given."
SEARCH = ("Find words in Ordubashy's past conversations and work, newest first. Every word must appear; put the text in double "
          "quotes for an exact phrase. Each line ends with an [event id] for history_read. When next_cursor comes back, pass "
          "it with the same arguments for older matches. " + WHEN)
READ = ("Read Ordubashy's transcript. Give event_id for one whole event (part: input, result, text or handoff), or from (and "
        "optionally to) for what happened in that time, oldest first. When next_cursor comes back, pass it with the same "
        "arguments for the rest. " + WHEN)

STRING = {"type": "string", "minLength": 1}
TIME = {**STRING, "maxLength": 40}
CURSOR = {**STRING, "maxLength": 400}


def tools(parts, gate) -> list[Tool]:
    history = History(parts)
    return [
        Tool("history_search", SEARCH, {"type": "object", "additionalProperties": False, "required": ["text"], "properties": {
            "text": {**STRING, "maxLength": 300}, "from": TIME, "to": TIME, "cursor": CURSOR}},
            lambda session, arguments: history.search(arguments)),
        Tool("history_read", READ, {"type": "object", "additionalProperties": False, "properties": {
            "event_id": {**STRING, "maxLength": 64}, "part": {"enum": ["input", "result", "text", "handoff"]},
            "from": TIME, "to": TIME, "cursor": CURSOR}},
            lambda session, arguments: history.read(arguments)),
    ]


class History:
    def __init__(self, parts):
        self.parts = parts

    @contextmanager
    def opened(self):
        """``(trace, view, connection, ordubashy)``: the Trace helper, the reader's context over the open Trace file."""
        trace = Trace(self.parts)
        with self.parts.application.database.read() as uow:
            ordubashy = configured_ordubashy(uow)
            if not ordubashy:
                raise DomainError("not_found", "This installation has no configured Ordubashy")
            view = trace.context(uow)
        with trace.store() as connection:
            yield trace, view.bound(connection), connection, ordubashy

    @staticmethod
    def query(trace, view, ordubashy, arguments):
        lo, hi = trace.period(arguments, view.zone, required=False)
        return read.Query(read.utc_ts(lo) if lo else None, read.utc_ts(hi) if hi else None, ordubashy)

    def search(self, arguments):
        text = str(arguments.get("text") or "").strip()
        if not text:
            raise DomainError("validation_error", "text: give the words to find")
        with self.opened() as (trace, view, connection, ordubashy):
            return read.search_page(connection, self.query(trace, view, ordubashy, arguments), text, view,
                                    cursor=arguments.get("cursor"))

    def read(self, arguments):
        event_id = arguments.get("event_id")
        if not event_id and not arguments.get("from"):
            raise DomainError("validation_error", "Give event_id for one event, or from for a period")
        with self.opened() as (trace, view, connection, ordubashy):
            if not event_id:
                return read.read_page(connection, self.query(trace, view, ordubashy, arguments), view,
                                      cursor=arguments.get("cursor"))
            if not connection.execute("SELECT 1 FROM event_agents WHERE event_id=? AND agent_id=?",
                                      (event_id, ordubashy)).fetchone():
                raise DomainError("not_found", "Ordubashy's transcript has no event with this id")
            cursor = arguments.get("cursor")
            if cursor and not (cursor.isascii() and cursor.isdigit()):
                raise DomainError("validation_error", "cursor: pass next_cursor of the same event back unchanged")
            return read.open_event(connection, view, event_id, part=arguments.get("part"), cursor=cursor)
