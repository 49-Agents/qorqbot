"""The records producer of the Trace (``docs/TRACE.md`` section 2, "Producer records").

It reads the operations database and writes the ``records`` kinds into the Trace store, for every agent:

    signoff_answered, signoff_note, signoff_draft_edit, signoff_outcome, owner_action, agent_message, thread_comment,
    telegram_in, inbox_event, process_start, process_end, compaction

The Trace says what happened; the operations tables only supply what a captured transcript lacks. "Transcript first":
anything an agent did is a transcript event, so its own rows (its Signoff decisions, notes and draft saves, its comments,
its messages to other agents) are never emitted here. What is emitted is what the owner did, what the system did, and what
reached an agent.

What each source emits, for the cards and rows of every agent:

* ``db:signoffs``: the owner's decision on a card (choice labels, answers, draft values and the saved notes folded in), the
  owner's amend (a draft edit, emitted on the new card), the owner's draft saves and notes not folded into an answer, and the
  outcome of a card (applied with the job's finish, failed, cancelled, conflicted). A card replaced by an owner amend has no
  outcome of its own. Decisions, notes and draft saves by an agent are skipped.
* ``db:signoff_notifications``: the owner's dismissals of a notification. The table keeps no actor, so the system's
  dismissals are told apart by the rotation rule (``classify_dismissals``) and left out.
* ``db:signoff_attention``: the owner's snoozes of a card.
* ``db:idempotency_receipts``: the owner's dashboard actions, minus the operations another kind already covers
  (``SKIP_OWNER_OPS``). Reminder actions name the reminder text.
* ``db:agent_messages``: only when the sender is not an agent with a captured transcript (the owner, the system). The copy of an
  owner Telegram message is skipped when ``telegram_in`` has that Telegram row.
* ``db:thread_messages``: task-thread comments by the owner or the system. Relay copies the agent writes to record the
  owner's words are skipped (``RELAY_KINDS``), and so are comments by agents.
* ``db:telegram_messages``: inbound owner Telegram messages, with ``refs.telegram_message_id``.
* ``db:inbox``: each inbox delivery, with its acknowledgement, outcome and nudge attempt. ``db:attention_reminders``: each
  attention reminder delivered to an agent (``inbox_event`` with sub ``attention``, ``refs.native_input_id`` and
  ``refs.source_key``).
* ``db:native_sessions``: process start and end. ``db:compactions``: the compaction phases (requested, filed, opened).

``events.agent_id`` is the agent the row concerns most (the card's proposer, the message recipient, the delivery agent);
``event_agents`` lists every agent it concerns.

Incremental: every source keeps one position in ``index_state`` (``producer = 'records'``). A source re-reads the rows that
change after they are written (cards, deliveries, sessions, compactions, notifications) and reads timestamps with a ten
minute overlap, so a row that committed late is still seen. Writes are ``INSERT OR REPLACE`` on a stable id, so reading a row
twice never adds a row. When the rules of this module change, ``LOGIC_VERSION`` rises and the next run rebuilds the producer's
rows from scratch.

The operations database is only read: ``index_records`` opens one read unit (``database.read()``) per source, and the unit's
connection must return ``sqlite3.Row`` rows, as the app's connections do.

Use::

    result = index_records(database, trace_connection, budget_seconds=2.0)
    while result.more:
        result = index_records(database, trace_connection, budget_seconds=2.0)

Rows are written through ``trace.store`` (``upsert`` takes the ``agents`` and ``text`` keys of a row).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import sqlite3
import time

from qorqut_operations import local_time
from qorqut.oncall.actions import unmarked

from . import store
from .store import ensure_schema, event_id, get_position, norm_ts, now_ts, set_position, upsert  # noqa: F401  (re-exported)

LOG = logging.getLogger(__name__)
PRODUCER = "records"
# Bump when the rules that decide what is emitted change: the next run then rebuilds this producer's rows from scratch, so rows
# made by older rules never linger.
LOGIC_VERSION = 1
KINDS = frozenset({
    "signoff_answered", "signoff_note", "signoff_draft_edit", "signoff_outcome", "owner_action", "agent_message",
    "thread_comment", "telegram_in", "inbox_event", "process_start", "process_end", "compaction",
})
# TRACE.md section 4: the owner's own interaction and the messages are shown in full by default; the rest as one line.
FULL = {"signoff_answered": 1, "signoff_note": 1, "signoff_draft_edit": 1, "signoff_outcome": 0, "owner_action": 1,
        "agent_message": 1, "thread_comment": 1, "telegram_in": 1, "inbox_event": 0, "process_start": 0, "process_end": 0,
        "compaction": 0}
# Operations whose owner receipts another kind already covers (so owner_action skips them).
SKIP_OWNER_OPS = (
    "signoffs_respond", "signoffs_review", "signoffs_amend", "signoffs_draft_save",   # signoff_answered, signoff_draft_edit
    "signoffs_comment",         # the note itself: signoff_note
    "owner_conversation_send",  # the owner's chat message: a transcript event (owner_message)
    "agents_message_send",      # a direct message: agent_messages
    "tasks_comment",            # a task comment: thread_comment
)
# Comment rows an agent writes to record the owner's words; the owner's original is already a message.
RELAY_KINDS = ("explicit_owner_statement", "owner_intent")
ACTIVE_JOB_STATES = ("queued", "running", "applying", "retrying", "claimed", "pending")  # anything else is a finish
# A notification dismissal is the SYSTEM's when (a) another notification is created within 3 s for one of the same cards, or a
# summary is replaced by a new summary within 3 s (the hourly rotation in the delivery code), or (b) it falls 3,500-3,700 s after
# the notification was created (the same rotation, seen from its age). One within 3 s of a Signoff snooze of that card is folded
# into the snooze event. Everything else is the owner's, inferred: no code path dismisses on an answer, so answering a card is
# not an exclusion.
SYSTEM_DISMISS_WINDOW_S = 3.0
ROTATION_AGE_S = (3500.0, 3700.0)
NEAR_ROTATION_AGE_S = (3400.0, 3800.0)      # outside the rotation band but close to it: noted in refs, still the owner's
OVERLAP = timedelta(minutes=10)             # re-read window for timestamp watermarks
SUMMARY_MAX = 200
NOTE_AMEND_WINDOW_S = 5.0                   # a note this close to an amend is the amend's own note
WRITE_BATCH = 500                           # events written to the Trace store per short transaction
NUDGE_IDS_SHOWN = 20                        # an event nudged hundreds of times names its last attempts, not all of them
REMINDER_OPS = {"reminders_dismiss": ("dismissed", "dismissed"), "reminders_snooze": ("snoozed", "snoozed"),
                "reminders_cancel": ("cancelled", "cancelled"),     # operation -> (verb, occurrence close_reason)
                # Reminders are message schedules now; the old names stay for receipts written before the change.
                "schedules_message_dismiss": ("dismissed", "dismissed"), "schedules_message_snooze": ("snoozed", "snoozed"),
                "schedules_remove": ("cancelled", "cancelled")}
SNOOZE_OPS = ("reminders_snooze", "schedules_message_snooze")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# The cards read: the proposer is an agent (``proposer_agent_id``, or ``proposer_principal_id`` on older cards).
AGENT_CARD = "COALESCE(s.proposer_agent_id, s.proposer_principal_id) IN (SELECT id FROM principals WHERE kind = 'agent')"

_UTC = timezone.utc
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_NUMERIC = re.compile(r"^[+-]?\d+(\.\d+)?$")


# --------------------------------------------------------------------------------------------------------------------
# The Trace store is ``trace.store`` (the names below are its own, re-exported here for the callers of this module).
# --------------------------------------------------------------------------------------------------------------------

def purge(conn: sqlite3.Connection) -> int:
    """Forget everything this producer wrote: its events, their agent and text rows and its positions."""
    return store.delete_producer(conn, PRODUCER)


def _marks(items) -> str:
    return ",".join("?" * len(items))


def chunks(seq, size: int = WRITE_BATCH):
    seq = list(seq)
    for start in range(0, len(seq), size):
        yield seq[start:start + size]


# --------------------------------------------------------------------------------------------------------------------
# text and time helpers
# --------------------------------------------------------------------------------------------------------------------

def _dt(value) -> datetime:
    """Any timestamp the database uses as an aware UTC datetime. Raises ValueError when it cannot."""
    text = norm_ts(value)
    if text is None:
        raise ValueError("empty timestamp")
    return datetime.strptime(text, _TS_FORMAT).replace(tzinfo=_UTC)


def _try_ts(value) -> str | None:
    try:
        return norm_ts(value)
    except (ValueError, OverflowError, OSError):
        return None


def clip(text, limit: int = SUMMARY_MAX) -> str:
    flat = " ".join(str(text if text is not None else "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def loads(text, default=None):
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def pretty(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)).fetchone() is not None


def _epoch(ts: str | None) -> float | None:
    return _dt(ts).timestamp() if ts else None


def local_clock(ts: str | None, ref: str | None = None) -> str:
    """'14:00 -04:00' in the installation's zone; 'Dec 3 14:00 -04:00' when that is not the same day as `ref`."""
    if not ts:
        return "?"
    zone = local_time.current_zone()
    moment = _dt(ts).astimezone(zone)
    out = moment.strftime("%H:%M")
    if ref:
        other = _dt(ref).astimezone(zone)
        if (other.year, other.month, other.day) != (moment.year, moment.month, moment.day):
            out = f"{MONTHS[moment.month - 1]} {moment.day} {out}"
    offset = moment.strftime("%z")
    return f"{out} {offset[:3]}:{offset[3:]}" if offset else out


def make_event(source: str, kind: str, sub: str, ts: str, actor: str, summary: str, *, target=None, agent_id=None, agents=(),
               body: str | None = None, searchable: bool = False, conversation_id=None, refs=None, ts_end=None) -> dict:
    """One row for the Trace store (``docs/TRACE.md`` section 1), plus its ``agents`` and search ``text``.

    ``body`` is the row's full text. The store keeps none (a body is read again from the operations row by ``source``); it
    goes into the search text only when ``searchable``. ``agents`` lists every agent the row concerns, ``agent_id`` the main
    one (the only one when not given and the row concerns exactly one)."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    refs = {key: value for key, value in (refs or {}).items() if value is not None and value != [] and value != ""}
    members = list(dict.fromkeys(a for a in ([agent_id] if agent_id else []) + list(agents) if a))
    line = clip(summary) or kind
    body = body if body else None
    return {
        "id": event_id(source, kind, sub), "ts": ts, "ts_end": ts_end,
        "agent_id": agent_id or (members[0] if len(members) == 1 else None),
        "actor": actor, "target": target, "kind": kind, "summary": line, "full": FULL[kind], "conversation_id": conversation_id,
        "turn_id": None, "refs_json": json.dumps(refs, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "source": source, "producer": PRODUCER, "agents": members,
        "text": line + ("\n" + body if searchable and body else ""),
    }


# --------------------------------------------------------------------------------------------------------------------
# context: principals, display lookups, timestamp watermarks
# --------------------------------------------------------------------------------------------------------------------

class Ctx:
    """What one read unit knows: who the principals are, and the names a summary shows. Built per source run."""

    def __init__(self, ops: sqlite3.Connection):
        self.c = ops
        self._principals: dict[str, tuple[str, str]] | None = None
        self._owner_ids: list[str] | None = None
        self._tables: dict[str, bool] = {}
        self._cards: dict[str, dict | None] = {}
        self._tasks: dict[tuple, tuple[str | None, str | None]] = {}
        self._has_occ: bool | None = None

    def has_table(self, name: str) -> bool:
        if name not in self._tables:
            self._tables[name] = _has_table(self.c, name)
        return self._tables[name]

    # ---- principals
    def _load_principals(self) -> dict[str, tuple[str, str]]:
        if self._principals is None:
            self._principals = {r["id"]: (r["kind"], r["display_name"]) for r in
                                self.c.execute("SELECT id, kind, display_name FROM principals")}
        return self._principals

    def owner_ids(self) -> list[str]:
        """The installation's owner and any other human principal: whose actions are the owner's."""
        if self._owner_ids is None:
            ids = {pid for pid, (kind, _) in self._load_principals().items() if kind == "human"}
            if self.has_table("installation"):
                row = self.c.execute("SELECT owner_principal_id FROM installation LIMIT 1").fetchone()
                if row is not None and row[0]:
                    ids.add(row[0])
            self._owner_ids = sorted(ids)
        return self._owner_ids

    def pname(self, pid: str | None) -> str:
        if pid is None:
            return ""
        found = self._load_principals().get(pid)
        return found[1] if found and found[1] else pid[:8]

    def is_agent(self, pid: str | None) -> bool:
        found = self._load_principals().get(pid) if pid else None
        return found is not None and found[0] == "agent"

    def actor(self, pid: str | None) -> str:
        """``owner``, ``system`` or ``agent:<agent id>``."""
        if pid is None:
            return "system"
        if pid in self.owner_ids():
            return "owner"
        found = self._load_principals().get(pid)
        if found is None:
            return "system"
        kind = found[0]
        if kind == "human":
            return "owner"
        if kind == "agent":
            return "agent:" + pid
        return "system"

    def agents_among(self, *pids) -> list[str]:
        return list(dict.fromkeys(p for p in pids if p and self.is_agent(p)))

    # ---- Signoff cards
    def card(self, sid: str | None) -> dict | None:
        """A Signoff card as the owner sees it: its title and its proposer. None when there is no such card.
        ``agent`` is the proposing agent (None when a human proposed it), ``who`` its name, ``prop_actor`` its actor form."""
        if not sid:
            return None
        if sid not in self._cards:
            row = self.c.execute("SELECT preview_json, operation_name, proposer_agent_id, proposer_principal_id "
                                 "FROM signoffs WHERE id=?", (sid,)).fetchone()
            if row is None:
                self._cards[sid] = None
            else:
                proposer = row["proposer_agent_id"] or row["proposer_principal_id"]
                agent = proposer if self.is_agent(proposer) else None
                self._cards[sid] = {
                    "id": sid, "title": _title(loads(row["preview_json"], {}) or {}, row["operation_name"]), "agent": agent,
                    "who": self.pname(agent) if agent else None, "prop_actor": "agent:" + agent if agent else None}
        return self._cards[sid]

    def occurrence(self, reminder_id: str | None, reason: str, ts: str) -> sqlite3.Row | None:
        """The occurrence of a reminder closed for `reason` at about `ts` (within 10 s)."""
        if not reminder_id:
            return None
        if self._has_occ is None:
            self._has_occ = self.has_table("reminder_occurrences")
        if not self._has_occ:
            return None
        row = self.c.execute(
            "SELECT id, due_at, closed_at FROM reminder_occurrences WHERE reminder_id=? AND close_reason=? "
            "AND closed_at IS NOT NULL ORDER BY abs(julianday(closed_at) - julianday(?)) LIMIT 1",
            (reminder_id, reason, ts)).fetchone()
        close = _try_ts(row["closed_at"]) if row is not None else None
        return row if close and abs((_dt(close) - _dt(ts)).total_seconds()) <= 10 else None

    # ---- display lookups (names only, never records)
    def task(self, task_id: str | None, project_id: str | None) -> tuple[str | None, str | None]:
        """(title, project id) of a Task. Task ids repeat across projects, so the lookup names the project; None is the
        global scope."""
        if not task_id:
            return None, project_id
        key = (task_id, project_id)
        if key not in self._tasks:
            row = self.c.execute("SELECT title, project_id FROM tasks WHERE id=? AND project_id IS ?", key).fetchone()
            self._tasks[key] = (row["title"], row["project_id"]) if row is not None else (None, project_id)
        return self._tasks[key]


def ts_expr(col: str) -> str:
    """SQL that turns any of the database's timestamp spellings into a comparable 'YYYY-MM-DDTHH:MM:SS.fffZ'."""
    return f"strftime('%Y-%m-%dT%H:%M:%fZ', {col})"


def lower_bound(ts: str | None) -> str | None:
    """Watermark minus the overlap, in the millisecond format ts_expr() produces."""
    if not ts:
        return None
    moment = _dt(ts) - OVERLAP
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def newer(col: str, watermark: str | None) -> tuple[str, list]:
    bound = lower_bound(watermark)
    if bound is None:
        return "1=1", []
    return f"{ts_expr(col)} > ?", [bound]


def keep_max(old: str | None, *values) -> str | None:
    best = None
    for value in (old, *values):
        text = _try_ts(value)
        if text and (best is None or text > best):
            best = text
    return best


# --------------------------------------------------------------------------------------------------------------------
# Signoffs
# --------------------------------------------------------------------------------------------------------------------

def _labels(choices, selected) -> list[str]:
    by_id = {c.get("id"): c.get("label") or c.get("id") for c in (choices or []) if isinstance(c, dict)}
    return [str(by_id.get(s, s)) for s in (selected or [])]


def _title(preview: dict, fallback: str) -> str:
    inp = preview.get("input") if isinstance(preview.get("input"), dict) else {}
    return preview.get("title") or inp.get("title") or fallback


def card_text(preview: dict) -> str:
    """The card as the owner saw it: question or change proposal, with its options."""
    lines: list[str] = []
    inp = preview.get("input")
    if isinstance(inp, dict):
        explanation = inp.get("explanation") or preview.get("explanation")
        if explanation:
            lines.append(str(explanation).strip())
        questions = inp.get("questions")
        if isinstance(questions, list) and questions:
            for q in questions:
                lines.append(f"Question {q.get('id')}: {q.get('prompt')}")
                options = [str(c.get("label") or c.get("id")) for c in q.get("choices") or []]
                if options:
                    lines.append("  Options: " + " | ".join(options))
        else:
            options = [str(c.get("label") or c.get("id")) for c in inp.get("choices") or []]
            if options:
                lines.append("Options: " + " | ".join(options))
        fields = inp.get("draft_fields")
        if isinstance(fields, list) and fields:
            names = [str(f.get("label") or f.get("id") or f.get("name") or f) if isinstance(f, dict) else str(f) for f in fields]
            lines.append("Draft fields: " + ", ".join(names))
    else:
        if preview.get("rationale"):
            lines.append(str(preview["rationale"]).strip())
        changes = changes_text(preview)
        if changes:
            lines.append(changes)
        for effect in preview.get("effects") or []:
            lines.append(f"Effect: {effect}")
    return "\n".join(line for line in lines if line)


def changes_text(preview: dict) -> str:
    out: list[str] = []
    for change in preview.get("changes") or []:
        if not isinstance(change, dict):
            continue
        resource = change.get("resource") or {}
        label = resource.get("label") or resource.get("resource_type") or ""
        if label:
            out.append(f"Change on {label}:")
        for f in change.get("fields") or []:
            before, after = f.get("before"), f.get("after")
            if before in (None, ""):
                out.append(f"  {f.get('path')}: {after}")
            else:
                out.append(f"  {f.get('path')}: {before} → {after}")
    return "\n".join(out)


def answer_parts(preview: dict, decision: dict, notes_by_id: dict[str, sqlite3.Row]) -> tuple[str, str, list[str]]:
    """(body text, short text for the summary, ids of the notes folded in)."""
    inp = preview.get("input") if isinstance(preview.get("input"), dict) else {}
    folded: list[str] = []
    lines: list[str] = []
    short = ""

    def note_for(message_id, fallback=""):
        note = notes_by_id.get(message_id) if message_id else None
        if note is not None:
            folded.append(note["id"])
            return note["body"]
        return fallback or ""

    kind = decision.get("kind")
    answers = decision.get("answers")
    if isinstance(answers, list) and answers:
        if decision.get("talk_first"):
            lines.append("Talk first")
        questions = {q.get("id"): q for q in inp.get("questions") or [] if isinstance(q, dict)}
        shorts = []
        for answer in answers:
            question = questions.get(answer.get("question_id"), {})
            labels = _labels(question.get("choices"), answer.get("selected_choices"))
            # the saved note of a questionnaire repeats the question and the choice; the free text is answers[].notes
            note_for(answer.get("message_id"))
            note = (answer.get("notes") or "").strip()
            head = question.get("prompt") or answer.get("question_id")
            if answer.get("status") == "not_now":
                line = f"{head}: Not now"
            elif labels:
                line = f"{head}: {', '.join(labels)}"
            elif answer.get("status") == "skipped":
                line = f"{head}: (skipped)"
            else:
                line = f"{head}:"
            if note:
                line += f"\n  Notes: {note}"
            lines.append(line)
            shorts.append("Not now" if answer.get("status") == "not_now" else ", ".join(labels) or (clip(note, 40) if note else "-"))
        short = "Talk first" if decision.get("talk_first") else " | ".join(shorts)
    else:
        labels = _labels(inp.get("choices"), decision.get("selected_choices"))
        note = note_for(decision.get("message_id"))
        if decision.get("talk_first"):
            lines.append("Talk first")
        elif kind == "approve":
            lines.append("Approved")
        elif kind == "reject":
            lines.append("Rejected")
        elif labels:
            lines.append("Answer: " + ", ".join(labels))
        elif not note:
            lines.append("Acknowledged (no choice, no note)")
        if note:
            lines.append(f"Notes: {note}")
        short = "Talk first" if decision.get("talk_first") else ", ".join(labels) or (clip(note, 80) if note else "")
    values = decision.get("draft_values")
    if isinstance(values, dict) and values:
        lines.append(f"Edited draft values (revision {decision.get('draft_revision')}):")
        for key, value in values.items():
            lines.append(f"  {key}: {value}")
        short = short or "edited draft"
    return "\n".join(lines), short, folded


def _link_refs(ctx: Ctx, s: sqlite3.Row, links: list[sqlite3.Row]) -> dict:
    tasks = [link for link in links if link["source_type"] == "task"]
    projects = [link for link in links if link["source_type"] == "project"]
    task_id = tasks[0]["source_id"] if tasks else None
    title, task_project = ctx.task(task_id, tasks[0]["source_project_id"] if tasks else None)
    project_id = (tasks[0]["source_project_id"] if tasks else None) or task_project \
        or (projects[0]["source_id"] if projects else None) or s["review_project_id"]
    refs = {"task_id": task_id, "task_title": title, "project_id": project_id}
    if len(tasks) > 1:
        refs["task_ids"] = [t["source_id"] for t in tasks]
    return refs


def signoff_events(ctx: Ctx, s: sqlite3.Row, notes: list[sqlite3.Row], drafts: list[sqlite3.Row], links: list[sqlite3.Row],
                   job: sqlite3.Row | None = None) -> list[dict]:
    """Every event of one card of an agent. Decisions, notes and draft saves by an agent are not emitted (they are tool calls
    in its transcript); the owner's, and the card's outcome, are."""
    out: list[dict] = []
    sid = s["id"]
    src = f"db:signoffs#{sid}"
    preview = loads(s["preview_json"], {}) or {}
    title = _title(preview, s["operation_name"])
    decision = loads(s["decision_json"])
    owner_edit = preview.get("owner_edit") if isinstance(preview.get("owner_edit"), dict) else None
    card = ctx.card(sid)
    agent, who, prop_actor = card["agent"], card["who"], card["prop_actor"]
    agents = [agent] if agent else []
    base = {"signoff_id": sid, "signoff_title": title, "category": s["category"], "operation_name": s["operation_name"],
            "proposal_revision": s["proposal_revision"], "supersedes_id": s["supersedes_id"], "proposer": prop_actor,
            **_link_refs(ctx, s, links)}

    def to(by):
        """Who an action of `by` is addressed to: the proposing agent when the owner acts."""
        return prop_actor if ctx.actor(by) == "owner" else None

    def card_of(verb):
        return f"{verb} {who}'s card" if who else f"{verb} card"

    notes_by_id = {n["id"]: n for n in notes}
    folded: set[str] = set()

    # the owner amended a proposal: a new card replaces the old one; emitted once, on the new card
    if owner_edit and ctx.actor(owner_edit.get("by")) == "owner":
        at = _try_ts(owner_edit.get("at")) or _try_ts(s["created_at"])
        by = owner_edit.get("by")
        amend_notes = [n for n in notes if n["created_by"] == by and at
                       and abs((_dt(n["created_at"]) - _dt(at)).total_seconds()) <= NOTE_AMEND_WINDOW_S]
        folded.update(n["id"] for n in amend_notes)
        lines = [f"Edited the proposal \"{title}\"; it replaces {owner_edit.get('previous_id') or s['supersedes_id']}."]
        changes = changes_text(preview)
        if changes:
            lines.append(changes)
        for n in amend_notes:
            lines.append(f"Note: {n['body']}")
        out.append(make_event(
            src, "signoff_draft_edit", "amend", at, ctx.actor(by), f"edited {who + chr(39) + 's ' if who else ''}proposal "
            f"before answering: {title}", target=to(by), agents=agents, body="\n".join(lines), searchable=True,
            refs={**base, "previous_id": owner_edit.get("previous_id"), "amend": True,
                  "note_ids": [n["id"] for n in amend_notes]}))

    # the answer: the owner's (or the system's) decision; an agent's is a tool call in its transcript
    if isinstance(decision, dict) and not ctx.is_agent(decision.get("by")):
        at = _try_ts(decision.get("at")) or _try_ts(s["updated_at"])
        by = decision.get("by")
        text, short, folded_ids = answer_parts(preview, decision, notes_by_id)
        folded.update(folded_ids)
        verb = {"respond": "answered", "approve": "approved", "reject": "rejected"}.get(decision.get("kind"), str(decision.get("kind")))
        shown = card_text(preview)
        out.append(make_event(
            src, "signoff_answered", "decision", at, ctx.actor(by), f"{card_of(verb)}: {title}" + (f" → {short}" if short else ""),
            target=to(by), agents=agents, body=(shown + "\n\n" if shown else "") + "— " + verb + " —\n" + text, searchable=True,
            refs={**base, "decision_kind": decision.get("kind"), "selected_choices": decision.get("selected_choices"),
                  "note_ids": folded_ids, "draft_revision": decision.get("draft_revision"), "decided_by": by}))

    # draft saves before answering: only the owner's
    for d in drafts:
        if ctx.actor(d["created_by"]) != "owner":
            continue
        values = loads(d["field_values_json"], {}) or {}
        out.append(make_event(
            f"db:signoff_draft_revisions#{sid}/{d['revision']}", "signoff_draft_edit", "", norm_ts(d["created_at"]),
            "owner", f"edited {who + chr(39) + 's ' if who else ''}draft (revision {d['revision']}): {title}",
            target=prop_actor, agents=agents, body="\n".join(f"{k}: {v}" for k, v in values.items()), searchable=True,
            refs={**base, "revision": d["revision"]}))

    # the owner's notes not already folded into an answer or an amend
    for n in notes:
        if n["id"] in folded or ctx.actor(n["created_by"]) != "owner":
            continue
        out.append(make_event(
            f"db:signoff_notes#{n['id']}", "signoff_note", "", norm_ts(n["created_at"]), "owner",
            f"note on {who + chr(39) + 's card' if who else 'card'}: {title} — {n['body']}", target=prop_actor, agents=agents,
            body=n["body"], searchable=True, refs={**base, "note_id": n["id"], "note_summary": n["summary"]}))

    # the outcome
    err = loads(s["error_json"], {}) or {}
    result = loads(s["apply_result_json"], {}) or {}
    job_id = (result.get("data") or {}).get("job_id") if isinstance(result.get("data"), dict) else None
    job_id = job_id or s["execution_job_id"]
    state = s["state"]
    job_state = job["state"] if job is not None else None
    job_finished = _try_ts(job["updated_at"]) if job is not None and job_state not in ACTIVE_JOB_STATES else None
    outcome_refs = {**base, "job_id": job_id, "job_kind": job["kind"] if job is not None else None, "job_state": job_state,
                    "job_finished_at": job_finished, "error_code": err.get("code"), "superseded_by_id": s["superseded_by_id"]}
    if s["applied_at"]:
        text = f"Applied. Job {job_id}" if job_id else "Applied."
        if job is not None:
            text += f" ({job['kind']}): {job_state}" + (f" at {job_finished}" if job_finished else "")
        out.append(make_event(src, "signoff_outcome", "applied", norm_ts(s["applied_at"]), "system",
                              f"{card_of('applied')}: {title}" + (f" ({job_state})" if job_state else ""), target=prop_actor,
                              agents=agents, body=text + ".", searchable=True, refs=outcome_refs, ts_end=job_finished))
    elif state in ("failed", "cancelled", "conflicted") and not (state == "conflicted" and err.get("code") == "superseded"):
        # a card replaced by an owner amend is not an outcome of its own: the amend is on the new card
        text = err.get("message") or err.get("code") or state
        out.append(make_event(src, "signoff_outcome", state, norm_ts(s["updated_at"]), "system",
                              f"{card_of(state)}: {title}" + (f" ({err.get('code')})" if err.get("code") else ""),
                              target=prop_actor, agents=agents, body=f"{state}: {text}" + (f"\n{pretty(err)}" if err else ""),
                              searchable=True, refs=outcome_refs))
    return [e for e in out if e["ts"]]


def card_job_id(s) -> str | None:
    """The job an approved card started: the apply result names it, the execution column repeats it."""
    result = loads(s["apply_result_json"], {}) or {}
    data = result.get("data") if isinstance(result, dict) else None
    return (data.get("job_id") if isinstance(data, dict) else None) or s["execution_job_id"]


def src_signoffs(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    c = ctx.c
    has_jobs = ctx.has_table("jobs")
    dirty: set[str] = set()
    if pos.get("seq") is None:
        dirty.update(r[0] for r in c.execute(f"SELECT s.id FROM signoffs s WHERE {AGENT_CARD}"))
    else:
        dirty.update(r[0] for r in c.execute(f"SELECT s.id FROM signoffs s WHERE {AGENT_CARD} AND s.updated_sequence > ?",
                                             (pos["seq"],)))
        dirty.update(r[0] for r in c.execute(
            f"SELECT DISTINCT n.signoff_id FROM signoff_notes n JOIN signoffs s ON s.id=n.signoff_id "
            f"WHERE {AGENT_CARD} AND n.sequence > ?", (pos.get("note_seq") or 0,)))
        for table, key in (("signoff_draft_revisions", "draft_ts"), ("signoff_source_links", "link_ts")):
            where, params = newer("t.created_at", pos.get(key))
            dirty.update(r[0] for r in c.execute(
                f"SELECT DISTINCT t.signoff_id FROM {table} t JOIN signoffs s ON s.id=t.signoff_id "
                f"WHERE {AGENT_CARD} AND {where}", params))
        if has_jobs:  # a send finishes some seconds after the card was applied: its card is read again then
            where, params = newer("j.updated_at", pos.get("job_ts"))
            dirty.update(r[0] for r in c.execute(
                f"SELECT s.id FROM signoffs s JOIN jobs j ON j.id = COALESCE(json_extract(s.apply_result_json, '$.data.job_id'), "
                f"s.execution_job_id) WHERE {AGENT_CARD} AND {where}", params))
    new_pos = {
        "seq": c.execute(f"SELECT max(s.updated_sequence) FROM signoffs s WHERE {AGENT_CARD}").fetchone()[0],
        "note_seq": c.execute("SELECT max(sequence) FROM signoff_notes").fetchone()[0],
        "draft_ts": keep_max(pos.get("draft_ts"), c.execute("SELECT max(created_at) FROM signoff_draft_revisions").fetchone()[0]),
        "link_ts": keep_max(pos.get("link_ts"), c.execute("SELECT max(created_at) FROM signoff_source_links").fetchone()[0]),
        "job_ts": keep_max(pos.get("job_ts"), c.execute("SELECT max(updated_at) FROM jobs").fetchone()[0]) if has_jobs else None,
    }
    if new_pos["seq"] is None:
        new_pos["seq"] = pos.get("seq") if pos.get("seq") is not None else 0
    events: list[dict] = []
    for batch in chunks(sorted(dirty)):
        marks = _marks(batch)
        cards = c.execute(
            f"SELECT s.id, s.review_project_id, s.category, s.operation_name, s.proposal_revision, s.preview_json, s.state, "
            f"s.decision_json, s.applied_at, s.apply_result_json, s.error_json, s.supersedes_id, s.superseded_by_id, "
            f"s.created_at, s.updated_at, s.execution_job_id, s.proposer_agent_id, s.proposer_principal_id "
            f"FROM signoffs s WHERE s.id IN ({marks}) AND {AGENT_CARD}", batch).fetchall()
        notes, drafts, links = defaultdict(list), defaultdict(list), defaultdict(list)
        for r in c.execute(f"SELECT id, signoff_id, body, created_by, created_at, summary FROM signoff_notes "
                           f"WHERE signoff_id IN ({marks}) ORDER BY sequence", batch):
            notes[r["signoff_id"]].append(r)
        for r in c.execute(f"SELECT signoff_id, revision, field_values_json, created_by, created_at "
                           f"FROM signoff_draft_revisions WHERE signoff_id IN ({marks}) ORDER BY revision", batch):
            drafts[r["signoff_id"]].append(r)
        for r in c.execute(f"SELECT signoff_id, source_type, source_id, source_project_id, created_at "
                           f"FROM signoff_source_links WHERE signoff_id IN ({marks}) ORDER BY created_at", batch):
            links[r["signoff_id"]].append(r)
        jobs = {}
        job_ids = sorted({j for j in (card_job_id(s) for s in cards) if j})
        if has_jobs and job_ids:
            for part in chunks(job_ids):
                for r in c.execute(f"SELECT id, kind, state, created_at, updated_at FROM jobs WHERE id IN ({_marks(part)})", part):
                    jobs[r["id"]] = r
        for s in cards:
            events.extend(signoff_events(ctx, s, notes[s["id"]], drafts[s["id"]], links[s["id"]], jobs.get(card_job_id(s))))
    return events, new_pos


# --------------------------------------------------------------------------------------------------------------------
# owner receipts
# --------------------------------------------------------------------------------------------------------------------

def reminder_parts(ctx: Ctx, op: str, rem: dict, ts: str | None) -> tuple[str, dict]:
    """The summary and refs of an owner receipt on a reminder: its text and the occurrence it closed.

    "dismissed the reminder “call the bank” (fired 14:00 -04:00)", "snoozed the reminder “…” until 16:00 -04:00 (fired …)".
    The occurrence is the reminder_occurrences row closed by this receipt (same reminder, matching reason, within 10 s);
    without one, a dismissed or cancelled reminder's own time stands in ("due 14:00 -04:00"). The receipt carries no reminder text:
    it is read from the reminders table (``text``) when the receipt has none."""
    verb, reason = REMINDER_OPS[op]
    rid = rem.get("reminder_id") or rem.get("id")
    occ = ctx.occurrence(rid, reason, ts) if ts else None
    fired = _try_ts(occ["due_at"]) if occ is not None else None
    until = _try_ts(rem.get("snoozed_until") or rem.get("next_at") or rem.get("at")) if op in SNOOZE_OPS else None
    text = rem.get("text") or ""
    if not text and rid and ctx.has_table("reminders"):
        row = ctx.c.execute("SELECT text FROM reminders WHERE id=?", (rid,)).fetchone()
        text = row["text"] if row is not None else ""
    summary = f"{verb} the reminder “{clip(text, 110)}”"
    if until:
        summary += f" until {local_clock(until, ts)}"
    if fired:
        summary += f" (fired {local_clock(fired, ts)})"
    elif op not in SNOOZE_OPS and _try_ts(rem.get("at")):
        summary += f" (due {local_clock(_try_ts(rem.get('at')), ts)})"
    refs = {"reminder_id": rid, "reminder_text": clip(text, 240), "reminder_state": rem.get("state"), "snoozed_until": until,
            "occurrence_id": occ["id"] if occ is not None else None, "occurrence_due_at": fired,
            "occurrence_closed_at": _try_ts(occ["closed_at"]) if occ is not None else None}
    return summary, refs


def receipt_summary(ctx: Ctx, op: str, data: dict) -> str:
    verb = op.replace("_", " ")
    d = data if isinstance(data, dict) else {}
    doc = d.get("document") if isinstance(d.get("document"), dict) else None
    if op.startswith("notes_") and doc:
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        what = {"notes_create": "created", "notes_register": "registered", "notes_update": "edited", "notes_delete": "deleted"}.get(op, verb)
        return f"{what} note: {meta.get('title') or doc.get('path')}"
    if op == "agents_update":
        overrides = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
        return (f"changed settings of {ctx.pname(d.get('agent_id'))}: {len(overrides)} tool overrides, "
                f"profile revision {d.get('profile_revision')}")
    if op in ("roles_publish", "plugins_publish"):
        art = d.get("artifact") if isinstance(d.get("artifact"), dict) else {}
        return f"published {op.split('_')[0][:-1]} {art.get('id')} v{art.get('version')}"
    if op == "owner_conversation_mark_read":
        state = d.get("read_state") if isinstance(d.get("read_state"), dict) else {}
        return f"marked the chat read (through message {state.get('last_read_sequence')})"
    if op.startswith("tasks_"):
        task = d.get("task") if isinstance(d.get("task"), dict) else {}
        if task.get("title"):
            return f"{verb}: {task.get('title')}"
    for key in ("title", "name", "text", "summary", "path"):
        if isinstance(d.get(key), str) and d[key]:
            return f"{verb}: {d[key]}"
    return verb


def src_receipts(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    c = ctx.c
    where, params = newer("created_at", pos.get("ts"))
    owners = ctx.owner_ids()
    if not owners:
        return [], {"ts": pos.get("ts")}
    rows = c.execute(
        f"SELECT principal_id, target_namespace, operation_name, idempotency_key, result_json, created_at "
        f"FROM idempotency_receipts WHERE principal_id IN ({_marks(owners)}) "
        f"AND operation_name NOT IN ({_marks(SKIP_OWNER_OPS)}) AND {where}", [*owners, *SKIP_OWNER_OPS, *params]).fetchall()
    events, top = [], pos.get("ts")
    for r in rows:
        ts = _try_ts(r["created_at"])
        if not ts:
            continue
        top = keep_max(top, ts)
        result = loads(r["result_json"], {}) or {}
        data = result.get("data", result) if isinstance(result, dict) else result
        data = data if isinstance(data, dict) else {}
        op = r["operation_name"]
        key = unmarked(r["idempotency_key"])
        refs = {"operation_name": op, "receipt": key, "target_namespace": r["target_namespace"]}
        rem = data.get("reminder") if isinstance(data.get("reminder"), dict) else None
        schedule = data.get("schedule") if isinstance(data.get("schedule"), dict) else None
        if rem is None and op in REMINDER_OPS and schedule and isinstance(schedule.get("reminder"), dict):
            # A reminder schedule's own receipt: the payload sits under the schedule view.
            rem = {**schedule["reminder"], "state": schedule.get("status"), "next_at": schedule.get("next_at")}
        elif op == "schedules_remove":
            rem = None  # a session, script or broadcast schedule removed: an ordinary receipt
        agents: list[str] = []
        if op in REMINDER_OPS and rem:
            summary, extra = reminder_parts(ctx, op, rem, ts)
            refs.update(extra)
            agents = ctx.agents_among(rem.get("creator_id"), rem.get("recipient_id"))
        else:
            summary = receipt_summary(ctx, op, data)
            if op == "agents_update":
                agents = ctx.agents_among(data.get("agent_id"))
        events.append(make_event(
            f"db:idempotency_receipts#{r['principal_id']}|{r['target_namespace']}|{op}|{key}",
            "owner_action", "", ts, ctx.actor(r["principal_id"]), summary, agents=agents, refs=refs))
    return events, {"ts": keep_max(pos.get("ts"), top)}


# --------------------------------------------------------------------------------------------------------------------
# the owner's snoozes and notification dismissals (direct writes, not in receipts)
# --------------------------------------------------------------------------------------------------------------------

def _first_task_links(c: sqlite3.Connection, ids) -> dict[str, tuple[str, str | None]]:
    """{card id: (task id, task project id)} of the oldest Task link of each card."""
    out: dict[str, tuple[str, str | None]] = {}
    for batch in chunks(ids):
        for r in c.execute(f"SELECT signoff_id, source_id, source_project_id FROM signoff_source_links WHERE source_type='task' "
                           f"AND signoff_id IN ({_marks(batch)}) ORDER BY created_at DESC", batch):
            out[r["signoff_id"]] = (r["source_id"], r["source_project_id"])  # oldest wins: DESC order, last write
    return out


class Dismissal:
    """One dismissed notification and what the rule makes of it."""
    __slots__ = ("n", "ids", "known", "dismissed", "created", "age", "cls", "flag")

    def __init__(self, n, ids, known, dismissed, created, age, cls, flag):
        self.n, self.ids, self.known, self.dismissed, self.created, self.age = n, ids, known, dismissed, created, age
        self.cls, self.flag = cls, flag      # cls: replaced | hourly | snooze | owner | no_card; flag: why it is odd, or None


def _near(times: list, t: float, own_id: str, window: float = SYSTEM_DISMISS_WINDOW_S) -> bool:
    """Is there an entry (epoch, id) other than `own_id` within `window` seconds of t? `times` is sorted."""
    i = bisect_left(times, (t - window, ""))
    while i < len(times) and times[i][0] <= t + window:
        if times[i][1] != own_id:
            return True
        i += 1
    return False


def snooze_marks(ctx: Ctx) -> dict[str, list[tuple[float, float, bool]]]:
    """When each card was snoozed: {card id: [(from, to, window)]} in epoch seconds. A snooze dismisses the card's individual
    notifications at its own instant. ``signoff_attention.updated_at`` is that instant while nothing has touched the row since
    (from == to)."""
    marks: dict[str, list] = defaultdict(list)
    if ctx.has_table("signoff_attention"):
        for r in ctx.c.execute("SELECT signoff_id, updated_at FROM signoff_attention WHERE snoozed_until IS NOT NULL"):
            t = _epoch(_try_ts(r["updated_at"]))
            if t is not None:
                marks[r["signoff_id"]].append((t, t, False))
    return marks


def classify_dismissals(ctx: Ctx) -> list[Dismissal]:
    """Every dismissed notification, with the rotation rule applied (see ``SYSTEM_DISMISS_WINDOW_S``)."""
    c = ctx.c
    known = {r[0] for r in c.execute("SELECT id FROM signoffs")}
    rows = c.execute("SELECT id, kind, signoff_ids_json, created_at, dismissed_at FROM signoff_notifications").fetchall()
    by_card: dict[str, list] = defaultdict(list)
    summaries: list = []
    for n in rows:
        created = _epoch(_try_ts(n["created_at"]))
        if created is None:
            continue
        for sid in loads(n["signoff_ids_json"], []) or []:
            by_card[sid].append((created, n["id"]))
        if n["kind"] == "summary":
            summaries.append((created, n["id"]))
    summaries.sort()
    for lst in by_card.values():
        lst.sort()
    marks = snooze_marks(ctx)
    out = []
    for n in rows:
        dismissed = _try_ts(n["dismissed_at"])
        if not dismissed:
            continue
        ids = [i for i in (loads(n["signoff_ids_json"], []) or []) if isinstance(i, str)]
        d, created = _epoch(dismissed), _epoch(_try_ts(n["created_at"]))
        age = d - created if created is not None else None
        in_extract = [i for i in ids if i in known]
        flag = None
        if not in_extract:
            cls = "no_card"
        elif any(_near(by_card[i], d, n["id"]) for i in ids) or (n["kind"] == "summary" and _near(summaries, d, n["id"])):
            cls = "replaced"
        elif age is not None and ROTATION_AGE_S[0] <= age <= ROTATION_AGE_S[1]:
            cls = "hourly"
        elif any(lo - SYSTEM_DISMISS_WINDOW_S <= d <= hi + SYSTEM_DISMISS_WINDOW_S and (n["kind"] == "individual" or not window)
                 for i in ids for lo, hi, window in marks.get(i, ())):
            cls = "snooze"
        else:
            cls = "owner"
            if age is None:
                flag = "no created_at"
            elif age < 0:
                flag = "dismissed before it was created"
            elif NEAR_ROTATION_AGE_S[0] <= age <= NEAR_ROTATION_AGE_S[1]:
                flag = f"age {age:.0f} s is near the rotation band"
        out.append(Dismissal(n, ids, in_extract, dismissed, created, age, cls, flag))
    return out


def src_signoff_notifications(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """notification_dismiss: the owner dismissed the notification of a card (or of a summary naming it). The table keeps no
    actor, so the system's dismissals are told apart by the rule in ``classify_dismissals``: the hourly rotation (a successor
    created within 3 s, a summary replaced by a summary, an age of 3,500-3,700 s) and the dismissals a snooze makes are left out;
    what remains is the owner's, by inference (``refs.attribution = 'inferred'``)."""
    c = ctx.c
    bound = lower_bound(pos.get("ts"))
    top = pos.get("ts")
    counts: Counter = Counter()
    wanted = []
    for dm in classify_dismissals(ctx):
        top = keep_max(top, dm.dismissed)
        if bound is not None and dm.dismissed[:23] + "Z" <= bound:
            continue
        counts[dm.cls] += 1
        if dm.cls == "owner":
            wanted.append(dm)
    links = _first_task_links(c, sorted({dm.known[0] for dm in wanted}))
    events = []
    for dm in wanted:
        n, ids = dm.n, dm.known
        card = ctx.card(ids[0])
        task_id, task_project = links.get(ids[0], (None, None))
        task_title, task_project = ctx.task(task_id, task_project)
        proposers = sorted({ctx.card(i)["prop_actor"] or "" for i in ids} - {""})
        agents = [a for a in dict.fromkeys(ctx.card(i)["agent"] for i in ids) if a]
        head = f"dismissed the {n['kind']} notification" + (f" on {card['who']}'s card" if card["who"] else "")
        events.append(make_event(
            f"db:signoff_notifications#{n['id']}", "owner_action", "notification_dismiss", dm.dismissed, "owner",
            f"{head}: {card['title']}" + (f" (+{len(ids) - 1} more)" if len(ids) > 1 else ""),
            target=card["prop_actor"], agents=agents,
            refs={"notification_id": n["id"], "notification_kind": n["kind"], "signoff_id": ids[0],
                  "signoff_title": card["title"], "signoff_ids": ids if len(ids) > 1 else None,
                  "notification_created_at": _try_ts(n["created_at"]), "proposer": card["prop_actor"],
                  "proposers": proposers if len(proposers) > 1 else None, "task_id": task_id, "task_title": task_title,
                  "project_id": task_project, "attribution": "inferred",
                  "age_s": round(dm.age) if dm.age is not None else None, "rule_note": dm.flag}))
    return events, {"ts": top, "last_run": dict(counts)}


def src_signoff_attention(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """signoff_snooze: the owner snoozed a card. The row is overwritten in place, so only the latest snooze of a card is known,
    and ``updated_at`` is the snooze time only while nothing touched the row since (``refs.ts_approximate``)."""
    c = ctx.c
    where, params = newer("a.updated_at", pos.get("ts"))
    rows = c.execute(
        f"SELECT a.signoff_id, a.snoozed_until, a.updated_at, a.revision FROM signoff_attention a "
        f"JOIN signoffs s ON s.id=a.signoff_id WHERE a.snoozed_until IS NOT NULL AND {where}", params).fetchall()
    links = _first_task_links(c, [r["signoff_id"] for r in rows])
    events, top = [], pos.get("ts")
    for r in rows:
        ts, until = _try_ts(r["updated_at"]), _try_ts(r["snoozed_until"])
        if not ts:
            continue
        top = keep_max(top, ts)
        card = ctx.card(r["signoff_id"])
        task_id, task_project = links.get(r["signoff_id"], (None, None))
        task_title, task_project = ctx.task(task_id, task_project)
        who = f" {card['who']}'s card" if card["who"] else ""
        events.append(make_event(
            f"db:signoff_attention#{r['signoff_id']}", "owner_action", "signoff_snooze", ts, "owner",
            f"snoozed{who} until {(until or '?')[:16]}: {card['title']}", target=card["prop_actor"], agent_id=card["agent"],
            refs={"signoff_id": r["signoff_id"], "signoff_title": card["title"], "snoozed_until": until, "ts_approximate": True,
                  "attention_revision": r["revision"], "proposer": card["prop_actor"], "task_id": task_id,
                  "task_title": task_title, "project_id": task_project}))
    return events, {"ts": top}


# --------------------------------------------------------------------------------------------------------------------
# messages: agent messages, thread comments, Telegram
# --------------------------------------------------------------------------------------------------------------------

def _telegram_copy_id(body: str) -> str | None:
    """The Telegram row id a direct-message copy of an owner Telegram message names in its first line, or None."""
    if body.startswith("[Telegram message ") and "]" in body:
        return body[18:body.index("]")]
    return None


def src_agent_messages(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """Every direct message whose sender is not an agent with a captured transcript (the owner, the system), whoever it was
    sent to. An agent's own messages are tool calls in its transcript. The owner's Telegram message is also written as a direct
    message to the agent; when ``telegram_in`` has that Telegram row, ``telegram_in`` is its one record and the copy is skipped."""
    c = ctx.c
    after = pos.get("event_id")
    rows = c.execute(
        "SELECT m.id, m.event_id, m.project_id, m.sender_id, m.recipient_id, m.reply_to, m.thread_id, m.body, m.summary, "
        "m.created_at FROM agent_messages m WHERE (? IS NULL OR m.event_id > ?) "
        "AND NOT EXISTS (SELECT 1 FROM native_captures n WHERE n.agent_id = m.sender_id) ORDER BY m.event_id",
        (after, after)).fetchall()
    tg_ids = ({r[0] for r in c.execute("SELECT id FROM telegram_messages WHERE direction='inbound'")}
              if rows and ctx.has_table("telegram_messages") else set())
    events, top = [], after
    for r in rows:
        top = max(top or 0, r["event_id"])
        body = r["body"] or ""
        if _telegram_copy_id(body) in tg_ids and r["sender_id"] in ctx.owner_ids():
            continue
        ts = _try_ts(r["created_at"])
        if not ts:
            continue
        agents = ctx.agents_among(r["recipient_id"], r["sender_id"])
        events.append(make_event(
            f"db:agent_messages#{r['id']}", "agent_message", "", ts, ctx.actor(r["sender_id"]), r["summary"] or body,
            target=ctx.actor(r["recipient_id"]), agent_id=r["recipient_id"] if ctx.is_agent(r["recipient_id"]) else None,
            agents=agents, body=body, searchable=True,
            refs={"agent_message_id": r["id"], "thread_id": r["thread_id"], "reply_to": r["reply_to"],
                  "inbox_event_id": r["event_id"], "project_id": r["project_id"], "sender_id": r["sender_id"],
                  "recipient_id": r["recipient_id"]}))
    mx = c.execute("SELECT max(event_id) FROM agent_messages").fetchone()[0]
    return events, {"event_id": max(top or 0, mx or 0)}


def src_thread_comments(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """Task-thread comments by the owner or the system. Comments by agents are tool calls in their transcripts; relay copies
    (``attribution_json.kind`` in ``RELAY_KINDS``) record the owner's words, whose original is already a message. The agents
    a comment concerns are the agents its inbox event was delivered to."""
    c = ctx.c
    where, params = newer("t.created_at", pos.get("ts"))
    rows = c.execute(
        f"SELECT t.project_id, t.id, t.item_type, t.item_id, t.body, t.summary, t.author_id, t.recorder_id, t.attribution_json, "
        f"t.event_id, t.created_at FROM thread_messages t WHERE t.kind='comment' AND t.author_id IS NOT NULL "
        f"AND t.author_id NOT IN (SELECT id FROM principals WHERE kind = 'agent') "
        f"AND coalesce(json_extract(t.attribution_json,'$.kind'),'') NOT IN ({_marks(RELAY_KINDS)}) AND {where}",
        [*RELAY_KINDS, *params]).fetchall()
    delivered: dict[int, list[str]] = defaultdict(list)
    event_ids = sorted({r["event_id"] for r in rows if r["event_id"] is not None})
    for batch in chunks(event_ids):
        for d in c.execute(f"SELECT event_id, agent_id FROM inbox_deliveries WHERE event_id IN ({_marks(batch)}) ORDER BY agent_id",
                           batch):
            delivered[d["event_id"]].append(d["agent_id"])
    events, top = [], pos.get("ts")
    for r in rows:
        ts = _try_ts(r["created_at"])
        if not ts:
            continue
        top = keep_max(top, ts)
        attr = loads(r["attribution_json"], {}) or {}
        task_id = r["item_id"] if r["item_type"] == "task" else None
        title, task_project = ctx.task(task_id, r["project_id"])
        project_id = r["project_id"] or task_project
        first = (r["body"] or "").strip().splitlines()[0] if (r["body"] or "").strip() else ""
        events.append(make_event(
            f"db:thread_messages#{r['project_id'] or '-'}/{r['id']}", "thread_comment", "", ts, ctx.actor(r["author_id"]),
            f"{title or r['item_type'] + ' ' + r['item_id']}: {first}", agents=delivered.get(r["event_id"], ()),
            body=r["body"], searchable=True,
            refs={"thread_message_id": r["id"], "item_type": r["item_type"], "item_id": r["item_id"], "task_id": task_id,
                  "task_title": title, "project_id": project_id,
                  "recorder_id": r["recorder_id"] if r["recorder_id"] != r["author_id"] else None,
                  "attribution_kind": attr.get("kind"), "audience": attr.get("audience"), "inbox_event_id": r["event_id"]}))
    return events, {"ts": keep_max(pos.get("ts"), top)}


def src_telegram(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """Inbound owner Telegram messages. A message to an agent names it (``agent_id``); a reply on a card's post names the card's
    proposer through the post row (exact; no post row, no link)."""
    c = ctx.c
    where, params = newer("created_at", pos.get("ts"))
    rows = c.execute(
        f"SELECT id, chat_name, telegram_message_id, agent_id, purpose, body, body_redacted, sensitive, reply_to_id, "
        f"reply_to_telegram_id, update_id, occurred_at, created_at FROM telegram_messages "
        f"WHERE direction='inbound' AND {where}", params).fetchall()
    # the direct-message copy of each owner Telegram message names the Telegram row in its first line
    copies = {}
    if rows:
        owners = ctx.owner_ids()
        for r in c.execute(f"SELECT id, event_id, substr(body, 19, instr(body, ']') - 19) AS tg FROM agent_messages "
                           f"WHERE sender_id IN ({_marks(owners)}) AND body LIKE '[Telegram message %'", owners):
            copies[r["tg"]] = (r["id"], r["event_id"])
    has_posts = ctx.has_table("telegram_signoff_posts")
    events, top = [], pos.get("ts")
    for r in rows:
        created = _try_ts(r["created_at"])
        ts = _try_ts(r["occurred_at"]) or created
        if not ts:
            continue
        top = keep_max(top, created)
        signoff_id = note_id = agent = None
        if r["purpose"] == "signoff_reply":
            if has_posts and r["reply_to_id"]:
                post = c.execute("SELECT signoff_id FROM telegram_signoff_posts WHERE message_id=?", (r["reply_to_id"],)).fetchone()
                if post is not None:
                    signoff_id = post["signoff_id"]
                    card = ctx.card(signoff_id)
                    agent = card["agent"] if card else None
                    if r["body"]:  # the note the reply was saved as, for the link to the card
                        hit = c.execute(
                            f"SELECT id FROM signoff_notes WHERE signoff_id=? AND created_by IN ({_marks(ctx.owner_ids())}) "
                            f"AND body=? ORDER BY abs(julianday(created_at) - julianday(?)) LIMIT 1",
                            (signoff_id, *ctx.owner_ids(), r["body"], r["created_at"])).fetchone()
                        note_id = hit["id"] if hit else None
        elif ctx.is_agent(r["agent_id"]):
            agent = r["agent_id"]
        body = r["body"]
        copy = copies.get(r["id"])
        events.append(make_event(
            f"db:telegram_messages#{r['id']}", "telegram_in", "", ts, "owner", body if body else "(body not stored: redacted)",
            target="agent:" + agent if agent else None, agent_id=agent, body=body, searchable=True,
            refs={"telegram_message_id": r["id"], "provider_message_id": r["telegram_message_id"], "purpose": r["purpose"],
                  "chat_name": r["chat_name"], "received_at": created, "reply_to_id": r["reply_to_id"],
                  "reply_to_provider_id": r["reply_to_telegram_id"], "update_id": r["update_id"],
                  "agent_message_id": copy[0] if copy else None, "inbox_event_id": copy[1] if copy else None,
                  "signoff_id": signoff_id, "signoff_note_id": note_id}))
    return events, {"ts": keep_max(pos.get("ts"), top)}


# --------------------------------------------------------------------------------------------------------------------
# inbox deliveries and attention reminders
# --------------------------------------------------------------------------------------------------------------------

def src_inbox(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    """One ``inbox_event`` per delivery (an inbox event and the agent it was delivered to), with the acknowledgement, the
    outcome and the nudge attempt that carried it."""
    c = ctx.c
    dirty: set[int] = set()
    after = pos.get("event_id")
    dirty.update(r[0] for r in c.execute(
        "SELECT DISTINCT e.id FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id WHERE (? IS NULL OR e.id > ?)",
        (after, after)))
    if after is not None:
        where, params = newer("d.acknowledged_at", pos.get("ack_ts"))
        dirty.update(r[0] for r in c.execute(
            f"SELECT d.event_id FROM inbox_deliveries d WHERE d.acknowledged_at IS NOT NULL AND {where}", params))
        # an attempt prepared after the last run names events that were already emitted: refresh their nudge refs
        where, params = newer("prepared_at", pos.get("attempt_ts"))
        for r in c.execute(f"SELECT event_ids_json FROM inbox_nudge_attempts WHERE {where}", params):
            dirty.update(e for e in (loads(r["event_ids_json"], []) or []) if isinstance(e, int))

    # the attempts that name these events: none was prepared before the earliest of them was created
    attempts: dict[tuple[str, int], list[sqlite3.Row]] = defaultdict(list)
    created = [t for batch in chunks(sorted(dirty)) for r in c.execute(
        f"SELECT created_at FROM inbox_events WHERE id IN ({_marks(batch)})", batch) if (t := _try_ts(r[0]))]
    if created:
        where, params = newer("prepared_at", min(created))
        for a in c.execute(f"SELECT id, agent_id, kind, state, reason, prepared_at, event_ids_json FROM inbox_nudge_attempts "
                           f"WHERE {where} ORDER BY prepared_at", params):
            for eid in loads(a["event_ids_json"], []) or []:
                if isinstance(eid, int):
                    attempts[(a["agent_id"], eid)].append(a)

    events: list[dict] = []
    for batch in chunks(sorted(dirty)):
        for r in c.execute(
            f"SELECT e.id, e.project_id, e.source_type, e.source_id, e.source_revision, e.actor_id, e.event_type, e.summary, "
            f"e.created_at, d.agent_id, d.acknowledged_at, d.outcome, d.required FROM inbox_events e "
            f"JOIN inbox_deliveries d ON d.event_id=e.id WHERE e.id IN ({_marks(batch)})", batch):
            ts = _try_ts(r["created_at"])
            if not ts:
                continue
            att = attempts.get((r["agent_id"], r["id"]), [])
            sent = [a for a in att if a["state"] == "submitted"] or att
            task_id = r["source_id"] if r["source_type"] == "tasks" else None
            title, task_project = ctx.task(task_id, r["project_id"])
            text = r["summary"] or ""
            events.append(make_event(
                f"db:inbox_deliveries#{r['id']}/{r['agent_id']}", "inbox_event", "", ts, ctx.actor(r["actor_id"]),
                f"{r['event_type']} · {r['source_type']} · {text}", target="agent:" + r["agent_id"], agent_id=r["agent_id"],
                body=text if len(text) > 150 else None, searchable=True,
                refs={"inbox_event_id": r["id"], "event_type": r["event_type"], "source_type": r["source_type"],
                      "source_id": r["source_id"], "source_revision": r["source_revision"], "project_id": r["project_id"],
                      "task_id": task_id, "task_title": title,
                      "signoff_id": r["source_id"] if r["source_type"] == "signoffs" else None,
                      "acknowledged_at": _try_ts(r["acknowledged_at"]), "outcome": r["outcome"] or None,
                      "required": bool(r["required"]), "nudge_attempt_id": sent[0]["id"] if sent else None,
                      "nudge_attempts": len(att) if len(att) > 1 else None,
                      "nudge_attempt_ids": [a["id"] for a in att[-NUDGE_IDS_SHOWN:]] if len(att) > 1 else None,
                      "nudge_reason": sent[0]["reason"] if sent else None}))
    top_event = c.execute("SELECT max(e.id) FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id").fetchone()[0]
    top_ack = c.execute("SELECT max(acknowledged_at) FROM inbox_deliveries").fetchone()[0]
    top_attempt = c.execute("SELECT max(prepared_at) FROM inbox_nudge_attempts").fetchone()[0]
    return events, {
        "event_id": max(top_event or 0, after or 0),
        "ack_ts": keep_max(pos.get("ack_ts"), top_ack),
        "attempt_ts": keep_max(pos.get("attempt_ts"), top_attempt),
    }


def src_attention_reminders(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    c = ctx.c
    where, params = newer("delivered_at", pos.get("ts"))
    rows = c.execute(
        f"SELECT id, agent_id, kind, focus_generation, sequence, state, route, native_input_id, due_at, not_before, delivered_at "
        f"FROM attention_reminders WHERE delivered_at IS NOT NULL AND {where}", params).fetchall()
    events, top = [], pos.get("ts")
    for r in rows:
        ts = _try_ts(r["delivered_at"])
        if not ts:
            continue
        top = keep_max(top, ts)
        events.append(make_event(
            f"db:attention_reminders#{r['id']}", "inbox_event", "attention", ts, "system",
            f"attention reminder ({r['kind']}) delivered via {r['route'] or 'unknown route'}", target="agent:" + r["agent_id"],
            agent_id=r["agent_id"],
            refs={"attention_reminder_id": r["id"], "reminder_kind": r["kind"], "route": r["route"],
                  "focus_generation": r["focus_generation"], "sequence": r["sequence"], "state": r["state"],
                  "native_input_id": r["native_input_id"], "source_key": f"attention:{r['id']}",
                  "due_at": _try_ts(r["due_at"]), "not_before": _try_ts(r["not_before"])}))
    return events, {"ts": keep_max(pos.get("ts"), top)}


# --------------------------------------------------------------------------------------------------------------------
# sessions: processes and compactions
# --------------------------------------------------------------------------------------------------------------------

def src_sessions(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    c = ctx.c
    w1, p1 = newer("observed_at", pos.get("observed"))
    w2, p2 = newer("ended_at", pos.get("ended"))
    rows = c.execute(
        f"SELECT id, agent_id, provider, conversation_id, generation, transport, process_pid, owner, observed_at, ended_at, "
        f"end_reason, final_captured_at FROM native_sessions WHERE (({w1}) OR ({w2}))", p1 + p2).fetchall()
    events, top_o, top_e = [], pos.get("observed"), pos.get("ended")
    for r in rows:
        start, end = _try_ts(r["observed_at"]), _try_ts(r["ended_at"])
        top_o, top_e = keep_max(top_o, start), keep_max(top_e, end)
        agent = r["agent_id"]
        refs = {"native_session_id": r["id"], "conversation_id": r["conversation_id"], "generation": r["generation"],
                "provider": r["provider"], "transport": r["transport"], "process_pid": r["process_pid"], "host": r["owner"]}
        src = f"db:native_sessions#{r['id']}"
        if start:
            events.append(make_event(
                src, "process_start", "", start, "system",
                f"{r['provider']} process started ({r['transport']}, generation {r['generation']})", agent_id=agent,
                conversation_id=r["conversation_id"], refs=refs))
        if end:
            seconds = (_dt(end) - _dt(start)).total_seconds() if start else None
            events.append(make_event(
                src, "process_end", "", end, "system",
                f"{r['provider']} process ended: {r['end_reason'] or 'no reason recorded'}"
                + (f" after {int(seconds)} s" if seconds is not None else ""), agent_id=agent,
                conversation_id=r["conversation_id"],
                refs={**refs, "end_reason": r["end_reason"], "final_captured_at": _try_ts(r["final_captured_at"]),
                      "duration_s": round(seconds, 3) if seconds is not None else None}))
    return events, {"observed": top_o, "ended": top_e}


def filing_text(filing: dict) -> str:
    stop = filing.get("stopped") if isinstance(filing.get("stopped"), dict) else {}
    lines = [f"{k}: {stop[k]}" for k in ("doing", "last_action", "next_action", "waiting_on") if stop.get(k)]
    lines.append("filed: " + ", ".join(f"{len(filing[k])} {k}" for k in ("messages", "tasks", "workers")
                                       if isinstance(filing.get(k), list)))
    return "\n".join(lines)


def src_compactions(ctx: Ctx, pos: dict) -> tuple[list[dict], dict]:
    c = ctx.c
    parts, params = [], []
    for col, key in (("requested_at", "requested"), ("filed_at", "filed"), ("opened_at", "opened")):
        where, p = newer(col, pos.get(key))
        parts.append(f"({where})")
        params += p
    rows = c.execute(
        f"SELECT id, agent_id, reason, requested_at, request_json, filed_at, filing_json, opened_at, opened_json FROM compactions "
        f"WHERE {' OR '.join(parts)}", params).fetchall()
    top = {"requested": pos.get("requested"), "filed": pos.get("filed"), "opened": pos.get("opened")}
    events: list[dict] = []
    for r in rows:
        req, filing, opened = loads(r["request_json"], {}) or {}, loads(r["filing_json"], {}) or {}, loads(r["opened_json"], {}) or {}
        old_conv = req.get("session_id") or opened.get("closed")
        new_conv = opened.get("session")
        src = f"db:compactions#{r['id']}"
        agent = r["agent_id"]
        refs = {"compaction_id": r["id"], "prev_conversation": old_conv, "next_conversation": new_conv,
                "tokens": req.get("tokens"), "limit": req.get("limit"), "window": req.get("window"), "reason": r["reason"]}
        t = _try_ts(r["requested_at"])
        if t:
            top["requested"] = keep_max(top["requested"], t)
            events.append(make_event(
                src, "compaction", "requested", t, "system",
                f"compaction requested at {req.get('tokens')} tokens (limit {req.get('limit')})", agent_id=agent,
                conversation_id=old_conv, refs={**refs, "phase": "requested"}))
        t = _try_ts(r["filed_at"])
        if t:
            top["filed"] = keep_max(top["filed"], t)
            doing = (filing.get("stopped") or {}).get("doing") if isinstance(filing.get("stopped"), dict) else None
            events.append(make_event(
                src, "compaction", "filed", t, "agent:" + agent, "compaction filed" + (f": {doing}" if doing else ""),
                agent_id=agent, body=filing_text(filing), searchable=True, conversation_id=old_conv,
                refs={**refs, "phase": "filed"}))
        t = _try_ts(r["opened_at"])
        if t:
            top["opened"] = keep_max(top["opened"], t)
            events.append(make_event(
                src, "compaction", "opened", t, "system",
                f"new conversation opened: {str(new_conv)[:8]} (closed {str(old_conv)[:8]})", agent_id=agent,
                conversation_id=new_conv, refs={**refs, "phase": "opened"}))
    return events, top


# --------------------------------------------------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------------------------------------------------

SOURCES = (
    ("db:signoffs", src_signoffs),
    ("db:signoff_notifications", src_signoff_notifications),
    ("db:signoff_attention", src_signoff_attention),
    ("db:idempotency_receipts", src_receipts),
    ("db:agent_messages", src_agent_messages),
    ("db:thread_messages", src_thread_comments),
    ("db:telegram_messages", src_telegram),
    ("db:inbox", src_inbox),
    ("db:attention_reminders", src_attention_reminders),
    ("db:native_sessions", src_sessions),
    ("db:compactions", src_compactions),
)
# Tables a source cannot run without (the Telegram tables belong to the optional Telegram add-on), and tables it only enriches
# from. When an optional table appears later, the source reads everything again (its position is dropped), so the new refs
# reach rows already written.
REQUIRES = {"db:signoff_notifications": ("signoff_notifications",), "db:signoff_attention": ("signoff_attention",),
            "db:telegram_messages": ("telegram_messages",), "db:attention_reminders": ("attention_reminders",)}
OPTIONAL = {"db:signoffs": ("jobs",), "db:telegram_messages": ("telegram_signoff_posts",)}
RESUME = "db:_resume"      # the source a run cut short by its budget starts with next time


@dataclass
class RecordsResult:
    """What one ``index_records`` call did. ``more`` is True when the time budget ended it before every source was read.
    ``errors`` names a source that failed and why: its position did not move, so the next call reads it again."""
    written: int = 0
    kinds: Counter = field(default_factory=Counter)
    sources: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)
    errors: dict = field(default_factory=dict)
    more: bool = False
    rebuilt: bool = False
    seconds: float = 0.0


def index_records(database, trace: sqlite3.Connection, *, budget_seconds: float | None = None, only=None,
                  monotonic=time.monotonic) -> RecordsResult:
    """Read what is new in the operations database and write its records events into the Trace store.

    ``database.read()`` must give a read unit whose ``connection`` returns ``sqlite3.Row`` rows; each source reads in one such
    unit (one snapshot), so a live database that keeps changing never gives a source a torn view. ``trace`` is a connection to
    the Trace store, with the section 1 tables. Events are written in batches of ``WRITE_BATCH`` rows, each its own short
    transaction, and a source's position is saved only after its last batch: a crash in between re-reads that source, which is
    harmless. When ``budget_seconds`` is given, the run stops between sources once the budget is spent (after at least one
    source), remembers the next source and sets ``more``; the next call starts there, so every call makes progress however
    small the budget. A call that reaches the last source ends the cycle. ``only`` is a set of source names to run."""
    started = monotonic()
    result = RecordsResult()
    if not only and get_version(trace) != LOGIC_VERSION:
        purge(trace)
        set_position(trace, PRODUCER, "db:_logic", json.dumps({"v": LOGIC_VERSION}))
        result.rebuilt = True
    names = [name for name, _ in SOURCES]
    resume = get_position(trace, PRODUCER, RESUME) if not only else None
    first = names.index(resume) if resume in names else 0
    for name, fn in SOURCES[first:]:
        if only and name not in only:
            continue
        if budget_seconds is not None and monotonic() - started >= budget_seconds and (result.sources or result.skipped):
            result.more = True
            set_position(trace, PRODUCER, RESUME, name)
            break
        t0 = monotonic()
        try:
            with database.read() as uow:
                ctx = Ctx(uow.connection)
                missing = [t for t in REQUIRES.get(name, ()) if not ctx.has_table(t)]
                if missing:
                    result.skipped.append(name)
                    continue
                optional = [t for t in OPTIONAL.get(name, ()) if ctx.has_table(t)]
                pos = loads(get_position(trace, PRODUCER, name), {}) or {}
                if name in OPTIONAL and pos.get("_opt", []) != optional:
                    pos = {}  # an optional table appeared or went away: read this source again
                events, new_pos = fn(ctx, pos)
            if name in OPTIONAL:
                new_pos["_opt"] = optional
            for batch in chunks(events):
                upsert(trace, batch)
            set_position(trace, PRODUCER, name, json.dumps(new_pos, sort_keys=True))
        except Exception as exc:       # one source that cannot be read must not stop the others
            LOG.exception("The Trace records source %s failed", name)
            result.errors[name] = f"{type(exc).__name__}: {exc}"
            continue
        kinds = Counter(e["kind"] for e in events)
        result.written += len(events)
        result.kinds.update(kinds)
        result.sources[name] = {"emitted": len(events), "seconds": round(monotonic() - t0, 3), "kinds": dict(kinds)}
    if not result.more and resume:
        set_position(trace, PRODUCER, RESUME, "")      # the cycle that was cut short has now reached its end
    result.seconds = round(monotonic() - started, 3)
    return result


def get_version(trace: sqlite3.Connection) -> int | None:
    """The logic version this producer last ran with on this store, or None when it never ran."""
    return (loads(get_position(trace, PRODUCER, "db:_logic"), {}) or {}).get("v")
