"""The Actions and Signoffs of a Story: a Task with, unless the caller leaves them out, all Tasks below it.

Only stored links count, never text: ``concerns`` relationships, the Task in an Action's evidence, the Task that a Signoff changes, was
raised from or reports on, and the references in the Tasks' own discussions. A bare id is read in the scope where it was written.

A Task that has moved keeps what was linked to it while it stayed in an earlier scope. Another Task may have had the same id there
before or after, so a link by a bare id has to date from the stay itself.

For the owner alone, a Global Action shared with projects also belongs to the one Task that its evidence can mean: the only one with
that id in Global and those projects."""

from __future__ import annotations

from collections.abc import Mapping
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.actions.scope import is_owner
from qorqut_operations.application.plans import IDENTITY, PAGE, page, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.errors import require
from qorqut_operations.items import UNAVAILABLE
from .detail import select
from .lookup import LOCATED
from .relocation import proven_journey, scope_of
from .scope import COMMON, SCOPE

OPERATION = "tasks_associated_records"
_EVIDENCE = "json_extract(a.refs_json, '$.task')"
_ACTIONS = f"SELECT a.id, a.revision, {_EVIDENCE} AS task_id FROM action_logs a "
_OWN_ACTIONS = f"{_ACTIONS}WHERE a.project_id IS ? AND {_EVIDENCE} IN {{ids}}"
_SHARED_ACTIONS = (f"{_ACTIONS}JOIN action_projects m ON m.action_id = a.id WHERE a.project_id IS NULL "
                   f"AND a.category = 'project-operational' AND m.project_id = ? AND {_EVIDENCE} IN {{ids}}")
_TARGETS = ("SELECT s.id, s.created_at, json_extract(t.value, '$.resource.resource_id') AS task_id "
            "FROM signoffs s, json_each(s.expected_targets_json) t WHERE s.review_project_id IS ? "
            "AND json_extract(t.value, '$.resource.resource_type') = 'tasks' AND json_extract(t.value, '$.resource.project_id') IS ? "
            "AND json_extract(t.value, '$.resource.resource_id') IN {ids}")


def _shared_with(uow, action_ids):
    found = {action_id: set() for action_id in action_ids}
    for action_id, project_id in select(uow, "SELECT action_id, project_id FROM action_projects WHERE action_id IN {ids}", found):
        found[action_id].add(project_id)
    return found


def _concerning(uow, project_id, task_ids, record_type):
    """``(record id, Task id, when it was linked)`` of the ``concerns`` relationships between Tasks and records, either way round."""
    for source, target in (("from", "to"), ("to", "from")):
        yield from map(tuple, select(
            uow, f"SELECT {target}_id, {source}_id, created_at FROM relationships WHERE project_id IS ? AND role='concerns' "
            f"AND {source}_type='task' AND {target}_type=? AND {source}_id IN {{ids}}", task_ids, project_id, record_type))


class TaskAssociatedRecords:
    """A source of records is ``(record id, Task id, origin)``: the origin is the scope in which the link was made and where the
    caller's right to the record is judged."""

    def __init__(self, tasks):
        self.tasks = tasks

    @property
    def items(self):
        return self.tasks.items

    def descriptor(self):
        return OperationDescriptor(
            OPERATION, schema({**SCOPE, **PAGE, "task_id": IDENTITY, "record_type": {"enum": ["action", "signoff"]},
                               "include_descendants": {"type": "boolean", "default": True}}, ("task_id", "record_type")), **COMMON,
            effect_kind="read", supports_signoff=False, locate_scope=self.tasks.lookup,
            description=instruction_text("associated-read-the-actions-or-signoffs-associated-with-a") + LOCATED,
            read=lambda ctx, args, options, uow: self.tasks.read(OPERATION, ctx, args, uow))

    def read(self, ctx, arguments, uow):
        record_type, descendants = arguments["record_type"], arguments.get("include_descendants", True)
        require(record_type in self.items.kinds, f"The {record_type} record domain is not installed in this host", "operation_unavailable")
        root = self.tasks.require(ctx, uow, arguments["task_id"])["id"]
        story = self.story_tasks(uow, ctx.project_id, root, descendants)
        items = self.records(ctx, uow, self.sources(ctx, uow, ctx.project_id, story, record_type), record_type)
        # The cursor is bound to what the page is, however the call names its scope.
        selected, cursor = page(items, {
            "task_id": root, "record_type": record_type, "include_descendants": descendants,
            **{name: arguments[name] for name in ("cursor", "limit") if name in arguments}}, ctx.project_id, OPERATION,
            key=lambda item: (item["type"], item["id"]), reverse=False)
        return {"items": selected, "total": len(items), "next_cursor": cursor}

    @staticmethod
    def story_tasks(uow, project_id, root_id, include_descendants):
        found = frontier = {root_id}
        while frontier and include_descendants:
            frontier = {row["id"] for row in select(uow, "SELECT id FROM tasks WHERE project_id IS ? AND parent_id IN {ids}", frontier,
                                                    project_id)} - found
            found = found | frontier
        return found

    def sources(self, ctx, uow, project_id, task_ids, record_type):
        stays = self.stays(uow, project_id, task_ids)
        settled = {*task_ids} - stays.keys()
        found = self.concerns(uow, project_id, task_ids, record_type)
        if record_type == "action":
            found |= self.action_evidence(uow, project_id, settled) | self.shared_action_evidence(ctx, uow, project_id, settled)
        else:
            found |= self.signoff_targets(uow, project_id, settled)
        found = {(*pair, project_id) for pair in found}
        if record_type == "signoff":
            found |= self.signoff_links(uow, project_id, task_ids)
        return found | self.thread_references(uow, project_id, task_ids, record_type) | self.stay_sources(ctx, uow, record_type, stays)

    @staticmethod
    def concerns(uow, project_id, task_ids, record_type):
        return {(identity, task_id) for identity, task_id, _ in _concerning(uow, project_id, task_ids, record_type)}

    def action_evidence(self, uow, project_id, task_ids):
        return {(row["id"], row["task_id"]) for row in select(uow, _OWN_ACTIONS, task_ids, project_id)}

    @staticmethod
    def shared_action_evidence(ctx, uow, project_id, task_ids):
        """The inference for the owner, for Tasks that never moved."""
        if project_id is None or not is_owner(ctx, uow):
            return set()
        candidates = {row["id"]: row["task_id"] for row in select(uow, _SHARED_ACTIONS, task_ids, project_id)}
        shared, places = _shared_with(uow, candidates), {}
        for row in select(uow, "SELECT id, project_id FROM tasks WHERE id IN {ids}", candidates.values()):
            places.setdefault(row["id"], set()).add(row["project_id"])
        return {(action_id, task_id) for action_id, task_id in candidates.items()
                if places.get(task_id, set()) & {None, *shared[action_id]} == {project_id}}

    @staticmethod
    def signoff_targets(uow, project_id, task_ids):
        return {(row["id"], row["task_id"]) for row in select(uow, _TARGETS, task_ids, project_id, project_id)}

    @staticmethod
    def signoff_links(uow, project_id, task_ids):
        """The Signoffs raised from a Story Task, about it or reporting on it. These links go along when their Task moves. The origin
        is where the Signoff is reviewed."""
        found = set()
        for table, name, condition in (("signoff_source_links", "source", "l.source_type='task' AND "), ("signoff_report_tasks", "task", "")):
            if table in uow.database.assembly.tables:  # a host may have no Signoffs
                found.update(map(tuple, select(
                    uow, f"SELECT l.signoff_id, l.{name}_id, s.review_project_id FROM {table} l JOIN signoffs s ON s.id=l.signoff_id "
                    f"WHERE {condition}l.{name}_project_id IS ? AND l.{name}_id IN {{ids}}", task_ids, project_id)))
        if "signoff_about_tasks" in uow.database.assembly.tables:
            # An about link names its Task by the id alone, and these ids are the ones of this scope's Tasks.
            found.update(map(tuple, select(
                uow, "SELECT l.signoff_id, l.task_id, s.review_project_id FROM signoff_about_tasks l "
                "JOIN signoffs s ON s.id=l.signoff_id WHERE l.task_id IN {ids}", task_ids)))
        return found

    @staticmethod
    def thread_references(uow, project_id, task_ids, record_type):
        found = set()
        for row in select(uow, "SELECT item_id, refs_json, reference_namespace FROM thread_messages WHERE project_id IS ? "
                          "AND item_type='task' AND item_id IN {ids} AND refs_json NOT IN ('[]', 'null')", task_ids, project_id):
            written = row["reference_namespace"]
            valid, origin = (True, project_id) if written is None else scope_of(written)
            for item in json.loads(row["refs_json"]) if valid else ():
                if isinstance(item, Mapping) and item.get("type") == record_type and isinstance(item.get("id"), str) and item["id"]:
                    found.add((item["id"], row["item_id"], origin))
        return found

    @staticmethod
    def stays(uow, project_id, task_ids):
        """For each Task whose id was ever moved, its ``(scope, since, until)`` stays, the present one first. None where the recorded
        moves do not prove them: then no link by a bare id counts for it in any scope."""
        moved = sorted({row[0] for row in select(uow, "SELECT task_id FROM task_moves WHERE task_id IN {ids}", task_ids)})
        return {task_id: proven_journey(uow, project_id, task_id) for task_id in moved}

    @staticmethod
    def within(when, since, until):
        return since <= when and (until is None or when < until)

    def _during(self, when, spans):
        return any(self.within(when, *span) for span in spans)

    @staticmethod
    def evidence(uow, action_id, revision, holds):
        """``(created_at, state)`` of the revision from which on ``holds(state)`` is true without a break up to the current
        ``revision``; None when it is not true now or a revision is missing."""
        began = None
        for row in uow.connection.execute("SELECT revision, created_at, snapshot_json FROM action_revisions WHERE action_id=? "
                                          "ORDER BY revision DESC", (action_id,)):
            if row["revision"] != revision:
                return None
            state = json.loads(row["snapshot_json"])
            if not holds(state):
                return began
            began, revision = (row["created_at"], state), revision - 1
        return None if revision else began

    def stay_sources(self, ctx, uow, record_type, stays):
        """What was linked during a stay. ``by_scope`` maps each scope to its Tasks and the times that they were there."""
        stays, by_scope = {task_id: spans for task_id, spans in stays.items() if spans}, {}
        for task_id, spans in stays.items():
            for scope, *span in spans:
                by_scope.setdefault(scope, {}).setdefault(task_id, []).append(span)
        found = self.stay_concerns(uow, by_scope, record_type)
        if record_type == "signoff":
            return found | self.stay_signoff_targets(uow, by_scope)
        return found | self.stay_action_evidence(uow, by_scope) | self.stay_shared_evidence(ctx, uow, stays, by_scope)

    def stay_concerns(self, uow, by_scope, record_type):
        """A relationship stays behind when only one of its ends moves."""
        return {(identity, task_id, scope) for scope, tasks in by_scope.items()
                for identity, task_id, linked in _concerning(uow, scope, tasks, record_type) if self._during(linked, tasks[task_id])}

    def _established(self, uow, sql, scope, tasks, holds):
        """The Actions whose present evidence dates from a stay, each with its ``evidence``."""
        for row in select(uow, sql, tasks, scope):
            task_id = row["task_id"]
            began = self.evidence(uow, row["id"], row["revision"],
                                  lambda state: state.get("refs", {}).get("task") == task_id and holds(state))
            if began is not None and self._during(began[0], tasks[task_id]):
                yield row["id"], task_id, began

    def stay_action_evidence(self, uow, by_scope):
        return {(action_id, task_id, scope) for scope, tasks in by_scope.items()
                for action_id, task_id, _ in self._established(uow, _OWN_ACTIONS, scope, tasks, lambda state: True)}

    def stay_signoff_targets(self, uow, by_scope):
        return {(row["id"], row["task_id"], scope) for scope, tasks in by_scope.items()
                for row in select(uow, _TARGETS, tasks, scope, scope) if self._during(row["created_at"], tasks[row["task_id"]])}

    def stay_shared_evidence(self, ctx, uow, stays, by_scope):
        """The inference for the owner, as things stood when the evidence was established: the Action was shared with the project of
        the stay, and no other Task had the id there, in Global or in any project that the Action was or is shared with."""
        found = set()
        for scope, tasks in by_scope.items() if is_owner(ctx, uow) else ():
            if scope is None:
                continue
            for action_id, task_id, (when, state) in self._established(
                    uow, _SHARED_ACTIONS, scope, tasks,
                    lambda state: state.get("category") == "project-operational" and scope in state.get("project_ids", ())):
                namespaces = {None, *state.get("project_ids", ()), *_shared_with(uow, [action_id])[action_id]}
                task = uow.connection.execute("SELECT created_at FROM tasks WHERE project_id IS ? AND id=?",
                                              (stays[task_id][0][0], task_id)).fetchone()
                if task and self.lifetimes_at(uow, task_id, namespaces, when) == {(scope, task["created_at"])}:
                    found.add((action_id, task_id, scope))
        return found

    @staticmethod
    def lifetimes_at(uow, task_id, namespaces, when):
        """``(scope, creation time)`` of every Task that had the id at ``when`` in one of ``namespaces``. None when the stays of one are
        not proven, since that one may have been there."""
        found = set()
        for row in uow.connection.execute("SELECT project_id, created_at FROM tasks WHERE id=?", (task_id,)).fetchall():
            spans = proven_journey(uow, row["project_id"], task_id)
            if spans is None:
                return None
            found |= {(scope, row["created_at"]) for scope, *span in spans
                      if scope in namespaces and TaskAssociatedRecords.within(when, *span)}
        return found

    def records(self, ctx, uow, sources, record_type):
        """Each record once, with the Tasks of all origins where the caller may read it. One that is readable in none is left out."""
        grouped = {}
        for identity, task_id, origin in sources:
            if record := self.record(uow, origin, record_type, identity):
                grouped.setdefault(record, {}).setdefault(origin, set()).add(task_id)
        items = []
        for (identity, project_id), origins in sorted(grouped.items(), key=lambda entry: entry[0][0]):
            shown, task_ids = None, set()
            for origin in sorted(origins, key=lambda scope: (scope != ctx.project_id, scope is not None, scope or "")):
                if view := self.view(ctx, uow, origin, record_type, identity):
                    shown, task_ids = shown or view, task_ids | origins[origin]
            if shown:
                items.append({"type": record_type, "id": identity, "project_id": project_id, "label": shown.get("label", ""),
                              "state": shown.get("state"), "revision": shown.get("revision"), "task_ids": sorted(task_ids)})
        return items

    @staticmethod
    def record(uow, origin, record_type, identity):
        """The id and the project of the stored record, or None. A Signoff is only known in the scope of its review."""
        table, column = ("action_logs", "project_id") if record_type == "action" else ("signoffs", "review_project_id")
        row = uow.connection.execute(f"SELECT id, {column} FROM {table} WHERE id=?", (identity,)).fetchone()
        return tuple(row) if row and (record_type == "action" or row[1] == origin) else None

    def view(self, ctx, uow, origin, record_type, identity):
        try:
            return self.items.resolve(self.tasks.history.context(ctx, origin, uow), {"type": record_type, "id": identity}, uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE:
                raise
            return None
