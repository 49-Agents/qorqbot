from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
import json
import logging
from operator import itemgetter
import re
import sqlite3
import time

from qorqut_operations import local_time
from qorqut.oncall.actions import unmarked

from . import store
from .store import ensure_schema, event_id, get_position, loads, norm_ts, one_line, part, set_position, upsert  # noqa: F401

LOG = logging.getLogger(__name__)
PRODUCER = store.PRODUCER_RECORDS
# Raise it when the rules below change: the next run then writes this producer's rows again from nothing.
LOGIC_VERSION = 1
FULL = store.RECORDS_FULL
KINDS = frozenset(FULL)
# Owner receipts that another kind already tells.
SKIP_OWNER_OPS = ("signoffs_respond", "signoffs_review", "signoffs_amend", "signoffs_draft_save", "signoffs_comment",
                  "owner_conversation_send", "agents_message_send", "tasks_comment")
RELAY_KINDS = ("explicit_owner_statement", "owner_intent")  # comments in which an agent records the owner's words
ACTIVE_JOB_STATES = ("queued", "running", "applying", "retrying", "claimed", "pending")
# signoff_notifications keeps no actor. A dismissal within 3 s of a successor's creation, or at the age of the hourly rotation,
# is the system's; one within 3 s of a snooze belongs to the snooze; every other one is taken for the owner's.
DISMISS_WINDOW_S = 3.0
ROTATION_AGE_S = (3500, 3700)
NEAR_ROTATION_AGE_S = (3400, 3800)
OVERLAP = timedelta(minutes=10)  # read again behind a time position, for rows that were committed late
NOTE_AMEND_WINDOW_S = 5.0
WRITE_BATCH = 500
NUDGE_IDS_SHOWN = 20
# What the owner did, which is also the close_reason of the reminder's occurrence. Old receipts have the reminders_ names.
REMINDER_OPS = {"reminders_dismiss": "dismissed", "reminders_snooze": "snoozed", "reminders_cancel": "cancelled",
                "schedules_message_dismiss": "dismissed", "schedules_message_snooze": "snoozed", "schedules_remove": "cancelled"}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()  # strftime would follow the locale
IS_AGENT = "(SELECT id FROM principals WHERE kind = 'agent')"
AGENT_CARD = f"COALESCE(s.proposer_agent_id, s.proposer_principal_id) IN {IS_AGENT}"
CARD_JOB = "COALESCE(json_extract(s.apply_result_json, '$.data.job_id'), s.execution_job_id)"


def marks(items) -> str:
    return ",".join("?" * len(items))


def chunks(items):
    items = list(items)
    for start in range(0, len(items), WRITE_BATCH):
        yield items[start:start + WRITE_BATCH]


def instant(value) -> datetime:
    if (ts := norm_ts(value)) is None:
        raise ValueError("empty timestamp")
    return datetime.strptime(ts, store.TS_FORMAT).replace(tzinfo=timezone.utc)  # its message for a year before 1000 is reported


def valid_ts(value) -> str | None:
    try:
        return norm_ts(value)
    except (ValueError, OverflowError, OSError):
        return None


def seconds_apart(start, end) -> float:
    return (instant(end) - instant(start)).total_seconds()  # end first: its error is the one reported


def latest(*values) -> str | None:
    return max(filter(None, map(valid_ts, values)), default=None)


def lower_bound(position: str | None) -> str | None:
    return norm_ts(instant(position) - OVERLAP)[:23] + "Z" if position else None


def newer(column: str, position: str | None) -> tuple[str, list]:
    """SQL and its parameters: the column's time, in any of the database's spellings, is after the position less ``OVERLAP``."""
    bound = lower_bound(position)
    return (f"strftime('%Y-%m-%dT%H:%M:%fZ', {column}) > ?", [bound]) if bound else ("1=1", [])


def local_clock(ts: str, ref: str) -> str:
    """``14:00 -04:00`` in the installation's zone, with ``Dec 3`` before it when that is not the day of ``ref``."""
    zone = local_time.current_zone()
    moment = instant(ts).astimezone(zone)
    day = "" if moment.date() == instant(ref).astimezone(zone).date() else f"{MONTHS[moment.month - 1]} {moment.day} "
    offset = f"{moment:%z}"  # +hhmm, or +hhmmss in some zones before 1973: unlike store.offset_text this keeps the seconds
    return f"{day}{moment:%H:%M} {offset[:3]}:{offset[3:]}"


def make_event(source: str, kind: str, sub: str, ts: str, actor: str, summary: str, *, target=None, agent_id=None, agents=(),
               body: str | None = None, searchable: bool = False, conversation_id=None, refs=None, ts_end=None) -> dict:
    """One row for ``store.upsert``. ``body`` is only searched, and only when ``searchable``: the store keeps no bodies."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    refs = {key: value for key, value in (refs or {}).items() if value is not None and value != [] and value != ""}
    members = list(dict.fromkeys(agent for agent in (agent_id, *agents) if agent))
    line = one_line(summary) or kind
    return {
        "id": event_id(source, kind, sub), "ts": ts, "ts_end": ts_end,
        "agent_id": agent_id or (members[0] if len(members) == 1 else None), "actor": actor, "target": target, "kind": kind,
        "summary": line, "full": FULL[kind], "conversation_id": conversation_id, "turn_id": None,
        "refs_json": json.dumps(refs, ensure_ascii=False, sort_keys=True, separators=(",", ":")), "source": source,
        "producer": PRODUCER, "agents": members, "text": f"{line}\n{body}" if searchable and body else line}


# The queries below name columns that nothing reads, in this order and with these aliases: where a table lacks one, the source must
# fail at its query, with SQLite's own message as the reported error, before an event is written or a position moves.
# For the same reason a few texts are joined with +: a NULL there must fail the source, where an f-string would store "None".

class Ctx:
    def __init__(self, ops: sqlite3.Connection):
        self.c = ops
        self._cards, self._titles = {}, {}

    @cached_property
    def tables(self) -> set[str]:
        return {row[0] for row in self.c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}

    @cached_property
    def principals(self) -> dict[str, tuple]:
        return {ident: (kind, name) for ident, kind, name in self.c.execute("SELECT id, kind, display_name FROM principals")}

    @cached_property
    def owner_ids(self) -> list[str]:
        ids = {ident for ident, (kind, _) in self.principals.items() if kind == "human"}
        if "installation" in self.tables:
            ids.update(row[0] for row in self.c.execute("SELECT owner_principal_id FROM installation LIMIT 1") if row[0])
        return sorted(ids)

    def name(self, ident) -> str:
        return "" if ident is None else self.principals.get(ident, ("", ""))[1] or ident[:8]

    def is_agent(self, ident) -> bool:
        return bool(ident) and self.principals.get(ident, ("",))[0] == "agent"

    def actor(self, ident) -> str:
        if ident is not None and ident in self.owner_ids:
            return "owner"
        # Not is_agent, which takes any empty value for no agent: here only None is nobody.
        return f"agent:{ident}" if ident is not None and self.principals.get(ident, ("",))[0] == "agent" else "system"

    def agents_among(self, *ids) -> list[str]:
        return [ident for ident in ids if self.is_agent(ident)]

    def one(self, sql, *params):
        return self.c.execute(sql, params).fetchone()

    def top(self, column, table):
        return self.one(f"SELECT max({column}) FROM {table}")[0]

    def among(self, sql, ids):
        """The rows for all ``ids``; ``{}`` in ``sql`` takes the marks of a batch of them."""
        for batch in chunks(ids):
            yield from self.c.execute(sql.format(marks(batch)), batch)

    def since(self, sql, column, pos, *params):
        """The rows newer than the position's ``ts``, each with its time from ``column``, and the next position; ``{}`` in ``sql``
        takes the condition."""
        where, bound = newer(column, pos.get("ts"))
        name = column.rpartition(".")[2]
        rows = [(row, ts) for row in self.c.execute(sql.format(where), (*params, *bound)) if (ts := valid_ts(row[name]))]
        return rows, {"ts": latest(pos.get("ts"), *(ts for _, ts in rows))}

    def card(self, ident) -> dict | None:
        """The title and the proposing agent: its id, actor form and ``Name's ``, all empty for a human's card."""
        if ident not in self._cards:
            row = self.one("SELECT preview_json, operation_name, proposer_agent_id, proposer_principal_id FROM signoffs WHERE id=?", ident)
            if row:
                preview, proposer = loads(row["preview_json"]) or {}, row["proposer_agent_id"] or row["proposer_principal_id"]
                agent = proposer if self.is_agent(proposer) else None
                row = {"title": preview.get("title") or part(preview, "input").get("title") or row["operation_name"], "agent": agent,
                       "actor": agent and f"agent:{agent}", "whose": f"{self.name(agent)}'s " if agent else ""}
            self._cards[ident] = row
        return self._cards[ident]

    def task_refs(self, task_id, project_id) -> dict:
        """A task id is only unique within its project; no project is the global scope."""
        key = task_id, project_id
        if task_id and key not in self._titles:
            self._titles[key] = self.one("SELECT title, project_id FROM tasks WHERE id=? AND project_id IS ?", *key)
        return {"task_id": task_id, "task_title": (self._titles.get(key) or [None])[0], "project_id": project_id}

    def card_refs(self, ids) -> dict[str, dict]:
        """The refs of each card, with its oldest task."""
        ids = list(ids)
        links = {row["signoff_id"]: (row["source_id"], row["source_project_id"]) for row in self.among(
            "SELECT signoff_id, source_id, source_project_id FROM signoff_source_links WHERE source_type='task' "
            "AND signoff_id IN ({}) ORDER BY created_at DESC", ids)}
        return {ident: {"signoff_id": ident, "signoff_title": self.card(ident)["title"], "proposer": self.card(ident)["actor"],
                        **self.task_refs(*links.get(ident, (None, None)))} for ident in ids}


# ----- Signoff cards

def _labels(choices, selected) -> list[str]:
    names = {choice.get("id"): choice.get("label") or choice.get("id") for choice in choices or [] if isinstance(choice, dict)}
    return [str(names.get(ident, ident)) for ident in selected or []]


def card_text(preview: dict) -> str:
    inp = preview.get("input")
    if not isinstance(inp, dict):
        lines = [str(preview.get("rationale") or "").strip(), changes_text(preview)]
        return "\n".join(filter(None, lines + [f"Effect: {effect}" for effect in preview.get("effects") or []]))

    def options(holder):
        shown = [str(choice.get("label") or choice.get("id")) for choice in holder.get("choices") or []]
        return shown and "Options: " + " | ".join(shown)

    questions, fields = inp.get("questions"), inp.get("draft_fields")
    lines = [str(inp.get("explanation") or preview.get("explanation") or "").strip()]
    if isinstance(questions, list) and questions:
        for question in questions:
            shown = options(question)
            lines += [f"Question {question.get('id')}: {question.get('prompt')}", shown and f"  {shown}"]
    else:
        lines.append(options(inp))
    if isinstance(fields, list) and fields:
        lines.append("Draft fields: " + ", ".join(
            str(f.get("label") or f.get("id") or f.get("name") or f) if isinstance(f, dict) else str(f) for f in fields))
    return "\n".join(filter(None, lines))


def changes_text(preview: dict) -> str:
    lines = []
    for change in preview.get("changes") or []:
        if isinstance(change, dict):
            resource = change.get("resource") or {}
            label = resource.get("label") or resource.get("resource_type")
            if label:
                lines.append(f"Change on {label}:")
            for f in change.get("fields") or []:
                before = f.get("before")
                lines.append(f"  {f.get('path')}: " + ("" if before in (None, "") else f"{before} → ") + str(f.get("after")))
    return "\n".join(lines)


def answer_parts(preview: dict, decision: dict, notes_by_id: dict[str, sqlite3.Row]) -> tuple[str, str, list[str]]:
    """The answer's text, its short form and the ids of the notes it includes."""
    inp, talk, folded = part(preview, "input"), decision.get("talk_first"), []

    def saved_note(ident):
        note = notes_by_id.get(ident) if ident else None
        if note is None:
            return ""
        folded.append(note["id"])
        return note["body"]

    lines, answers, values = ["Talk first"] if talk else [], decision.get("answers"), decision.get("draft_values")
    if isinstance(answers, list) and answers:
        questions = {q.get("id"): q for q in inp.get("questions") or [] if isinstance(q, dict)}
        shorts = []
        for answer in answers:
            question, status = questions.get(answer.get("question_id"), {}), answer.get("status")
            chosen = _labels(question.get("choices"), answer.get("selected_choices"))  # a chosen label can be empty text
            saved_note(answer.get("message_id"))  # it only repeats the question and the choice
            note = (answer.get("notes") or "").strip()
            said = "Not now" if status == "not_now" else ", ".join(chosen)
            shorts.append(said or one_line(note, 40) or "-")
            said = said or ("(skipped)" if status == "skipped" and not chosen else "")
            lines.append(f"{question.get('prompt') or answer.get('question_id')}:" + (f" {said}" if said or chosen else "")
                         + (f"\n  Notes: {note}" if note else ""))
        short = " | ".join(shorts)
    else:
        chosen, note = _labels(inp.get("choices"), decision.get("selected_choices")), saved_note(decision.get("message_id"))
        short = ", ".join(chosen)
        verdict = {"approve": "Approved", "reject": "Rejected"}.get(decision.get("draft_answer") or decision.get("kind"))
        said = ". ".join(filter(None, (verdict, chosen and f"Answer: {short}")))
        if not talk and (said or not note):
            lines.append(said or "Acknowledged (no choice, no note)")
        if note:
            lines.append(f"Notes: {note}")
        short = short or one_line(note, 80)
        if decision.get("draft_answer"):
            short = f"{verdict}: {short}" if short else verdict
    short = "Talk first" if talk else short
    if isinstance(values, dict) and values:
        lines += [f"Edited draft values (revision {decision.get('draft_revision')}):", *(f"  {k}: {v}" for k, v in values.items())]
        short = short or "edited draft"
    return "\n".join(lines), short, folded


def signoff_events(ctx, s, notes, drafts, links, job) -> list[dict]:
    """What an agent decided, wrote or saved is left out: its transcript has that tool call."""
    events, folded, src, card = [], set(), f"db:signoffs#{s['id']}", ctx.card(s["id"])
    preview, decision, title, whose = loads(s["preview_json"]) or {}, loads(s["decision_json"]), card["title"], card["whose"]
    tasks = [link for link in links if link["source_type"] == "task"]
    projects = [link["source_id"] for link in links if link["source_type"] == "project"]
    refs = ctx.task_refs(tasks[0]["source_id"], tasks[0]["source_project_id"]) if tasks else ctx.task_refs(None, None)
    refs.update({"signoff_id": s["id"], "signoff_title": title, "proposer": card["actor"],
                 "project_id": refs["project_id"] or (projects[0] if projects else None) or s["review_project_id"],
                 "task_ids": [link["source_id"] for link in tasks] if len(tasks) > 1 else None,
                 **{key: s[key] for key in ("category", "operation_name", "proposal_revision", "supersedes_id")}})

    def add(kind, sub, ts, actor, summary, body, more, source=src, target=card["actor"], ts_end=None):
        if ts:
            events.append(make_event(source, kind, sub, ts, actor, summary, target=target, agents=[card["agent"]], body=body,
                                     searchable=True, refs={**refs, **more}, ts_end=ts_end))

    edit = part(preview, "owner_edit")
    if edit and ctx.actor(edit.get("by")) == "owner":  # an amend makes a new card, and only that one tells it
        at = valid_ts(edit.get("at")) or valid_ts(s["created_at"])
        own = [note for note in notes if note["created_by"] == edit.get("by") and at
               and abs(seconds_apart(at, note["created_at"])) <= NOTE_AMEND_WINDOW_S]
        folded.update(note["id"] for note in own)
        lines = [f"Edited the proposal \"{title}\"; it replaces {edit.get('previous_id') or s['supersedes_id']}.", changes_text(preview)]
        add("signoff_draft_edit", "amend", at, "owner", f"edited {whose}proposal before answering: {title}",
            "\n".join([*filter(None, lines), *(f"Note: {note['body']}" for note in own)]),
            {"previous_id": edit.get("previous_id"), "amend": True, "note_ids": [note["id"] for note in own]})

    if isinstance(decision, dict) and not ctx.is_agent(decision.get("by")):
        by, kind = decision.get("by"), decision.get("kind")
        text, short, used = answer_parts(preview, decision, {note["id"]: note for note in notes})
        folded.update(used)
        verb = {"respond": "answered", "approve": "approved", "reject": "rejected"}.get(kind, str(kind))
        shown, actor = card_text(preview), ctx.actor(by)
        add("signoff_answered", "decision", valid_ts(decision.get("at")) or valid_ts(s["updated_at"]), actor,
            f"{verb} {whose}card: {title}" + (f" → {short}" if short else ""), (shown and f"{shown}\n\n") + f"— {verb} —\n{text}",
            {"decision_kind": kind, "selected_choices": decision.get("selected_choices"), "note_ids": used,
             "draft_revision": decision.get("draft_revision"), "decided_by": by}, target=card["actor"] if actor == "owner" else None)

    for draft in drafts:
        if ctx.actor(draft["created_by"]) == "owner":
            number, values = draft["revision"], loads(draft["field_values_json"]) or {}
            add("signoff_draft_edit", "", norm_ts(draft["created_at"]), "owner", f"edited {whose}draft (revision {number}): {title}",
                "\n".join(f"{key}: {value}" for key, value in values.items()), {"revision": number},
                f"db:signoff_draft_revisions#{s['id']}/{number}")
    for note in notes:
        if note["id"] not in folded and ctx.actor(note["created_by"]) == "owner":
            add("signoff_note", "", norm_ts(note["created_at"]), "owner", f"note on {whose}card: {title} — {note['body']}", note["body"],
                {"note_id": note["id"], "note_summary": note["summary"]}, f"db:signoff_notes#{note['id']}")

    error, state, job_id = loads(s["error_json"]) or {}, s["state"], card_job_id(s)
    code, kind, job_state = error.get("code"), job and job["kind"], job and job["state"]
    finished = valid_ts(job["updated_at"]) if job and job_state not in ACTIVE_JOB_STATES else None
    more = {"job_id": job_id, "job_kind": kind, "job_state": job_state, "job_finished_at": finished, "error_code": code,
            "superseded_by_id": s["superseded_by_id"]}
    if s["applied_at"]:
        text = "Applied." + (f" Job {job_id}" if job_id else "")
        if job:
            text += f" ({kind}): {job_state}" + (f" at {finished}" if finished else "")
        add("signoff_outcome", "applied", norm_ts(s["applied_at"]), "system",
            f"applied {whose}card: {title}" + (f" ({job_state})" if job_state else ""), text + ".", more, ts_end=finished)
    elif state in ("failed", "cancelled") or state == "conflicted" and code != "superseded":
        text = f"{state}: {error.get('message') or code or state}"
        if error:
            text += "\n" + json.dumps(error, ensure_ascii=False, indent=1, sort_keys=True)
        add("signoff_outcome", state, norm_ts(s["updated_at"]), "system",
            f"{state} {whose}card: {title}" + (f" ({code})" if code else ""), text, more)
    return events


def card_job_id(s) -> str | None:
    return part(loads(s["apply_result_json"]), "data").get("job_id") or s["execution_job_id"]


def src_signoffs(ctx, pos):
    c, seq, jobs = ctx.c, pos.get("seq"), {}
    where, params = ("", ()) if seq is None else (" AND s.updated_sequence > ?", (seq,))  # a bare comparison, for an index
    dirty = {row[0] for row in c.execute(f"SELECT s.id FROM signoffs s WHERE {AGENT_CARD}{where}", params)}
    times = {"draft_ts": ("created_at", "signoff_draft_revisions"), "link_ts": ("created_at", "signoff_source_links")}
    if "jobs" in ctx.tables:  # a job finishes some time after its card was applied
        times["job_ts"] = ("updated_at", "jobs")
    if seq is not None:
        changed = [("signoff_notes n", "n.signoff_id", "n.sequence > ?", [pos.get("note_seq") or 0])]
        for key, (column, table) in times.items():
            alias, card = ("j", "s.id") if table == "jobs" else ("t", "t.signoff_id")
            changed.append((f"{table} {alias}", card, *newer(f"{alias}.{column}", pos.get(key))))
        for table, card, where, params in changed:
            on = f"j.id = {CARD_JOB}" if card == "s.id" else f"s.id = {card}"
            dirty.update(row[0] for row in c.execute(
                f"SELECT DISTINCT {card} FROM {table} JOIN signoffs s ON {on} WHERE {AGENT_CARD} AND {where}", params))
    top = ctx.top("s.updated_sequence", f"signoffs s WHERE {AGENT_CARD}")
    new_pos = {"seq": top if top is not None else seq or 0, "note_seq": ctx.top("sequence", "signoff_notes"), "job_ts": None,
               **{key: latest(pos.get(key), ctx.top(column, table)) for key, (column, table) in times.items()}}
    cards = list(ctx.among(
        "SELECT s.id, s.review_project_id, s.category, s.operation_name, s.proposal_revision, s.preview_json, s.state, "
        "s.decision_json, s.applied_at, s.apply_result_json, s.error_json, s.supersedes_id, s.superseded_by_id, s.created_at, "
        "s.updated_at, s.execution_job_id, s.proposer_agent_id, s.proposer_principal_id FROM signoffs s WHERE s.id IN ({}) AND "
        + AGENT_CARD, sorted(dirty)))
    rows = {}
    for table, columns, order in (
            ("signoff_notes", "id, signoff_id, body, created_by, created_at, summary", "sequence"),
            ("signoff_draft_revisions", "signoff_id, revision, field_values_json, created_by, created_at", "revision"),
            ("signoff_source_links", "signoff_id, source_type, source_id, source_project_id, created_at", "created_at")):
        rows[table] = defaultdict(list)
        for row in ctx.among(f"SELECT {columns} FROM {table} WHERE signoff_id IN ({{}}) ORDER BY {order}", sorted(dirty)):
            rows[table][row["signoff_id"]].append(row)
    if "jobs" in ctx.tables:
        jobs = {row["id"]: row for row in ctx.among("SELECT id, kind, state, created_at, updated_at FROM jobs WHERE id IN ({})",
                                                    {card_job_id(s) for s in cards} - {None, ""})}
    return [event for s in cards for event in signoff_events(
        ctx, s, *(found[s["id"]] for found in rows.values()), jobs.get(card_job_id(s)))], new_pos


# ----- owner receipts

def reminder_parts(ctx, op: str, rem: dict, ts: str) -> tuple[str, dict]:
    """The summary and refs, with the reminder's occurrence that was closed within 10 s of the receipt."""
    done, ident, occurrence = REMINDER_OPS[op], rem.get("reminder_id") or rem.get("id"), None
    if ident and "reminder_occurrences" in ctx.tables:
        occurrence = ctx.one(
            "SELECT id, due_at, closed_at FROM reminder_occurrences WHERE reminder_id=? AND close_reason=? "
            "AND closed_at IS NOT NULL ORDER BY abs(julianday(closed_at) - julianday(?)) LIMIT 1", ident, done, ts)
        closed = occurrence and valid_ts(occurrence["closed_at"])
        if not closed or abs(seconds_apart(ts, closed)) > 10:
            occurrence = None
    fired, due, until = valid_ts(occurrence["due_at"]) if occurrence else None, valid_ts(rem.get("at")), None
    if done == "snoozed":
        until, due = valid_ts(rem.get("snoozed_until") or rem.get("next_at") or rem.get("at")), None
    text = rem.get("text") or ""
    if not text and ident and "reminders" in ctx.tables:
        row = ctx.one("SELECT text FROM reminders WHERE id=?", ident)
        text = row["text"] if row else ""
    summary = f"{done} the reminder “{one_line(text, 110)}”"
    if until:
        summary += f" until {local_clock(until, ts)}"
    if fired or due:
        summary += f" ({'fired' if fired else 'due'} {local_clock(fired or due, ts)})"
    return summary, {"reminder_id": ident, "reminder_text": one_line(text, 240), "reminder_state": rem.get("state"),
                     "snoozed_until": until, "occurrence_id": occurrence and occurrence["id"], "occurrence_due_at": fired,
                     "occurrence_closed_at": occurrence and closed}


def receipt_summary(ctx, op: str, data: dict) -> str:
    verb, group = op.replace("_", " "), op.partition("_")[0]
    document, task = part(data, "document"), part(data, "task")
    if group == "notes" and document:
        done = {"create": "created", "register": "registered", "update": "edited",
                "delete": "deleted" if document.get("archived", 1) else "restored"}.get(op[6:], verb)
        return f"{done} note: {part(document, 'metadata').get('title') or document.get('path')}"
    if op == "agents_update":
        return (f"changed settings of {ctx.name(data.get('agent_id'))}: {len(part(data, 'overrides'))} tool overrides, "
                f"profile revision {data.get('profile_revision')}")
    if op in ("roles_publish", "plugins_publish"):
        artifact = part(data, "artifact")
        return f"published {group[:-1]} {artifact.get('id')} v{artifact.get('version')}"
    if op == "owner_conversation_mark_read":
        return f"marked the chat read (through message {part(data, 'read_state').get('last_read_sequence')})"
    if group == "tasks" and task.get("title"):
        return f"{verb}: {task['title']}"
    words = (data.get(key) for key in ("title", "name", "text", "summary", "path"))
    return next((f"{verb}: {word}" for word in words if word and isinstance(word, str)), verb)


def src_receipts(ctx, pos):
    if not ctx.owner_ids:
        return [], {"ts": pos.get("ts")}
    rows, new_pos = ctx.since(
        "SELECT principal_id, target_namespace, operation_name, idempotency_key, result_json, created_at FROM idempotency_receipts "
        f"WHERE principal_id IN ({marks(ctx.owner_ids)}) AND operation_name NOT IN ({marks(SKIP_OWNER_OPS)}) AND {{}}",
        "created_at", pos, *ctx.owner_ids, *SKIP_OWNER_OPS)
    events = []
    for row, ts in rows:
        op, namespace, key = row["operation_name"], row["target_namespace"], unmarked(row["idempotency_key"])
        result = loads(row["result_json"]) or {}
        data = result.get("data", result) if isinstance(result, dict) else {}
        data = data if isinstance(data, dict) else {}
        refs = {"operation_name": op, "receipt": key, "target_namespace": namespace}
        reminder, schedule = data.get("reminder"), part(data, "schedule")
        if isinstance(reminder, dict):
            reminder = None if op == "schedules_remove" else reminder
        elif isinstance(schedule.get("reminder"), dict):
            reminder = {**schedule["reminder"], "state": schedule.get("status"), "next_at": schedule.get("next_at")}
        else:
            reminder = None
        if reminder and op in REMINDER_OPS:
            summary, extra = reminder_parts(ctx, op, reminder, ts)
            refs.update(extra)
            agents = ctx.agents_among(reminder.get("creator_id"), reminder.get("recipient_id"))
        else:
            summary = receipt_summary(ctx, op, data)
            agents = ctx.agents_among(data.get("agent_id")) if op == "agents_update" else ()
        events.append(make_event(f"db:idempotency_receipts#{row['principal_id']}|{namespace}|{op}|{key}", "owner_action", "", ts,
                                 ctx.actor(row["principal_id"]), summary, agents=agents, refs=refs))
    return events, new_pos


# ----- the owner's dismissals and snoozes, which write no receipt

def dismissal_class(n, ids, known, at, age, created, summaries, snoozed) -> str:
    """``created`` (by card) and ``summaries`` are sorted lists of (epoch, notification id)."""
    def successor(times):
        near = times[bisect_left(times, at - DISMISS_WINDOW_S, key=itemgetter(0)):
                     bisect_right(times, at + DISMISS_WINDOW_S, key=itemgetter(0))]
        return any(ident != n["id"] for _, ident in near)

    if not known:
        return "no_card"
    if any(successor(created[ident]) for ident in ids) or n["kind"] == "summary" and successor(summaries):
        return "replaced"
    if age is not None and ROTATION_AGE_S[0] <= age <= ROTATION_AGE_S[1]:
        return "hourly"
    if any(abs(at - time) <= DISMISS_WINDOW_S for ident in ids for time in snoozed[ident]):
        return "snooze"
    return "owner"


def src_signoff_notifications(ctx, pos):
    def epoch(value):
        ts = valid_ts(value)
        return instant(ts).timestamp() if ts else None

    cards = {row[0] for row in ctx.c.execute("SELECT id FROM signoffs")}
    created, summaries, snoozed, dismissed = defaultdict(list), [], defaultdict(list), []
    for n in ctx.c.execute("SELECT id, kind, signoff_ids_json, created_at, dismissed_at FROM signoff_notifications"):
        ids, born, ts = loads(n["signoff_ids_json"]) or [], epoch(n["created_at"]), valid_ts(n["dismissed_at"])
        if born is not None:
            for times in [created[ident] for ident in ids] + [summaries] * (n["kind"] == "summary"):
                times.append((born, n["id"]))
        if ts:
            dismissed.append((n, [ident for ident in ids if isinstance(ident, str)], born, ts))
    for times in (summaries, *created.values()):
        times.sort()
    if "signoff_attention" in ctx.tables:
        for ident, value in ctx.c.execute("SELECT signoff_id, updated_at FROM signoff_attention WHERE snoozed_until IS NOT NULL"):
            if valid_ts(value):
                snoozed[ident].append(epoch(value))
    bound, counts, wanted = lower_bound(pos.get("ts")), Counter(), []
    for n, ids, born, ts in dismissed:
        if bound is None or ts[:23] + "Z" > bound:
            at, known = epoch(ts), [ident for ident in ids if ident in cards]
            age = None if born is None else at - born
            cls = dismissal_class(n, ids, known, at, age, created, summaries, snoozed)
            counts[cls] += 1
            if cls == "owner":
                wanted.append((n, known, ts, age))
    refs, events = ctx.card_refs(sorted({known[0] for _, known, _, _ in wanted})), []
    for n, ids, ts, age in wanted:
        concerned = [ctx.card(ident) for ident in ids]
        proposers = sorted({card["actor"] for card in concerned if card["actor"]})
        card, odd = concerned[0], None
        if age is None:
            odd = "no created_at"
        elif age < 0:
            odd = "dismissed before it was created"
        elif NEAR_ROTATION_AGE_S[0] <= age <= NEAR_ROTATION_AGE_S[1]:
            odd = f"age {age:.0f} s is near the rotation band"
        events.append(make_event(
            f"db:signoff_notifications#{n['id']}", "owner_action", "notification_dismiss", ts, "owner",
            f"dismissed the {n['kind']} notification" + (f" on {card['whose']}card" if card["whose"] else "") + f": {card['title']}"
            + (f" (+{len(ids) - 1} more)" if len(ids) > 1 else ""), target=card["actor"], agents=[card["agent"] for card in concerned],
            refs={**refs[ids[0]], "notification_id": n["id"], "notification_kind": n["kind"], "signoff_ids": ids if len(ids) > 1 else None,
                  "notification_created_at": valid_ts(n["created_at"]), "proposers": proposers if len(proposers) > 1 else None,
                  "attribution": "inferred", "age_s": None if age is None else round(age), "rule_note": odd}))
    return events, {"ts": latest(pos.get("ts"), *(ts for _, _, _, ts in dismissed)), "last_run": dict(counts)}


def src_signoff_attention(ctx, pos):
    rows, new_pos = ctx.since("SELECT a.signoff_id, a.snoozed_until, a.updated_at, a.revision FROM signoff_attention a JOIN signoffs s "
                              "ON s.id=a.signoff_id WHERE a.snoozed_until IS NOT NULL AND {}", "a.updated_at", pos)
    refs, events = ctx.card_refs(row["signoff_id"] for row, _ in rows), []
    for row, ts in rows:
        ident, until = row["signoff_id"], valid_ts(row["snoozed_until"])
        card = ctx.card(ident)
        events.append(make_event(
            f"db:signoff_attention#{ident}", "owner_action", "signoff_snooze", ts, "owner",
            f"snoozed{' ' + card['whose'] + 'card' if card['whose'] else ''} until {(until or '?')[:16]}: {card['title']}",
            target=card["actor"], agent_id=card["agent"],  # updated_at is the snooze only until something else changes the row
            refs={**refs[ident], "snoozed_until": until, "ts_approximate": True, "attention_revision": row["revision"]}))
    return events, new_pos


# ----- messages

def src_agent_messages(ctx, pos):
    after = pos.get("event_id")
    rows = ctx.c.execute(  # what an agent with captured transcripts sent is a tool call there
        "SELECT m.id, m.event_id, m.project_id, m.sender_id, m.recipient_id, m.reply_to, m.thread_id, m.body, m.summary, "
        "m.created_at FROM agent_messages m WHERE (? IS NULL OR m.event_id > ?) AND NOT EXISTS "
        "(SELECT 1 FROM native_captures n WHERE n.agent_id = m.sender_id) ORDER BY m.event_id", (after, after)).fetchall()
    telegrams = {row[0] for row in ctx.c.execute("SELECT id FROM telegram_messages WHERE direction='inbound'")
                 } if rows and "telegram_messages" in ctx.tables else ()
    events = []
    for row in rows:
        after = max(after or 0, row["event_id"])  # raises on a NULL, which must fail the source
        body, ts, sender, recipient = row["body"] or "", valid_ts(row["created_at"]), row["sender_id"], row["recipient_id"]
        copied = re.match(r"\[Telegram message (.*?)\]", body, re.S)
        # telegram_in tells a copy. No copy is None, which is among the ids when a Telegram row has a NULL id.
        if not ts or (copied and copied[1]) in telegrams and sender in ctx.owner_ids:
            continue
        events.append(make_event(
            f"db:agent_messages#{row['id']}", "agent_message", "", ts, ctx.actor(sender), row["summary"] or body,
            target=ctx.actor(recipient), agent_id=recipient if ctx.is_agent(recipient) else None,
            agents=ctx.agents_among(sender), body=body, searchable=True,
            refs={"agent_message_id": row["id"], "inbox_event_id": row["event_id"],
                  **{key: row[key] for key in ("thread_id", "reply_to", "project_id", "sender_id", "recipient_id")}}))
    return events, {"event_id": max(after or 0, ctx.top("event_id", "agent_messages") or 0)}


def src_thread_comments(ctx, pos):
    rows, new_pos = ctx.since(
        "SELECT t.project_id, t.id, t.item_type, t.item_id, t.body, t.summary, t.author_id, t.recorder_id, t.attribution_json, "
        "t.event_id, t.created_at FROM thread_messages t WHERE t.kind='comment' AND t.author_id IS NOT NULL "
        f"AND t.author_id NOT IN {IS_AGENT} AND coalesce(json_extract(t.attribution_json,'$.kind'),'') NOT IN "
        f"({marks(RELAY_KINDS)}) AND {{}}",
        "t.created_at", pos, *RELAY_KINDS)
    delivered = defaultdict(list)
    for event, agent in ctx.among("SELECT event_id, agent_id FROM inbox_deliveries WHERE event_id IN ({}) ORDER BY agent_id",
                                  sorted({row["event_id"] for row, _ in rows} - {None})):
        delivered[event].append(agent)
    events = []
    for row, ts in rows:
        item, ident, author = row["item_type"], row["item_id"], row["author_id"]
        said, refs = loads(row["attribution_json"]) or {}, ctx.task_refs(ident if item == "task" else None, row["project_id"])
        first = ((row["body"] or "").strip().splitlines() or [""])[0]
        events.append(make_event(
            f"db:thread_messages#{row['project_id'] or '-'}/{row['id']}", "thread_comment", "", ts, ctx.actor(author),
            f"{refs['task_title'] or item + ' ' + ident}: {first}", agents=delivered.get(row["event_id"], ()), body=row["body"],
            searchable=True, refs={**refs, "thread_message_id": row["id"], "item_type": item, "item_id": ident,
                                   "recorder_id": row["recorder_id"] if row["recorder_id"] != author else None,
                                   "attribution_kind": said.get("kind"), "audience": said.get("audience"),
                                   "inbox_event_id": row["event_id"]}))
    return events, new_pos


def src_telegram(ctx, pos):
    where, params = newer("created_at", pos.get("ts"))
    rows = [(row, valid_ts(row["created_at"])) for row in ctx.c.execute(
        "SELECT id, chat_name, telegram_message_id, agent_id, purpose, body, body_redacted, sensitive, reply_to_id, "
        "reply_to_telegram_id, update_id, occurred_at, created_at FROM telegram_messages "
        f"WHERE direction='inbound' AND {where}", params)]
    owners, copies, events = f"IN ({marks(ctx.owner_ids)})", {}, []
    if rows:  # the owner's message also reached the agent as a direct message, whose first line names this row
        copies = {ident: (message, event) for message, event, ident in ctx.c.execute(
            "SELECT id, event_id, substr(body, 19, instr(body, ']') - 19) FROM agent_messages "
            f"WHERE sender_id {owners} AND body LIKE '[Telegram message %'", ctx.owner_ids)}
    for row, created in rows:
        ts = valid_ts(row["occurred_at"]) or created
        if not ts:
            continue
        body, replied, agent, signoff_id, note = row["body"], row["reply_to_id"], None, None, None
        if row["purpose"] != "signoff_reply":
            agent = row["agent_id"] if ctx.is_agent(row["agent_id"]) else None
        elif replied and "telegram_signoff_posts" in ctx.tables and (
                post := ctx.one("SELECT signoff_id FROM telegram_signoff_posts WHERE message_id=?", replied)):
            signoff_id = post[0]
            agent = (ctx.card(signoff_id) or {}).get("agent")
            note = body and ctx.one(f"SELECT id FROM signoff_notes WHERE signoff_id=? AND created_by {owners} AND body=? ORDER BY "
                                    "abs(julianday(created_at) - julianday(?)) LIMIT 1",
                                    signoff_id, *ctx.owner_ids, body, row["created_at"])
        message, event = copies.get(row["id"], (None, None))
        events.append(make_event(
            f"db:telegram_messages#{row['id']}", "telegram_in", "", ts, "owner", body or "(body not stored: redacted)",
            target=agent and f"agent:{agent}", agent_id=agent, body=body, searchable=True,
            refs={"telegram_message_id": row["id"], "provider_message_id": row["telegram_message_id"], "received_at": created,
                  "reply_to_id": replied, "reply_to_provider_id": row["reply_to_telegram_id"], "agent_message_id": message,
                  "inbox_event_id": event, "signoff_id": signoff_id, "signoff_note_id": note[0] if note else None,
                  **{key: row[key] for key in ("purpose", "chat_name", "update_id")}}))
    return events, {"ts": latest(pos.get("ts"), *(created for _, created in rows))}


# ----- inbox, attention reminders, processes, compactions

def src_inbox(ctx, pos):
    c, after = ctx.c, pos.get("event_id")
    dirty = {row[0] for row in c.execute("SELECT e.id FROM inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id "
                                         "WHERE (? IS NULL OR e.id > ?)", (after, after))}
    if after is not None:
        where, params = newer("d.acknowledged_at", pos.get("ack_ts"))
        dirty.update(row[0] for row in c.execute(
            f"SELECT d.event_id FROM inbox_deliveries d WHERE d.acknowledged_at IS NOT NULL AND {where}", params))
        where, params = newer("prepared_at", pos.get("attempt_ts"))
        for row in c.execute(f"SELECT event_ids_json FROM inbox_nudge_attempts WHERE {where}", params):
            dirty.update(ident for ident in loads(row[0]) or [] if isinstance(ident, int))
    dirty, attempts = sorted(dirty), defaultdict(list)
    created = min(filter(None, (valid_ts(row[0]) for row in ctx.among("SELECT created_at FROM inbox_events WHERE id IN ({})", dirty))),
                  default=None)
    if created:  # no attempt was prepared before the first event it could name
        where, params = newer("prepared_at", created)
        for attempt in c.execute("SELECT id, agent_id, kind, state, reason, prepared_at, event_ids_json FROM inbox_nudge_attempts "
                                 f"WHERE {where} ORDER BY prepared_at", params):
            for ident in loads(attempt["event_ids_json"]) or []:
                if isinstance(ident, int):
                    attempts[attempt["agent_id"], ident].append(attempt)
    events = []
    for row in ctx.among("SELECT e.id, e.project_id, e.source_type, e.source_id, e.source_revision, e.actor_id, e.event_type, "
                         "e.summary, e.created_at, d.agent_id, d.acknowledged_at, d.outcome, d.required FROM inbox_events e "
                         "JOIN inbox_deliveries d ON d.event_id=e.id WHERE e.id IN ({})", dirty):
        ts, agent, source, source_id, text = (
            valid_ts(row["created_at"]), row["agent_id"], row["source_type"], row["source_id"], row["summary"] or "")
        if not ts:
            continue
        tried = attempts.get((agent, row["id"]), [])
        sent = next((attempt for attempt in tried if attempt["state"] == "submitted"), tried[0] if tried else None)
        several = len(tried) > 1
        events.append(make_event(
            f"db:inbox_deliveries#{row['id']}/{agent}", "inbox_event", "", ts, ctx.actor(row["actor_id"]),
            f"{row['event_type']} · {source} · {text}", target="agent:" + agent, agent_id=agent,
            body=text if len(text) > 150 else None, searchable=True,
            refs={**ctx.task_refs(source_id if source == "tasks" else None, row["project_id"]), "inbox_event_id": row["id"],
                  **{key: row[key] for key in ("event_type", "source_type", "source_id", "source_revision", "outcome")},
                  "signoff_id": source_id if source == "signoffs" else None, "acknowledged_at": valid_ts(row["acknowledged_at"]),
                  "required": bool(row["required"]), "nudge_attempt_id": sent and sent["id"], "nudge_reason": sent and sent["reason"],
                  "nudge_attempts": len(tried) if several else None,
                  "nudge_attempt_ids": [attempt["id"] for attempt in tried[-NUDGE_IDS_SHOWN:]] if several else None}))
    return events, {
        "event_id": max(ctx.top("e.id", "inbox_events e JOIN inbox_deliveries d ON d.event_id=e.id") or 0, after or 0),
        "ack_ts": latest(pos.get("ack_ts"), ctx.top("acknowledged_at", "inbox_deliveries")),
        "attempt_ts": latest(pos.get("attempt_ts"), ctx.top("prepared_at", "inbox_nudge_attempts"))}


def src_attention_reminders(ctx, pos):
    rows, new_pos = ctx.since(
        "SELECT id, agent_id, kind, focus_generation, sequence, state, route, native_input_id, due_at, not_before, delivered_at "
        "FROM attention_reminders WHERE delivered_at IS NOT NULL AND {}", "delivered_at", pos)
    return [make_event(
        f"db:attention_reminders#{row['id']}", "inbox_event", "attention", ts, "system",
        f"attention reminder ({row['kind']}) delivered via {row['route'] or 'unknown route'}", target="agent:" + row["agent_id"],
        agent_id=row["agent_id"],
        refs={"attention_reminder_id": row["id"], "reminder_kind": row["kind"], "source_key": f"attention:{row['id']}",
              "due_at": valid_ts(row["due_at"]), "not_before": valid_ts(row["not_before"]),
              **{key: row[key] for key in ("route", "focus_generation", "sequence", "state", "native_input_id")}})
        for row, ts in rows], new_pos


def changed_rows(ctx, select, pos, columns):
    """The rows with a newer time in any column and the next position; ``columns``: position key -> column."""
    found = [newer(column, pos.get(key)) for key, column in columns.items()]
    rows = ctx.c.execute(f"{select} WHERE {' OR '.join(where for where, _ in found)}",
                         [value for _, params in found for value in params]).fetchall()
    return rows, {key: latest(pos.get(key), *(row[column] for row in rows)) for key, column in columns.items()}


def src_sessions(ctx, pos):
    rows, new_pos = changed_rows(
        ctx, "SELECT id, agent_id, provider, conversation_id, generation, transport, process_pid, owner, observed_at, ended_at, "
        "end_reason, final_captured_at FROM native_sessions", pos, {"observed": "observed_at", "ended": "ended_at"})
    events = []
    for row in rows:
        start, end, conversation = valid_ts(row["observed_at"]), valid_ts(row["ended_at"]), row["conversation_id"]
        refs = {"native_session_id": row["id"], "host": row["owner"],
                **{key: row[key] for key in ("conversation_id", "generation", "provider", "transport", "process_pid")}}
        place = {"agent_id": row["agent_id"], "conversation_id": conversation}
        if start:
            events.append(make_event(f"db:native_sessions#{row['id']}", "process_start", "", start, "system",
                                     f"{row['provider']} process started ({row['transport']}, generation {row['generation']})",
                                     refs=refs, **place))
        if end:
            seconds = seconds_apart(start, end) if start else None
            events.append(make_event(
                f"db:native_sessions#{row['id']}", "process_end", "", end, "system",
                f"{row['provider']} process ended: {row['end_reason'] or 'no reason recorded'}"
                + (f" after {int(seconds)} s" if start else ""), **place,
                refs={**refs, "end_reason": row["end_reason"], "final_captured_at": valid_ts(row["final_captured_at"]),
                      "duration_s": round(seconds, 3) if start else None}))
    return events, new_pos


def src_compactions(ctx, pos):
    rows, new_pos = changed_rows(
        ctx, "SELECT id, agent_id, reason, requested_at, request_json, filed_at, filing_json, opened_at, opened_json "
        "FROM compactions", pos, {phase: f"{phase}_at" for phase in ("requested", "filed", "opened")})
    events = []
    for row in rows:
        asked, filing, opened = (loads(row[key]) or {} for key in ("request_json", "filing_json", "opened_json"))
        old, new, stopped = asked.get("session_id") or opened.get("closed"), opened.get("session"), part(filing, "stopped")
        for phase, conversation, summary in (
                ("requested", old, f"compaction requested at {asked.get('tokens')} tokens (limit {asked.get('limit')})"),
                ("filed", old, "compaction filed" + (f": {stopped['doing']}" if stopped.get("doing") else "")),
                ("opened", new, f"new conversation opened: {str(new)[:8]} (closed {str(old)[:8]})")):
            if ts := valid_ts(row[f"{phase}_at"]):
                actor, body = "system", None
                if phase == "filed":  # a filing that is no object, or no agent, fails the source only once it is filed
                    filed = [f"{key}: {stopped[key]}" for key in ("doing", "last_action", "next_action", "waiting_on") if stopped.get(key)]
                    filed.append("filed: " + ", ".join(f"{len(filing[key])} {key}" for key in ("messages", "tasks", "workers")
                                                       if isinstance(filing.get(key), list)))
                    actor, body = "agent:" + row["agent_id"], "\n".join(filed)
                events.append(make_event(
                    f"db:compactions#{row['id']}", "compaction", phase, ts, actor, summary, agent_id=row["agent_id"], body=body,
                    searchable=True, conversation_id=conversation,
                    refs={"compaction_id": row["id"], "prev_conversation": old, "next_conversation": new, "phase": phase,
                          "reason": row["reason"], **{key: asked.get(key) for key in ("tokens", "limit", "window")}}))
    return events, new_pos


# ----- the driver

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
# These tables have the name of their source, which is skipped while its table is missing.
REQUIRED = ("signoff_notifications", "signoff_attention", "telegram_messages", "attention_reminders")
# Tables a source only enriches from; it reads everything again when one of them appears or goes away.
OPTIONAL = {"db:signoffs": "jobs", "db:telegram_messages": "telegram_signoff_posts"}
LOGIC, RESUME = "db:_logic", "db:_resume"


@dataclass
class RecordsResult:
    written: int = 0
    kinds: Counter = field(default_factory=Counter)
    sources: dict = field(default_factory=dict)
    skipped: list = field(default_factory=list)
    errors: dict = field(default_factory=dict)
    more: bool = False  # the budget ended the run before its last source
    rebuilt: bool = False
    seconds: float = 0.0


def index_records(database, trace: sqlite3.Connection, *, budget_seconds: float | None = None, only=None,
                  monotonic=time.monotonic) -> RecordsResult:
    """A run over its budget stops between two sources, after one at least, and the next run goes on from there."""
    started, result, names, resume = monotonic(), RecordsResult(), [name for name, _ in SOURCES], None
    if not only:
        if get_version(trace) != LOGIC_VERSION:
            store.delete_producer(trace, PRODUCER)
            set_position(trace, PRODUCER, LOGIC, json.dumps({"v": LOGIC_VERSION}))
            result.rebuilt = True
        resume = get_position(trace, PRODUCER, RESUME)
    for name, read in SOURCES[names.index(resume) if resume in names else 0:]:
        if only and name not in only:
            continue
        if budget_seconds is not None and monotonic() - started >= budget_seconds and (result.sources or result.skipped):
            result.more = True
            set_position(trace, PRODUCER, RESUME, name)
            break
        begun = monotonic()
        try:
            with database.read() as uow:
                ctx = Ctx(uow.connection)
                if name[3:] in REQUIRED and name[3:] not in ctx.tables:
                    result.skipped.append(name)
                    continue
                pos = loads(get_position(trace, PRODUCER, name)) or {}
                optional = [table for table in (OPTIONAL.get(name),) if table in ctx.tables]
                if pos.get("_opt", []) != optional:
                    pos = {}
                events, new_pos = read(ctx, pos)
            if name in OPTIONAL:
                new_pos["_opt"] = optional
            for batch in chunks(events):
                upsert(trace, batch)
            # Only now: a run that ends before this reads the source again, which adds no row twice.
            set_position(trace, PRODUCER, name, json.dumps(new_pos, sort_keys=True))
        except Exception as error:
            LOG.exception("The Trace records source %s failed", name)
            result.errors[name] = f"{type(error).__name__}: {error}"
            continue
        kinds = Counter(event["kind"] for event in events)
        result.written += len(events)
        result.kinds.update(kinds)
        result.sources[name] = {"emitted": len(events), "seconds": round(monotonic() - begun, 3), "kinds": dict(kinds)}
    if resume and not result.more:
        set_position(trace, PRODUCER, RESUME, "")
    result.seconds = round(monotonic() - started, 3)
    return result


def get_version(trace: sqlite3.Connection) -> int | None:
    return (loads(get_position(trace, PRODUCER, LOGIC)) or {}).get("v")
