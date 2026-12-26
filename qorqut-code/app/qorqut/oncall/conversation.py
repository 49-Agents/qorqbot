"""What passes between the owner and Ordubashy, as On-call is given it: at start and while it is active.

Both read the same rows: the indexed user turns of Ordubashy's chat (Chat, Telegram, or typed in its terminal), the owner's
notes on Signoffs, both sides of the private threads on Signoffs, Tasks and other items, Ordubashy's final replies and the
Signoffs it raises. The text of a chat turn or reply stays in the transcript archive and is read from there the way
``domains/owner_inputs.py`` reads it. A turn that may hold a private input is never read, and neither is the reply to it.
Nothing here writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cached_property
import heapq
from itertools import islice
import json

from qorqut_operations.contracts import DomainError

from qorqut.domains.owner_inputs import _Reading
from qorqut.management.identity import configured_ordubashy, installation_owner
from qorqut.native_chat import store
from qorqut.trace.transcripts import CODEX_NUDGE_PREFIXES, CODEX_RECOVERY_PREFIXES, CODEX_SKIP_PREFIXES, classify_input

from .describe import about
from .ports import KEY_PREFIX

OWNER = "owner"
REPLY = "reply"
SIGNOFF = "signoff"
CHAT = "chat"
TELEGRAM = "Telegram"
NOTE = "note"
THREAD = "thread"
# The same words met again in another place (chat, note, thread) are one message, passed on once, when they are at least this
# long and this close in time. Anything shorter ("Yes") is often said twice: losing a message is worse than repeating one.
SAME_WORDS_LEAST = 40
SAME_WORDS = timedelta(minutes=5)
# The most of one message that is passed on.
MESSAGE_CHARACTERS = 2_000
# How long after it happened a turn or reply may still be indexed and count as new. An older one that appears only now is an
# old conversation being indexed again.
LATE = timedelta(minutes=10)
UNREADABLE = "(this message cannot be read right now)"
# What a Codex client records as a user turn on its own; none of it was typed by the owner.
CODEX_PREFIXES = (*CODEX_NUDGE_PREFIXES, *CODEX_RECOVERY_PREFIXES, *CODEX_SKIP_PREFIXES)

_TURNS = "SELECT * FROM native_owner_turns WHERE redacted=0 AND via IN ('chat','telegram','typed') "
_NOTES = ("SELECT n.id,n.body,n.created_at,json_extract(s.preview_json,'$.title') AS title "
          "FROM signoff_notes n JOIN signoffs s ON s.id=n.signoff_id WHERE n.created_by=? ")
# The lines of Ordubashy's private threads; a row bound to another peer is a retired channel and never read.
_LINES = ("SELECT m.id,m.body,m.created_at,m.author_role,c.source_type,c.source_id,c.project_id,"
          "(SELECT p.author_role FROM owner_conversation_messages p WHERE p.conversation_id=m.conversation_id "
          "AND p.sequence<m.sequence ORDER BY p.sequence DESC LIMIT 1) AS follows "
          "FROM owner_conversation_messages m JOIN owner_conversations c ON c.id=m.conversation_id "
          "WHERE c.peer_agent_id IS NULL AND m.author_role=? ")


@dataclass(frozen=True)
class Item:
    key: str
    kind: str                    # OWNER, REPLY or SIGNOFF
    at: datetime
    text: str                    # whole; a SIGNOFF's is its title
    channel: str = CHAT          # CHAT, TELEGRAM, NOTE or THREAD
    place: str = ""              # what a NOTE or THREAD message is on, for example ``the task "Ship it"``
    answers_owner: bool = False  # a reply: its turn, or its thread, had the owner's own input before it
    detail: str = ""             # a SIGNOFF: what kind it is, and its id
    about: str = ""              # a SIGNOFF that is an action: what it is about

    @property
    def source(self) -> str:
        """Where the words were written, as ``Heard`` tells places apart: chat (Telegram too), note or thread."""
        return self.channel if self.channel in (NOTE, THREAD) else CHAT


class Heard:
    """The words already passed on, so a message written in two places is passed on once."""

    def __init__(self, found=()):
        self.found = [tuple(entry) for entry in found]  # (kind, digest, source, ISO time)

    def repeats(self, item: Item) -> bool:
        """Whether these words of the same side were passed on from another place; if not, long ones are remembered."""
        if len(item.text.strip()) < SAME_WORDS_LEAST:
            return False
        digest = store.text_digest(item.text)
        for kind, known, source, at in self.found:
            if kind == item.kind and known == digest and source != item.source and abs(moment(at) - item.at) <= SAME_WORDS:
                return True
        self.found.append((item.kind, digest, item.source, item.at.isoformat()))
        return False

    def recent(self, now: datetime) -> list:
        return [list(entry) for entry in self.found if now - moment(entry[3]) <= SAME_WORDS]


def cut(text: str, limit: int = MESSAGE_CHARACTERS) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[cut here: the first {limit} of {len(text)} characters]"


def moment(stamp: str) -> datetime:
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def cursor(connection, now: datetime | None = None) -> dict:
    """Where the feed starts: the newest row of each source in the caller's snapshot."""
    def top(column, table):
        return connection.execute(f"SELECT COALESCE(max({column}),0) FROM {table}").fetchone()[0]

    return {"turn": top("rowid", "native_owner_turns"), "reply": top("rowid", "native_replies"),
            "note": top("sequence", "signoff_notes"), "thread": top("sequence", "owner_conversation_messages"),
            "signoff": top("rowid", "signoffs"), "since": (now or datetime.now(timezone.utc)).isoformat(), "heard": []}


class Conversation:
    """The owner's and Ordubashy's side of it within one read unit of ``parts.database``."""

    def __init__(self, parts, uow):
        self.parts, self.uow, self.connection = parts, uow, uow.connection
        self.owner = installation_owner(uow)
        self.lead = configured_ordubashy(uow)
        self.archive = _Reading(parts.owner_inputs, None, uow, self.owner, self.lead)

    # ----- one row ---------------------------------------------------------------------------------------------------

    def turn(self, row) -> Item | None:
        """The owner's message of one indexed turn, or None when the turn is not one (a service notice, for example)."""
        key, at, delivered = "chat:" + row["id"], moment(row["occurred_at"]), row["input_id"] is not None
        channel = TELEGRAM if row["via"] == "telegram" else CHAT
        text = self.archive.turn_text(row)
        if text is None:
            return Item(key, OWNER, at, UNREADABLE, channel) if delivered else None
        if not delivered and text.lstrip().startswith(CODEX_PREFIXES):
            return None
        kind, info = classify_input(text, "human")
        if kind == "owner_telegram":
            if "signoff_note_id" in info:  # a reply to a Signoff post is that Signoff's note, read from the notes
                return None
            return Item(key, OWNER, at, info["text"], TELEGRAM)
        # A turn a delivered owner input typed is the owner's even when it opens like a record the trace leaves out.
        if kind == "owner_chat" or (kind is None and delivered):
            return Item(key, OWNER, at, text, channel)
        return None

    def note(self, row) -> Item:
        return Item("signoff-note:" + row["id"], OWNER, moment(row["created_at"]), row["body"], NOTE,
                    f'the signoff "{row["title"] or ""}"')

    def line(self, row) -> Item:
        """One line of a private thread: the owner's message, or Ordubashy's reply."""
        if self.archive.ctx is None:  # an item's name is read in the owner's own view, built only when a line needs one
            self.archive.ctx = self.parts.application.policy.context_for(
                self.owner, project_id=None, review_project_id=None, uow=self.uow, source="dashboard")
        try:
            source = self.archive.source(row["source_type"], row["source_id"], row["project_id"])
        except DomainError:
            source = None
        place = f'the {row["source_type"]} "{source["title"]}"' if source and source.get("title") else f'a {row["source_type"]}'
        kind = OWNER if row["author_role"] == "owner" else REPLY
        return Item("thread:" + row["id"], kind, moment(row["created_at"]), row["body"], THREAD, place,
                    answers_owner=kind == REPLY and row["follows"] == "owner")

    def reply(self, row) -> Item | None:
        """One reply of Ordubashy (a row of ``reply_rows``), or None when it answers a possibly private input."""
        if "author_role" in row:
            return self.line(row)
        asked = self.archive.asked(row)
        if asked is not None and asked["redacted"]:
            return None
        text = self.archive.reply_text(row) or row["preview"] or UNREADABLE
        return Item("reply:" + row["id"], REPLY, moment(row["completed_at"]), text, answers_owner=bool(row["user_work"]))

    @staticmethod
    def signoff(row) -> Item:
        kind = row["input_kind"] if row["category"] == "input_request" else None
        kind = "report to read" if kind == "acknowledge" else (kind or "approval").replace("_", " ")
        replaces = ", replaces an earlier one" if row["supersedes_id"] else ""
        return Item("signoff:" + row["id"], SIGNOFF, moment(row["created_at"]), row["title"] or "",
                    detail=f"{kind}{replaces}; signoff id {row['id']}",
                    about=about(json.loads(row["preview_json"]), row["operation_name"]) if row["preview_json"] else "")

    # ----- at start --------------------------------------------------------------------------------------------------

    def latest_owner(self, count: int, heard: Heard) -> list[Item]:
        """The owner's newest ``count`` messages across Ordubashy's conversations, the Signoff notes and the private threads,
        newest first."""
        turns = () if self.lead is None else (
            item for row in self.connection.execute(_TURNS + "AND agent_id=? ORDER BY occurred_at DESC,id DESC", (self.lead,))
            if (item := self.turn(dict(row))) is not None)
        notes = (self.note(row) for row in self.connection.execute(_NOTES + "ORDER BY n.sequence DESC", (self.owner,))
                 if row["id"] not in self._edit_notes)
        lines = (self.line(dict(row))
                 for row in self.connection.execute(_LINES + "ORDER BY m.sequence DESC", ("owner",)))
        merged = heapq.merge(turns, notes, lines, key=lambda item: item.at, reverse=True)
        return list(islice((item for item in merged if not heard.repeats(item)), count))

    def reply_rows(self, since: datetime) -> list[dict]:
        """Ordubashy's final replies and thread lines from ``since`` on, newest first, for ``reply`` to read. ``at`` is when,
        and ``user_work`` whether it answers the owner."""
        rows = [{**dict(row), "at": moment(row["created_at"]), "user_work": row["follows"] == "owner"}
                for row in self.connection.execute(_LINES + "AND julianday(m.created_at)>=julianday(?)",
                                                   ("coordinator", since.isoformat()))]
        if self.lead is not None:
            rows += [{**dict(row), "at": moment(row["completed_at"])} for row in self.connection.execute(
                "SELECT * FROM native_replies WHERE agent_id=? AND julianday(completed_at)>=julianday(?)",
                (self.lead, since.isoformat()))]
        return sorted(rows, key=lambda row: row["at"], reverse=True)

    # ----- while active ----------------------------------------------------------------------------------------------

    def since(self, after: dict) -> tuple[list[Item], dict]:
        """What appeared beyond the cursor ``after``, oldest first and without what On-call sent itself, and the new
        cursor."""
        position = {**cursor(self.connection), "since": after["since"]}
        oldest = moment(after["since"]) - LATE
        items = []

        def rows(sql, values, name):
            # The unary + keeps SQLite on the row order, so a look for news does not walk every row of an agent.
            return [dict(row) for row in self.connection.execute(sql, (*values, after[name], position[name]))]

        if self.lead is not None:
            for row in rows(_TURNS + "AND +agent_id=? AND rowid>? AND rowid<=? ORDER BY rowid", (self.lead,), "turn"):
                if moment(row["occurred_at"]) >= oldest:
                    item = self.turn(row)
                    if item is not None and not self._sent_by_oncall(row, item):
                        items.append(item)
            for row in rows("SELECT * FROM native_replies WHERE +agent_id=? AND rowid>? AND rowid<=? ORDER BY rowid",
                            (self.lead,), "reply"):
                if moment(row["completed_at"]) >= oldest:
                    item = self.reply(row)
                    if item is not None:
                        items.append(item)
            items.extend(self.signoff(row) for row in rows(
                "SELECT id,category,supersedes_id,created_at,operation_name,json_extract(preview_json,'$.title') AS title,"
                "json_extract(preview_json,'$.input.kind') AS input_kind,"
                "CASE WHEN category<>'input_request' THEN preview_json END AS preview_json FROM signoffs "
                "WHERE +proposer_principal_id=? AND rowid>? AND rowid<=? ORDER BY rowid", (self.lead,), "signoff")
                if row["id"] not in self._edits)
        for row in rows(_NOTES + "AND n.sequence>? AND n.sequence<=? ORDER BY n.sequence", (self.owner,), "note"):
            if row["id"] not in self._edit_notes and not self._wrote_by_oncall(row["id"]):
                items.append(self.note(row))
        for role in ("owner", "coordinator"):
            for row in rows(_LINES + "AND m.sequence>? AND m.sequence<=? ORDER BY m.sequence", (role,), "thread"):
                if not self._wrote_by_oncall(row["id"]):
                    items.append(self.line(row))
        items.sort(key=lambda item: item.at)
        heard = Heard(after["heard"])
        items = [item for item in items if item.kind == SIGNOFF or not heard.repeats(item)]
        position["heard"] = heard.recent(datetime.now(timezone.utc))
        return items, position

    def _sent_by_oncall(self, row, item) -> bool:
        if row["input_id"] is not None:
            sent = store.get_input(self.connection, row["input_id"])
            key = store.chat_key(sent) if sent else None
            return bool(key and key.startswith(KEY_PREFIX))
        # A turn that was not matched to its input may still be On-call's: the same text, typed under its key.
        prefix = store.chat_source_key(self.owner, KEY_PREFIX)
        return self.connection.execute(
            "SELECT 1 FROM native_inputs WHERE agent_id=? AND substr(source_key,1,?)=? "
            "AND json_extract(metadata_json,'$.text_sha256')=? LIMIT 1",
            (self.lead, len(prefix), prefix, store.text_digest(item.text))).fetchone() is not None

    @cached_property
    def _edits(self) -> dict:
        """The Signoffs the owner's edits of proposals made, each with the id of the note its edit wrote on it itself.

        Such a Signoff keeps the proposer of the one it replaces, but Ordubashy did not raise it; its first note is the
        service's own words, not something the owner typed. Later notes on it are the owner's."""
        return dict(self.connection.execute(
            "SELECT e.signoff,(SELECT n.id FROM signoff_notes n WHERE n.signoff_id=e.signoff ORDER BY n.sequence LIMIT 1) "
            "FROM (SELECT json_extract(result_json,'$.data.signoff.id') AS signoff FROM idempotency_receipts "
            "WHERE principal_id=? AND operation_name='signoffs_amend') e", (self.owner,)).fetchall())

    @cached_property
    def _edit_notes(self) -> set:
        return set(self._edits.values())

    def _wrote_by_oncall(self, identity: str) -> bool:
        """Whether an act under an On-call key wrote this note or thread line: the key's receipt names it."""
        return self.connection.execute(
            "SELECT 1 FROM idempotency_receipts WHERE principal_id=? AND substr(idempotency_key,1,?)=? "
            "AND instr(result_json,?)>0 LIMIT 1", (self.owner, len(KEY_PREFIX), KEY_PREFIX, identity)).fetchone() is not None
