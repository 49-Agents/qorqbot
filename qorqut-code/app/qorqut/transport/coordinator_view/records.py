"""Records: a copy of what the same answer already shows is named, not repeated."""
from __future__ import annotations

from collections import Counter
import json

DRAFT_FROM = "input.draft_fields by id"             # where the values of an unchanged draft stand
DRAFT_SAME = {"same_as": "draft_review"}            # a history that is only that draft
SOURCES_SAME = "sources_same_as_sequence"
TITLES = "task_titles_by_id"


def signoff(arguments, value):
    """A full read of one card: a draft nobody has changed holds the values of the form's own draft fields, and a history
    that is only that draft is that draft again. The decision, the note, the hashes and the revisions stay as they are."""
    if arguments.get("response_detail") != "full" or arguments.get("draft_history_before") is not None:
        return None
    data = value.get("data")
    card = data.get("signoff") if isinstance(data, dict) else None
    draft, form = (card.get("draft_review"), card.get("input")) if isinstance(card, dict) else (None, None)
    if not (isinstance(draft, dict) and set(draft) == {"revision", "values", "created_by", "created_at"}
            and isinstance(form, dict) and _exact(draft["revision"]) == _exact(0)
            and draft["created_by"] == card.get("proposer_principal_id") and draft["created_at"] == card.get("created_at")):
        return None
    proposed = _proposed(form.get("draft_fields"))
    if proposed is None or _exact(proposed) != _exact(draft["values"]):
        return None
    shown = {**card, "draft_review": {**{key: item for key, item in draft.items() if key != "values"}, "values_from": DRAFT_FROM}}
    history = card.get("draft_history")
    if (isinstance(history, dict) and set(history) == {"items", "next_before"} and history["next_before"] is None
            and _exact(history["items"]) == _exact([draft])):
        shown["draft_history"] = {**history, "items": [DRAFT_SAME]}
    return {**value, "data": {**data, "signoff": shown}}


def _proposed(fields):
    """The draft fields of a form as a draft keeps them, ``{id: value}``; ``None`` when they are not plainly that."""
    if not isinstance(fields, list):
        return None
    found = {}
    for field in fields:
        if (not isinstance(field, dict) or not isinstance(field.get("id"), str) or field["id"] in found
                or "value" not in field or "value_cut" in field):
            return None
        found[field["id"]] = field["value"]
    return found


def timeline(arguments, value):
    """A timeline's history: sources that are those of the entry directly before are not written again; the entry names the
    first of that run, which has them."""
    data = value.get("data")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) and type(entry.get("sequence")) is int
                                                and SOURCES_SAME not in entry for entry in entries):
        return None
    if len({entry["sequence"] for entry in entries}) != len(entries):
        return None
    shown, before, first = [], None, None
    for entry in entries:
        cited = (_exact({key: entry[key] for key in ("same_in_all_sources", "sources") if key in entry})
                 if entry.get("sources") else None)
        if cited is not None and cited == before:
            entry = {**{key: item for key, item in entry.items() if key != "sources"}, SOURCES_SAME: first}
        else:
            first = entry["sequence"]
        before = cited
        shown.append(entry)
    return {**value, "data": {**data, "entries": shown}}


def schedules(arguments, value):
    """A schedule list: the title of a Task that is linked more than once stands once, before the rows."""
    data = value.get("data")
    rows = data.get("schedules") if isinstance(data, dict) else None
    if (arguments.get("response_detail") == "full" or not isinstance(rows, list) or TITLES in data
            or not all(isinstance(row, dict) and isinstance(row.get("tasks", []), list) for row in rows)):
        return None
    titles, linked = {}, Counter()
    for task in (task for row in rows for task in row.get("tasks", [])):
        # A link that could not be read has no title; a field not known here may be about the title.
        if not (isinstance(task, dict) and {"id", "title"} <= set(task) <= {"id", "title", "status"}
                and isinstance(task["id"], str) and isinstance(task["title"], str)
                and titles.setdefault(task["id"], task["title"]) == task["title"]):
            return None
        linked[task["id"]] += 1
    once = {identity: title for identity, title in titles.items() if linked[identity] > 1}
    if not once:
        return None
    shown = [{**row, "tasks": [{key: item for key, item in task.items() if key != "title" or task["id"] not in once}
                               for task in row["tasks"]]} if "tasks" in row else row for row in rows]
    return {**value, "data": {TITLES: once, **data, "schedules": shown}}


def _exact(value):
    """``value`` as text: equal texts are equal values of equal types in the same order."""
    return json.dumps(value)


FORMS = {"signoffs_get": signoff, "timeline_get": timeline, "schedules_list": schedules}
