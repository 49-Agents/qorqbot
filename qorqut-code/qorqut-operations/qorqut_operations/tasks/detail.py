"""The full view of Tasks, with a fixed number of queries for any number of them."""

from __future__ import annotations

from qorqut_operations.discussion.follows import ThreadItem
from qorqut_operations.records.locate import marks
from . import lifecycle
from .models import snooze_view
from .schema import CLOSED_STATES, PAUSED_STATES
from .types import attributes, custom_fields
from .workers import People, project_workers

HIDDEN = frozenset({"fields_json", "worker_ids_json", "snoozed_until", "snooze_generation"})
CHUNK = 400
CHILDREN = 50


def select(uow, sql, ids, *parameters):
    """The rows of ``sql``, whose ``{ids}`` stand for ``ids``, a chunk of them at a time. The other parameters come before those."""
    ids, found = [*dict.fromkeys(ids)], []
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start:start + CHUNK]
        found += uow.connection.execute(sql.replace("{ids}", marks(chunk)), [*parameters, *chunk * sql.count("{ids}")])
    return found


class _Reads:
    """What the views of the Tasks of one scope need."""

    def __init__(self, uow, project_id, tasks, principal_id):
        ids = [task["id"] for task in tasks]

        def grouped(sql, *parameters, view=lambda row: row[1]):
            """By the first column, the views of its rows."""
            found = {}
            for row in select(uow, sql, ids, project_id, *parameters):
                found.setdefault(row[0], []).append(view(row))
            return found

        self.blockers = grouped("SELECT DISTINCT from_id, to_id FROM relationships WHERE project_id IS ? AND from_type='task' "
                                "AND from_id IN {ids} AND to_type='task' AND role='blocked_by' ORDER BY to_id")
        self.blocks = grouped(
            "SELECT DISTINCT r.to_id, t.id FROM relationships r JOIN tasks t ON t.project_id IS r.project_id AND t.id=r.from_id "
            "WHERE r.project_id IS ? AND r.from_type='task' AND r.to_type='task' AND r.to_id IN {ids} AND r.role='blocked_by' "
            "AND t.status NOT IN ('done','cancelled') ORDER BY t.id")
        self.children = grouped(
            "SELECT parent_id, id, title, status FROM (SELECT parent_id, id, title, status, "
            "ROW_NUMBER() OVER (PARTITION BY parent_id ORDER BY created_at, id) AS position FROM tasks "
            f"WHERE project_id IS ? AND parent_id IN {{ids}}) WHERE position <= {CHILDREN + 1} ORDER BY parent_id, position",
            view=lambda row: {name: row[name] for name in ("id", "title", "status")})
        self.follows = grouped("SELECT item_id, following, reason FROM thread_follows WHERE project_id IS ? AND item_type='task' "
                               "AND principal_id=? AND item_id IN {ids}", principal_id, view=dict)
        self.labels = grouped("SELECT i.item_id, t.label FROM item_tags i JOIN tags t ON t.id=i.tag_id WHERE i.project_id IS ? "
                              "AND i.item_type='task' AND i.item_id IN {ids} ORDER BY t.label_key")
        self.comments = grouped("SELECT item_id, count(*) FROM thread_messages WHERE project_id IS ? AND item_type='task' "
                                "AND kind='comment' AND item_id IN {ids} GROUP BY item_id")
        self.assigned = grouped("SELECT from_id, to_id FROM relationships WHERE project_id IS ? AND from_type='task' "
                                "AND role='assigned_to' AND from_id IN {ids} ORDER BY to_id")
        self.outcomes = grouped(
            "SELECT o.task_id,o.*,e.label AS evidence_label,e.reference AS evidence_reference,e.recorded_by AS evidence_recorded_by "
            "FROM task_outcomes o JOIN tasks t ON t.id=o.task_id LEFT JOIN task_outcome_evidence e ON e.id=o.evidence_id "
            "WHERE t.project_id IS ? AND o.task_id IN {ids} ORDER BY o.created_at,o.id", view=dict)
        named = [*(blocker for found in self.blockers.values() for blocker in found), *filter(None, (task.get("parent_id") for task in tasks))]
        self.related = {row["id"]: dict(row) for row in select(
            uow, "SELECT id,title,status FROM tasks WHERE project_id IS ? AND id IN {ids}", named, project_id)}


def task_views(ctx, tasks, uow, now):
    """The views in the order of the Tasks, without their comments."""
    people, scopes, projects = People(uow), {}, {None: "Global"}
    for task in tasks:
        scopes.setdefault(task["project_id"], []).append(task)
    for project_id in scopes.keys() - {None}:
        project = uow.repository("projects").get(project_id)
        projects[project_id] = project and (project.get("name") or project.get("slug"))
    reads = {project_id: _Reads(uow, project_id, members, ctx.principal_id) for project_id, members in scopes.items()}

    def person(identity):
        found = people.principal(identity) or {}
        return {"id": identity, "kind": found.get("kind"), "name": found.get("display_name")}

    def view(task):
        task_id, read = task["id"], reads[task["project_id"]]
        creator = people.principal(task["created_by"]) if task.get("created_by") else None
        blockers = [read.related.get(blocker) or {"id": blocker, "title": None, "status": None}
                    for blocker in read.blockers.get(task_id, ())]
        parent, children = read.related.get(task.get("parent_id")), read.children.get(task_id, [])
        follow, assignees = read.follows.get(task_id, [{}])[0], read.assigned.get(task_id, [])
        return {
            **{name: value for name, value in task.items() if name not in HIDDEN}, **snooze_view(task, now),
            "project_name": projects[task["project_id"]], "created_by_name": creator.get("display_name", "") if creator else "",
            "created_by_kind": creator.get("kind", "") if creator else "", "tags": read.labels.get(task_id, []),
            "fields": custom_fields(task), **attributes(task), "thread_id": ThreadItem(task["project_id"], "task", task_id).thread_id,
            "note_count": read.comments.get(task_id, [0])[0],
            "outcomes": [{**row, "next_actor_name": person(row["next_actor_id"])["name"]} for row in read.outcomes.get(task_id, ())],
            **project_workers(uow, task, people), "assignee_ids": assignees, "assignees": [*map(person, assignees)],
            "archived": bool(task.get("archived")), "blocked_by": [row["id"] for row in blockers],
            # A blocker that is not found counts as resolved.
            "unresolved_blockers": sorted(row["id"] for row in blockers if row["status"] not in (None, *CLOSED_STATES)),
            "blocks": read.blocks.get(task_id, []), "blockers": [dict(row) for row in blockers], "parent": parent and dict(parent),
            "children": children[:CHILDREN], "children_has_more": len(children) > CHILDREN, "closed": task["status"] in CLOSED_STATES,
            "paused": task["status"] in PAUSED_STATES, "stalled": lifecycle.stalled(task, now),
            "following": bool(follow.get("following")), "follow_reason": follow.get("reason")}

    return [view(task) for task in tasks]
