"""Files changes on an item's timeline. A change is one of::

    {action: add,    kind, text, refs?}
    {action: remove, entry_id, reason?}
    {action: ask,    text, blocking, raised_by?}   raised_by is owner or coordinator (the default)
    {action: answer, question_id, kind, text}      the answer becomes a decision or a fact
    {action: drop,   question_id}"""

from __future__ import annotations

import json
import secrets

from qorqut_operations.contracts import DomainError

from .schema import ENTRIES, KINDS, QUESTIONS
from .state import entry_rows, next_sequence, question_rows, standing_rows

MAX_CHANGES = 10
MAX_TEXT = 400
MAX_SOURCES = 10
MAX_QUOTE = 1000


def check(connection, item, changes):
    """The rows that the changes remove (``entries``) or close (``questions``); refuses a change that cannot apply now."""
    def refuse(problem):
        raise DomainError("validation_error", problem)

    if not 0 < len(changes) <= MAX_CHANGES:
        refuse(f"File between 1 and {MAX_CHANGES} changes in one call")
    entries = {row["id"]: row for row in entry_rows(connection, item)}
    open_questions = {row["id"]: row for row in question_rows(connection, item) if row["state"] == "open"}
    removed = {row["removes_id"] for row in entries.values()}
    pins = {"entries": [], "questions": []}
    for number, change in enumerate(changes, 1):
        action = change["action"]
        if action == "add" and change["kind"] not in KINDS:
            refuse(f"Change {number}: kind is goal, decision, fact or progress")
        elif action == "remove":
            entry_id = change["entry_id"]
            if entry_id not in entries or entries[entry_id]["action"] != "add":
                refuse(f"Change {number}: entry {entry_id} is not an entry of this item; read timeline_get again")
            if entry_id in removed:
                refuse(f"Change {number}: entry {entry_id} is already removed")
            removed.add(entry_id)
            pins["entries"].append(entries[entry_id])
        elif action in ("answer", "drop"):
            question = open_questions.pop(change["question_id"], None)
            if question is None:
                refuse(f"Change {number}: question {change['question_id']} is not an open question of this item")
            if action == "answer" and change["kind"] not in ("decision", "fact"):
                refuse(f"Change {number}: an answer is filed as a decision or a fact")
            pins["questions"].append(question)
    return pins


def _key(row):
    return row["kind"], " ".join(row["text"].split()).casefold()


def write(connection, item, changes, sources, *, created_by, at):
    """Checks again and appends in the caller's transaction; an add that repeats a standing entry is ``skipped``."""
    kinds = {row["id"]: row["kind"] for row in check(connection, item, changes)["entries"]}
    kept, latest = standing_rows(entry_rows(connection, item))
    standing = {_key(row): row["id"] for row in (*kept, *latest.values())}
    made = {"entries": [], "questions": [], "closed": [], "skipped": []}
    common = {"item_type": item["type"], "item_id": item["id"], "project_id": item["project_id"],
              "sources_json": json.dumps(sources), "created_by": created_by, "created_at": at}

    def insert(table, **values):
        identity = None
        while identity is None or connection.execute(f"SELECT 1 FROM {table} WHERE id=?", (identity,)).fetchone():
            identity = secrets.token_hex(4)
        row = {"id": identity, **common, "sequence": next_sequence(connection), **values}
        connection.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        made["entries" if table == ENTRIES else "questions"].append(identity)
        return identity, row["sequence"]

    def enter(action, kind, text, refs=(), **links):
        return insert(ENTRIES, action=action, kind=kind, text=text, refs_json=json.dumps(refs), **links)

    for change in changes:
        action = change["action"]
        if action == "add":
            key = kind, _ = _key(change)
            if key in standing:
                made["skipped"].append({"kind": kind, "text": change["text"], "stands_as": standing[key]})
                continue
            if kind in ("goal", "progress"):
                standing = {held: entry for held, entry in standing.items() if held[0] != kind}
            standing[key], _ = enter(action, kind, change["text"], change.get("refs", []))
        elif action == "remove":
            removed = change["entry_id"]
            enter(action, kinds[removed], change.get("reason", ""), removes_id=removed)
            standing = {held: entry for held, entry in standing.items() if entry != removed}
        elif action == "ask":
            insert(QUESTIONS, text=change["text"], blocking=int(change["blocking"]), raised_by=change.get("raised_by", "coordinator"))
        else:
            closed, answer = change["question_id"], None
            if action == "answer":
                answer, sequence = enter("add", change["kind"], change["text"], question_id=closed)
            else:
                sequence = next_sequence(connection)
            connection.execute(f"UPDATE {QUESTIONS} SET state=?,answer_entry_id=?,sequence=?,revision=revision+1,closed_at=? "
                               "WHERE id=? AND state='open'", ("answered" if answer else "dropped", answer, sequence, at, closed))
            made["closed"].append(closed)
    return made
