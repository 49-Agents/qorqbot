"""Lists: the field names stand once above the rows that share them.

A table page of a few chosen columns and the session list: rows that follow each other with the same fields, and the same
cells, become one block, ``{"columns", "cells_columns", "rows"}``, where they stood; a row that differs stays as it is.
The Task list: every row is ``[id, revision, title, status, other]``, its other fields by name, and the workers and
assignees of the page stand once by id. The two roles are told apart, because one person may be shown differently in each.

A full or text answer and a conditional read keep their form, as does an answer with a text that names a row by its place
(``lean.repeats``).
"""
from __future__ import annotations

from itertools import groupby
import json

from .. import mcp_presentation

TABLE_COLUMNS = 8       # a table page is turned only when the call itself chose its columns, at most this many
TASK_COLUMNS = ("id", "revision", "title", "status")
# A field of a Task row that lists people, the field that holds their ids in their order, and the directory of the page.
TASK_PEOPLE = (("workers", "worker_ids", "workers_by_id"), ("assignees", "assignee_ids", "assignees_by_id"))
BLOCK_KEYS = frozenset({"columns", "cells_columns", "rows"})       # a row with such a field could be taken for a block
PLACE = "(same text as "


def _rows(arguments, value, name):
    """The rows ``name`` of a plain compact answer, or ``None``."""
    if arguments.get("response_detail", "compact") != "compact" or "if_read_token" in arguments or "read_state" in value:
        return None
    data = value.get("data")
    rows = data.get(name) if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return None if PLACE in mcp_presentation.serialize(value) else rows


def _answer(value, name, rows):
    return {**value, "data": {**value["data"], name: rows}}


def _fields(row):
    """What rows of one block share: their field names, and the names of their cells."""
    cells = row.get("cells")
    return tuple(row), tuple(cells) if isinstance(cells, dict) else None


def _blocks(arguments, value, name):
    rows = _rows(arguments, value, name)
    if rows is None or any(BLOCK_KEYS & row.keys() for row in rows):
        return None
    shown = []
    for (fields, cells), run in groupby(rows, _fields):
        run = list(run)
        block = {"columns": list(fields), **({} if cells is None else {"cells_columns": list(cells)}),
                 "rows": [[list(item.values()) if key == "cells" and cells is not None else item for key, item in row.items()]
                          for row in run]}
        shorter = len(mcp_presentation.serialize([block])) < len(mcp_presentation.serialize(run))
        shown.extend([block] if shorter else run)
    return _answer(value, name, shown)


def table_rows(arguments, value):
    chosen = arguments.get("columns")
    if not isinstance(chosen, list) or not 0 < len(chosen) <= TABLE_COLUMNS:
        return None
    return _blocks(arguments, value, "items")


def sessions(arguments, value):
    return _blocks(arguments, value, "sessions")


def tasks(arguments, value):
    rows = _rows(arguments, value, "tasks")
    if not rows:
        return None
    directories, shown = {directory: {} for _, _, directory in TASK_PEOPLE}, []
    for row in rows:
        if any(key not in row for key in TASK_COLUMNS) or any(ids in row for _, ids, _ in TASK_PEOPLE):
            return None
        other = {key: item for key, item in row.items() if key not in TASK_COLUMNS}
        for field, ids, directory in TASK_PEOPLE:
            if field not in other:
                continue
            people = other.pop(field)
            if not isinstance(people, list):
                return None
            other[ids] = []
            for person in people:
                if not isinstance(person, dict) or not isinstance(person.get("id"), str):
                    return None
                details = {key: item for key, item in person.items() if key != "id"}
                known = directories[directory].setdefault(person["id"], details)
                if json.dumps(known, sort_keys=True) != json.dumps(details, sort_keys=True):
                    return None
                other[ids].append(person["id"])
        shown.append([*(row[key] for key in TASK_COLUMNS), other])
    return _answer(value, "tasks", {"columns": [*TASK_COLUMNS, "other"],
                                    **{name: people for name, people in directories.items() if people}, "rows": shown})


FORMS = {"tables_rows_list": table_rows, "sessions_list": sessions, "tasks_list": tasks}
