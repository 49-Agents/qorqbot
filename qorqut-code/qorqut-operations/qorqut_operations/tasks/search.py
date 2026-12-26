"""What a Task search reads besides the Tasks' own words, and where each hit holds the searched text.

A search also reads what holds now on a timeline: the standing entries of the Tasks, and of the projects whose timeline
the caller may read. A hit says where it holds the text, of which date, with a short passage, so that it can be judged
without opening it and an old comment is not taken for a decision that holds."""
from __future__ import annotations

from qorqut_operations.passages import excerpt

# How much of a long text a hit shows, and how many projects one search shows as rows of their own.
PASSAGE = 160
PROJECT_ROWS = 5
# A timeline entry ``e`` that holds now, as ``timeline.state`` reads it: added and not removed, and of goal and progress
# only the latest.
_SAME_ITEM = "{0}.item_type=e.item_type AND {0}.item_id=e.item_id AND {0}.project_id IS e.project_id"
_STANDING = (
    "e.action='add' AND NOT EXISTS (SELECT 1 FROM timeline_entries r WHERE " + _SAME_ITEM.format("r") + " AND r.removes_id=e.id) "
    "AND (e.kind IN ('decision','fact') OR NOT EXISTS (SELECT 1 FROM timeline_entries l WHERE " + _SAME_ITEM.format("l")
    + " AND l.action='add' AND l.kind=e.kind AND l.sequence>e.sequence))")
_HOLDS = "instr(qorqut_casefold(e.text), ?) > 0"
# The condition of a Task list on the timeline of the Task it filters; its one value is the case-folded text.
TASK_ENTRY_HOLDS = ("EXISTS (SELECT 1 FROM timeline_entries e WHERE e.item_type='task' AND e.item_id=tasks.id "
                    f"AND e.project_id IS tasks.project_id AND {_HOLDS} AND {_STANDING})")
# Where a Task can hold the text, what holds before what was only said: entries, its own lines (a progress note is
# mostly older than the status line), then its comments.
ORDER = ("decision", "fact", "goal", "status line", "next step", "progress", "overview")
LINE_OF = {"status line": "status_line", "next step": "next_step", "overview": "overview"}
PROJECT_ORDER = ("decision", "fact", "goal", "progress")


def standing_entries(connection, item_type, where="1", parameters=(), needle=None):
    """The entries that hold now on items of ``item_type``, on all or those ``where`` names, newest first; with ``needle``
    (case-folded) only those that hold it."""
    values = [item_type, *parameters] + ([needle] if needle is not None else [])
    return connection.execute(
        f"SELECT e.item_id,e.project_id,e.kind,e.text,e.sequence,e.created_at FROM timeline_entries e WHERE e.item_type=? AND {where} "
        f"AND {_STANDING}{' AND ' + _HOLDS if needle is not None else ''} ORDER BY e.sequence DESC", values).fetchall()


def _marks(values):
    return ",".join("?" * len(values))


def project_entries(connection, ids, needle=None):
    """``standing_entries`` of these projects' own timelines."""
    ids = list(ids)
    if not ids:
        return []
    return standing_entries(connection, "project", f"e.project_id=e.item_id AND e.item_id IN ({_marks(ids)})", ids, needle)


def _match(place, stamp, text, needle):
    """One line: where the text was found, of which date, and the passage."""
    return f"{place}, {stamp[:10]}: {excerpt(text, (' '.join(needle.split()),), PASSAGE)}"


def _written(connection, project_id, task, line):
    """When the Task's line was last written: the newest system line that names it, else the Task's creation."""
    row = connection.execute(
        "SELECT created_at FROM thread_messages WHERE project_id IS ? AND item_type='task' AND item_id=? AND kind='system' "
        "AND EXISTS (SELECT 1 FROM json_each(change_json, '$.fields') WHERE value=?) ORDER BY created_at DESC LIMIT 1",
        (project_id, task["id"], line)).fetchone()
    return row["created_at"] if row else task["created_at"]


def mark_tasks(uow, project_id, tasks, needle, comments, handovers):
    """Give each Task of a listed page its ``match``: the best place that holds the case-folded ``needle``, and in
    ``more_entries`` how many further timeline entries do. A Task that holds it only in its title or id gets neither, since
    its row shows them. ``comments(task_ids)`` gives the comments that hold it; a handover note counts last."""
    if not tasks:
        return
    connection, ids = uow.connection, [task["id"] for task in tasks]
    entries, unplaced = {}, []
    for row in standing_entries(connection, "task", f"e.project_id IS ? AND e.item_id IN ({_marks(ids)})", [project_id, *ids], needle):
        entries.setdefault(row["item_id"], []).append(row)
    for task in tasks:
        held = entries.get(task["id"], [])
        for place in ORDER:
            line = LINE_OF.get(place)
            entry = None if line else next((row for row in held if row["kind"] == place), None)
            if entry is not None:
                task["match"] = _match(place, entry["created_at"], entry["text"], needle)
            elif line and needle in (task.get(line) or "").casefold():
                task["match"] = _match(place, _written(connection, project_id, task, line), task[line], needle)
            else:
                continue
            further = len(held) - (entry is not None)
            if further:
                task["more_entries"] = further
            break
        else:
            unplaced.append(task)
    said = {}
    if unplaced:
        for row in sorted(comments([task["id"] for task in unplaced]), key=lambda row: (row["created_at"], row["id"]), reverse=True):
            said.setdefault(row["item_id"], []).append(row)
    for task in unplaced:
        rows = said.get(task["id"])
        if not rows:
            continue
        written = next((row for row in rows if handovers is None or not handovers.among(uow, [row])), None)
        row = written or rows[0]
        task["match"] = _match("comment" if written else "handover note", row["created_at"], row["body"], needle)


def project_rows(connection, names, readable, needle):
    """``projects``: a row for each project of ``names`` (``{id: name}``) whose own standing entries hold the case-folded
    ``needle`` and whose timeline ``readable`` allows, newest match first, and ``projects_not_shown`` for the rows past
    ``PROJECT_ROWS``."""
    held = {}
    for row in project_entries(connection, names, needle):
        held.setdefault(row["item_id"], []).append(row)
    # Permission is asked only where there is something to show.
    ordered = sorted(filter(readable, held), key=lambda identity: held[identity][0]["sequence"], reverse=True)
    result, rows = {}, []
    for identity in ordered[:PROJECT_ROWS]:
        best = min(held[identity], key=lambda row: PROJECT_ORDER.index(row["kind"]))
        rows.append({"id": identity, "name": names[identity], "match": _match(best["kind"], best["created_at"], best["text"], needle),
                     **({"more_entries": len(held[identity]) - 1} if len(held[identity]) > 1 else {})})
    if rows:
        result["projects"] = rows
    if ordered[PROJECT_ROWS:]:
        result["projects_not_shown"] = {"count": len(ordered) - PROJECT_ROWS, "in": [
            {"id": identity, "name": names[identity]} for identity in ordered[PROJECT_ROWS:]]}
    return result
