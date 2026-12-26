"""The conversation between the owner and Ordubashy: a read for the owner and Ordubashy. A worker reads by ID, with
``conversation_history_get``, only the owner's messages in its own chat.

``conversation_history_search`` reads it in two ways. Without ``query`` it lists, oldest first, what the owner wrote in a
time window or the owner's last N messages:

* ``chat``: every agent's native conversation. The index (``native_owner_turns``) holds where each turn starts in the
  transcript archive; the text is read from the archive for this answer and is stored nowhere else. What the service typed
  there for somebody else (the brief and messages Ordubashy or a schedule sends a session) is not the owner's: it is counted
  as left out, and listed with its real sender only for the agent it was sent to (``agent_id``).
* ``thread``: the private owner–Ordubashy channel of a Task, Signoff, Table, Project or Focus Reference.
* ``note``: what the owner wrote personally in a Task or Table discussion, on a Signoff or on a Focus card.

Each item is the exact text with its time and place and, where the records can tell, what followed it: the reply that
came after it, the record changes the addressed agent wrote and the outcomes: the cards (Signoffs) it raised and its Telegram
messages to the owner, before the owner's next message there. What the owner wrote on a record is matched with the cards
linked to that record instead, and on a card with that card. All this is matched by time and place, not by meaning; whether an
ask was met is the reader's judgement, and where nothing was matched the item says that this proves nothing.

With ``query`` it searches both sides of those places over a number of days, newest first: the owner's messages and
Ordubashy's chat replies and thread messages. A reply is read from the archive at the position its completion
(``native_replies``) recorded, exactly as an owner turn is. Only what the chat shows is searched: no tool call, no tool
result, no message between agents and no reply of another agent. A search that finds nothing looks a little further, for a
bounded time: it counts the messages its own arguments left out and names the words spelled like the ones asked for.

A source the caller may not read now is left out, exactly as its own read would refuse it. A turn that may be a private
input is returned without text. Nothing is written: no read position moves and nothing is acknowledged.
"""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import cached_property, partial
import hashlib
from itertools import islice
import json
import re
from time import monotonic

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.near_spelling import near_spellings

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import WORKER_ROLES
from qorqut.domains.card_outcomes import TRIED_STATES, CardOutcomes
from qorqut.inbox.private_conversations import UNAVAILABLE
from qorqut.managed_runtime.clients import TAKE_UP_WORK
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.native_archive import CaptureError
from qorqut.native_chat import store
from qorqut.native_chat.projection import SPEAKER_AGENT, SPEAKER_USER
from qorqut.native_chat.reader import ConversationReader
from qorqut.sessions.schema import SESSIONS
from qorqut.sessions.service import Sessions

CHANNELS = ("chat", "thread", "note")
DEFAULT_HOURS = 24
MAX_HOURS = 24 * 90
PAGE_LIMIT = 100
DEFAULT_LIMIT = 50
TEXT_LIMIT = 2000
FULL_TEXT_LIMIT = 200_000
PAGE_CHARACTERS = 36_000         # of the messages of one page as JSON: more, and the transport would cut some that the cursor passes
PREVIEW = 180
RECORDS_PER_ITEM = 5
RECORD_SCAN = 2000
NOTHING_MATCHED = ("Nothing was matched by time and place. That does not show that nothing followed: look for the person or the "
                   "subject in work_review_get (carried_out), the Signoffs and the Task.")
NOT_LOOKED_UP = "A possibly private message: what followed it was not looked up."
SCAN_ENDED = ("More was recorded than one read covers: what followed after {} was not read. conversation_history_get(id) reads what "
              "followed this message alone.")
# What an agent sent the owner over Telegram. A message can leave in several parts; it is sent when all of them are.
TELEGRAM = """
SELECT m.agent_id AS actor, m.occurred_at AS at, m.id AS id, NULL AS replaced, CASE WHEN m.sensitive OR m.body_redacted THEN NULL ELSE m.body END AS body,
       (SELECT CASE WHEN sum(o.state='sent')=count(*) THEN 'sent' WHEN sum(o.state IN ('failed','cancelled'))>0 THEN 'failed'
        WHEN sum(o.state='uncertain')>0 THEN 'uncertain' ELSE 'queued' END FROM telegram_outbox o WHERE o.message_id=m.id) AS result
FROM telegram_messages m WHERE m.direction='outbound' AND m.purpose IN ('reply','blocking_input','update')"""
FIRST = ""
SEARCH_DAYS = 4
MAX_DAYS = MAX_HOURS // 24
SEARCH_LIMIT = 10
SEARCH_MAX = 50
# The newest messages one search reads. A period that holds more is searched from ``searched_from`` on.
SEARCH_SCAN = 6000
# A search that finds nothing looks this far back to say what its own arguments left out, and spends this long in the
# archive on each of them: a month of messages there can take most of a minute.
LOOK_DAYS = 30
LOOK_SECONDS = 2
LEFT_OUT = {"by": "other_side", "channels": "other_channels", "agent_id": "other_agents"}
MANAGER_WORDS = Sessions.wording("").strip()       # how a later message of a session's manager begins
SESSIONS_NAMED = 5      # the sessions a search names whose messages it left out
MAX_WORDS = 12
EXCERPT = 240
WORD = re.compile(r"\w+", re.UNICODE)
MINUTE = re.compile(r".*T\d\d:\d\d(Z|[+-]\d\d:\d\d)")
SIDES = ("owner", "ordubashy")

SEARCH_DESCRIPTION = (
    "Only the owner and Ordubashy may call it. The conversation between the owner and Ordubashy, read in one of two ways. "
    "WITH query it searches: it returns the messages of the period that hold every word of query, newest first. Searched: "
    "the owner's messages in every agent's chat, in the private owner threads (on Tasks, Signoffs, Tables, Projects and Focus "
    "References) and in the owner's own notes; and Ordubashy's chat replies and thread messages. Not "
    "searched: what other agents replied, tool calls and what tools returned, messages between agents, WhatsApp, mail, and "
    "the text of Tasks and Signoffs themselves. query is the few words that must appear, in any "
    "order: a name, a number, a subject. Not a sentence. Case is ignored. A word matches any word that starts with it: "
    "reserv finds reservation, but mail does not find fastmail. The period is days back from now (4 when you give none, 90 "
    "at most), or hours, or since/until (ISO-8601 with a UTC offset). by narrows the search to one side: by: owner returns "
    "only what the owner wrote, by: ordubashy only what Ordubashy wrote. Without by, both are searched and Ordubashy's own "
    "replies are most of the hits. "
    "Each item has excerpt, a part of the text around the first word found, and chars, the whole length, when that is not all "
    "of it. An excerpt is not the message: read it with conversation_history_get(id) "
    "before you rely on it or quote it. more: true means more messages matched than limit (10 by default, 50 at most): add a "
    "word or shorten the period. searched_from is the oldest moment that was searched. No items means only that no searched "
    "message of that period holds every word. It never means the thing was not said. "
    "With no items the answer may add two things. left_out counts the messages your own arguments kept out: why (other_side, "
    "other_channels, other_agents, or older, up to 30 days back), matches (at least that many when more is true) and with, "
    "the complete call that shows them. near_spellings names words in the messages it read that are spelled like yours, and "
    "where they stand; they are not matches and may be another name, so read the message first. "
    "WITHOUT query it lists: the owner's exact messages, oldest first, across every agent's chat, the private "
    "owner threads and the owner's own notes in Task or Table discussions, on Signoffs and on Focus cards. "
    "Choose the period with hours (default 24), days, since/until or last_n (the newest N messages). Each item has text (cut at "
    "text_limit, 2000 by default; then chars is the whole length and conversation_history_get(id) reads the rest), redacted for "
    "a possibly private input (no text, and what followed was not looked up) and followed_by, what was recorded after it: "
    "reply, how the answer that came after it begins; first_change, the first of the record changes the addressed agent wrote "
    "before the owner's next message there (record_count: how many, when more); and outcomes: the cards it raised in that time "
    "and its Telegram messages to the owner, each with who it went to, its result (completed or applied: carried out, at done_at; "
    "sent) and the owner's answer (outcome_count: how many, when more). For a message on a record, outcomes are the cards linked "
    "to that record. conversation_history_get(id) reads more. "
    "followed_by is matched by time and place, not by meaning: read the records before you call an ask done, and never call "
    "one undone because nothing was matched. Follow next_cursor, without last_n. "
    "In both, an item has id, whose start is the channel (chat, reply, thread or a note), at (UTC, to the minute; an until "
    "to the minute includes that minute), by when the owner did not write it, agent when it was not in Ordubashy's chat, via "
    "when it came over Telegram or as a broadcast, and source, the record it was written on. "
    "What Ordubashy, a schedule or the service sent to a session or another agent is not the owner's: left_out counts it "
    "(to_sessions), and agent_id with that agent's id lists or searches it. "
    "gaps names what could not be read; chat_not_indexed_before is when indexing of the owner's chat messages began. "
    "Changes nothing and marks nothing read.")
GET_DESCRIPTION = (
    "One message by its id, with its full text (up to 200000 characters). The owner and Ordubashy read any message "
    "conversation_history_search returned: a message to an agent comes with followed_by (up to 100 lines of each kind), and a chat reply with after, the owner "
    "message it came after in that chat. A worker reads only what was written to it in its own chat, by the id its "
    "handoff opening gives, and gets the message alone. by says who wrote it. Changes nothing.")

TIME = {"type": "string", "minLength": 1, "maxLength": 40}
LIST_SCHEMA = schema({
    "scope": {"const": "global"},
    "query": {"type": "string", "minLength": 1, "maxLength": 200,
              "description": "The few words that must all appear, in any order. Not a sentence. Leave out to list instead."},
    "hours": {"type": "integer", "minimum": 1, "maximum": MAX_HOURS},
    "days": {"type": "integer", "minimum": 1, "maximum": MAX_DAYS},
    "since": TIME, "until": TIME,
    "by": {"enum": list(SIDES), "description": "With query only: search what this side wrote. Leave out for both sides."},
    "last_n": {"type": "integer", "minimum": 1, "maximum": PAGE_LIMIT},
    "channels": {"type": "array", "items": {"enum": list(CHANNELS)}, "minItems": 1, "uniqueItems": True},
    "agent_id": UUID,
    "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_LIMIT,
              "description": "Without query: messages per page, 50 by default. With query: 10 by default, 50 at most."},
    "text_limit": {"type": "integer", "minimum": 200, "maximum": 20_000},
    "cursor": {"type": "string", "maxLength": 2000},
})
GET_SCHEMA = schema({"scope": {"const": "global"}, "id": {"type": "string", "minLength": 6, "maxLength": 200}}, ("id",))


def reads_own_messages(connection, agent_id) -> bool:
    """Whether this agent is a worker, which may read by ID the owner's messages in its own chat (and nothing else here)."""
    profile = active_global(connection, agent_id)
    return profile is not None and profile["role"]["id"] in WORKER_ROLES


# The owner wrote these personally: a relay recorded by an agent is the agent's account of what the owner said elsewhere.
NOTE_ROWS = """
SELECT 'task-note:' || m.id AS item, m.created_at AS at, m.body AS body, m.item_type AS source_type, m.item_id AS source_id,
       m.project_id AS project_id
  FROM thread_messages m WHERE m.kind='comment' AND m.author_id=:owner AND m.recorder_id=:owner AND m.item_type IN ('task','table')
UNION ALL
SELECT 'signoff-note:' || n.id, n.created_at, n.body, 'signoff', n.signoff_id, s.review_project_id
  FROM signoff_notes n JOIN signoffs s ON s.id=n.signoff_id WHERE n.created_by=:owner
UNION ALL
SELECT 'focus-note:' || n.id, n.created_at, n.body, 'focus_card', n.card_id, NULL FROM focus_notes n WHERE n.created_by=:owner
"""
THREAD_ROWS = ("SELECT 'thread:' || m.id AS item, m.created_at AS at, m.body AS body, m.sequence AS sequence, c.id AS conversation_id, "
               "c.source_type AS source_type, c.source_id AS source_id, c.project_id AS project_id, m.author_role AS author_role "
               "FROM owner_conversation_messages m JOIN owner_conversations c ON c.id=m.conversation_id "
               "WHERE c.peer_agent_id IS NULL")
ROWS = {
    "chat": "SELECT 'chat:' || t.id AS item, t.occurred_at AS at, t.* FROM native_owner_turns t",
    "thread": THREAD_ROWS + " AND m.author_role='owner'",
    "note": NOTE_ROWS,
}
# A message the owner sent to an agent's inbox, as one from Telegram is. Only its ID reads it: the lists hold the chat turn
# that also types it into the conversation.
MESSAGE_ROWS = ("SELECT 'message:' || m.id AS item, m.created_at AS at, m.body AS body, m.current_recipient_id AS agent_id "
                "FROM agent_messages m WHERE m.sender_id=:owner AND m.current_sender_id=:owner")
# Both sides, for the search: the owner's messages and what Ordubashy wrote. Every chat reply of Ordubashy is something the
# owner was told. Another agent's reply is not searched.
SEARCH_ROWS = {
    "chat": ROWS["chat"],
    "reply": ("SELECT 'reply:' || r.id AS item, r.completed_at AS at, r.* FROM native_replies r "
              "WHERE r.agent_id=:coordinator"),
    "thread": THREAD_ROWS,
    "note": NOTE_ROWS,
}
# ``by``: the rows of one side. A kind of row that side never writes is not read at all.
SIDE_ROWS = {
    "owner": {"chat": "", "thread": " AND author_role='owner'", "note": ""},
    "ordubashy": {"chat": "", "reply": "", "thread": " AND author_role<>'owner'"},
}
# The channel an item id was written in, from its prefix: a note says on what it was written, and a ``reply:`` is a chat
# reply (a search hit; the list of the owner's messages holds the owner's side only).
CHANNEL_OF = {"chat": "chat", "message": "message", "reply": "reply", "thread": "thread", "task-note": "note", "signoff-note": "note",
              "focus-note": "note"}


def channel_of(identity):
    """The channel an item id names, from its prefix, or ``None`` when the id is not one of the reads'."""
    return CHANNEL_OF.get(identity.split(":", 1)[0])


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def moment(text: str, name: str) -> datetime:
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise DomainError("validation_error", f"{name} must be an ISO-8601 timestamp") from None
    if value.tzinfo is None:
        raise DomainError("validation_error", f"{name} must carry a UTC offset")
    return value


def cut(text: str | None, limit: int = PREVIEW) -> str:
    return " ".join((text or "").split())[:limit]


class Words:
    """The distinct words of one query, case-folded."""

    def __init__(self, query):
        self.all = tuple(dict.fromkeys(word.casefold() for word in WORD.findall(query)))
        if not self.all:
            raise DomainError("validation_error", "query needs at least one word")
        if len(self.all) > MAX_WORDS:
            raise DomainError("validation_error", f"query has more than {MAX_WORDS} words: give the few words that must appear")

    def held(self, text) -> bool:
        """Whether the text holds every word."""
        folded = (text or "").casefold()
        return all(position(folded, word) >= 0 for word in self.all)


def position(folded, word):
    """Where ``word`` first begins a word of the case-folded text, or -1: at the start, or after anything that is not a
    letter or a digit (a space, a hyphen, the underscore of a variable name)."""
    found = folded.find(word)
    while found > 0 and folded[found - 1].isalnum():
        found = folded.find(word, found + 1)
    return found


def excerpt(text, words, width=EXCERPT):
    """About ``width`` characters of ``text`` on one line, around the first of the words found in it."""
    flat = " ".join((text or "").split())
    if len(flat) <= width:
        return flat
    folded = flat.casefold()
    found = [place for place in (position(folded, word) for word in words.all) if place >= 0]
    begin = min(max(0, min(found) - width // 4) if found else 0, len(flat) - width)
    return ("…" if begin else "") + flat[begin:begin + width] + ("…" if begin + width < len(flat) else "")


class OwnerInputs:
    def __init__(self, runtime, *, clock=utc_clock):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock

    def register(self):
        common = dict(scope_kinds=frozenset({"global"}), global_capability="read_global_context", effect_kind="read",
                      supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}),
                      resolve_namespace=lambda ctx, args: "global")
        self.runtime.registry.register(OperationDescriptor("conversation_history_search", LIST_SCHEMA, description=SEARCH_DESCRIPTION,
                                                           read=self.list, **common))
        self.runtime.registry.register(OperationDescriptor("conversation_history_get", GET_SCHEMA, description=GET_DESCRIPTION,
                                                           read=self.get, **common))
        self.runtime.owner_inputs = self
        return self

    # ----- who may read ----------------------------------------------------------------------------------------------

    def caller(self, ctx, uow, *, any_agent=False):
        """The installation owner or the configured coordinator in person, at Global; with ``any_agent``, any agent in person.
"""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        owner, coordinator = installation_owner(uow), configured_ordubashy(uow)
        agent = ctx.principal_kind == "agent" and (any_agent or coordinator and ctx.principal_id == coordinator)
        if not owner or not ((ctx.principal_kind == "human" and ctx.principal_id == owner) or agent):
            raise DomainError("forbidden", "The conversation with the owner is read by the owner or Ordubashy")
        return _Reading(self, ctx, uow, owner, coordinator)

    # ----- the reads -------------------------------------------------------------------------------------------------

    def list(self, ctx, args, options, uow):
        reading = self.caller(ctx, uow)
        if "query" in args:
            return self.search(reading, args)
        if "by" in args:
            raise DomainError("validation_error", "by belongs to a search. Without query, the owner's messages are listed")
        window = self.window(args)
        channels = [name for name in CHANNELS if name in args.get("channels", CHANNELS)]
        limit = args.get("last_n") or args.get("limit", DEFAULT_LIMIT)
        rows = reading.rows(channels, window, limit + 1, args.get("agent_id"), newest="last_n" in args)
        more = len(rows) > limit
        rows = rows[:limit] if "last_n" not in args else rows[-limit:]
        if more and "last_n" in args:
            window = {**window, "since": rows[0]["at"]}         # the newest N reach back to here
        fits = len(rows)
        while True:
            items, used, read = [], 0, 0
            for read, row in enumerate(rows[:fits], 1):
                item = reading.item(row, args.get("text_limit", TEXT_LIMIT))
                if item is None:
                    continue
                items.append(item)
                used += len(item["text"] or "")
                if used >= PAGE_CHARACTERS:
                    break
            reading.follow(items, window["until"])
            items = _merge_broadcasts(items)
            size = len(json.dumps(items, separators=(",", ":"), default=str))
            if size <= PAGE_CHARACTERS or read <= 1:
                break
            fits = max(1, min(read - 1, read * PAGE_CHARACTERS // size))
        consumed = rows[read - 1] if read else None
        # A page that was full before its last row goes on from there, also one of the newest N.
        unread = consumed is not None and (consumed is not rows[-1] or more and "last_n" not in args)
        next_cursor = _encode({**window, "after": [consumed["at"], consumed["item"]], "filters": _filters(args)}) if unread else None
        others = [row for row in reading.others.values() if row["at"] >= window["since"] and (
            not unread or (row["at"], row["item"]) <= (consumed["at"], consumed["item"]))]
        covered, gaps = self.coverage(reading, channels, window)
        return {"since": window["since"], "until": window["until"], "channels": channels, "items": items,
                "nothing_matched": sum(1 for item in items if item["followed_by"].get("note") == NOTHING_MATCHED),
                **({"left_out": [_to_sessions(others)]} if others else {}),
                "chat_covered_from": covered, "gaps": gaps, "next_cursor": next_cursor}

    @staticmethod
    def coverage(reading, channels, window):
        """``(chat_covered_from, gaps)``: when indexing of the owner's chat messages began, and what could not be read."""
        covered = reading.connection.execute("SELECT min(indexed_at) FROM native_owner_turns").fetchone()[0]
        gaps = list(reading.gaps.values())
        if "chat" in channels and (covered is None or window["since"] < covered):
            gaps.append({"code": "chat_not_indexed_before", "at": covered,
                         "message": "The owner's chat messages written before chat indexing began are not read."})
        return covered, gaps

    def search(self, reading, args):
        """The messages of the period, on both sides, that hold every word of the query: the newest first."""
        for name in ("last_n", "cursor"):
            if name in args:
                raise DomainError("validation_error", f"{name} belongs to the list. With query, give days, hours or since/until")
        words = Words(args["query"])
        if args.get("limit", SEARCH_LIMIT) > SEARCH_MAX:
            raise DomainError("validation_error", f"With query, limit is at most {SEARCH_MAX}")
        window = self.window(args)
        channels = [name for name in CHANNELS if name in args.get("channels", CHANNELS)]
        items, more, searched_from, read = self.find(reading, args, window, words)
        reached = items[-1]["at"] if more else searched_from
        others = [row for row in reading.others.values() if row["at"] >= reached and words.held(reading.text(row))]
        unfound = {}
        if not items:
            searched_from, unfound = self.unfound(reading, args, window, words, searched_from, read)
        if others:
            agents = list(dict.fromkeys(row["agent_id"] for row in sorted(others, key=lambda row: row["at"], reverse=True)))
            unfound["left_out"] = [{**_to_sessions(others), "agent_ids": agents[:SESSIONS_NAMED]}, *unfound.get("left_out", ())]
        covered, gaps = self.coverage(reading, channels, window)
        # ``searched_from`` is later than ``since`` when the period held more messages than one search reads, and earlier
        # when a search that found nothing looked further back and found nothing there either.
        return {"query": args["query"], "words": list(words.all), "by": args.get("by", "both"), "since": window["since"],
                "until": window["until"], "channels": channels, "order": "newest_first", "items": items, "more": more,
                "searched_from": searched_from, "chat_covered_from": covered, "gaps": gaps, **unfound}

    def find(self, reading, args, window, words, *, scan=SEARCH_SCAN, deadline=None):
        """``(items, more, searched_from, read)``: the newest messages of the window that hold every word, whether there may be
        more, the oldest moment searched, and the messages read as ``(row, text)``. With a ``deadline`` it opens the archive
        only for what the index cannot settle; past it, it goes on without the archive until one message is found."""
        limit = args.get("limit", SEARCH_LIMIT)
        channels = [name for name in CHANNELS if name in args.get("channels", CHANNELS)]
        rows = reading.rows(channels, window, scan + 1, args.get("agent_id"), newest=True, both=True, by=args.get("by"))
        capped = len(rows) > scan
        rows = rows[-scan:]
        searched_from, reached = rows[0]["at"] if capped else window["since"], window["until"]
        items, more, broadcasts, read, skipped = [], False, set(), [], False
        for row in reversed(rows):
            if skipped and items:
                break
            text = None if deadline is None else reading.indexed(row, words)
            if text is None:
                if deadline is not None and monotonic() >= deadline:
                    skipped = True
                    continue
                text = reading.text(row)
            if not skipped:
                reached = row["at"]
            if text is None:
                continue
            read.append((row, text))
            if not words.held(text):
                continue
            if row["channel"] == "chat" and not row["reply"] and row["via"] == "broadcast":
                # One broadcast is a turn in every agent's chat: one hit.
                if (text, row["at"][:16]) in broadcasts:
                    continue
                broadcasts.add((text, row["at"][:16]))
            if len(items) == limit:
                more = True
                break
            hit = reading.hit(row, text, words)
            if hit is not None:
                items.append(hit)
        return items, more or skipped, reached if skipped else searched_from, read

    def unfound(self, reading, args, window, words, searched_from, read):
        """What a search that found nothing can still say: ``(searched_from, {left_out, near_spellings})``, each only when
        there is something to say. ``left_out`` counts the messages one of the search's own arguments kept out, found by the
        very search its ``with`` describes. The words spelled alike are of the messages those arguments allow."""
        left_out, asked = [], {name: value for name, value in args.items() if name not in ("hours", "days")}

        def look(why, wider, period, **bounds):
            items, more, reached, seen = self.find(reading, wider, period, words, deadline=monotonic() + LOOK_SECONDS, **bounds)
            if items:
                left_out.append({"why": why, "matches": len(items), **({"more": True} if more else {}), "with": wider})
            return items, reached, seen

        for name, why in LEFT_OUT.items():
            if name in args:
                look(why, {**{key: value for key, value in asked.items() if key != name}, "since": window["since"]}, window)
        back = stamp(moment(window["until"], "until") - timedelta(days=LOOK_DAYS))
        if back < window["since"] == searched_from and len(read) < SEARCH_SCAN:
            older = {**asked, "since": back, "until": window["since"]}
            found, reached, seen = look("older", older, {**window, "since": back, "until": window["since"]},
                                        scan=SEARCH_SCAN - len(read))
            read = read + seen
            if not found:
                searched_from = reached
            elif len(found) < args.get("limit", SEARCH_LIMIT):
                older["since"] = found[-1]["at"]        # the call that shows them need not read further back
        near = reading.near(args["query"], words, read)
        return searched_from, {**({"left_out": left_out} if left_out else {}), **({"near_spellings": near} if near else {})}

    def own(self, reading, identity):
        """One message to the calling worker in its own chat, alone. Every other id gets one refusal, whether it exists or not."""
        rows = reading.connection.execute(f"SELECT * FROM ({ROWS['chat']}) WHERE item=:item AND agent_id=:agent",
                                          {"owner": reading.owner, "item": identity, "agent": reading.ctx.principal_id}).fetchall()
        if len(rows) != 1:
            raise DomainError("forbidden", "You may read here only the messages sent to you in your own chat")
        item = reading.item({**dict(rows[0]), "channel": "chat"}, FULL_TEXT_LIMIT)
        if item is None:
            raise DomainError("operation_unavailable", "The text of this message cannot be read from the archive now",
                              details={"gaps": list(reading.gaps.values())})
        return {key: item[key] for key in ("id", "at", "channel", "by", "text", "chars", "truncated", "redacted")}

    def get(self, ctx, args, options, uow):
        if ctx.principal_kind == "agent" and reads_own_messages(uow.connection, ctx.principal_id):
            reading = self.caller(ctx, uow, any_agent=True)
            if reading.ctx.principal_id != reading.coordinator:
                return {"item": self.own(reading, args["id"])}
        reading = self.caller(ctx, uow)
        channel = channel_of(args["id"])
        if channel is None:
            raise DomainError("validation_error", "id must be an item id that conversation_history_search returned")
        # A thread message of either side has an id; the other channels are read as the list reads them.
        table = SEARCH_ROWS if channel in ("reply", "thread") else {**ROWS, "message": MESSAGE_ROWS}
        rows = reading.connection.execute(f"SELECT * FROM ({table[channel]}) WHERE item=:item",
                                          {"owner": reading.owner, "coordinator": reading.coordinator, "item": args["id"]}).fetchall()
        row = {**dict(rows[0]), "channel": "chat" if channel == "reply" else channel, "reply": channel == "reply"} if len(rows) == 1 else None
        item = None if row is None else reading.reply(row, FULL_TEXT_LIMIT) if row["reply"] else reading.item(row, FULL_TEXT_LIMIT)
        if item is None:
            if reading.gaps:
                raise DomainError("operation_unavailable", "The text of this message cannot be read from the archive now",
                                  details={"gaps": list(reading.gaps.values())})
            raise DomainError("not_found", "This message does not exist or is not readable now")
        if channel == "chat" or item["by"] == "owner" and channel != "message":
            reading.follow([item], stamp(self.clock()), PAGE_LIMIT)
        else:
            item.pop("_row", None)
        return {"item": item}

    def named(self, ctx, kind, source_id, uow):
        """Where and when the owner wrote the message ``source_id``, for the coordinator's own record of it:
        ``{at, owner, project_id, agent_id, conversation_id}``, never its text. A withdrawn message and one whose place may
        not be read answer like one that does not exist."""
        reading = self.caller(ctx, uow)
        channel = {"owner_chat": "chat", "owner_thread": "thread", "owner_note": "note"}[kind]
        table = MESSAGE_ROWS if channel == "chat" and channel_of(source_id) == "message" else ROWS[channel]
        rows = reading.connection.execute(f"SELECT * FROM ({table}) WHERE item=:item",
                                          {"owner": reading.owner, "item": source_id}).fetchall()
        row = {**dict(rows[0]), "channel": channel} if len(rows) == 1 else None
        if row is None or (row.get("redacted") or "via" in row and reading.sender(row) if channel == "chat"
                           else reading.source(row["source_type"], row["source_id"], row["project_id"]) is None):
            raise DomainError("not_found", "This message does not exist or is not readable now")
        return {"at": row["at"], "owner": reading.owner, "project_id": row.get("project_id"), "agent_id": row.get("agent_id"),
                "conversation_id": row.get("conversation_id")}

    def addressed(self, ctx, uow, *, since, until, ids=(), limit=PAGE_LIMIT):
        """The messages to the calling agent itself, oldest first: its own chat and, for the coordinator, the private
        owner threads and the owner's notes on cards, Tasks and focus cards. The newest ``limit`` of each written in
        ``[since, until)``, and the ones named by ``ids`` whenever they were written. Each is
        ``{id, at, channel, by, place, text, redacted}``; ``text`` is None for a possibly private input and for a message that
        cannot be read now, so a message never drops out of the list for that. ``by`` is who wrote it: a session works from
        what its manager or a schedule sent it, so those are here with the owner's. For any agent in person, and for the
        owner, whose messages are the coordinator's. A compaction handoff answers for exactly these."""
        reading, agent, sources = self._addressee(ctx, uow)
        window = {"since": since, "until": until, "after": (FIRST, FIRST)}
        rows = {row["item"]: row for channel, owner_of in sources
                for row in reading.rows([channel], window, limit, owner_of, newest=True)}
        for identity in ids:
            channel = channel_of(identity)
            if identity in rows or channel not in dict(sources):
                continue
            own = " AND agent_id=:agent" if channel == "chat" and agent != reading.coordinator else ""
            found = reading.connection.execute(f"SELECT * FROM ({ROWS[channel]}) WHERE item=:item{own}",
                                               {"owner": reading.owner, "item": identity, "agent": agent}).fetchall()
            if len(found) == 1:
                rows[identity] = {**dict(found[0]), "channel": channel}
        return [reading.message(row) for row in sorted(rows.values(), key=lambda row: (row["at"], row["item"]))]

    def unlisted(self, ctx, uow, *, since, until, listed):
        """The owner's messages to the calling agent written in ``[since, until)`` that are not among the ids ``listed``:
        ``{channel, count, first, last}`` for each channel of ``addressed`` that has any, ``first`` and ``last`` being their
        times. Counted in the database; no text is read."""
        reading, agent, sources = self._addressee(ctx, uow)
        found = []
        for channel, owner_of in sources:
            own = " AND agent_id=:agent" if owner_of else ""
            row = reading.connection.execute(
                f"SELECT count(*) AS count, min(at) AS first, max(at) AS last FROM ({ROWS[channel]}) "
                f"WHERE at>=:since AND at<:until AND item NOT IN (SELECT value FROM json_each(:listed)){own}",
                {"owner": reading.owner, "since": since, "until": until, "listed": json.dumps(list(listed)), "agent": owner_of}).fetchone()
            if row["count"]:
                found.append({"channel": channel, **dict(row)})
        return found

    def _addressee(self, ctx, uow):
        """``(reading, agent, sources)``: whose messages are the caller's own, and each channel they are written in with the
        agent whose chat it is."""
        reading = self.caller(ctx, uow, any_agent=True)
        agent = reading.ctx.principal_id if reading.ctx.principal_kind == "agent" else reading.coordinator
        sources = ((("chat", agent), ("thread", None), ("note", None)) if agent == reading.coordinator
                   else (("chat", agent),))
        return reading, agent, sources

    # ----- the period ------------------------------------------------------------------------------------------------

    def window(self, args):
        """``{since, until, after}`` in the stored UTC text form. A cursor carries the period of its first page, so a window
        given in hours does not slide between pages."""
        if "cursor" in args:
            if "last_n" in args:
                raise DomainError("validation_error", "Give next_cursor without last_n")
            value = _decode(args["cursor"])
            if value.get("filters") != _filters(args):
                raise DomainError("validation_error", "The cursor belongs to a read with other arguments")
            return {"since": value["since"], "until": value["until"], "after": tuple(value["after"])}
        if sum(name in args for name in ("hours", "days", "since")) > 1:
            raise DomainError("validation_error", "Give one of hours, days or since")
        now = self.clock()
        until = asked = moment(args["until"], "until") if "until" in args else now
        if MINUTE.fullmatch(args.get("until", "")):
            until += timedelta(minutes=1)       # agents are shown times to the minute; one given back skips no message of it
        if "since" in args:
            since = moment(args["since"], "since")
        elif "days" in args:
            since = asked - timedelta(days=args["days"])
        elif "hours" in args or "last_n" not in args:
            # A search looks back over days; the list is of the last day.
            since = asked - timedelta(hours=args.get("hours", SEARCH_DAYS * 24 if "query" in args else DEFAULT_HOURS))
        else:
            since = datetime(1970, 1, 1, tzinfo=timezone.utc)
        if since >= until:
            raise DomainError("validation_error", "since must be earlier than until")
        return {"since": stamp(since), "until": stamp(until), "after": (FIRST, FIRST)}


def has_telegram(connection):
    """Whether this installation has the Telegram extension's tables."""
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_messages'").fetchone() is not None


class _Reading:
    """One answer: the caller's identity, the sources already resolved and the archives already opened."""

    def __init__(self, service, ctx, uow, owner, coordinator):
        self.service, self.ctx, self.uow, self.owner, self.coordinator = service, ctx, uow, owner, coordinator
        self.connection = uow.connection
        self.sources, self.agents, self.archives, self.gaps, self.memo, self.texts, self.senders = {}, {}, {}, {}, {}, {}, {}
        self.others = {}        # the chat messages ``rows`` left out because the owner did not write them, by item

    # ----- rows ------------------------------------------------------------------------------------------------------

    def rows(self, channels, window, limit, agent_id, *, newest, both=False, by=None):
        """The next ``limit`` rows of the period across the channels in time order; the newest ``limit`` for ``last_n``.
        ``both`` reads both sides of the conversation: Ordubashy's chat replies and thread messages too. ``by``
        keeps one side of them. A chat message the owner did not write is among them only for the ``agent_id`` it was sent to."""
        table, found = SEARCH_ROWS if both else ROWS, []
        for channel in channels:
            if agent_id is not None and channel != "chat":
                continue
            where = "at>=:since AND at<:until AND (at,item)>(:after_at,:after_item)"
            if channel == "chat" and agent_id is not None:
                where += " AND agent_id=:agent"
            order = "at DESC,item DESC" if newest else "at,item"
            for name in (("chat", "reply") if both and channel == "chat" else (channel,)):
                if by is not None and name not in SIDE_ROWS[by]:
                    continue
                side = SIDE_ROWS[by][name] if by is not None else ""
                read = ({**dict(row), "channel": channel, "reply": name == "reply"} for row in self.connection.execute(
                    f"SELECT * FROM ({table[name]}) WHERE {where}{side} ORDER BY {order}",
                    {"owner": self.owner, "coordinator": self.coordinator, "since": window["since"], "until": window["until"],
                     "after_at": window["after"][0], "after_item": window["after"][1], "agent": agent_id}))
                found.extend(islice((row for row in read if name != "chat" or self.wanted(row, agent_id, by)), limit))
        found.sort(key=lambda row: (row["at"], row["item"]), reverse=newest)
        found = found[:limit]
        return found[::-1] if newest else found

    def wanted(self, row, agent_id, by):
        """Whether ``rows`` returns this chat message; one it leaves out only because the owner did not write it is kept in
        ``others``."""
        mine = self.sender(row) is None
        if by is not None and mine != (by == "owner"):
            return False
        if mine or agent_id is not None:
            return True
        self.others[row["item"]] = row
        return False

    def sender(self, row):
        """Who wrote a chat message that is not the owner's: ``ordubashy``, ``schedule`` (the brief of the session it started)
        or ``service`` (its line that starts an agent's work). ``None`` for the owner, and whenever nothing shows otherwise."""
        if row["item"] not in self.senders:
            self.senders[row["item"]] = self._sender(row)
        return self.senders[row["item"]]

    def _sender(self, row):
        agent, session = row["agent_id"], self.sessions.get(row["agent_id"])
        sent = store.sender_of(self.connection, agent, row["input_id"], row["identity_key"]) is not None
        if not sent and not row["redacted"] and row["via"] == "typed" and (
                row["provider"] == "codex" or store.derived_uuid(row["identity_key"])) and (
                store.input_by_message_uuid(self.connection, agent, row["identity_key"]) is None):
            # Codex keeps no uuid of ours on a message: its text and place tell there. An input delivered as this message has
            # told already.
            text = self.text(row) or ""
            if text.strip() == TAKE_UP_WORK:
                return "service"
            sent = session is not None and (self.opens(row) or text.startswith(MANAGER_WORDS))
        if not sent:
            return None
        return "schedule" if session is not None and session["schedule_id"] and self.opens(row) else "ordubashy"

    @cached_property
    def sessions(self):
        return {row["id"]: row for row in self.connection.execute(f"SELECT id,schedule_id FROM {SESSIONS}")}

    def opens(self, row):
        """Whether no message came to this agent before this one."""
        return self.connection.execute("SELECT 1 FROM native_owner_turns WHERE agent_id=? AND (occurred_at,id)<(?,?) LIMIT 1",
                                       (row["agent_id"], row["at"], row["id"])).fetchone() is None

    def side(self, row):
        """Who wrote a row: ``owner`` or ``ordubashy``, and for a chat message also ``schedule`` or ``service``. The thread
        table stores Ordubashy's messages under the role name ``coordinator``; the answer names him."""
        if row["channel"] == "chat":
            return "ordubashy" if row.get("reply") else self.sender(row) or "owner"
        return "owner" if (row.get("author_role") or "owner") == "owner" else "ordubashy"

    # ----- one item --------------------------------------------------------------------------------------------------

    def item(self, row, text_limit):
        """The public item of one row, or ``None`` when its place is not readable now."""
        base = {"id": row["item"], "at": row["at"], "channel": row["channel"], "by": self.side(row)}
        if row["channel"] == "chat":
            agent = self.agent(row["agent_id"])
            if row["redacted"]:
                return {**base, "via": row["via"], "agent": agent, "text": None, "chars": None, "truncated": False,
                        "redacted": True, "followed_by": {"reply": None, "records": [], "outcomes": [], "note": NOT_LOOKED_UP},
                        "_row": row}
            text = self.text(row)
            if text is None:
                return None
            return {**base, "via": row["via"], "agent": agent, **_text(text, text_limit), "redacted": False, "_row": row}
        if row["channel"] == "message":
            return {**base, "agent": self.agent(row["agent_id"]), **_text(row["body"], text_limit), "redacted": False, "_row": row}
        source = self.source(row["source_type"], row["source_id"], row["project_id"])
        if source is None:
            return None
        return {**base, "source": source, **_text(row["body"], text_limit), "redacted": False, "_row": row}

    def message(self, row):
        """One row as a compaction handoff lists it: who wrote it, where, and its whole text."""
        item = self.item(row, FULL_TEXT_LIMIT) or {}
        source = item.get("source")
        return {"id": row["item"], "at": row["at"], "channel": row["channel"], "by": self.side(row),
                "place": source and {key: source[key] for key in ("type", "id", "project_id", "title")},
                "text": item.get("text"), "redacted": bool(item.get("redacted"))}

    def agent(self, agent_id):
        if agent_id not in self.agents:
            found = store.agent_identity(self.connection, agent_id) or {"agent_id": agent_id, "display_name": None}
            self.agents[agent_id] = {"id": found["agent_id"], "name": found["display_name"],
                                     **({"role": found["role"]["id"]} if found.get("role") else {})}
        return self.agents[agent_id]

    def source(self, kind, identity, project_id):
        """Where a thread message or note was written, through the caller's own read of that record; ``None`` when that read
        is refused or the record is gone."""
        key = (kind, identity, project_id)
        if key not in self.sources:
            self.sources[key] = self._source(kind, identity, project_id)
        return self.sources[key]

    def _source(self, kind, identity, project_id):
        threads = self.service.runtime.private_conversations
        try:
            if kind == "focus_card":
                self.service.app.authorize(self.ctx, self.service.app.registry.get("focus_get"), (), self.uow, namespace="global")
                card = self.connection.execute("SELECT display_name,reference_json FROM focus_cards WHERE id=?", (identity,)).fetchone()
                if card is None:
                    return None
                title = card["display_name"] or (json.loads(card["reference_json"] or "{}").get("title")) or "Focus card"
                return {"type": "focus_card", "id": identity, "project_id": None, "title": title}
            source = {"type": kind, "id": identity, "project_id": project_id}
            from qorqut.inbox.thread_views import project
            _, source = threads.resolve(self.ctx, {"source": source}, self.uow, self.memo)
            shown = project(threads, self.ctx, source, self.uow)
            return {"type": kind, "id": identity, "project_id": project_id, "title": shown.get("label"),
                    **({"project": shown["project_slug"]} if shown.get("project_slug") else {})}
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            return None

    def entries(self, row):
        """The chat entries of one indexed position, read from the archive as exactly those bytes; ``None`` when it cannot be
        read now."""
        key = (row["agent_id"], row["provider"], row["conversation_id"])
        if key not in self.archives:
            self.archives[key] = self._archive(*key)
        opened = self.archives[key]
        if opened is None:
            return None
        archive, receipt = opened
        try:
            return ConversationReader._project(archive, receipt, row["provider"], row["conversation_id"], row["raw_offset"],
                                               row["raw_offset"] + row["raw_length"], bounded=True)
        except (CaptureError, ValueError) as error:
            self.gap(row["agent_id"], getattr(error, "code", "archive_unavailable"))
            return None

    def turn_text(self, row):
        """The exact text of one indexed turn, read from the archive at its recorded position."""
        entries = self.entries(row)
        if entries is None:
            return None
        for entry in entries:
            if entry.speaker == SPEAKER_USER and entry.offset == row["raw_offset"] and entry.key == row["identity_key"]:
                return entry.text
        self.gap(row["agent_id"], "turn_not_found")
        return None

    def reply_text(self, row):
        """The text of one chat reply, read from the archive at the position its completion recorded."""
        entries = self.entries(row)
        if entries is None:
            return None
        for entry in entries:
            if entry.speaker == SPEAKER_AGENT and entry.offset == row["raw_offset"] and entry.text:
                return entry.text
        self.gap(row["agent_id"], "reply_not_found")
        return None

    # ----- both sides, for the search --------------------------------------------------------------------------------

    def text(self, row):
        """The text of one row of the search, or ``None`` when there is none to read now. The archive is read once for it."""
        if row["channel"] != "chat":
            return row["body"]
        if row["item"] not in self.texts:
            self.texts[row["item"]] = (self.reply_text(row) if row.get("reply") else
                                       None if row["redacted"] else self.turn_text(row))
        return self.texts[row["item"]]

    def indexed(self, row, words):
        """The text of a row without opening the archive, where that settles the search: one already read, the whole of a
        short reply from its index entry, or a beginning that already holds every word. ``None`` when only the archive can
        tell."""
        if row["channel"] != "chat":
            return row["body"]
        text = self.texts.get(row["item"])
        if text is None and row["reply"] and (len(row["preview"]) < store.PREVIEW_CHARS or words.held(row["preview"])):
            text = row["preview"] or None
        return text

    def near(self, query, words, read):
        """The words of these messages spelled like the asked ones, each with the id and time of messages it stands in. A
        message the search would not return is not named, and neither is a word that stands only in such messages."""
        rows = {row["item"]: (row, text) for row, text in read}
        found = near_spellings(query, ((row["item"], text) for row, text in read))
        named = []
        for word in found["words"] if found else ():
            hits = [self.hit(*rows[identity], words) for identity in word["in"]]
            if any(hits):
                named.append({**word, "in": [{"id": hit["id"], "at": hit["at"]} for hit in hits if hit is not None]})
        return {**found, "words": named} if named else None

    def asked(self, row):
        """The owner's turn a chat reply came after in its conversation, or ``None``."""
        found = self.connection.execute(
            "SELECT 'chat:' || t.id AS item, t.occurred_at AS at, t.* FROM native_owner_turns t WHERE t.agent_id=? AND t.provider=? "
            "AND t.conversation_id=? AND t.archive_id=? AND t.raw_offset<? ORDER BY t.raw_offset DESC LIMIT 1",
            (row["agent_id"], row["provider"], row["conversation_id"], row["archive_id"], row["raw_offset"])).fetchone()
        return dict(found) if found else None

    def hit(self, row, text, words):
        """One search hit, or ``None`` when its place is not readable now. A reply that came after a possibly private input
        may repeat it, so it is not returned either."""
        base = {"id": row["item"], "at": row["at"], "channel": row["channel"]}
        found = {"excerpt": excerpt(text, words), "chars": len(text)}
        if row["channel"] == "chat":
            if not row["reply"]:
                return {**base, "by": self.side(row), "via": row["via"], "agent": self.agent(row["agent_id"]), **found}
            turn = self.asked(row)
            if turn is not None and turn["redacted"]:
                return None
            return {**base, "by": "ordubashy", "agent": self.agent(row["agent_id"]), **found}
        source = self.source(row["source_type"], row["source_id"], row["project_id"])
        if source is None:
            return None
        return {**base, "by": self.side(row), "source": source, **found}

    def reply(self, row, text_limit):
        """One chat reply in full with the owner message it came after, or ``None`` when it cannot be returned now."""
        turn = self.asked(row)
        if turn is not None and turn["redacted"]:
            return None
        text = self.reply_text(row)
        if text is None:
            return None
        after = None
        if turn is not None:
            asked = self.turn_text(turn)
            after = {"id": turn["item"], "at": turn["at"], "preview": None if asked is None else cut(asked)}
        return {"id": row["item"], "at": row["at"], "channel": "chat", "by": "ordubashy", "agent": self.agent(row["agent_id"]),
                **_text(text, text_limit), "redacted": False, "after": after}

    def _archive(self, agent_id, provider, conversation_id):
        chat = self.service.runtime.native_chat
        # A retired agent's conversations stay readable: the owner's words to it are still part of the period.
        profile = store.active_profile(self.connection, agent_id, any_status=True)
        capture = store.get_capture(self.connection, agent_id, provider, conversation_id)
        if profile is None or capture is None or not capture["receipt_id"]:
            self.gap(agent_id, "conversation_unavailable")
            return None
        try:
            archive = chat.indexer.archive(profile)
            return archive, archive.load_receipt(capture["receipt_id"])
        except (CaptureError, ValueError) as error:
            self.gap(agent_id, getattr(error, "code", "archive_unavailable"))
            return None

    def gap(self, agent_id, code):
        self.gaps.setdefault((agent_id, code), {"code": code, "agent": self.agent(agent_id)})

    # ----- what followed ---------------------------------------------------------------------------------------------

    def follow(self, items, until, limit=RECORDS_PER_ITEM):
        """Add ``followed_by`` to each item, with at most ``limit`` lines of each kind, and drop the private row it was built from."""
        spans, chats, matched, read_to = [], [], [], {}
        for item in items:
            row = item.pop("_row")
            if item["redacted"]:
                continue
            reply, actor, ends = getattr(self, "_after_" + item["channel"])(row)
            item["followed_by"] = {"reply": reply, "records": [], "outcomes": []}
            matched.append((item, ends or until))
            if actor is not None:
                spans.append((item, actor, row["at"], ends or until))
            if item["channel"] == "chat":
                chats.append(spans[-1])
            else:
                _add(item, "outcomes", self.linked(row, ends or until), limit)
        for name, among in (("records", spans), ("outcomes", chats)):
            found, read_to[name] = getattr(self, name)(among)
            for item, lines in found:
                _add(item, name, lines, limit)
        ended = min(filter(None, read_to.values()), default=None)
        for item, ends in matched:
            followed = item["followed_by"]
            if ended is not None and ended < ends:
                followed["note"] = SCAN_ENDED.format(ended)
            elif not (followed["reply"] or followed["records"] or followed["outcomes"]):
                followed["note"] = NOTHING_MATCHED

    def _after_chat(self, row):
        place = (row["agent_id"], row["provider"], row["conversation_id"], row["archive_id"], row["raw_offset"])
        reply = self.connection.execute(
            "SELECT completed_at,preview FROM native_replies WHERE agent_id=? AND provider=? AND conversation_id=? AND archive_id=? "
            "AND raw_offset>? AND (origin='user' OR user_work=1) ORDER BY raw_offset LIMIT 1", place).fetchone()
        following = self.connection.execute(
            "SELECT occurred_at FROM native_owner_turns WHERE agent_id=? AND provider=? AND conversation_id=? AND archive_id=? "
            "AND raw_offset>? ORDER BY raw_offset LIMIT 1", place).fetchone()
        return (_reply(reply["completed_at"], reply["preview"]) if reply else None, row["agent_id"],
                following["occurred_at"] if following else None)

    def _after_thread(self, row):
        reply = self.connection.execute(
            "SELECT created_at,summary,body FROM owner_conversation_messages WHERE conversation_id=? AND sequence>? "
            "AND author_role='coordinator' ORDER BY sequence LIMIT 1", (row["conversation_id"], row["sequence"])).fetchone()
        following = self.connection.execute(
            "SELECT created_at FROM owner_conversation_messages WHERE conversation_id=? AND sequence>? AND author_role='owner' "
            "ORDER BY sequence LIMIT 1", (row["conversation_id"], row["sequence"])).fetchone()
        return (_reply(reply["created_at"], reply["summary"] or reply["body"]) if reply else None, self.coordinator,
                following["created_at"] if following else None)

    def _after_note(self, row):
        kind, identity = row["item"].split(":", 1)[0], row["source_id"]
        if kind == "task-note":
            reply = self.connection.execute(
                "SELECT created_at,summary,body FROM thread_messages WHERE project_id IS ? AND item_type=? AND item_id=? "
                "AND kind='comment' AND created_at>? AND author_id IS NOT ? ORDER BY created_at LIMIT 1",
                (row["project_id"], row["source_type"], identity, row["at"], self.owner)).fetchone()
        else:
            table, column = ("signoff_notes", "signoff_id") if kind == "signoff-note" else ("focus_notes", "card_id")
            reply = self.connection.execute(
                f"SELECT created_at,summary,body FROM {table} WHERE {column}=? AND created_at>? AND created_by IS NOT ? "
                "ORDER BY sequence LIMIT 1", (identity, row["at"], self.owner)).fetchone()
        return (_reply(reply["created_at"], reply["summary"] or reply["body"]) if reply else None), None, None

    def records(self, spans):
        """For each ``(item, actor, from, to)``: the record changes that actor wrote in that span, oldest first. One bounded
        scan of the system lines serves the whole page; a line on a record the caller may not read is left out. With them, the
        time the scan ended at when the period holds more, else ``None``."""
        if not spans:
            return [], None
        lines, ended = _scanned(self.connection.execute(
            "SELECT project_id,item_type,item_id,body,recorder_id AS actor,created_at AS at FROM thread_messages WHERE kind='system' "
            "AND item_type IN ('task','table') AND recorder_id IN (SELECT value FROM json_each(?)) AND created_at>=? AND created_at<? "
            "ORDER BY created_at LIMIT ?", (*_covering(spans), RECORD_SCAN + 1)).fetchall())

        def shown(line):
            source = self.source(line["item_type"], line["item_id"], line["project_id"])
            return source and {"at": line["at"], "record": source, "change": cut(line["body"], 200)}
        return [(item, [line for line in map(shown, own) if line is not None]) for item, own in _spread(spans, lines)], ended

    @cached_property
    def cards(self):
        """The cards the caller may see; ``None`` when the caller's own Signoff read is refused."""
        try:
            return CardOutcomes(self.service.app, self.ctx, self.uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            return None

    def outcomes(self, spans):
        """For each ``(item, actor, from, to)``: the cards that actor raised and the Telegram messages it sent the owner in that
        span, oldest first, read in one scan as ``records`` is."""
        if not spans:
            return [], None
        actors, begins, ends = _covering(spans)
        rows = self.connection.execute(f"SELECT * FROM ({TELEGRAM}) WHERE actor IN (SELECT value FROM json_each(?)) AND at>=? AND at<? "
                                       "ORDER BY at LIMIT ?", (actors, begins, ends, RECORD_SCAN + 1)).fetchall() \
            if has_telegram(self.connection) else []
        if self.cards is not None:
            rows += self.cards.rows(
                "s.proposer_agent_id AS actor,s.created_at AS at,s.id AS id,s.superseded_by_id AS replaced,NULL AS result",
                "s.proposer_agent_id IN (SELECT value FROM json_each(?)) AND s.created_at>=? AND s.created_at<?",
                (actors, begins, ends), "ORDER BY s.created_at LIMIT ?", (RECORD_SCAN + 1,))
        lines, ended = _scanned(sorted(rows, key=lambda row: row["at"]))
        return [(item, self.outcome_lines(own)) for item, own in _spread(spans, lines)], ended

    def outcome_lines(self, rows):
        """What builds the line of each of these cards and messages, once each: a card that was replaced counts as the one that
        replaced it. Only the lines an answer shows are built."""
        found = {}
        for row in rows:
            card = self.cards.card(row["id"]) if row["replaced"] else None
            found.setdefault(card["id"] if card else row["id"], row)
        return [partial(self.outcome, identity, row) for identity, row in found.items()]

    def outcome(self, identity, row):
        if row["result"] is None:
            card = self.cards.card(identity)
            done = {"done_at": card["done_at"]} if card["state"] in TRIED_STATES else {}
            return {"at": row["at"], **self.cards.line(card), **done}
        said = f", “{cut(row['body'], 80)}”" if row["body"] else ""
        return {"at": row["at"], "id": identity, "operation": "telegram_send", "about": "to the owner" + said, "result": row["result"]}

    def linked(self, row, until):
        """What became of the cards tied to a private thread or a note, oldest first: on a card, that card if anything happened
        to it since; on another record, the cards raised from it before ``until``."""
        if self.cards is None:
            return []
        kind = {"focus_card": "reference"}.get(row["source_type"], row["source_type"])
        columns = "s.created_at AS at,s.id AS id,s.superseded_by_id AS replaced,NULL AS result"
        if kind == "signoff":
            return self.outcome_lines(self.cards.rows(columns, "s.id=? AND s.updated_at>=?", (row["source_id"], row["at"])))
        return self.outcome_lines(self.cards.rows(
            columns, "s.created_at>=? AND s.created_at<? AND s.id IN (SELECT signoff_id FROM signoff_source_links "
            "WHERE source_type=? AND source_id=? AND source_project_id IS ?)",
            (row["at"], until, kind, row["source_id"], row["project_id"]), "ORDER BY s.created_at"))


def _to_sessions(rows):
    """What a read says of the messages it left out because they are not the owner's, and how to read them."""
    return {"why": "to_sessions", "matches": len(rows), "with": {"agent_id": "the session's id"}}


def _text(text, limit):
    return {"text": text[:limit], "chars": len(text), "truncated": len(text) > limit}


def _reply(at, text):
    return {"at": at, "preview": cut(text)}


def _add(item, name, lines, limit):
    """The first ``limit`` lines of ``name`` in the item's ``followed_by``, and how many more there are."""
    item["followed_by"][name] = [line() if callable(line) else line for line in lines[:limit]]
    if len(lines) > limit:
        item["followed_by"]["more_" + name] = len(lines) - limit


def _covering(spans):
    """``(actors as JSON, earliest begin, latest end)`` of these spans."""
    return json.dumps(sorted({span[1] for span in spans})), min(span[2] for span in spans), max(span[3] for span in spans)


def _scanned(rows):
    """The rows one scan covers and, when there were more, the time from which they were left out."""
    if len(rows) <= RECORD_SCAN:
        return rows, None
    ended = rows[RECORD_SCAN]["at"]
    return [row for row in rows if row["at"] < ended], ended


def _spread(spans, rows):
    """``(item, its actor's rows within its span)`` for each span."""
    return [(item, [row for row in rows if row["actor"] == actor and begins <= row["at"] < ends]) for item, actor, begins, ends in spans]


def _merge_broadcasts(items):
    """One broadcast reaches every agent as its own turn; list it once, with everyone it was typed to."""
    merged, seen = [], {}
    for item in items:
        key = (item["text"], item["at"][:16]) if item["channel"] == "chat" and item.get("via") == "broadcast" else None
        if key is not None and key in seen:
            seen[key].setdefault("also_to", []).append(item["agent"])
            continue
        if key is not None:
            seen[key] = item
        merged.append(item)
    return merged


def _filters(args):
    """What must stay the same between the pages of one read."""
    kept = {name: args[name] for name in ("channels", "agent_id", "hours", "days", "since", "until") if name in args}
    return hashlib.sha256(json.dumps(kept, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _encode(value):
    return base64.urlsafe_b64encode(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).decode("ascii")


def _decode(cursor):
    try:
        value = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        if (set(value) != {"since", "until", "after", "filters"} or not isinstance(value["after"], list) or len(value["after"]) != 2
                or not all(isinstance(part, str) for part in (value["since"], value["until"], value["filters"], *value["after"]))):
            raise ValueError("cursor")
        return value
    except (ValueError, TypeError, AttributeError):
        raise DomainError("validation_error", "Invalid conversation history cursor") from None
