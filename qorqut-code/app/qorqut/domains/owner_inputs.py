"""The conversation between the owner and Ordubashy, read only. The text of a chat turn or reply is read from the transcript
archive at its indexed position for each answer and is stored nowhere else; threads and notes are in the database. A chat
message the service typed there for Ordubashy, a schedule or itself is not the owner's: it is listed only for the agent it was
sent to."""
from __future__ import annotations

import base64
import hashlib
from itertools import islice
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import cached_property, partial
from time import monotonic

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.near_spelling import near_spellings
from qorqut_operations.passages import excerpt, position

from qorqut.agents.global_scope import active_global
from qorqut.agents.roles import WORKER_ROLES
from qorqut.domains.card_outcomes import TRIED_STATES, CardOutcomes
from qorqut.inbox import thread_views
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
# A page of the list ends before its messages take more than this as JSON: the transport would cut some that the cursor passes.
PAGE_CHARACTERS = 36_000
RECORDS_PER_ITEM = 5
# The most rows one scan of what followed reads.
RECORD_SCAN = 2000
NOTHING_MATCHED = ("Nothing was matched by time and place. That does not show that nothing followed: look for the person or the "
                   "subject in work_review_get (carried_out), the Signoffs and the Task.")
NOT_LOOKED_UP = "A possibly private message: what followed it was not looked up."
SCAN_ENDED = ("More was recorded than one read covers: what followed after {} was not read. conversation_history_get(id) reads what "
              "followed this message alone.")
SEARCH_DAYS = 4
SEARCH_LIMIT = 10
SEARCH_MAX = 50
# The newest messages one search reads; a fuller period is searched from ``searched_from`` on.
SEARCH_SCAN = 6000
# How far back a search that found nothing looks for what its own arguments left out, and how long it may read the archive
# for each of them.
LOOK_DAYS = 30
LOOK_SECONDS = 2
MAX_WORDS = 12
EXCERPT = 240
START = ("", "")
MANAGER_WORDS = Sessions.wording("").strip()  # how a later message of a session's manager begins
SESSIONS_NAMED = 5  # the sessions a search names whose messages it left out
MINUTE = re.compile(r".*T\d\d:\d\d(Z|[+-]\d\d:\d\d)")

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

# A message leaves in one or more parts and is sent when all of them are.
TELEGRAM = """
SELECT m.agent_id AS actor, m.occurred_at AS at, m.id AS id, NULL AS replaced,
       CASE WHEN m.sensitive OR m.body_redacted THEN NULL ELSE m.body END AS body,
       (SELECT CASE WHEN sum(o.state='sent')=count(*) THEN 'sent' WHEN sum(o.state IN ('failed','cancelled'))>0 THEN 'failed'
               WHEN sum(o.state='uncertain')>0 THEN 'uncertain' ELSE 'queued' END
          FROM telegram_outbox o WHERE o.message_id=m.id) AS result
  FROM telegram_messages m WHERE m.direction='outbound' AND m.purpose IN ('reply','blocking_input','update')"""
# The owner's own notes: one an agent recorded for the owner is that agent's account.
_NOTES = """
SELECT 'task-note:' || m.id AS item, m.created_at AS at, m.body AS body, m.item_type AS source_type, m.item_id AS source_id,
       m.project_id AS project_id
  FROM thread_messages m WHERE m.kind='comment' AND m.author_id=:owner AND m.recorder_id=:owner AND m.item_type IN ('task','table')
UNION ALL
SELECT 'signoff-note:' || n.id, n.created_at, n.body, 'signoff', n.signoff_id, s.review_project_id
  FROM signoff_notes n JOIN signoffs s ON s.id=n.signoff_id WHERE n.created_by=:owner
UNION ALL
SELECT 'focus-note:' || n.id, n.created_at, n.body, 'focus_card', n.card_id, NULL FROM focus_notes n WHERE n.created_by=:owner
"""
_THREADS = ("SELECT 'thread:' || m.id AS item, m.created_at AS at, m.body AS body, m.sequence AS sequence, c.id AS conversation_id, "
            "c.source_type AS source_type, c.source_id AS source_id, c.project_id AS project_id, m.author_role AS author_role "
            "FROM owner_conversation_messages m JOIN owner_conversations c ON c.id=m.conversation_id WHERE c.peer_agent_id IS NULL")
# The owner's messages by channel.
ROWS = {"chat": "SELECT 'chat:' || t.id AS item, t.occurred_at AS at, t.* FROM native_owner_turns t",
        "thread": _THREADS + " AND m.author_role='owner'", "note": _NOTES}
# Both sides, for a search; ``reply`` is Ordubashy's side of the chat channel.
SEARCH_ROWS = {**ROWS, "thread": _THREADS, "reply": "SELECT 'reply:' || r.id AS item, r.completed_at AS at, r.* FROM native_replies r "
                                                    "WHERE r.agent_id=:coordinator"}
# A message to an agent's inbox. It is read by its ID only: the lists have the chat turn that also typed it.
MESSAGE_ROWS = ("SELECT 'message:' || id AS item, created_at AS at, body, current_recipient_id AS agent_id "
                "FROM agent_messages WHERE sender_id=:owner AND current_sender_id=:owner")
# ``by``: what narrows each kind of row to that side; a kind the side never writes is not read.
SIDE_ROWS = {"owner": {"chat": "", "thread": " AND author_role='owner'", "note": ""},
             "ordubashy": {"chat": "", "reply": "", "thread": " AND author_role<>'owner'"}}
# The channel by the prefix of an item id.
CHANNEL_OF = {**{name: name for name in ("chat", "message", "reply", "thread")},
              **dict.fromkeys(("task-note", "signoff-note", "focus-note"), "note")}


def channel_of(identity):
    return CHANNEL_OF.get(identity.partition(":")[0])


def reads_own_messages(connection, agent_id) -> bool:
    """Whether this agent is a worker, which reads by ID only what the owner wrote in its own chat."""
    profile = active_global(connection, agent_id)
    return profile is not None and profile["role"]["id"] in WORKER_ROLES


def has_telegram(connection):
    """Whether the Telegram extension's tables are installed."""
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_messages'").fetchone())


def stamp(moment: datetime) -> str:
    """The stored text form of a time: UTC with microseconds and ``Z``."""
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def moment(text: str, name: str) -> datetime:
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise DomainError("validation_error", f"{name} must be an ISO-8601 timestamp") from None
    if value.tzinfo is None:
        raise DomainError("validation_error", f"{name} must carry a UTC offset")
    return value


def cut(text: str | None, limit: int = 180) -> str:
    return " ".join((text or "").split())[:limit]


class Words:
    def __init__(self, query):
        self.all = tuple(dict.fromkeys(word.casefold() for word in re.findall(r"\w+", query)))
        if not self.all:
            raise DomainError("validation_error", "query needs at least one word")
        if len(self.all) > MAX_WORDS:
            raise DomainError("validation_error", f"query has more than {MAX_WORDS} words: give the few words that must appear")

    def held(self, text) -> bool:
        """Whether the text holds every word."""
        folded = (text or "").casefold()
        return all(position(folded, word) >= 0 for word in self.all)


def _channels(args):
    return [name for name in CHANNELS if name in args.get("channels", CHANNELS)]


class OwnerInputs:
    def __init__(self, runtime, *, clock=utc_clock):
        self.runtime, self.app, self.clock = runtime, runtime.application, clock

    def register(self):
        def whole(maximum, **more):
            return {"type": "integer", "minimum": 1, "maximum": maximum, **more}

        fields = {
            "query": {"type": "string", "minLength": 1, "maxLength": 200,
                      "description": "The few words that must all appear, in any order. Not a sentence. Leave out to list instead."},
            "hours": whole(MAX_HOURS), "days": whole(MAX_HOURS // 24), "since": TIME, "until": TIME,
            "by": {"enum": list(SIDE_ROWS), "description": "With query only: search what this side wrote. Leave out for both sides."},
            "last_n": whole(PAGE_LIMIT),
            "channels": {"type": "array", "items": {"enum": list(CHANNELS)}, "minItems": 1, "uniqueItems": True}, "agent_id": UUID,
            "limit": whole(PAGE_LIMIT, description="Without query: messages per page, 50 by default. With query: 10 by default, 50 at most."),
            "text_limit": {"type": "integer", "minimum": 200, "maximum": 20_000}, "cursor": {"type": "string", "maxLength": 2000}}
        for name, takes, required, description, read in (
                ("conversation_history_search", fields, (), SEARCH_DESCRIPTION, self.list),
                ("conversation_history_get", {"id": {"type": "string", "minLength": 6, "maxLength": 200}}, ("id",), GET_DESCRIPTION, self.get)):
            self.runtime.registry.register(OperationDescriptor(
                name, schema({"scope": {"const": "global"}, **takes}, required), description=description, read=read,
                scope_kinds=frozenset({"global"}), global_capability="read_global_context", effect_kind="read",
                supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}), resolve_namespace=lambda ctx, args: "global"))
        self.runtime.owner_inputs = self
        return self

    def caller(self, ctx, uow, *, any_agent=False):
        """The ``_Reading`` of the owner or the coordinator; with ``any_agent`` of any agent."""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        owner, coordinator = installation_owner(uow), configured_ordubashy(uow)
        allowed = {"human": ctx.principal_id == owner,
                   "agent": any_agent or coordinator and ctx.principal_id == coordinator}.get(ctx.principal_kind)
        if not owner or not allowed:
            raise DomainError("forbidden", "The conversation with the owner is read by the owner or Ordubashy")
        return _Reading(self, ctx, uow, owner, coordinator)

    def list(self, ctx, args, options, uow):
        reading = self.caller(ctx, uow)
        if "query" in args:
            return self.search(reading, args)
        if "by" in args:
            raise DomainError("validation_error", "by belongs to a search. Without query, the owner's messages are listed")
        window, channels, newest = self.window(args), _channels(args), "last_n" in args
        limit = args.get("last_n") or args.get("limit", DEFAULT_LIMIT)
        rows = reading.rows(channels, window, limit + 1, args.get("agent_id"), newest=newest)
        more = len(rows) > limit
        rows = rows[-limit:] if newest else rows[:limit]
        if more and newest:
            window = {**window, "since": rows[0]["at"]}  # the newest N reach back to here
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
        unread = consumed is not None and (consumed is not rows[-1] or more and not newest)
        cursor = None
        if unread:
            cursor = base64.urlsafe_b64encode(_json({
                **window, "after": [consumed["at"], consumed["item"]], "filters": _filters(args)})).decode("ascii")
        others = [row for row in reading.others.values()
                  if row["at"] >= window["since"] and (not unread or _place(row) <= _place(consumed))]
        covered, gaps = self.coverage(reading, channels, window)
        return {"since": window["since"], "until": window["until"], "channels": channels, "items": items,
                "nothing_matched": sum(item["followed_by"].get("note") == NOTHING_MATCHED for item in items),
                **({"left_out": [_to_sessions(others)]} if others else {}),
                "chat_covered_from": covered, "gaps": gaps, "next_cursor": cursor}

    @staticmethod
    def coverage(reading, channels, window):
        """``(when indexing of the owner's chat began, what could not be read)``."""
        covered, = reading.connection.execute("SELECT min(indexed_at) FROM native_owner_turns").fetchone()
        gaps = list(reading.gaps.values())
        if "chat" in channels and (covered is None or window["since"] < covered):
            gaps.append({"code": "chat_not_indexed_before", "at": covered,
                         "message": "The owner's chat messages written before chat indexing began are not read."})
        return covered, gaps

    def search(self, reading, args):
        for name in ("last_n", "cursor"):
            if name in args:
                raise DomainError("validation_error", f"{name} belongs to the list. With query, give days, hours or since/until")
        words = Words(args["query"])
        if args.get("limit", SEARCH_LIMIT) > SEARCH_MAX:
            raise DomainError("validation_error", f"With query, limit is at most {SEARCH_MAX}")
        window, channels, unfound = self.window(args), _channels(args), {}
        items, more, searched_from, read = self.find(reading, args, window, words)
        # A search without agent_id leaves out what was sent to sessions; it counts those of them that hold the words.
        reached = items[-1]["at"] if more else searched_from
        others = [row for row in reading.others.values() if row["at"] >= reached and words.held(reading.text(row))]
        if not items:
            searched_from, unfound = self.unfound(reading, args, window, words, searched_from, read)
        if others:
            agents = list(dict.fromkeys(row["agent_id"] for row in sorted(others, key=lambda row: row["at"], reverse=True)))
            unfound["left_out"] = [{**_to_sessions(others), "agent_ids": agents[:SESSIONS_NAMED]}, *unfound.get("left_out", ())]
        covered, gaps = self.coverage(reading, channels, window)
        return {"query": args["query"], "words": list(words.all), "by": args.get("by", "both"), "since": window["since"],
                "until": window["until"], "channels": channels, "order": "newest_first", "items": items, "more": more,
                "searched_from": searched_from, "chat_covered_from": covered, "gaps": gaps, **unfound}

    def find(self, reading, args, window, words, *, scan=SEARCH_SCAN, deadline=None):
        """``(items, more, searched_from, read)``, newest first; ``read`` has the ``(row, text)`` pairs read. With a ``deadline``
        the archive is opened only for what the index cannot settle and, past it, not at all: the search then ends at its
        first hit."""
        limit = args.get("limit", SEARCH_LIMIT)
        rows = reading.rows(_channels(args), window, scan + 1, args.get("agent_id"), newest=True, both=True, by=args.get("by"))
        searched_from, reached = window["since"], window["until"]
        if len(rows) > scan:
            rows = rows[-scan:]
            searched_from = rows[0]["at"]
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
            if row.get("via") == "broadcast" and not row["reply"]:  # a turn in every agent's chat, but one hit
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
        """``(searched_from, {left_out, near_spellings})`` of a search that found nothing: what each of its own arguments kept
        out, counted by the very search that ``with`` gives, and words spelled like the asked ones in what it read."""
        left_out, asked = [], {name: value for name, value in args.items() if name not in ("hours", "days")}

        def look(why, wider, period, **bounds):
            items, more, reached, seen = self.find(reading, wider, period, words, deadline=monotonic() + LOOK_SECONDS, **bounds)
            if items:
                left_out.append({"why": why, "matches": len(items), **({"more": True} if more else {}), "with": wider})
            return items, reached, seen

        for name, why in (("by", "other_side"), ("channels", "other_channels"), ("agent_id", "other_agents")):
            if name in args:
                wider = {**asked, "since": window["since"]}
                del wider[name]
                look(why, wider, window)
        back = stamp(moment(window["until"], "until") - timedelta(days=LOOK_DAYS))
        if back < window["since"] == searched_from and len(read) < SEARCH_SCAN:
            period = {"since": back, "until": window["since"]}
            older = {**asked, **period}
            found, reached, seen = look("older", older, {**window, **period}, scan=SEARCH_SCAN - len(read))
            read = read + seen
            if not found:
                searched_from = reached
            elif len(found) < args.get("limit", SEARCH_LIMIT):
                older["since"] = found[-1]["at"]  # already in ``left_out``: its call need not read further back
        near = reading.near(args["query"], words, read)
        return searched_from, {name: value for name, value in (("left_out", left_out), ("near_spellings", near)) if value}

    @staticmethod
    def _unreadable(reading):
        return DomainError("operation_unavailable", "The text of this message cannot be read from the archive now",
                           details={"gaps": list(reading.gaps.values())})

    def own(self, reading, identity):
        """One message to the calling worker in its own chat. Any other id gets one refusal, whether it exists or not."""
        row = reading.row(ROWS["chat"], identity, " AND agent_id=:agent", agent=reading.ctx.principal_id)
        if row is None:
            raise DomainError("forbidden", "You may read here only the messages sent to you in your own chat")
        item = reading.item({**row, "channel": "chat"}, FULL_TEXT_LIMIT)
        if item is None:
            raise self._unreadable(reading)
        return {key: item[key] for key in ("id", "at", "channel", "by", "text", "chars", "truncated", "redacted")}

    def get(self, ctx, args, options, uow):
        if ctx.principal_kind == "agent" and reads_own_messages(uow.connection, ctx.principal_id):
            reading = self.caller(ctx, uow, any_agent=True)
            if reading.ctx.principal_id != reading.coordinator:
                return {"item": self.own(reading, args["id"])}
        reading, channel = self.caller(ctx, uow), channel_of(args["id"])
        if channel is None:
            raise DomainError("validation_error", "id must be an item id that conversation_history_search returned")
        reply, item = channel == "reply", None
        row = reading.row({**SEARCH_ROWS, "message": MESSAGE_ROWS}[channel], args["id"])
        if row is not None:
            row.update(channel="chat" if reply else channel, reply=reply)
            item = (reading.reply if reply else reading.item)(row, FULL_TEXT_LIMIT)
        if item is None:
            raise self._unreadable(reading) if reading.gaps else _not_readable()
        if channel == "chat" or item["by"] == "owner" and channel != "message":
            reading.follow([item], stamp(self.clock()), PAGE_LIMIT)
        else:
            item.pop("_row", None)
        return {"item": item}

    def named(self, ctx, kind, source_id, uow):
        """Where and when the owner wrote a message, for the coordinator's own record of it; never its text."""
        reading, row = self._named(ctx, kind, source_id, uow)
        return {"at": row["at"], "owner": reading.owner, **{name: row.get(name) for name in ("project_id", "agent_id", "conversation_id")}}

    def said(self, ctx, kind, source_id, uow):
        """The text of the message ``named`` finds, or None when it cannot be read now."""
        reading, row = self._named(ctx, kind, source_id, uow)
        item = reading.item({**row, "channel": "message"} if channel_of(source_id) == "message" else row, FULL_TEXT_LIMIT)
        return item and item["text"]

    def _named(self, ctx, kind, source_id, uow):
        reading, channel = self.caller(ctx, uow), kind.removeprefix("owner_")
        direct = channel == "chat" and channel_of(source_id) == "message"
        row = reading.row(MESSAGE_ROWS if direct else ROWS[channel], source_id)
        row = row and {**row, "channel": channel}
        if row is None or (row.get("redacted") or "via" in row and reading.sender(row) if channel == "chat"
                           else reading.source(row["source_type"], row["source_id"], row["project_id"]) is None):
            raise _not_readable()
        return reading, row

    def addressed(self, ctx, uow, *, since, until, ids=(), limit=PAGE_LIMIT):
        """The messages to the calling agent (for the owner, to the coordinator), oldest first: the newest ``limit`` of each
        channel in ``[since, until)`` and those of ``ids`` whenever written. ``by`` says who wrote each: what a session's
        manager or a schedule sent it is here with the owner's. One that cannot be read has ``text`` None."""
        reading, agent, sources = self._addressee(ctx, uow)
        window = {"since": since, "until": until, "after": START}
        rows = {row["item"]: row for channel, chat_of in sources.items()
                for row in reading.rows([channel], window, limit, chat_of, newest=True)}
        for identity in ids:
            channel = channel_of(identity)
            if identity not in rows and channel in sources:
                own = " AND agent_id=:agent" if channel == "chat" and agent != reading.coordinator else ""
                row = reading.row(ROWS[channel], identity, own, agent=agent)
                if row is not None:
                    rows[identity] = {**row, "channel": channel}
        return [reading.message(row) for row in sorted(rows.values(), key=_place)]

    def unlisted(self, ctx, uow, *, since, until, listed):
        """``{channel, count, first, last}`` of the messages of ``addressed`` in that time that ``listed`` does not name."""
        reading, _, sources = self._addressee(ctx, uow)
        found = []
        for channel, chat_of in sources.items():
            own = " AND agent_id=:agent" if chat_of else ""
            row, = reading.select(
                ROWS[channel], f"at>=:since AND at<:until AND item NOT IN (SELECT value FROM json_each(:listed)){own}",
                "count(*) AS count, min(at) AS first, max(at) AS last", since=since, until=until, listed=json.dumps(list(listed)),
                agent=chat_of)
            if row["count"]:
                found.append({"channel": channel, **row})
        return found

    def _addressee(self, ctx, uow):
        """``(reading, agent, {channel: whose chat})``: the channels in which the owner writes to the caller."""
        reading = self.caller(ctx, uow, any_agent=True)
        agent = reading.ctx.principal_id if reading.ctx.principal_kind == "agent" else reading.coordinator
        return reading, agent, {"chat": agent, **({"thread": None, "note": None} if agent == reading.coordinator else {})}

    def window(self, args):
        """``{since, until, after}``. A cursor carries the period of its first page, so that hours do not slide between pages."""
        if "cursor" in args:
            if "last_n" in args:
                raise DomainError("validation_error", "Give next_cursor without last_n")
            value = _decode(args["cursor"])
            if value.pop("filters") != _filters(args):
                raise DomainError("validation_error", "The cursor belongs to a read with other arguments")
            return {"since": value["since"], "until": value["until"], "after": tuple(value["after"])}
        if len({"hours", "days", "since"} & args.keys()) > 1:
            raise DomainError("validation_error", "Give one of hours, days or since")
        until = asked = moment(args["until"], "until") if "until" in args else self.clock()
        if MINUTE.fullmatch(args.get("until", "")):
            until += timedelta(minutes=1)  # agents are shown times to the minute; one given back skips no message of it
        if "since" in args:
            since = moment(args["since"], "since")
        elif "last_n" in args and not {"hours", "days"} & args.keys():
            since = datetime(1970, 1, 1, tzinfo=timezone.utc)
        else:
            default = {"days": SEARCH_DAYS} if "query" in args else {"hours": DEFAULT_HOURS}
            since = asked - timedelta(**({name: args[name] for name in ("hours", "days") if name in args} or default))
        if since >= until:
            raise DomainError("validation_error", "since must be earlier than until")
        return {"since": stamp(since), "until": stamp(until), "after": START}


def _not_readable():
    return DomainError("not_found", "This message does not exist or is not readable now")


class _Reading:
    """One answer: its caller and the places, agents, archives and texts already read for it."""

    def __init__(self, service, ctx, uow, owner, coordinator):
        self.service, self.ctx, self.uow, self.owner, self.coordinator = service, ctx, uow, owner, coordinator
        self.connection = uow.connection
        self.sources, self.agents, self.archives, self.gaps, self.memo, self.texts, self.senders = {}, {}, {}, {}, {}, {}, {}
        self.others = {}        # the chat messages ``rows`` left out because the owner did not write them, by item

    def select(self, source, where, columns="*", **values):
        return [dict(row) for row in self.connection.execute(
            f"SELECT {columns} FROM ({source}) WHERE {where}", {"owner": self.owner, "coordinator": self.coordinator, **values})]

    def row(self, source, identity, where="", **values):
        rows = self.select(source, "item=:item" + where, item=identity, **values)
        return rows[0] if len(rows) == 1 else None

    def _first(self, sql, *values):
        return self.connection.execute(sql + " LIMIT 1", values).fetchone()

    def rows(self, channels, window, limit, agent_id, *, newest, both=False, by=None):
        """The first ``limit`` rows of the period after its ``after``, or the last with ``newest``; oldest first either way.
        ``both`` adds Ordubashy's side, ``by`` keeps one of the two. An ``agent_id`` leaves only that agent's chat; without it,
        a chat message the owner did not write is left out too."""
        found, sides = [], SIDE_ROWS.get(by)
        for channel in channels:
            if agent_id is not None and channel != "chat":
                continue
            where = "at>=:since AND at<:until AND (at,item)>(:after_at,:after_item)" + (" AND agent_id=:agent" if agent_id is not None else "")
            order = "at DESC,item DESC" if newest else "at,item"
            for name in ("chat", "reply") if both and channel == "chat" else (channel,):
                if sides is None or name in sides:
                    read = ({**dict(row), "channel": channel, "reply": name == "reply"} for row in self.connection.execute(
                        f"SELECT * FROM ({(SEARCH_ROWS if both else ROWS)[name]}) WHERE {where}{sides[name] if sides else ''} "
                        f"ORDER BY {order}", {"owner": self.owner, "coordinator": self.coordinator, "since": window["since"],
                                              "until": window["until"], "after_at": window["after"][0],
                                              "after_item": window["after"][1], "agent": agent_id}))
                    found += islice((row for row in read if name != "chat" or self.wanted(row, agent_id, by)), limit)
        found.sort(key=_place)
        return found[-limit:] if newest else found[:limit]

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
        or ``service`` (its line that starts an agent's work). None for the owner, and whenever nothing shows otherwise."""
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
        return self._first("SELECT 1 FROM native_owner_turns WHERE agent_id=? AND (occurred_at,id)<(?,?)",
                           row["agent_id"], row["at"], row["id"]) is None

    def side(self, row):
        """Who wrote a row. The thread table names Ordubashy ``coordinator``; a chat message may also be a ``schedule``'s or
        the ``service``'s."""
        if row["channel"] == "chat":
            return "ordubashy" if row.get("reply") else self.sender(row) or "owner"
        return "ordubashy" if (row.get("author_role") or "owner") != "owner" else "owner"

    def _where(self, row):
        """The place of a thread message or note, or None when the caller may not read it now."""
        return self.source(row["source_type"], row["source_id"], row["project_id"])

    def item(self, row, text_limit):
        """The public item, with the private ``_row`` that ``follow`` takes off; None when it cannot be read now."""
        channel, redacted, text = row["channel"], False, row.get("body")
        item = {"id": row["item"], "at": row["at"], "channel": channel, "by": self.side(row)}
        if channel in ("chat", "message"):
            if channel == "chat":
                item["via"], redacted = row["via"], bool(row["redacted"])
                item["agent"] = self.agent(row["agent_id"])
                text = None if redacted else self.text(row)
            else:
                item["agent"] = self.agent(row["agent_id"])
        else:
            item["source"] = self._where(row)
            if item["source"] is None:
                return None
        if redacted:
            return {**item, "text": None, "chars": None, "truncated": False, "redacted": True,
                    "followed_by": {"reply": None, "records": [], "outcomes": [], "note": NOT_LOOKED_UP}, "_row": row}
        return None if text is None else {**item, **_text(text, text_limit), "redacted": False, "_row": row}

    def message(self, row):
        """One row as a compaction handoff lists it: who wrote it, where, and its whole text."""
        item = self.item(row, FULL_TEXT_LIMIT) or {}
        place = item.get("source")
        return {"id": row["item"], "at": row["at"], "channel": row["channel"], "by": self.side(row),
                "place": place and {key: place[key] for key in ("type", "id", "project_id", "title")},
                "text": item.get("text"), "redacted": item.get("redacted", False)}

    def agent(self, agent_id):
        if agent_id not in self.agents:
            found = store.agent_identity(self.connection, agent_id) or {"agent_id": agent_id, "display_name": None}
            role = found.get("role")
            self.agents[agent_id] = {"id": found["agent_id"], "name": found["display_name"], **({"role": role["id"]} if role else {})}
        return self.agents[agent_id]

    def source(self, kind, identity, project_id):
        """A thread's or note's record as the caller's own read of it shows it; None when that is refused or it is gone."""
        key = kind, identity, project_id
        if key not in self.sources:
            try:
                self.sources[key] = (self._focus_card(identity) if kind == "focus_card"
                                     else self._record({"type": kind, "id": identity, "project_id": project_id}))
            except DomainError as error:
                if error.code not in UNAVAILABLE:
                    raise
                self.sources[key] = None
        return self.sources[key]

    def _focus_card(self, identity):
        app = self.service.app
        app.authorize(self.ctx, app.registry.get("focus_get"), (), self.uow, namespace="global")
        card = self._first("SELECT display_name,reference_json FROM focus_cards WHERE id=?", identity)
        return card and {"type": "focus_card", "id": identity, "project_id": None, "title": card["display_name"] or json.loads(
            card["reference_json"] or "{}").get("title") or "Focus card"}

    def _record(self, place):
        threads = self.service.runtime.private_conversations
        _, source = threads.resolve(self.ctx, {"source": dict(place)}, self.uow, self.memo)
        shown = thread_views.project(threads, self.ctx, source, self.uow)
        slug = shown.get("project_slug")
        return {**place, "title": shown.get("label"), **({"project": slug} if slug else {})}

    def entries(self, row):
        """The chat entries at one indexed position of the archive, or None when it cannot be read now."""
        key = row["agent_id"], row["provider"], row["conversation_id"]
        if key not in self.archives:
            self.archives[key] = self._archived(row["agent_id"], self._archive, *key)
        begin = row["raw_offset"]
        return self.archives[key] and self._archived(
            row["agent_id"], partial(ConversationReader._project, bounded=True), *self.archives[key], *key[1:], begin,
            begin + row["raw_length"])

    def _archived(self, agent_id, read, *args):
        """What ``read`` returns; a failure of the archive is a gap of the answer and gives None."""
        try:
            return read(*args)
        except (CaptureError, ValueError) as error:
            self.gap(agent_id, getattr(error, "code", "archive_unavailable"))
            return None

    def _archive(self, agent_id, provider, conversation_id):
        """``(archive, receipt)``. A retired agent's conversations stay readable."""
        chat = getattr(self.service.runtime, "native_chat", None)
        profile = store.active_profile(self.connection, agent_id, any_status=True)
        capture = store.get_capture(self.connection, agent_id, provider, conversation_id)
        if chat is None or profile is None or capture is None or not capture["receipt_id"]:
            self.gap(agent_id, "conversation_unavailable")
            return None
        archive = chat.indexer.archive(profile)
        return archive, archive.load_receipt(capture["receipt_id"])

    def _said(self, row, wanted, code):
        entries = self.entries(row)
        for entry in entries or ():
            if entry.offset == row["raw_offset"] and wanted(entry):
                return entry.text
        if entries is not None:
            self.gap(row["agent_id"], code)
        return None

    def turn_text(self, row):
        return self._said(row, lambda entry: entry.speaker == SPEAKER_USER and entry.key == row["identity_key"], "turn_not_found")

    def reply_text(self, row):
        return self._said(row, lambda entry: entry.speaker == SPEAKER_AGENT and entry.text, "reply_not_found")

    def text(self, row):
        """The text of a row of a search, or None when there is none to read now."""
        if row["channel"] != "chat":
            return row["body"]
        if row["item"] not in self.texts:
            self.texts[row["item"]] = self.reply_text(row) if row.get("reply") else None if row["redacted"] else self.turn_text(row)
        return self.texts[row["item"]]

    def indexed(self, row, words):
        """The text where that settles the search without the archive: one already read, or the index entry of a reply when it
        is the whole of it or already holds every word."""
        if row["channel"] != "chat":
            return row["body"]
        text = self.texts.get(row["item"])
        if text is None and row["reply"] and (len(row["preview"]) < store.PREVIEW_CHARS or words.held(row["preview"])):
            return row["preview"] or None
        return text

    def near(self, query, words, read):
        """The words of the ``read`` messages spelled like the asked ones, without the messages the search would not return."""
        rows, named = {row["item"]: (row, text) for row, text in read}, []
        found = near_spellings(query, ((row["item"], text) for row, text in read))
        for word in found["words"] if found else ():
            hits = [hit for identity in word["in"] if (hit := self.hit(*rows[identity], words))]
            if hits:
                named.append({**word, "in": [{"id": hit["id"], "at": hit["at"]} for hit in hits]})
        return {**found, "words": named} if named else None

    def _beside(self, table, columns, row, test, *values):
        """The nearest row of the same archived conversation before or after this one, as ``test`` says."""
        place = [row[name] for name in ("agent_id", "provider", "conversation_id", "archive_id", "raw_offset")]
        return self._first(f"SELECT {columns} FROM {table} t WHERE agent_id=? AND provider=? AND conversation_id=? AND archive_id=? "
                           f"AND raw_offset{test}", *place)

    def asked(self, row):
        """The owner's turn a chat reply came after in its conversation, or None."""
        turn = self._beside("native_owner_turns", "'chat:' || t.id AS item, t.occurred_at AS at, t.*", row, "<? ORDER BY raw_offset DESC")
        return dict(turn) if turn else None

    def hit(self, row, text, words):
        """One search hit, or None when its place is not readable. A reply to a possibly private input may repeat it, so it is
        left out too."""
        hit = {"id": row["item"], "at": row["at"], "channel": row["channel"], "by": self.side(row)}
        if row["channel"] != "chat":
            hit["source"] = self._where(row)
            if hit["source"] is None:
                return None
        else:
            if not row["reply"]:
                hit["via"] = row["via"]
            elif (self.asked(row) or {}).get("redacted"):
                return None
            hit["agent"] = self.agent(row["agent_id"])
        return {**hit, "excerpt": excerpt(text, words.all, EXCERPT), "chars": len(text)}

    def reply(self, row, text_limit):
        """One chat reply with ``after``, the owner message it came after; None when it cannot be returned now."""
        turn = self.asked(row)
        text = None if turn and turn["redacted"] else self.reply_text(row)
        if text is None:
            return None
        asked = turn and self.turn_text(turn)
        after = turn and {"id": turn["item"], "at": turn["at"], "preview": None if asked is None else cut(asked)}
        return {"id": row["item"], "at": row["at"], "channel": "chat", "by": "ordubashy", "agent": self.agent(row["agent_id"]),
                **_text(text, text_limit), "redacted": False, "after": after}

    def gap(self, agent_id, code):
        self.gaps.setdefault((agent_id, code), {"code": code, "agent": self.agent(agent_id)})

    def follow(self, items, until, limit=RECORDS_PER_ITEM):
        """Adds ``followed_by``, at most ``limit`` lines of each kind, and takes ``_row`` off. What followed is matched by time
        and place up to the owner's next message there."""
        spans, chats, matched, read_to = [], [], [], []
        for item in items:
            row = item.pop("_row")
            if item["redacted"]:
                continue
            reply, actor, ends = getattr(self, "_after_" + item["channel"])(row)
            ends = ends or until
            item["followed_by"] = {"reply": reply and {"at": reply[0], "preview": cut(reply[1])}, "records": [], "outcomes": []}
            matched.append((item, ends))
            if actor is not None:
                spans.append((item, actor, row["at"], ends))
            if item["channel"] == "chat":
                chats.append(spans[-1])
            else:
                _add(item, "outcomes", self.linked(row, ends), limit)
        for name, read, among in (("records", self.records, spans), ("outcomes", self.outcomes, chats)):
            found, ended = read(among)
            read_to += [ended] if ended else []
            for item, lines in found:
                _add(item, name, lines, limit)
        for item, ends in matched:
            followed = item["followed_by"]
            if read_to and min(read_to) < ends:
                followed["note"] = SCAN_ENDED.format(min(read_to))
            elif not any(followed.values()):
                followed["note"] = NOTHING_MATCHED

    # Each answers ``((at, text) of the reply or None, the agent whose records followed or None, the owner's next message or None)``.

    def _after_chat(self, row):
        reply = self._beside("native_replies", "completed_at,preview", row, ">? AND (origin='user' OR user_work=1) ORDER BY raw_offset")
        following = self._beside("native_owner_turns", "occurred_at", row, ">? ORDER BY raw_offset")
        return reply, row["agent_id"], following and following[0]

    def _after_thread(self, row):
        reply, following = (self._first(
            "SELECT created_at,coalesce(nullif(summary,''),body) FROM owner_conversation_messages WHERE conversation_id=? AND sequence>? "
            "AND author_role=? ORDER BY sequence", row["conversation_id"], row["sequence"], role) for role in ("coordinator", "owner"))
        return reply, self.coordinator, following and following[0]

    def _after_note(self, row):
        table, where, order, values = {
            "task": ("thread_messages", "project_id IS ? AND item_type=? AND item_id=? AND kind='comment' AND author_id", "created_at",
                     (row["project_id"], row["source_type"])),
            "signoff": ("signoff_notes", "signoff_id=? AND created_by", "sequence", ()),
            "focus": ("focus_notes", "card_id=? AND created_by", "sequence", ())}[row["item"].partition("-note:")[0]]
        return self._first(f"SELECT created_at,coalesce(nullif(summary,''),body) FROM {table} WHERE {where} IS NOT ? AND created_at>? "
                           f"ORDER BY {order}", *values, row["source_id"], self.owner, row["at"]), None, None

    def records(self, spans):
        """``([(item, lines)], ended)`` for spans ``(item, actor, from, to)``: the record changes that actor wrote then, oldest
        first. One bounded scan serves all spans; ``ended`` is the time it stopped at, or None when it read everything."""
        if not spans:
            return [], None
        lines, ended = _scanned(self.connection.execute(
            "SELECT project_id,item_type,item_id,body,recorder_id AS actor,created_at AS at FROM thread_messages WHERE kind='system' "
            "AND item_type IN ('task','table') AND recorder_id IN (SELECT value FROM json_each(?)) AND created_at>=? AND created_at<? "
            "ORDER BY created_at LIMIT ?", (*_covering(spans), RECORD_SCAN + 1)).fetchall())
        return [(item, [{"at": line["at"], "record": record, "change": cut(line["body"], 200)} for line in own if (
            record := self.source(line["item_type"], line["item_id"], line["project_id"]))]) for item, own in _spread(spans, lines)], ended

    @cached_property
    def cards(self):
        """None when the caller's own Signoff read is refused."""
        try:
            return CardOutcomes(self.service.app, self.ctx, self.uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            return None

    def outcomes(self, spans):
        """As ``records``: the cards that actor raised and the Telegram messages it sent the owner."""
        if not spans:
            return [], None
        covering, rows = _covering(spans), []
        if has_telegram(self.connection):
            rows += self.connection.execute(f"SELECT * FROM ({TELEGRAM}) WHERE actor IN (SELECT value FROM json_each(?)) "
                                            "AND at>=? AND at<? ORDER BY at LIMIT ?", (*covering, RECORD_SCAN + 1))
        if self.cards is not None:
            rows += self.cards.rows(
                "s.proposer_agent_id AS actor,s.created_at AS at,s.id AS id,s.superseded_by_id AS replaced,NULL AS result",
                "s.proposer_agent_id IN (SELECT value FROM json_each(?)) AND s.created_at>=? AND s.created_at<?",
                covering, "ORDER BY s.created_at LIMIT ?", (RECORD_SCAN + 1,))
        lines, ended = _scanned(sorted(rows, key=lambda row: row["at"]))
        return [(item, self.outcome_lines(own)) for item, own in _spread(spans, lines)], ended

    def outcome_lines(self, rows):
        """A call that builds the line of each card and message; a replaced card counts once, as the one that replaced it."""
        found = {}
        for row in rows:
            card = self.cards.card(row["id"]) if row["replaced"] else None
            found.setdefault((card or row)["id"], row)
        return [partial(self.outcome, identity, row) for identity, row in found.items()]

    def outcome(self, identity, row):
        if row["result"] is not None:
            said = f", “{cut(row['body'], 80)}”" if row["body"] else ""
            return {"at": row["at"], "id": identity, "operation": "telegram_send", "about": f"to the owner{said}", "result": row["result"]}
        card = self.cards.card(identity)
        line = {"at": row["at"], **self.cards.line(card)}
        return {**line, "done_at": card["done_at"]} if card["state"] in TRIED_STATES else line

    def linked(self, row, until):
        """The outcome lines of a message on a record: of a card, that card if it changed since; of another record, the cards
        raised from it before ``until``."""
        if self.cards is None:
            return []
        kind, where, rest = row["source_type"], "s.id=? AND s.updated_at>=?", ""
        values = row["source_id"], row["at"]
        if kind != "signoff":
            where = ("s.created_at>=? AND s.created_at<? AND s.id IN (SELECT signoff_id FROM signoff_source_links "
                     "WHERE source_type=? AND source_id=? AND source_project_id IS ?)")
            values = row["at"], until, "reference" if kind == "focus_card" else kind, row["source_id"], row["project_id"]
            rest = "ORDER BY s.created_at"
        return self.outcome_lines(self.cards.rows(
            "s.created_at AS at,s.id AS id,s.superseded_by_id AS replaced,NULL AS result", where, values, rest))


def _place(row):
    return row["at"], row["item"]


def _to_sessions(rows):
    """What a read says of the messages it left out because they are not the owner's, and how to read them."""
    return {"why": "to_sessions", "matches": len(rows), "with": {"agent_id": "the session's id"}}


def _text(text, limit):
    return {"text": text[:limit], "chars": len(text), "truncated": len(text) > limit}


def _add(item, name, lines, limit):
    followed = item["followed_by"]
    followed[name] = [line() if callable(line) else line for line in lines[:limit]]
    if len(lines) > limit:
        followed["more_" + name] = len(lines) - limit


def _covering(spans):
    """``(actors as JSON, earliest begin, latest end)``."""
    _, actors, begins, ends = zip(*spans)
    return json.dumps(sorted(set(actors))), min(begins), max(ends)


def _scanned(rows):
    """The rows one scan covers whole moments of and, when there were more, the time from which they were left out."""
    if len(rows) <= RECORD_SCAN:
        return rows, None
    ended = rows[RECORD_SCAN]["at"]
    return [row for row in rows if row["at"] < ended], ended


def _spread(spans, rows):
    for item, actor, begins, ends in spans:
        yield item, [row for row in rows if row["actor"] == actor and begins <= row["at"] < ends]


def _merge_broadcasts(items):
    """A broadcast is a turn in every agent's chat: listed once, with the others it went to in ``also_to``."""
    merged = {}
    for item in items:
        key = (item["text"], item["at"][:16]) if item.get("via") == "broadcast" else item["id"]
        if merged.setdefault(key, item) is not item:
            merged[key].setdefault("also_to", []).append(item["agent"])
    return list(merged.values())


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _filters(args):
    """A digest of what must stay the same between the pages of one read."""
    names = ("channels", "agent_id", "hours", "days", "since", "until")
    return hashlib.sha256(_json({name: args[name] for name in names if name in args})).hexdigest()[:16]


def _decode(cursor):
    try:
        value = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
        since, until, (at, item), filters = (value[name] for name in ("since", "until", "after", "filters"))
        if len(value) == 4 and isinstance(value["after"], list) and all(isinstance(part, str) for part in (since, until, at, item, filters)):
            return value
    except (ValueError, TypeError, AttributeError, KeyError):
        pass
    raise DomainError("validation_error", "Invalid conversation history cursor")
