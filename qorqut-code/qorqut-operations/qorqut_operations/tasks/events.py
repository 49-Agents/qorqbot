"""The one event of each Task write, and the thread entry that tells what changed."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json

from qorqut_operations.discussion.events import emit_event
from qorqut_operations.discussion.follows import ThreadItem, followers
from qorqut_operations.discussion.threads import attach_event, system_entry
from qorqut_operations.records.locate import marks
from qorqut_operations.tags.catalog import applied_tags
from .types import KEY, attributes

SOURCE_TYPE = "tasks"
# Columns that do not change the details of a Task.
QUIET = {"revision", "updated_at", "status", "snooze_generation", "latest_completed_at"}
NAMED = 5  # names in one sentence
# Typed attributes with a sentence of their own.
TOLD = {"task_type", "overview", "customer_state", "status_line", "next_step"}


def _targets(uow, project_id, task_id, condition):
    return [row[0] for row in uow.connection.execute(
        "SELECT to_id FROM relationships WHERE project_id IS ? AND from_type='task' AND from_id=? AND "
        f"{condition} ORDER BY to_id", (project_id, task_id))]


def assigned(uow, project_id, task_id, *, agents_only: bool = False) -> list[str]:
    return _targets(uow, project_id, task_id, "role='assigned_to'" + (" AND to_type='agent'" if agents_only else ""))


def blockers(uow, project_id, task_id) -> list[str]:
    return [*dict.fromkeys(_targets(uow, project_id, task_id, "role='blocked_by' AND to_type='task'"))]


def state(uow, project_id, task_id) -> dict | None:
    """A snapshot of all that a write of the Task can change, with the row as stored; None without the Task."""
    row = uow.connection.execute("SELECT * FROM tasks WHERE project_id IS ? AND id=?", (project_id, task_id)).fetchone()
    return row and {"row": dict(row), "assignees": assigned(uow, project_id, task_id), "blockers": blockers(uow, project_id, task_id),
                    "tags": [tag["label_key"] for tag in applied_tags(uow, project_id, "task", task_id)]}


def _decoded(row, column):
    value = row.get(column)
    return json.loads(value) if value and isinstance(value, str) else value


def workers(state: Mapping | None) -> list[str]:
    return [*(state and _decoded(state["row"], "worker_ids_json") or ())]


def change(before: Mapping | None, after: Mapping) -> dict:
    """What the host's routing learns of a write, from two snapshots."""
    return {"from": before and before["row"]["status"], "to": after["row"]["status"],
            "new_workers": sorted({*workers(after)} - {*workers(before)})}


def announce(uow, routing, project_id, task: Mapping, actor_id, kinds, *, responsibility: bool, targets: Iterable[str] = (),
             summary=None, messages: Iterable[str] = (), change: Mapping | None = None, marker=None) -> int | None:
    """Emits one event, tied to the new thread ``messages``. It has to reach the ``targets``, the agents with a Task that this one
    blocks, those the host requires and, with ``responsibility``, the assigned agents; followers get it as an option."""
    item = ThreadItem(project_id, "task", task["id"])
    required, optional = routing.routes(uow, project_id, task, actor_id, change)
    dependents = uow.connection.execute(
        "SELECT a.to_id FROM relationships d JOIN relationships a ON a.project_id IS d.project_id AND a.from_type='task' "
        "AND a.from_id=d.from_id AND a.role='assigned_to' AND a.to_type='agent' WHERE d.project_id IS ? "
        "AND d.from_type='task' AND d.to_type='task' AND d.role='blocked_by' AND d.to_id=?", (project_id, task["id"]))
    required = {*required, *targets, *(row[0] for row in dependents),
                *(assigned(uow, project_id, task["id"], agents_only=True) if responsibility else ())}
    event_id = emit_event(uow, project_id=project_id, source_type=SOURCE_TYPE, source_id=task["id"], source_revision=task["revision"],
                          actor_id=actor_id, event_type=",".join(kinds), summary=summary or task["title"], required=required,
                          optional={*optional, *followers(uow, item)}, visibility=marker)
    if event_id is not None:
        attach_event(uow, item, messages, event_id)
    return event_id


def _changed(before, after):
    return (any(before["row"].get(column) != value for column, value in after["row"].items() if column not in QUIET)
            or any(before[part] != after[part] for part in ("assignees", "blockers", "tags")))


def _listed(verb, values, names):
    if not values:
        return []
    shown, more = names(sorted(values)), len(values) - NAMED
    return [f"{verb} " + ", ".join(map(str, shown[:NAMED])) + (f" and {more} more" if more > 0 else "")]


def _exchanged(label, old, new, names=list):
    parts = _listed("added", {*new} - {*old}, names) + _listed("removed", {*old} - {*new}, names)
    return parts and f"{label}: {'; '.join(parts)}."


def _untold(fields, typed):
    return ({name: value for name, value in fields.items() if name != KEY},
            {name: value for name, value in typed.items() if name not in TOLD})


def _sentences(before, after, names):
    """What changed besides the state, by field. A title or an overview is not quoted."""
    old, new = before["row"], after["row"]
    fields = [value if isinstance(value, dict) else {} for value in (_decoded(row, "fields_json") for row in (old, new))]
    old_typed, new_typed = typed = [attributes({"fields_json": value}) for value in fields]

    def told(name, text, cleared, rows=(old, new)):
        was, now = (row.get(name) or "" for row in rows)
        return was != now and (text.format(now) if now else cleared)

    added, removed = (len({*a["blockers"]} - {*b["blockers"]}) for a, b in ((after, before), (before, after)))
    blocking = [f"{count} {verb}" for count, verb in ((added, "added"), (removed, "removed")) if count]
    archived = bool(new.get("archived"))
    found = {
        "title": old.get("title") != new.get("title") and "Title changed.",
        "due": told("due", "Due set to {}.", "Due cleared."),
        "workers": _exchanged("Workers", workers(before), workers(after), names or list),
        "assignees": _exchanged("Assignees", before["assignees"], after["assignees"], names or list),
        "blockers": blocking and f"Blockers: {'; '.join(blocking)}.",
        "tags": _exchanged("Tags", before["tags"], after["tags"]),
        "parent": told("parent_id", "Parent changed." if old.get("parent_id") else "Parent set.", "Parent cleared."),
        "snooze": told("snoozed_until", "Snoozed until {}.", "Snooze cleared."),
        "archived": bool(old.get("archived")) != archived and ("Archived." if archived else "Restored."),
        "task_type": told("task_type", "Type changed to {}.", "", typed),
        "overview": told("overview", "Overview updated.", "Overview updated.", typed),
        "status_line": told("status_line", "Status line: {}", "Status line cleared.", typed),
        "next_step": told("next_step", "Next step: {}", "Next step cleared.", typed),
        "customer_state": told("customer_state", "Customer state set to {}.", "Customer state cleared.", typed),
        "fields": _untold(fields[0], old_typed) != _untold(fields[1], new_typed) and "Fields changed."}
    return {name: sentence for name, sentence in found.items() if sentence}


def describe(before: Mapping, after: Mapping, names=None) -> tuple[str, dict] | None:
    """The text and the structured change of the thread entry, or None without a change. ``names`` maps a list of principal ids to
    their display names."""
    was, now, details = before["row"]["status"], after["row"]["status"], _changed(before, after)
    if was == now and not details:
        return None
    told = _sentences(before, after, names) if details else {}
    sentences = [f"State changed from {was} to {now}."] if was != now else []
    sentences += told.values() or (["Task details changed."] if details else [])
    return " ".join(sentences), {"from": was if was != now else None, "to": now if was != now else None, "details": details,
                                 "fields": [*told]}


def record_change(uow, project_id, before: Mapping, after: Mapping, recorder_id) -> str | None:
    """Writes the thread entry and returns its id, or None without a change."""
    def names(ids):
        known = dict(tuple(row) for row in uow.connection.execute(
            f"SELECT id, display_name FROM principals WHERE id IN {marks(ids)}", ids))
        return [known.get(identity) or identity for identity in ids]
    described = describe(before, after, names)
    if described is None:
        return None
    return system_entry(uow, ThreadItem(project_id, "task", after["row"]["id"]), recorder_id=recorder_id, body=described[0],
                        change=described[1])


def event_kinds(before: Mapping | None, after: Mapping, *, commented: bool) -> list[str]:
    if before is None:
        kinds = ["created"]
    else:
        kinds = ["updated"] if before["row"]["status"] != after["row"]["status"] or _changed(before, after) else []
        kinds += ["assignment_changed"] if before["assignees"] != after["assignees"] else []
    return kinds + (["note_added"] if commented else [])


def assignment_targets(uow, before: Mapping | None, after: Mapping) -> set[str]:
    """The agents that were assigned or are no more."""
    moved = sorted({*(before["assignees"] if before else ())} ^ {*after["assignees"]})
    return {row[0] for row in uow.connection.execute(
        f"SELECT id FROM principals WHERE kind='agent' AND id IN {marks(moved)}", moved)}
