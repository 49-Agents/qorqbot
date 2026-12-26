"""An item is ``{type, id, project_id}``. A later goal or progress note replaces the earlier for good: removing it leaves none."""

from __future__ import annotations

import json

from .schema import ENTRIES, QUESTIONS

# Rendered length above which the filer is asked to clean up; never a limit.
WARNING_CHARACTERS = 3000
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def next_sequence(connection):
    """Both tables share one sequence; call this inside the writing transaction."""
    query = " UNION ALL ".join(f"SELECT MAX(sequence) AS top FROM {table}" for table in (ENTRIES, QUESTIONS))
    return connection.execute(f"SELECT COALESCE(MAX(top),0)+1 FROM ({query})").fetchone()[0]


def _rows(connection, table, item):
    found = connection.execute(f"SELECT * FROM {table} WHERE item_type=? AND item_id=? AND project_id IS ? ORDER BY sequence",
                               (item["type"], item["id"], item["project_id"]))
    return [dict(row) for row in found]


def entry_rows(connection, item):
    return _rows(connection, ENTRIES, item)


def question_rows(connection, item):
    return _rows(connection, QUESTIONS, item)


def standing_rows(entries):
    """``(kept, latest)``: the decisions and facts not removed, and the goal and progress note in force, by kind."""
    removed = {row["removes_id"] for row in entries if row["action"] == "remove"}
    kept, latest = [], {}
    for row in entries:
        if row["action"] == "add":
            if row["kind"] in ("goal", "progress"):
                latest[row["kind"]] = row
            elif row["id"] not in removed:
                kept.append(row)
    return kept, {kind: row for kind, row in latest.items() if row["id"] not in removed}


def revision(connection, item):
    """The sequence of the newest entry or question ever filed on ``item``, 0 without any."""
    return max((row["sequence"] for row in entry_rows(connection, item) + question_rows(connection, item)), default=0)


def _pick(row, *names):
    return row and {name: bool(row[name]) if name == "blocking" else row[name] for name in names}


def state(connection, item):
    entries, questions = entry_rows(connection, item), question_rows(connection, item)
    kept, latest = standing_rows(entries)
    shown = {kind: _pick(latest.get(kind), "id", "text", "created_at", "sequence") for kind in ("goal", "progress")}
    decisions, facts = ([_pick(row, "id", "text", "created_at", "sequence") for row in kept if row["kind"] == kind]
                        for kind in ("decision", "fact"))
    return {"item": {name: item[name] for name in ("type", "id", "project_id")},
            "revision": max((row["sequence"] for row in entries + questions), default=0),
            "goal": shown["goal"], "decisions": decisions, "facts": facts, "progress": shown["progress"],
            "questions": [_pick(row, "id", "text", "blocking", "raised_by", "created_at", "sequence")
                          for row in questions if row["state"] == "open"]}


def empty(held):
    return not any(held[name] for name in ("goal", "decisions", "facts", "progress", "questions"))


def day(stamp):
    return f"{int(stamp[8:10])} {_MONTHS[int(stamp[5:7]) - 1]}"


def heading(held, title):
    label = held["item"]["type"].capitalize()
    return f'{label} "{title}"' if title else label


def render(held, title=None, further=None, public=None):
    """``further`` counts ``subtasks``, ``approvals`` and ``reports``; ``public`` maps ids to the public ids shown for them."""
    if empty(held):
        return heading(held, title)

    def listed(row, note=""):
        return f"- [{(public or {}).get(row['id'], row['id'])}{note}] {row['text']}"

    def dated(row):
        return f"({day(row['created_at'])})"

    lines = [f"{heading(held, title)} — what holds now (revision {held['revision']})"]
    if held["goal"]:
        lines.append(f"Goal: {held['goal']['text']}")
    for name in ("decisions", "facts"):
        if held[name]:
            lines += [f"{name.capitalize()}:", *(f"{listed(row)} {dated(row)}" for row in held[name])]
    if held["progress"]:
        lines.append(f"Progress: {held['progress']['text']} {dated(held['progress'])}")
    if held["questions"]:
        lines += ["Open questions for the owner:", *(listed(row, ", blocks" if row["blocking"] else "") for row in held["questions"])]
    counts = [f"{count} {name[:-1] if count == 1 else name}" for name in ("subtasks", "approvals", "reports")
              if (count := (further or {}).get(name, 0))]
    if counts:
        lines.append(f"Further reading: {', '.join(counts)} (timeline_get with history)")
    return "\n".join(lines)


def standing_size(held, title=None):
    return len(render(held, title))


def closed_questions(connection, item, limit):
    closed = [_pick(row, "id", "text", "state", "blocking", "raised_by", "answer_entry_id", "closed_at")
              for row in question_rows(connection, item) if row["state"] != "open"]
    return closed[::-1][:limit]


def history(connection, item, limit, after=0, newest=False):
    """``(page, next_after)`` of the entries whose sequence is above ``after``; None ends the pages. With ``newest`` the pages
    go back in time: each holds the last entries before ``after`` (0: of all), itself oldest first."""
    entries = entry_rows(connection, item)
    removers = {row["removes_id"]: row["id"] for row in entries if row["action"] == "remove"}
    rest = [row for row in entries if (not after or row["sequence"] < after if newest else row["sequence"] > after)]
    page = []
    for row in rest[-limit:] if newest else rest[:limit]:
        value = _pick(row, "id", "sequence", "action", "kind", "text", "created_at", "created_by")
        value |= {"sources": json.loads(row["sources_json"]), "refs": json.loads(row["refs_json"])}
        value |= {name: row[name] for name in ("removes_id", "question_id") if row[name]}
        if row["action"] == "add" and row["id"] in removers:
            value["removed_by"] = removers[row["id"]]
        page.append(value)
    return page, page[0 if newest else -1]["sequence"] if len(rest) > limit else None
