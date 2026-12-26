"""Moves whole Task trees to another scope in one transaction: the ``project_id`` of the Tasks and of their rows changes, and no id
does. A preview (``inspect``) lists what stands against the move and gives the fingerprint with which ``apply`` proves that nothing
has changed since.

An adapter moves references that only the host knows. It has a ``name``, ``inspect(uow, relocation) -> AdapterReport`` and
``apply(uow, relocation, at) -> counts by name``, which runs in the same transaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
import hashlib
import json
from typing import Any

from qorqut_operations.contracts import DomainError, canonical_bytes
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.storage.relocation import MAXIMUM_TASKS
from .models import DEFAULT_CONFIG, stored_fields, validate_task
from .schema import CLOSED_STATES
from .types import LINKS, attributes, require

RelocationAdapter = Any
MAXIMUM_ROOTS = 100
MAXIMUM_BLOCKERS = 100
MAXIMUM_MESSAGES = 100_000
MAXIMUM_RELATED = 20_000
MAXIMUM_STEPS = 1_000
FORMAT = 1
# Relationships that are live work: one of these moves with its Task or stops the move. Any other can stay behind as history.
WORKFLOW_ROLES = frozenset({"assigned_to", "blocked_by"})
# Core tables whose rows follow a moved Task; a host table that references a Task is classified by its adapter. Promised results
# and card follow-ups name a Task by its permanent id alone, so they follow it without being rewritten.
FOREIGN_KEY_CHILDREN = frozenset({"task_snooze_wakes", "crm_entries", "crm_activity_events", "task_outcomes",
                                  "signoff_submission_tasks"})
OF_ITEM = "item_type='task' AND item_id"
# Tables whose rows move by their ``project_id`` alone: the part of the preview, the columns that it covers, the table, the column of
# the Task id, the order, and the blocker if the destination has rows for the same ids.
FOLLOWING = (
    ("follows", "*", "thread_follows", OF_ITEM, "item_id, principal_id", ("follow_exists", "follows")),
    ("completions", "*", "task_completions", "task_id", "task_id", ("completion_exists", "completion history")),
    ("wakes", "*", "task_snooze_wakes", "task_id", "task_id, snooze_generation", None),
    ("tags", "*", "item_tags", OF_ITEM, "item_id, tag_id", ("tag_exists", "tags")),
    ("subscriptions", "id, agent_id, source_type, source_id, include_related", "inbox_subscriptions",
     "source_type='tasks' AND source_id", "id", ("subscription_exists", "subscriptions")),
)


def scope_of(text):
    """Whether ``text`` is a namespace, and its project (None for Global)."""
    project_id = text.removeprefix("project:") if isinstance(text, str) and text.startswith("project:") else ""
    return (True, project_id) if project_id else (text == "global", None)


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def digest(rows) -> str:
    return hashlib.sha256("".join(canonical([*row]) + "\n" for row in rows).encode()).hexdigest()


def existing_tables(uow) -> set:
    return {name for name, in uow.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _of_tasks(connection, ids, columns, table, column, scope, *, project="project_id", tail=""):
    """The rows of these Tasks in one scope; ``column`` can start with a further condition."""
    return connection.execute(f"SELECT {columns} FROM {table} WHERE {project} IS ? AND {column} IN {marks(ids)} {tail}",
                              (scope, *ids)).fetchall()


def _by_ids(connection, statement, scope, keys):
    """The rows of a ``statement`` that ends in IN, for any number of keys."""
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        yield from connection.execute(statement + marks(chunk), (scope, *chunk))


def _retargeted(fields, source, destination, moving):
    """``fields_json`` with its links to moving Tasks led to the destination."""
    if not fields.get(LINKS):
        return fields
    return {**fields, LINKS: [{**link, "project_id": destination} if link.get("project_id") == source and link.get("task_id") in moving
                              else link for link in fields[LINKS]]}


@dataclass(frozen=True)
class AdapterReport:
    counts: Mapping[str, int] = field(default_factory=dict)
    blockers: Sequence[Mapping[str, Any]] = ()
    material: Any = None  # what the fingerprint covers


@dataclass(frozen=True)
class Relocation:
    source: str | None
    destination: str
    ids: tuple[str, ...]  # parents before their children
    roots: tuple[str, ...]


def blocker(code, message, task_id=None) -> dict:
    return {"code": code, "message": message, **({"task_id": task_id} if task_id else {})}


@dataclass(frozen=True)
class Inspection:
    relocation: Relocation
    roots: list
    tasks: list
    counts: dict
    blockers: list
    material: dict
    rows: dict = field(repr=False, default_factory=dict)

    @property
    def can_move(self) -> bool:
        return not self.blockers

    def fingerprint(self, principal_id) -> str:
        content = canonical({"format": FORMAT, "principal": principal_id, "material": self.material})
        return hashlib.sha256(content.encode()).hexdigest()


class TaskRelocation:
    """``operations`` is the ``TaskOperations`` whose record types and assignee rules decide."""

    def __init__(self, operations, adapters: Sequence[RelocationAdapter] = ()):
        self.operations, self.adapters = operations, tuple(adapters)

    @staticmethod
    def selection(task_ids) -> tuple[str, ...]:
        require(isinstance(task_ids, (list, tuple)) and 1 <= len(task_ids) <= MAXIMUM_ROOTS
                and all(isinstance(item, str) and item for item in task_ids) and len({*task_ids}) == len(task_ids),
                f"Name 1 to {MAXIMUM_ROOTS} unique Task ids")
        return tuple(task_ids)

    @staticmethod
    def tree(uow, source, given):
        """The rows of the given Tasks and of all below them, by id; the ids, parents first; and the roots, which are the given Tasks
        without a parent in the selection."""
        rows = {row["id"]: dict(row) for row in uow.connection.execute(
            f"WITH RECURSIVE tree(id) AS (SELECT id FROM tasks WHERE project_id IS ? AND id IN {marks(given)}"
            " UNION SELECT t.id FROM tasks t JOIN tree ON t.parent_id=tree.id WHERE t.project_id IS ?) "
            "SELECT * FROM tasks WHERE project_id IS ? AND id IN (SELECT id FROM tree) ORDER BY id LIMIT ?",
            (source, *given, source, source, MAXIMUM_TASKS + 1))}
        require(len(rows) <= MAXIMUM_TASKS, f"The selection expands to more than {MAXIMUM_TASKS} Tasks")
        require(rows.keys() >= {*given}, "Task does not exist in this scope", "not_found")
        roots = tuple(item for item in given if rows[item]["parent_id"] not in rows)
        children = {}
        for item, row in rows.items():
            children.setdefault(row["parent_id"], []).append(item)
        ordered, level = [], sorted(roots)
        while level:
            ordered += level
            level = sorted(child for item in level for child in children.get(item, ()))
        return rows, tuple(ordered), roots

    @staticmethod
    def top(connection, source, task_id):
        """The id and title of a Task's topmost ancestor in its scope."""
        return connection.execute(
            "WITH RECURSIVE up(id, title, parent_id) AS (SELECT id, title, parent_id FROM tasks WHERE project_id IS ? AND id=? "
            "UNION SELECT t.id, t.title, t.parent_id FROM tasks t JOIN up ON t.id=up.parent_id WHERE t.project_id IS ?) "
            "SELECT id, title FROM up WHERE parent_id IS NULL", (source, task_id, source)).fetchone()

    @staticmethod
    def reviewed(connection, source, edges):
        """The ids of the edges with review decisions, which are immutable and name the scope."""
        return {row[0] for row in _by_ids(
            connection, "SELECT DISTINCT relationship_id FROM context_reviews WHERE project_id IS ? AND relationship_id IN ", source,
            [edge["id"] for edge in edges])}

    @staticmethod
    def outside_states(connection, source, edges, rows):
        """The states, by id, of the Tasks outside the move that a moving Task blocks."""
        waiting = sorted({edge["from_id"] for edge in edges
                          if edge["role"] == "blocked_by" and edge["from_type"] == "task" and edge["from_id"] not in rows})
        return {row["id"]: row["status"] for row in _by_ids(
            connection, "SELECT id, status FROM tasks WHERE project_id IS ? AND id IN ", source, waiting)}

    def inspect(self, ctx, uow, source, destination, task_ids) -> Inspection:
        """Writes nothing. A wrong request raises; only what the caller can resolve is a blocker."""
        given, connection = self.selection(task_ids), uow.connection
        require(isinstance(destination, str) and destination and destination != source,
                "Choose a project other than the Task's current scope")
        target = connection.execute("SELECT id, slug, name, archived_at FROM projects WHERE id=?", (destination,)).fetchone()
        require(target is not None and target["archived_at"] is None, "Destination project is unavailable", "not_found")
        require(source is None or connection.execute("SELECT 1 FROM projects WHERE id=?", (source,)).fetchone() is not None,
                "Source project is unavailable", "not_found")
        rows, ids, roots = self.tree(uow, source, given)
        relocation, tables, blockers = Relocation(source, destination, ids, roots), existing_tables(uow), []

        def block(code, message, task_id=None):
            blockers.append(blocker(code, message, task_id))

        def there(table, column, **more):
            return _of_tasks(connection, ids, "1", table, column, destination, tail="LIMIT 1", **more)

        # Every key and value of ``material`` counts for the fingerprint, which another version may have to compute again.
        material = {
            "source": source, "destination": destination, "roots": [*roots], "destination_project": [*target],
            "tasks": [[rows[item][name] for name in ("id", "revision", "parent_id", "archived", "updated_at", "worker_ids_json",
                                                     "latest_completed_at")] for item in ids]}
        counts = {"tasks": len(ids)}

        for row in _of_tasks(connection, ids, "id", "tasks", "id", destination, tail="ORDER BY id"):
            block("task_id_exists", "The destination project already has a Task with this id", row["id"])

        config = connection.execute("SELECT config_json, revision FROM project_configs WHERE project_id IS ? AND domain='tasks'",
                                    (destination,)).fetchone()
        material["destination_config"] = [config["revision"], digest([[config["config_json"]]])] if config else None
        fields = stored_fields(json.loads(config["config_json"]) if config else DEFAULT_CONFIG)
        types, moved = self.operations.record_types.active(uow), {}
        for task_id in ids:
            stored = {**rows[task_id], "fields_json": json.loads(rows[task_id]["fields_json"])}
            moved[task_id] = {**stored, "fields_json": _retargeted(stored["fields_json"], source, destination, rows)}
            try:
                validate_task(moved[task_id], fields, stored, types=types)
            except DomainError as error:
                if error.code != "validation_error":
                    raise
                block("fields_invalid", "The destination project does not accept this Task as it is: " + error.message, task_id)

        # Promised results and card follow-ups come along untouched. But a Task that owes a result, itself or below it, cannot
        # leave its parent, or be rewritten while closed (``tasks_required_outcomes_update``): refuse that here, not mid-move.
        if "task_outcomes" in tables:
            results = connection.execute(f"SELECT task_id, state FROM task_outcomes WHERE task_id IN {marks(ids)}", ids).fetchall()
            counts["promised_results"] = len(results)
            owing = set()
            for result in results:
                identity = result["task_id"] if result["state"] not in ("satisfied", "waived") else None
                while identity in rows and identity not in owing:
                    owing.add(identity)
                    identity = rows[identity]["parent_id"]
            for identity in sorted(owing):
                if rows[identity]["status"] in CLOSED_STATES or rows[identity]["archived"]:
                    block("owed_result", "This closed or archived Task still owes a promised result; record it or an owner waiver "
                          "first", identity)
                elif identity in roots and rows[identity]["parent_id"]:
                    top = self.top(connection, source, identity)
                    block("owed_result", "This sub-task, or one below it, still owes a promised result, so it cannot leave its parent. "
                          f"Move Task “{top['title']}” ({top['id']}) instead, which takes its sub-tasks along, or first record the "
                          "result or an owner waiver", identity)
        if "signoff_submission_tasks" in tables:
            counts["card_follow_ups"] = connection.execute(
                f"SELECT COUNT(*) FROM signoff_submission_tasks WHERE task_id IN {marks(ids)}", ids).fetchone()[0]

        counts["comments"] = _of_tasks(connection, ids, "COUNT(*)", "thread_messages", OF_ITEM, source)[0][0]
        if counts["comments"] > MAXIMUM_MESSAGES:
            block("history_too_large", f"The selection has more than {MAXIMUM_MESSAGES} discussion entries")
        else:
            messages = _of_tasks(connection, ids, "item_id, id, event_id, created_at, reference_namespace", "thread_messages", OF_ITEM,
                                 source, tail="ORDER BY item_id, id")
            material["messages"] = [len(messages), digest(messages)]
            if connection.execute(
                    "SELECT 1 FROM thread_messages WHERE project_id IS ? AND id IN (SELECT id FROM thread_messages WHERE project_id IS ? "
                    f"AND {OF_ITEM} IN {marks(ids)}) LIMIT 1", (destination, source, *ids)).fetchone():
                block("message_id_exists", "The destination project already has a discussion entry with the same id")

        for name, columns, table, column, order, clash in FOLLOWING:
            found = _of_tasks(connection, ids, columns, table, column, source, tail="ORDER BY " + order) if table in tables else []
            material[name] = [len(found), digest(found)]
            # Without subscriptions of its own, a Task cannot clash with those left in the destination.
            if clash and (found or name != "subscriptions") and there(table, column):
                block(clash[0], f"The destination project already has {clash[1]} for the same Task ids")

        carried = self._relationships(ctx, uow, relocation, rows, tables, material, counts, block)

        # Tasks outside the move with a link to one in it: the link follows.
        linking = connection.execute(
            "SELECT DISTINCT t.project_id, t.id, t.revision, t.fields_json FROM tasks t, "
            "json_each(t.fields_json, '$.\"$task_links\"') edge "
            f"WHERE json_extract(edge.value,'$.project_id') IS ? AND json_extract(edge.value,'$.task_id') IN {marks(ids)} "
            f"AND NOT (t.project_id IS ? AND t.id IN {marks(ids)}) ORDER BY 1, 2 LIMIT ?",
            (source, *ids, source, *ids, MAXIMUM_RELATED + 1)).fetchall()
        if len(linking) > MAXIMUM_RELATED:
            block("relationships_too_large", "Too many Tasks outside the move link to these Tasks to retarget them safely")
            linking = []
        material["linking_tasks"] = [[row["project_id"], row["id"], row["revision"]] for row in linking]
        counts["linking_tasks"] = len(linking)

        entries = events = ()
        if "crm_entries" in tables:
            entries = _of_tasks(connection, ids, "id, project_id, table_id, revision, removed", "crm_entries", "record_task_id", source,
                                project="record_project_id", tail="ORDER BY project_id, id")
            events = _of_tasks(connection, ids, "id, content_hash", "crm_activity_events", "task_id", source, tail="ORDER BY id")
            if (there("crm_entries", "record_task_id", project="record_project_id") or there("crm_activity_events", "task_id")
                    or next(_by_ids(connection, "SELECT 1 FROM crm_activity_events WHERE project_id IS ? AND id IN ", destination,
                                    [event["id"] for event in events]), None)):
                block("crm_record_exists", "The destination project already has CRM records for the same Task ids")
        material["crm"] = [[tuple(row) for row in entries], len(events), digest(events)]
        counts["crm_entries"] = len(entries)

        links = _of_tasks(connection, ids, "*", "project_item_links", "target_id", namespace(source),
                          project="target_type='task' AND target_namespace", tail="ORDER BY id") if "project_item_links" in tables else []
        material["project_links"] = [len(links), digest(links)]
        counts["project_links"] = len(links)

        for adapter in self.adapters:
            report = adapter.inspect(uow, relocation)
            material["adapter:" + adapter.name] = report.material
            _add(counts, report.counts)
            blockers += map(dict, report.blockers)

        blockers.sort(key=lambda item: (item["code"], item.get("task_id") or "", item["message"]))
        if len(blockers) > MAXIMUM_BLOCKERS:
            blockers[MAXIMUM_BLOCKERS:] = [blocker("more_blockers", f"{len(blockers) - MAXIMUM_BLOCKERS} more reasons are not listed")]
        material["blockers"] = blockers
        return Inspection(
            relocation, [{"id": item, "title": rows[item]["title"], "previous_parent_id": rows[item]["parent_id"]} for item in roots],
            [{"id": item, "title": rows[item]["title"], "parent_id": rows[item]["parent_id"],
              "task_type": attributes(moved[item])["task_type"], "archived": bool(rows[item]["archived"])} for item in ids],
            counts, blockers, material, {"original": rows, "tasks": moved, "edges": carried, "project": dict(target), "links": links,
                                         "linking": linking, "tables": tables})

    def _relationships(self, ctx, uow, relocation, rows, tables, material, counts, block):
        """Those that move: between two moving Tasks, or from one to an agent or an assignee."""
        connection, source, destination, ids = uow.connection, relocation.source, relocation.destination, relocation.ids
        edges = connection.execute(
            f"SELECT * FROM relationships WHERE project_id IS ? AND ((from_type='task' AND from_id IN {marks(ids)}) "
            f"OR (to_type='task' AND to_id IN {marks(ids)})) ORDER BY id LIMIT ?", (source, *ids, *ids, MAXIMUM_RELATED + 1)).fetchall()
        if len(edges) > MAXIMUM_RELATED:
            block("relationships_too_large", "The selection has too many relationships to move safely")
            edges = []
        outside = self.outside_states(connection, source, edges, rows)
        reviewed = self.reviewed(connection, source, edges) if "context_reviews" in tables else ()
        carried, assignees = [], set()
        counts["historical_relationships"] = 0
        for edge in edges:
            role, start, end = edge["role"], edge["from_id"], edge["to_id"]
            leaving, arriving = (edge[side + "_type"] == "task" and edge[side + "_id"] in rows for side in ("from", "to"))
            moves = leaving and (arriving or role == "assigned_to" or edge["to_type"] == "agent")
            if moves and edge["id"] not in reviewed:
                carried.append(edge)
                if role == "assigned_to":
                    assignees.add((start, end))
            elif moves and role in WORKFLOW_ROLES:
                block("reviewed_relationship", "A moved relationship has Context review decisions that cannot be rewritten", start)
            elif (not moves and role == "blocked_by" and edge["from_type"] == edge["to_type"] == "task"
                  and (rows[start]["status"] if leaving else outside.get(start)) not in CLOSED_STATES):
                moving, other = (start, end) if leaving else (end, start)
                block("crossing_dependency", f"An open Task depends on Task {other} across the move; move both, finish the waiting Task "
                      "or remove the dependency", moving)
            else:
                counts["historical_relationships"] += 1
        material["relationships"] = [[edge[name] for name in ("id", "revision", "role", "from_type", "from_id", "to_type", "to_id",
                                                              "context")] for edge in edges]
        material["outside_dependents"] = sorted(outside.items())
        if next(_by_ids(connection, "SELECT 1 FROM relationships WHERE project_id IS ? AND id IN ", destination,
                        [edge["id"] for edge in carried]), None):
            block("relationship_id_exists", "The destination project already has a relationship with the same id")
        for task_id, assignee in sorted(assignees):
            try:
                self.operations.assignee(replace(ctx, project_id=destination, review_project_id=destination), assignee, uow)
            except DomainError:
                block("assignee_unavailable", "An assignee cannot work in the destination project", task_id)
        return carried

    def apply(self, ctx, uow, source, destination, task_ids, token, *, move_id, at):
        """``token`` is the fingerprint of the preview. Any error is for the caller to roll the unit back."""
        uow.require_write()
        inspection = self.inspect(ctx, uow, source, destination, task_ids)
        require(inspection.fingerprint(ctx.principal_id) == token, "The selection changed after the preview; preview it again",
                "revision_conflict")
        require(inspection.can_move, "The move is blocked", "move_blocked", details={"blockers": inspection.blockers})
        relocation, rows, run = inspection.relocation, inspection.rows, uow.connection.execute
        ids, original, tables, name = relocation.ids, rows["original"], rows["tables"], namespace(destination)

        def move(table, column, project="project_id", also="", *values):
            return run(f"UPDATE {table} SET {project}=?{also} WHERE {project} IS ? AND {column} IN {marks(ids)}",
                       (destination, *values, source, *ids)).rowcount

        def write_task(row, change, values, message):
            updated = run(f"UPDATE tasks SET {change}, revision=revision+1, updated_at=? WHERE project_id IS ? AND id=? AND revision=?",
                          (*values, at, row["project_id"], row["id"], row["revision"])).rowcount
            require(updated == 1, message, "revision_conflict")

        captured = run("SELECT COALESCE(MAX(id),0) FROM inbox_changes").fetchone()[0] if "inbox_changes" in tables else None
        counts = {"tasks": len(ids), "comments": 0, "crm_entries": 0, "project_links": len(rows["links"]),
                  "linking_tasks": len(rows["linking"])}
        with uow.relocating(source, destination, ids):
            for item in ids:
                fields, change, values = rows["tasks"][item]["fields_json"], "project_id=?, parent_id=parent_id", [destination]
                if item in relocation.roots:
                    change = "project_id=?, parent_id=NULL"
                if fields != json.loads(original[item]["fields_json"]):
                    change += ", fields_json=?"
                    values.append(canonical_bytes(fields).decode())
                write_task(original[item], change, values, "A Task changed during the move; preview it again")
            # The first move pins the scope that the references in a message are relative to.
            counts["comments"] = move("thread_messages", OF_ITEM, "project_id", ", reference_namespace=COALESCE(reference_namespace, ?)",
                                      namespace(source))
            for _, _, table, column, *_ in FOLLOWING:
                if table in tables:
                    move(table, column)
            if "crm_entries" in tables:
                counts["crm_entries"] = move("crm_entries", "record_task_id", "record_project_id",
                                             ", record_namespace=?, revision=revision+1, updated_at=?", name, at)
                move("crm_activity_events", "task_id")
            for edge in rows["edges"]:
                run("UPDATE relationships SET project_id=? WHERE project_id IS ? AND id=?", (destination, source, edge["id"]))
            for link in rows["links"]:
                if link["project_id"] == destination:
                    run("DELETE FROM project_item_links WHERE id=?", (link["id"],))
                else:
                    run("UPDATE project_item_links SET target_project_id=?, target_namespace=?, revision=revision+1, updated_at=? "
                        "WHERE id=?", (destination, name, at, link["id"]))
            for row in rows["linking"]:
                fields = _retargeted(json.loads(row["fields_json"]), source, destination, original)
                write_task(row, "fields_json=?", [canonical_bytes(fields).decode()],
                           "A linked Task changed during the move; preview it again")
            for adapter in self.adapters:
                _add(counts, adapter.apply(uow, relocation, at))
            for item in ids:
                row = original[item]
                run("INSERT INTO task_moves(move_id,task_id,source_project_id,destination_project_id,task_created_at,previous_parent_id,"
                    "revision_before,revision_after,actor_id,moved_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (move_id, item, source, destination, row["created_at"], row["parent_id"], row["revision"], row["revision"] + 1,
                     ctx.principal_id, at))
            if captured is not None:
                # A move is no activity: what the capture triggers wrote about it would announce every record.
                run("DELETE FROM inbox_changes WHERE id>?", (captured,))
            self.verify(uow, relocation, inspection)
        found = {row["id"]: dict(row) for row in _of_tasks(
            uow.connection, ids, "id, project_id, parent_id, revision", "tasks", "id", destination)}
        return {"moved": [found[item] for item in ids], "counts": counts}

    @staticmethod
    def verify(uow, relocation, inspection):
        connection, ids, source, destination = uow.connection, relocation.ids, relocation.source, relocation.destination
        original = inspection.rows["original"]

        def failed(problem):
            raise DomainError("relocation_failed", problem + "; nothing was changed")

        if (_of_tasks(connection, ids, "1", "tasks", "id", source) or _of_tasks(connection, ids, "1", "thread_messages", OF_ITEM, source)
                or _of_tasks(connection, ids, "1", "thread_messages", "reference_namespace IS NULL AND " + OF_ITEM, destination)):
            failed("The move left records behind")
        present = _of_tasks(connection, ids, "id, worker_ids_json, latest_completed_at", "tasks", "id", destination)
        if len(present) != len(ids):
            failed("The move did not reach every Task")
        if any(row[name] != original[row["id"]][name] for row in present for name in ("worker_ids_json", "latest_completed_at")):
            failed("The move changed Task Workers or completion")
        for table in sorted(FOREIGN_KEY_CHILDREN & inspection.rows["tables"]):
            if connection.execute(f'PRAGMA foreign_key_check("{table}")').fetchone() is not None:
                failed("The move would leave a dangling reference")


def _add(counts, more):
    for name, value in more.items():
        counts[name] = counts.get(name, 0) + value


def _moves(uow, task_id):
    """The recorded moves of each Task that has had this id, by its creation time; None when there are too many to tell."""
    found = uow.connection.execute("SELECT source_project_id, destination_project_id, task_created_at, moved_at FROM task_moves "
                                   "WHERE task_id=? ORDER BY seq LIMIT ?", (task_id, MAXIMUM_STEPS + 1)).fetchall()
    moves = {}
    for move in found:
        moves.setdefault(move["task_created_at"], []).append(move)
    return moves if len(found) <= MAXIMUM_STEPS else None


def _created_at(uow, project_id, task_id):
    row = uow.connection.execute("SELECT created_at FROM tasks WHERE project_id IS ? AND id=?", (project_id, task_id)).fetchone()
    return row and row[0]


def moved_location(uow, project_id, task_id):
    """The project that now has the Task which a stale reference names, or None: when a Task is still there, and in any doubt."""
    if _created_at(uow, project_id, task_id) is not None:
        return None
    left = [(created, moves) for created, moves in (_moves(uow, task_id) or {}).items()
            if any(move["source_project_id"] == project_id for move in moves)]
    if len(left) != 1:
        return None
    (created, moves), location = left[0], project_id
    for move in moves:
        if move["source_project_id"] == location:
            location = move["destination_project_id"]
    return location if location != project_id and _created_at(uow, location, task_id) == created else None


def proven_journey(uow, project_id, task_id):
    """``journey_spans`` of the Task, or None when the recorded moves do not prove it."""
    created = _created_at(uow, project_id, task_id)
    moves = _moves(uow, task_id) if created is not None else None
    if moves is None:
        return None
    moves, since, stays = moves.get(created, []), created, []
    scope = moves[0]["source_project_id"] if moves else project_id
    for move in moves:
        if move["source_project_id"] != scope:
            return None
        stays.append((scope, since, move["moved_at"]))
        scope, since = move["destination_project_id"], move["moved_at"]
    return [(scope, since, None), *stays] if scope == project_id else None


def journey_spans(uow, project_id, task_id) -> list:
    """``(scope, since, until)`` for each stay of the Task that is now in this scope: the current one, with None for ``until``, and then
    the earlier ones in order. Without proof it is only the current one, since the creation."""
    return proven_journey(uow, project_id, task_id) or [(project_id, _created_at(uow, project_id, task_id) or "", None)]
