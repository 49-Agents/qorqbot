"""What a decision touches, and what was decided before a card is renewed.

A filed decision answers with what it may override or make stale, so the coordinator does not have to go and look: the
standing decisions above the Task, the cards still waiting for the owner, and the open work below. A new goal and an
Action name the open work below only. An agent that replaces its card, or raises one for a Task again, is told what was
decided there since the earlier card was made.

Only what exists and the caller may read is listed, nothing is changed or refused, and with nothing to list there is no
line at all. A filing and an Action carry the text in the result's ``check_stale`` key, a card in ``changed_since``.
"""

from __future__ import annotations

from datetime import datetime
import json
import logging

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.hierarchy import descendants
from qorqut_operations.records.locate import ScopeReach
from qorqut_operations.timeline import state as timeline_state

from qorqut.composition.public_ids import names
from qorqut.management.identity import configured_ordubashy, installation_owner

# Unfinished work that can still go against a decision. A done, cancelled or needs_input Task is not listed, and neither
# is one archived off the boards.
OPEN_STATUSES = ("open", "working", "waiting", "blocked")
OPEN = "(" + ",".join("?" for _ in OPEN_STATUSES) + ")"
# The Tasks a card is linked to, from the link tables. A further kind of link is one more SELECT here.
CARD_TASKS = ("SELECT signoff_id, source_id AS task_id, source_project_id AS project_id FROM signoff_source_links "
              "WHERE source_type='task' UNION SELECT signoff_id, task_id, task_project_id FROM signoff_report_tasks "
              "UNION SELECT a.signoff_id, a.task_id, t.project_id FROM signoff_about_tasks a JOIN tasks t ON t.id=a.task_id")
# Every Task below one Task through ``parent_id`` in its own namespace; UNION stops a damaged store from looping.
BELOW = """WITH RECURSIVE below(id) AS (
    SELECT id FROM tasks WHERE project_id IS ? AND parent_id=?
    UNION
    SELECT t.id FROM tasks t JOIN below ON t.parent_id=below.id WHERE t.project_id IS ?) """
SHOWN_CARDS = 8       # waiting cards listed after a decision, oldest first; the rest are counted
SHOWN_TASKS = 5       # open Tasks named by id, oldest first; the rest are counted
SHOWN_CHANGES = 8     # decisions and answers listed for a renewed card, newest first; the rest are counted
CARD_ABOUT = 100      # characters of what a send card sends, after its title
ANSWER_WORDS = 300    # characters of the owner's answer
ANSWERED = {"approve": "approved", "reject": "rejected", "respond": "answered"}
logger = logging.getLogger(__name__)


def card_links(connection, *, cards=(), tasks=()) -> list:
    """``(signoff id, (project id, task id))`` for every Task link of ``cards`` and every card link of ``tasks``. The one
    place the links between cards and Tasks are read."""
    cards, tasks = set(cards), set(tasks)
    rows = connection.execute(
        f"SELECT signoff_id, project_id, task_id FROM ({CARD_TASKS}) WHERE signoff_id IN (SELECT value FROM json_each(?)) "
        "OR task_id IN (SELECT value FROM json_each(?))", (json.dumps(list(cards)), json.dumps([task for _, task in tasks])))
    return [(card, (project, task)) for card, project, task in rows if card in cards or (project, task) in tasks]


def filed_what(changes, filed) -> str | None:
    """The phrase for what a filing wrote: ``a decision``, ``a new goal``, ``a new goal and a decision``, or None.

    A decision is an ``add`` of kind decision, or an ``answer`` filed as one; a new goal is an ``add`` of kind goal. An
    add that only repeated an entry already standing wrote nothing and is listed under ``filed['skipped']``, so a filing
    of repeats alone asks for no check."""
    repeats = [(row["kind"], _same(row["text"])) for row in filed["skipped"]]
    goal = decision = False
    for change in changes:
        if change["action"] == "answer":
            if change["kind"] == "decision":
                decision = True
        elif change["action"] == "add" and change["kind"] in ("decision", "goal"):
            key = (change["kind"], _same(change["text"]))
            if key in repeats:
                repeats.remove(key)
                continue
            if change["kind"] == "goal":
                goal = True
            else:
                decision = True
    if goal and decision:
        return "a new goal and a decision"
    if goal:
        return "a new goal"
    return "a decision" if decision else None


def _same(text):
    return " ".join(text.split()).casefold()


def recorded_item(connection, action):
    """``(item, name)`` of the record an Action was recorded on: its linked Task, else its Project, else Global."""
    row = connection.execute("SELECT json_extract(refs_json,'$.task') AS task FROM action_logs WHERE id=?",
                             (action["action_id"],)).fetchone()
    task_id = row["task"] if row else None
    if task_id:
        task = connection.execute("SELECT project_id, title FROM tasks WHERE id=?", (task_id,)).fetchone()
        if task is not None:
            return {"type": "task", "id": task_id, "project_id": task["project_id"]}, task["title"]
    project_id = action.get("project_id")
    if project_id is None:
        links = [project.get("id") if isinstance(project, dict) else project for project in action.get("projects") or []]
        project_id = links[0] if links else None
    if project_id is None:
        return {"type": "global", "id": "global", "project_id": None}, "Global"
    row = connection.execute("SELECT name FROM projects WHERE id=?", (project_id,)).fetchone()
    return ({"type": "project", "id": project_id, "project_id": project_id}, row["name"]) if row else (None, None)


# -- what a filing and an Action touch -------------------------------------------------------------------------------

def filed_line(timeline, ctx, item, name, what, uow) -> str | None:
    """What a filing that wrote ``what`` on ``item`` touches, or None when that is nothing.

    It runs inside the filing's write and only reads it back to the coordinator, so a failure here never loses the
    filing."""
    app, lines = timeline.app, []
    try:
        if "decision" in what:
            if item["type"] == "task":
                lines += _decisions_above(timeline, ctx, item, uow)
            lines += _waiting_cards(app, ctx, item, uow)
        lines += _open_work(app, ctx, item, name, uow)
    except Exception:
        logger.exception("What the filing touches was not read")
    return "\n".join(lines) or None


def action_line(runtime, ctx, action):
    """What the coordinator is told after his own ``actions_record``, or None: for anybody else, and when nothing is open.

    Read-only, after the call's own work: the item is the Action's linked Task, else its Project, else Global."""
    with runtime.application.database.read() as uow:
        if ctx.principal_kind != "agent" or configured_ordubashy(uow) != ctx.principal_id:
            return None
        item, name = recorded_item(uow.connection, action)
        if item is None:
            return None
        return "\n".join(_open_work(runtime.application, ctx, item, name, uow)) or None


def _decisions_above(timeline, ctx, item, uow) -> list:
    """The standing decisions of the Project levels and parent Tasks above a Task, under one sentence."""
    levels = _levels(timeline, ctx, (item["project_id"], item["id"]), uow)
    levels = [level for level in levels if level[0] != item]
    if not levels:
        return []
    public = names(uow, [("timeline", row["id"]) for _, _, rows in levels for row in rows])
    lines = ["Standing decisions above this Task. Remove or replace any that this one overrides:"]
    for level, title, rows in levels:
        lines.append(timeline_state.heading({"item": level}, title) + ":")
        lines += [f"- [{public.get(row['id'], row['id'])}] {timeline_state.day(row['created_at'])}: {row['text']}" for row in rows]
    return lines


def _levels(timeline, ctx, task, uow) -> list:
    """``[(item, title, standing decisions)]`` from the root Project down to the Task ``(project id, task id)``: the
    levels that hold a decision and that the caller may read."""
    from qorqut.domains.timeline_delivery import TimelineDelivery  # it imports the timeline domain, which imports this

    row = uow.connection.execute("SELECT id, project_id, parent_id, title FROM tasks WHERE project_id IS ? AND id=?",
                                 task).fetchone()
    found = []
    for item, title in TimelineDelivery.levels(dict(row), uow) if row else ():
        decisions = timeline_state.state(uow.connection, item)["decisions"]
        if not decisions:
            continue
        try:
            timeline.readable(ctx, item, uow)
        except DomainError:
            continue
        found.append((item, title, decisions))
    return found


def _waiting_cards(app, ctx, item, uow) -> list:
    """The cards still waiting for the owner on a Task and below it, or in a Project and below it."""
    connection = uow.connection
    rows = connection.execute(
        "SELECT id, review_project_id, operation_name, preview_json, created_at FROM signoffs "
        "WHERE state='pending' AND superseded_by_id IS NULL ORDER BY created_at, id").fetchall()
    links = card_links(connection, cards=[row["id"] for row in rows])
    if item["type"] == "task":
        below = connection.execute(BELOW + "SELECT id FROM below", (item["project_id"], item["id"], item["project_id"]))
        tasks = {(item["project_id"], task) for task in [item["id"], *(row["id"] for row in below)]}
        touched = {card for card, task in links if task in tasks}
    else:
        projects = _projects(connection, item["id"])
        touched = {card for card, (project, _) in links if project in projects}
        touched |= {row["id"] for row in rows if row["review_project_id"] in projects}
        touched |= {row["signoff_id"] for row in connection.execute(
            "SELECT signoff_id FROM signoff_source_links WHERE source_type='project' "
            "AND source_id IN (SELECT value FROM json_each(?))", (json.dumps(projects),))}
    rows = [row for row in rows if row["id"] in touched]
    titles = _readable_cards(app, ctx, rows, uow)
    rows = [row for row in rows if row["id"] in titles]
    if not rows:
        return []
    public = names(uow, [("record", row["id"]) for row in rows[:SHOWN_CARDS]])
    now = timestamp()
    lines = ["Cards waiting for the owner here. Check that each still holds:"]
    for row in rows[:SHOWN_CARDS]:
        lines.append(f"- [{public.get(row['id'], row['id'])}] {titles[row['id']] or row['operation_name']}"
                     f"{_sends(row)}, {_age(row['created_at'], now)} old")
    if len(rows) > SHOWN_CARDS:
        lines.append(f"- and {len(rows) - SHOWN_CARDS} newer: signoffs_list")
    return lines


def _readable_cards(app, ctx, rows, uow) -> dict:
    """``{signoff id: title}`` of the rows' cards the caller may read."""
    if app.signoffs is None or not rows:
        return {}
    return app.signoffs.sources.readable(
        ctx, [{"signoff_id": row["id"], "review_project_id": row["review_project_id"]} for row in rows], uow)


def _sends(row) -> str:
    """For a card that sends something, whom to and the start of it: such cards all have the same title."""
    from qorqut.watcher.asks import about  # the watcher imports the domains

    text = about(json.loads(row["preview_json"]))
    if not text:
        return ""
    return " · " + (text if len(text) <= CARD_ABOUT else text[:CARD_ABOUT].rstrip() + "…")


def _age(made, now) -> str:
    hours = int((_moment(now) - _moment(made)).total_seconds() // 3600)
    return f"{hours // 24}d" if hours >= 48 else f"{max(hours, 0)}h"


def _moment(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _projects(connection, project_id) -> list:
    """A Project and every subproject below it, archived subprojects skipped."""
    return [project_id, *(row["id"] for row in descendants(connection, project_id) if row["archived_at"] is None)]


def _open_work(app, ctx, item, name, uow) -> list:
    """One line naming the open Tasks below the item, or nothing when there are none."""
    connection = uow.connection
    open_rows = f"SELECT id FROM tasks WHERE archived=0 AND status IN {OPEN} "
    order = " ORDER BY created_at, id"
    if item["type"] == "task":
        rows = connection.execute(
            BELOW + open_rows + "AND project_id IS ? AND id IN (SELECT id FROM below)" + order,
            (item["project_id"], item["id"], item["project_id"], *OPEN_STATUSES, item["project_id"])).fetchall()
        where = f'Open subtasks below Task "{name}"'
    else:
        reach = ScopeReach(app, app.current_context(ctx, uow), uow, "tasks_get")
        if item["type"] == "project":
            projects = [project for project in _projects(connection, item["id"]) if reach.can_read(project)]
            rows = connection.execute(
                open_rows + "AND project_id IN (SELECT value FROM json_each(?))" + order,
                (*OPEN_STATUSES, json.dumps(projects))).fetchall()
            where = f'Open Tasks in Project "{name}" and below it'
        else:
            rows = connection.execute(open_rows + "AND project_id IS NULL" + order, OPEN_STATUSES).fetchall() \
                if reach.can_read(None) else []
            where = "Open Global Tasks"
    if not rows:
        return []
    shown = [row["id"] for row in rows[:SHOWN_TASKS]]
    public = names(uow, [("task", task) for task in shown])
    more = f", and {len(rows) - SHOWN_TASKS} more: tasks_list" if len(rows) > SHOWN_TASKS else ""
    return [f"{where}: {len(rows)} ({', '.join(public.get(task, task) for task in shown)}{more}). "
            "Close or change what this makes stale."]


# -- what was decided before a card is renewed -----------------------------------------------------------------------

def renewed_card(runtime, ctx, card_id) -> str | None:
    """What was decided on a card's Tasks since the earlier card it takes over from was made, or None.

    The earlier card is the one it supersedes or revises; without one, the caller's own latest earlier card for each of
    its Tasks, counting from the oldest of those. Decisions are the standing ones of each Task, its parent Tasks and its
    Projects; answers are the owner's on any card of these Tasks."""
    timeline = getattr(runtime, "timeline", None)
    if timeline is None or ctx.principal_kind != "agent":
        return None
    with runtime.application.database.read() as uow:
        connection = uow.connection
        own = "SELECT * FROM signoffs WHERE id=? AND proposer_principal_id=?"
        card = connection.execute(own, (card_id, ctx.principal_id)).fetchone()
        if card is None:
            return None
        revised = (json.loads(card["preview_json"]).get("input") or {}).get("previous_review_id")
        earlier = card["supersedes_id"] or revised
        earlier = connection.execute(own, (earlier, ctx.principal_id)).fetchone() if earlier else None
        replaced = [earlier["id"]] if earlier else []
        tasks = {task for _, task in card_links(connection, cards=[card_id, *replaced])}
        if not tasks:
            return None
        links = card_links(connection, tasks=tasks)
        cards = connection.execute(
            "SELECT id, review_project_id, proposer_principal_id, preview_json, decision_json, created_at FROM signoffs "
            "WHERE id IN (SELECT value FROM json_each(?)) AND id<>?",
            (json.dumps([linked for linked, _ in links]), card_id)).fetchall()
        since = earlier["created_at"] if earlier else _last_raised(cards, links, card, ctx.principal_id)
        if since is None:
            return None
        found = _decided_since(timeline, ctx, tasks, since, uow) + _answered_since(timeline, ctx, cards, since, uow)
        if not found:
            return None
        found.sort(key=lambda row: row[0], reverse=True)
        public = names(uow, [(kind, identity) for _, kind, identity, _, _ in found[:SHOWN_CHANGES]])
        lines = [f"Decided since your card of {timeline_state.day(since)}. Check that this card still holds:"]
        lines += [f"- {timeline_state.day(at)}, {what} [{public.get(identity, identity)}] {said}"
                  for at, _, identity, what, said in found[:SHOWN_CHANGES]]
        if len(found) > SHOWN_CHANGES:
            lines.append(f"- and {len(found) - SHOWN_CHANGES} older: timeline_get, signoffs_list")
        return "\n".join(lines)


def _last_raised(cards, links, card, principal) -> str | None:
    """When the caller last raised a card for each Task of ``card``, the oldest of those; None when it never did."""
    made = {row["id"]: row["created_at"] for row in cards
            if row["proposer_principal_id"] == principal and row["created_at"] < card["created_at"]}
    latest = {}
    for linked, task in links:
        if linked in made:
            latest[task] = max(latest.get(task, ""), made[linked])
    return min(latest.values()) if latest else None


def _decided_since(timeline, ctx, tasks, since, uow) -> list:
    """``(filed at, id kind, id, what, said)`` of each standing decision on the Tasks and above them made after
    ``since``."""
    found = {}
    for task in sorted(tasks, key=str):
        for item, title, rows in _levels(timeline, ctx, task, uow):
            where = timeline_state.heading({"item": item}, title)
            found.update({row["id"]: (row["created_at"], "timeline", row["id"], "decision", f"on {where}: {row['text']}")
                          for row in rows if row["created_at"] > since})
    return list(found.values())


def _answered_since(timeline, ctx, cards, since, uow) -> list:
    """``(answered at, id kind, id, what, said)`` of each answer the owner gave to these cards after ``since``."""
    owner, answered = installation_owner(uow), []
    for row in cards:
        decision = json.loads(row["decision_json"] or "{}")
        form = json.loads(row["preview_json"]).get("input") or {}
        if (decision.get("by") == owner and decision.get("kind") in ANSWERED and decision.get("at", "") > since
                and form.get("kind") != "acknowledge"):
            answered.append((row, decision))
    titles = _readable_cards(timeline.app, ctx, [row for row, _ in answered], uow)
    found = []
    for row, decision in answered:
        if row["id"] not in titles:
            continue
        try:
            words = " ".join(timeline.owner_words(row, uow).split())
        except DomainError:  # an answer without words or choices
            words = ""
        if len(words) > ANSWER_WORDS:
            words = words[:ANSWER_WORDS].rstrip() + "…"
        said = f'"{titles[row["id"]]}"' + (f": {words}" if words else "")
        found.append((decision["at"], "record", row["id"], f"the owner {ANSWERED[decision['kind']]} card", said))
    return found


__all__ = ["action_line", "card_links", "filed_line", "filed_what", "recorded_item", "renewed_card"]
