"""Snooze expiry: one durable due event per Task and snooze generation.

A snooze only defers the Task's due reminder to ``snoozed_until``; it is not a state, a cancellation or a subscription
change, and it changes nothing about the Task when it expires. The backend reconciler finds snoozes that have passed,
records a wake for the Task's current generation in the same transaction as the event it emits, and so a repeated tick,
a restart or two racing ticks cannot notify twice for the same due state. A Task that is done or cancelled gets no
reminder.

Responsibility is computed once: all of the Task's actual assignees, or its creator when it has none, and always its
recorded workers, who are the ones to pick the work up again. Each responsible principal is classified from the
principal registry. Agents receive the event through the inbox (the event writer
keeps only the eligible ones). Human responsibility is not an inbox row: it always goes through the typed host
``Routing.snooze_routes(uow, project_id, task, human_ids)``, creator fallback included, and the host answers with the
agents to tell on their behalf. The creator is never told while somebody else is assigned. A wake nobody is eligible
for is still recorded, so it is never retried.

The wake says more than the title (``wake_facts``): where the Task stands and how old that is, how often in a row it
was only put off, and a due date or an archiving that makes the reminder stale. It is kept on the event and read by
whoever may read the Task."""

from __future__ import annotations

from datetime import timedelta
import json

from qorqut_operations.application.plans import timestamp, utc_clock
from qorqut_operations.contracts import DomainError, utc_now
from qorqut_operations.discussion.events import emit_event
from qorqut_operations.local_time import instant, local_date, utc_text
from qorqut_operations.tasks.events import SOURCE_TYPE, assigned


def responsible(uow, task) -> list[str]:
    """The principals a snooze wake is for: every actual assignee, otherwise the creator, and every recorded worker."""
    workers = task.get("worker_ids_json") or []
    workers = json.loads(workers) if isinstance(workers, str) else list(workers)
    return (assigned(uow, task["project_id"], task["id"]) or [task["created_by"]]) + workers


def recipients(uow, routing, task) -> list[str]:
    """The required recipients of a snooze wake for ``task``."""
    identities = sorted(set(responsible(uow, task)))
    kinds = {row[0]: row[1] for row in uow.connection.execute(
        f"SELECT id, kind FROM principals WHERE id IN ({','.join('?' for _ in identities)})", identities)}
    required = {identity for identity in identities if kinds.get(identity) == "agent"}
    humans = [identity for identity in identities if kinds.get(identity) == "human"]
    if humans:
        required |= set(routing.snooze_routes(uow, task["project_id"], task, humans))
    return sorted(required)


WAKE_TEXT_LIMIT = 200  # a longer status line or next step is cut in the wake
# A snooze this soon after something happened is part of the same piece of work, not a put-off.
SAME_WORK = timedelta(seconds=60)
# Changing only these says nothing new about a Task.
QUIET_FIELDS = frozenset({"snooze", "next_step", "status_line"})
# The tables that tie a card to a Task, with the clause that picks this Task's rows.
CARD_LINKS = {"signoff_source_links": "source_type='task' AND source_id=?", "signoff_report_tasks": "task_id=?",
              "signoff_about_tasks": "task_id=?"}


def _age(since, now) -> str:
    hours = int((instant(now) - instant(since)).total_seconds() // 3600)
    return f"{hours // 24}d" if hours >= 24 else f"{hours}h" if hours > 0 else "<1h"


def last_news(uow, task, entries, handovers) -> str:
    """When something last happened on or for the Task: a note, a card or its answer, a session report, a result or a
    change below it. Handover notes, rewording and snoozing are none. Empty when nothing ever did."""
    identity, project = task["id"], task["project_id"]
    tables = {row[0] for row in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    below = [row[0] for row in uow.connection.execute(      # every subtask, at any depth
        "WITH RECURSIVE below(id) AS (SELECT id FROM tasks WHERE project_id IS ? AND parent_id=? UNION "
        "SELECT t.id FROM below b CROSS JOIN tasks t ON t.parent_id=b.id AND t.project_id IS ?) SELECT id FROM below",
        (project, identity, project))]
    times = [created for created, change in entries if {"woken_by", "resource_id", "link_id"} & change.keys()]

    def latest(sql, parameters):
        times.extend(value for value in uow.connection.execute(sql, parameters).fetchone() if value)

    def among(ids):
        return f"IN ({','.join('?' * len(ids))})"

    for row in uow.connection.execute(
            "SELECT id,author_id,body,created_at FROM thread_messages WHERE project_id IS ? AND item_type='task' "
            f"AND item_id {among([identity, *below])} AND kind='comment' ORDER BY created_at DESC", (project, identity, *below)):
        if handovers is None or not handovers.among(uow, [dict(row)]):
            times.append(row["created_at"])
            break
    if below:
        latest(f"SELECT MAX(created_at) FROM tasks WHERE id {among(below)}", below)
        for created, change in uow.connection.execute(
                "SELECT created_at,change_json FROM thread_messages WHERE project_id IS ? AND item_type='task' "
                f"AND item_id {among(below)} AND kind='system'", (project, *below)):
            change = json.loads(change or "{}")
            if change.get("to") or not change.get("fields") or not QUIET_FIELDS.issuperset(change["fields"]):
                times.append(created)
    for table, clause in CARD_LINKS.items():
        if table in tables:
            latest(f"SELECT MAX(updated_at) FROM signoffs WHERE id IN (SELECT signoff_id FROM {table} WHERE {clause})",
                   (identity,))
    if "signoff_submission_tasks" in tables:
        latest("SELECT MAX(created_at) FROM signoff_submission_tasks WHERE task_id=?", (identity,))
    if "task_outcome_evidence" in tables:
        latest("SELECT MAX(e.created_at) FROM task_outcome_evidence e JOIN task_outcomes o ON o.id=e.outcome_id "
               "WHERE o.task_id=?", (identity,))
    if "session_updates" in tables:
        latest("SELECT MAX(u.created_at) FROM session_updates u JOIN sessions s ON s.id=u.session_id "
               "WHERE s.id IN (SELECT value FROM json_each(?)) "
               "OR EXISTS(SELECT 1 FROM json_each(s.task_ids_json) WHERE value=?)",
               (task["worker_ids_json"] or "[]", identity))
    return max(times, default="")


def wake_facts(uow, task, now, handovers=None) -> dict:
    """What a wake says about the Task beside its title, as it stands at ``now``; what there is nothing to say of is left out."""
    typed = json.loads(task["fields_json"] or "{}").get("$task") or {}
    entries = [(row["created_at"], json.loads(row["change_json"] or "{}"), row["body"]) for row in uow.connection.execute(
        "SELECT created_at,change_json,body FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? "
        "AND kind='system'", (task["project_id"], task["id"]))]
    facts = {}
    for field in ("status_line", "next_step"):
        text = typed.get(field)
        if text:
            since = max((at for at, change, _ in entries if field in change.get("fields", ())), default=task["created_at"])
            facts[field] = text if len(text) <= WAKE_TEXT_LIMIT else text[:WAKE_TEXT_LIMIT - 1].rstrip() + "…"
            facts[field + "_age"] = _age(since, now)
    news = last_news(uow, task, [(at, change) for at, change, _ in entries], handovers)
    floor = utc_text(instant(news) + SAME_WORK) if news else ""
    put_offs = sum(at > floor and "snooze" in change.get("fields", ()) and "Snoozed until " in body
                   for at, change, body in entries)
    if put_offs > 1:
        facts["put_off_with_nothing_new"] = put_offs
    if task["due"] and task["due"] < local_date(now):
        facts["due_passed"] = task["due"]
    if task["archived"]:
        facts["archived"] = True
    return facts


def past_due(before, after) -> str | None:
    """The due date a write has just snoozed a Task beyond, for its answer to name. ``before`` is None for a new Task."""
    until, due = after["snoozed_until"], after["due"]
    if until and due and until != (before["snoozed_until"] if before else None) and local_date(until) > due:
        return due
    return None


def reconcile_snoozes(uow, routing, *, now: str | None = None, limit: int = 500, handovers=None) -> list[dict]:
    """Emit ``snooze_expired`` once for every passed snooze generation; returns what was woken.

    The caller opens one write unit of work (the backend lifecycle owns scheduling); nothing here calls a provider."""
    uow.require_write()
    if type(limit) is not int or not 1 <= limit <= 5000:
        raise DomainError("validation_error", "The snooze batch size is between 1 and 5000")
    now = now or timestamp(utc_clock)
    due = uow.connection.execute(
        "SELECT * FROM tasks t WHERE t.snoozed_until IS NOT NULL AND t.snoozed_until<=? AND t.status NOT IN ('done','cancelled') "
        "AND NOT EXISTS (SELECT 1 FROM task_snooze_wakes w WHERE w.project_id IS t.project_id AND w.task_id=t.id "
        "AND w.snooze_generation=t.snooze_generation) ORDER BY t.snoozed_until, t.project_id, t.id LIMIT ?", (now, limit)).fetchall()
    woken = []
    for row in due:
        task = dict(row)
        facts = wake_facts(uow, task, now, handovers)
        event_id = emit_event(uow, project_id=task["project_id"], source_type=SOURCE_TYPE, source_id=task["id"],
                              source_revision=task["revision"], actor_id=None, event_type="snooze_expired",
                              summary=task["title"], required=recipients(uow, routing, task),
                              visibility={"wake": facts} if facts else None)
        uow.connection.execute(
            "INSERT INTO task_snooze_wakes(project_id,task_id,snooze_generation,snoozed_until,event_id,created_at) VALUES(?,?,?,?,?,?)",
            (task["project_id"], task["id"], task["snooze_generation"], task["snoozed_until"], event_id, utc_now()))
        woken.append({"project_id": task["project_id"], "task_id": task["id"], "snoozed_until": task["snoozed_until"],
                      "snooze_generation": task["snooze_generation"], "event_id": event_id})
    return woken


__all__ = ["past_due", "reconcile_snoozes", "recipients", "responsible", "wake_facts"]
