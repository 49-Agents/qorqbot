"""What was sent to a chat through approved cards, read only as far as the caller may read cards and Tasks."""
from __future__ import annotations

import json

from qorqut_operations.local_time import local_date
from qorqut_operations.records import public_ids
from qorqut_operations.signoffs.about import SOURCES, TABLE

NONE = "no confirmed send here"
TASKS_SHOWN = 3  # newest; a Task asked about or also sent to another of the chats is listed regardless
ELSEWHERE = "sent for this Task to another chat here, {}"
# One query for all chats; a send counts once the job of an applied Global card succeeded.
_SENDS = (
    "SELECT s.id AS signoff_id, s.review_project_id, json_extract(j.arguments_json, '$.chat_id') AS chat_id, "
    "j.updated_at AS sent_at FROM signoffs s CROSS JOIN jobs j ON j.id = json_extract(s.apply_result_json, '$.data.job_id') "
    "WHERE s.review_scope_kind = 'global' AND s.review_project_id IS NULL AND s.state = 'applied' "
    "AND j.kind = ? AND j.state = 'succeeded' "
    "AND json_extract(j.arguments_json, '$.chat_id') IN (SELECT value FROM json_each(?))")


def chat_sends(app, ctx, uow, program, chats, *, about=(), full=()) -> list:
    """For each chat (a set of its ids) NONE or {count, last, tasks, ...} of the sends by job kind ``program``.

    ``about`` names Tasks; a chat holding an id of ``full`` lists all its Tasks.
    """
    signoffs = app.signoffs
    asked = set(signoffs.about.tasks(ctx, about, uow))
    chats = [frozenset(chat) for chat in chats]
    ids = sorted(set().union(*chats))
    rows = uow.connection.execute(_SENDS, (program, json.dumps(ids))).fetchall() if ids else []
    readable = signoffs.sources.readable(ctx, rows, uow)
    rows = sorted((row for row in rows if row["signoff_id"] in readable), key=lambda row: row["sent_at"])
    linked = signoffs.about.linked_cards([row["signoff_id"] for row in rows], uow, tables=(SOURCES, TABLE))
    tasks = _tasks(signoffs, ctx, {task for found in linked.values() for task in found}, uow)
    sends = {chat: [row for row in rows if row["chat_id"] in chat] for chat in chats}
    latest = {}  # {task: {chat: newest send there}}; rows run oldest first
    for chat, mine in sends.items():
        for row in mine:
            for task in linked.get(row["signoff_id"], ()):
                if task in tasks:
                    latest.setdefault(task, {})[chat] = row["sent_at"]
    return [_said(chat, sends[chat], latest, tasks, asked, not chat.isdisjoint(full)) for chat in chats]


def _said(chat, sends, latest, tasks, asked, full):
    """Built from new objects each time: the answer is written as YAML, which marks an object used twice."""
    if not sends:
        return NONE
    mine = sorted((task for task in latest if chat in latest[task]), key=lambda task: latest[task][chat], reverse=True)
    listed = {task for task in mine if full or task in asked or len(latest[task]) > 1}
    listed.update([task for task in mine if task not in listed][:max(0, TASKS_SHOWN - len(listed))])
    said = {"count": len(sends), "last": local_date(sends[-1]["sent_at"])}
    for task in mine:
        if task not in listed:
            continue
        entry = dict(tasks[task])
        if others := [sent for other, sent in latest[task].items() if other != chat]:
            entry["also"] = ELSEWHERE.format("later" if max(others) > latest[task][chat] else "earlier")
        said.setdefault("tasks", []).append(entry)
    if len(mine) > len(listed):
        said["more_tasks"] = len(mine) - len(listed)
    if asked.intersection(mine):
        said["sent_for_about_tasks"] = True
    return said


def _tasks(signoffs, ctx, identities, uow):
    found, readable = {}, {}
    for row in uow.connection.execute("SELECT id, project_id, title FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                                      (json.dumps(sorted(identities)),)):
        project = row["project_id"]
        if project not in readable:
            readable[project] = signoffs.reports.readable(ctx, project, uow)
        if readable[project]:
            public = public_ids.registered(uow.connection, row["id"], "task")
            found[row["id"]] = {"id": public or row["id"], "title": row["title"]}
    return found
