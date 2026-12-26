"""The entries of a CRM Table. A write is one plan on the Table, which takes one revision and saves one version, however many entries it
changes. The Task of a new entry comes from ``tasks_create`` itself, prepared and applied inside of that plan."""

from __future__ import annotations

from dataclasses import replace
import json

from qorqut_operations.application.plans import PlanBuilder, page, ref, require_revision, timestamp
from qorqut_operations.contracts import OperationResult, new_id, plain
from qorqut_operations.errors import require
from qorqut_operations.records.locate import namespace
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.tables import crm_model
from qorqut_operations.tables.operations import MAX_ROWS, cells_checked, columns_checked, table_context, table_namespace
from qorqut_operations.tasks import lifecycle
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from .access import Reader, own_cells, record_ref, render

LIST = "crm_entries_list"
PAGE_MAXIMUM = 100
MAX_UPDATES = 100
UPDATE_FIELDS = {"cells_json", "stage_id", "updated_by", "updated_at"}
REMOVED = "This entry was removed; add the record again to restore it"


def _of_type(changes, kind):
    return [change for change in changes if change.resource.resource_type == kind]


def _split(plan):
    """The changes on the side of the Table, and those that ``tasks_create`` made."""
    def on_table(change):
        kind = change.resource.resource_type
        return kind in ("data_tables", "crm_entries", "table_versions", "jobs") or (
            kind in ("thread_messages", "thread_follows") and change.values.get("item_type") == "table")

    return tuple(filter(on_table, plan.changes)), tuple(change for change in plan.changes if not on_table(change))


def _created_task(changes):
    """The reference to the Task that they insert, or None."""
    return next((change.resource for change in _of_type(changes, "tasks") if change.action == "insert"), None)


def _record_of(entry):
    return record_ref(entry["record_project_id"], entry["record_task_id"])


def _writable(table):
    require(not table["archived"], "Unarchive the table before changing its entries")


def _asked_updates(args):
    """``(entry id, changes)`` of each entry that ``crm_entries_update`` names, alone or in ``updates``."""
    single = {"entry_id", "changes"} & args.keys()
    if "updates" not in args:
        require(len(single) == 2, "Name entry_id with changes, or updates")
        return [(args["entry_id"], args["changes"])]
    require(not single, "Name either entry_id with changes or updates, not both")
    asked = [(item["entry_id"], item["changes"]) for item in args["updates"]]
    names = [identity for identity, _ in asked]
    require(len({*names}) == len(names), "Each entry can appear only once in updates",
            details={"entry_ids": sorted({name for name in names if names.count(name) > 1})})
    return asked


def _checked_own(table, cells, refusal):
    """Refuses cells that do not fit columns with values of their own, which it returns by id."""
    own = {column["id"]: column for column in table["columns_json"] if column.get("record_field") is None}
    shared = sorted(cells.keys() & {column["id"] for column in table["columns_json"]} - own.keys())
    require(not shared, refusal, details={"columns": shared})
    cells_checked(cells, columns_checked(own.values()))
    return own


def _own_cells_given(table, cells):
    _checked_own(table, cells, "These columns show Task fields; edit the record itself with tasks_update")
    return cells


class Entries:
    def __init__(self, crm):
        self.crm = crm

    def table(self, ctx, table_id, uow):
        table = self.crm.tables.table(ctx, table_id, uow)
        require(table["table_kind"] == crm_model.CRM, "This table is a general table; CRM entries belong to a CRM table")
        return table

    @staticmethod
    def find(ctx, table_id, entry_id, uow):
        entry = uow.repository("crm_entries", project_id=ctx.project_id).get(entry_id)
        require(entry and entry["table_id"] == table_id, "Entry does not belong to this table", "not_found")
        return entry

    @staticmethod
    def lookup(ctx, table_id, reference, uow):
        """The entry of the Task, also a removed one, or None."""
        return decode_row(uow.connection.execute(
            "SELECT * FROM crm_entries WHERE project_id IS ? AND table_id=? AND record_namespace=? AND record_task_id=?",
            (ctx.project_id, table_id, namespace(reference["project_id"]), reference["id"])).fetchone())

    # Reading

    def views(self, reader, table, entries):
        """The entries as the caller may see them. Of one whose Task it may not read it learns only that there is an entry."""
        columns, tasks = table["columns_json"], {}
        for entry in entries:
            if task := reader.task(entry["record_project_id"], entry["record_task_id"]):
                tasks[entry["id"]] = task
        details = dict(zip(tasks, self.crm.tasks.details(reader.ctx, [*tasks.values()], reader.uow, timestamp(self.crm.clock)) if tasks else ()))

        def view(entry):
            def told(*names):
                return {name: entry[name] for name in names}

            removed, record = {"removed": bool(entry["removed"])}, details.get(entry["id"])
            if record is None:
                return {**told("id", "revision", "position"), "unavailable": True, **removed}
            cells, errors = render(entry, columns, record, reader.definitions(entry["record_project_id"], record["record_type"]))
            return {**told("id", "table_id", "project_id", "revision", "position", "stage_id"), "cells": cells,
                    "local_cells": own_cells(entry, columns), **removed, **told("created_at", "updated_at"), "record": record,
                    "record_ref": _record_of(entry), **({"cell_errors": errors} if errors else {})}

        return [view(entry) for entry in entries]

    def list_entries(self, ctx, table, args, uow, operation=LIST):
        if operation != LIST:
            # The rows of a CRM are its entries, so the other name must not open what a policy denies under this one.
            application = self.crm.application
            application.authorize(ctx, application.registry.get(LIST), (), uow, namespace=table_namespace(ctx, args))
        equals, order_by, stage, descending = args.get("equals", {}), args.get("order_by"), args.get("stage_id"), args.get("descending", False)
        own = _checked_own(table, equals, "Filter on local columns only; these columns show Task fields")
        require(order_by is None or own.get(order_by, {"type": "json"})["type"] != "json",
                "Sort by a local text, number, boolean or date column; Task fields are not sortable because a Task edit does not change the Table")
        require(stage is None or stage in crm_model.stage_ids(table["crm_config_json"]), "The stage is not configured on this CRM",
                details={"stage_id": stage})
        query, reader = (args.get("query") or "").casefold(), Reader(self.crm, ctx, uow)
        found = [decode_row(row) for row in uow.connection.execute(
            "SELECT e.*, t.id AS _task, t.archived AS _archived FROM crm_entries e LEFT JOIN tasks t ON t.project_id IS e.record_project_id "
            f"AND t.id=e.record_task_id WHERE e.project_id IS ? AND e.table_id=?{'' if args.get('include_removed') else ' AND e.removed=0'} "
            "LIMIT ?", (ctx.project_id, table["id"], MAX_ROWS + 1))]
        require(len(found) <= MAX_ROWS, "Narrow the query period or filters", "result_too_large")

        def readable(entry):
            return entry["_task"] is not None and reader.reads_tasks(entry["record_project_id"])

        def wanted(entry):
            if not readable(entry):
                return not (query or equals or stage)  # a match would tell what is hidden
            cells = entry["cells_json"]
            return ((args.get("include_archived") or not entry["_archived"]) and stage in (None, entry["stage_id"])
                    and all(key in cells and cells[key] == value for key, value in equals.items())
                    and (not query or self._matches(entry, table, reader, query)))

        def order(entry):
            place = entry["position"], entry["id"]
            if not order_by:
                return place
            # The hidden ones come last either way, by their position: another place would tell of their values.
            if not readable(entry):
                return int(not descending), False, "", *place
            value = entry["cells_json"].get(order_by)
            return int(descending), value is not None, "" if value is None else value, *place

        revision = {"table_revision": table["revision"]}
        chosen, cursor = page([entry for entry in found if wanted(entry)], {
            **args, "limit": min(args.get("limit", 50), PAGE_MAXIMUM), **revision}, ctx.project_id, operation, key=order, reverse=descending)
        items = self.views(reader, table, chosen)
        self._add_decisions(ctx, items, uow)
        return {"items": items, "next_cursor": cursor, **revision}

    def _matches(self, entry, table, reader, query):
        """Whether the title, a value of the entry or a shown field of the Task has the text."""
        project_id = entry["record_project_id"]
        record = reader.searched(reader.task(project_id, entry["record_task_id"]))
        cells, _ = render(entry, table["columns_json"], record, reader.definitions(project_id, record["record_type"]))
        return query in f"{record['title']} {json.dumps([*cells.values()], ensure_ascii=False)}".casefold()

    def _add_decisions(self, ctx, items, uow):
        """Says of each entry whether the owner still has to decide something about its Task, and what was decided last."""
        signoffs, items = getattr(self.crm.application, "signoffs", None), [item for item in items if "record" in item]
        if signoffs is None or not items:
            return
        latest = signoffs.sources.decided(ctx, [item["record_ref"] for item in items], uow)
        for item in items:
            pending, last = len(item["record"].get("input_requests") or ()), latest.get((*item["record_ref"].values(),))
            state = "waiting_on_owner" if pending else "decided" if last else "none"
            item["decisions"] = {"state": state, "pending": pending, "last": last}

    # Preparing

    def prepare(self, operation, ctx, args, options, uow):
        ctx = table_context(ctx, args, uow)
        builder = PlanBuilder(ctx, operation, args, operation.replace("_", " ").title(), clock=self.crm.clock)
        table = self.table(ctx, args["table_id"], uow)
        require_revision(table, options.expected_revision)
        _writable(table)
        builder.expect(ref("data_tables", table["id"], ctx.project_id), table)
        if operation == "crm_entries_add":
            self._add(builder, table, args, options, uow)
        elif operation == "crm_entries_update":
            for entry_id, changes in _asked_updates(args):
                self._update(builder, table, self.find(ctx, table["id"], entry_id, uow), changes, uow)
        else:
            entry = self.find(ctx, table["id"], args["entry_id"], uow)
            self._change(builder, entry, {} if entry["removed"] else {"removed": 1})
        if builder.changes:
            builder.record("data_tables", table["id"], table, {"updated_at": builder.at}, label=table["title"])
            self.crm.tables.plan_version(builder, table["id"], uow)
        builder.effects.append("Changes only this Table's membership of existing Task records; the Tasks keep their type, parent, "
                               "state, assignees, thread and history.")
        return builder.build()

    @staticmethod
    def _change(builder, entry, values):
        """Without values the plan only depends on the entry."""
        if values:
            builder.record("crm_entries", entry["id"], entry, {**values, "updated_by": builder.ctx.principal_id, "updated_at": builder.at},
                           label=entry["id"])
        else:
            builder.expect(ref("crm_entries", entry["id"], builder.ctx.project_id), entry)

    def _add(self, builder, table, args, options, uow):
        ctx, table_id, entry, config = builder.ctx, table["id"], None, table["crm_config_json"]
        require(("record" in args) != ("create" in args), "Name exactly one of record (an existing Task) or create (a new Task)")
        cells = _own_cells_given(table, args.get("cells", {}))
        if "create" in args:
            stage = crm_model.stage_checked(config, args.get("stage_id"))
            reference = record_ref(ctx.project_id, self._create_task(builder, args, options, uow))
        else:
            reference = args["record"]
            task = self.crm.access.require(ctx, reference, uow, builder)
            entry = self.lookup(ctx, table_id, reference, uow)
            member = entry is not None and not entry["removed"]
            require(member or ctx.principal_kind != "agent" or not lifecycle.work(task),
                    "This Task is a piece of work, and a CRM row is a record. Add the row with create (it is stored as a Customer record), "
                    "or change the Task's task_type first; keep the work on the rows as one separate Task")
            held = entry["cells_json"] if entry else {}
            if member:
                differs = sorted(key for key, value in cells.items() if key not in held or held[key] != value)
                require(not differs and args.get("stage_id", entry["stage_id"]) == entry["stage_id"],
                        "The record is already an entry with different values; use crm_entries_update", "conflict",
                        details={"entry_id": entry["id"], "columns": differs})
                return self._change(builder, entry, {})
            stage = entry and entry["stage_id"]
            if "stage_id" in args:
                stage = crm_model.stage_checked(config, args["stage_id"], current=stage)
            if entry:
                # The entry comes back as it was, with its place and its values.
                return self._change(builder, entry, {"removed": 0, "cells_json": {**held, **cells}, "stage_id": stage})
        count, position = uow.connection.execute("SELECT count(*), COALESCE(MAX(position),-1)+1 FROM crm_entries WHERE project_id IS ? AND "
                                                 "table_id=?", (ctx.project_id, table_id)).fetchone()
        require(count < MAX_ROWS, f"A CRM supports up to {MAX_ROWS} entries")
        identity, author = new_id(), ctx.principal_id
        builder.record("crm_entries", identity, None, {
            "id": identity, "table_id": table_id, "record_task_id": reference["id"], "record_project_id": reference["project_id"],
            "record_namespace": namespace(reference["project_id"]), "position": position, "stage_id": stage, "cells_json": cells, "removed": 0,
            "created_by": author, "updated_by": author, "created_at": builder.at, "updated_at": builder.at}, label=identity)

    def _task_arguments(self, ctx, args, uow):
        """What ``tasks_create`` gets for a new entry, which is a Customer unless its type is given."""
        # Whether two rows have the same name is a question of the Table and not of duplicate Tasks.
        create = {"allow_duplicate": True, **args["create"]}
        kind = self.crm.tasks.record_types.active(uow).get(create.get("record_type"))
        if create.get("record_type") is None:
            create.setdefault("task_type", "customer")
        if ctx.principal_kind == "agent":
            require(kind is None or kind.based_on != "task",
                    f"A {kind and kind.label} is based on a Task, which is a piece of work, so it cannot be a CRM row.")
            require(create.get("task_type") != "task", "A CRM row is a record, not a piece of work: leave task_type out (the row is stored as "
                    "a Customer record) and keep the work on the rows as one separate Task")
        return {**create, **({"scope": "global"} if ctx.project_id is None else {})}

    def _task_plan(self, ctx, plan, changes, uow):
        """The part of the plan that ``tasks_create`` made, as its own plan."""
        return replace(plan, operation_name="tasks_create", arguments=self._task_arguments(ctx, plan.arguments, uow), changes=changes)

    def _create_task(self, builder, args, options, uow):
        """Takes over the plan of a ``tasks_create`` and returns the id of the Task."""
        plan = self.crm.tasks.prepare("tasks_create", builder.ctx, self._task_arguments(builder.ctx, args, uow), options, uow)
        for target in plan.expected_targets:
            require(builder.targets.setdefault(target.resource, target) == target, "Prepared snapshots disagree", "invalid_plan")
        shown = plain(plan.preview)
        builder.changes += plan.changes
        builder.resources += shown["resources"]
        builder.previews += shown["changes"]
        builder.effects += shown["effects"]
        task = _created_task(plan.changes)
        # The policy of the Task operation has to allow it too.
        builder.policy_effect(task, "tasks_create", "Creates the Task of the new entry")
        return task.resource_id

    def _update(self, builder, table, entry, changes, uow):
        require(not entry["removed"], REMOVED)
        self.crm.access.require(builder.ctx, _record_of(entry), uow, builder)
        cells, stage = {**entry["cells_json"], **_own_cells_given(table, changes.get("cells", {}))}, entry["stage_id"]
        if "stage_id" in changes:
            stage = crm_model.stage_checked(table["crm_config_json"], changes["stage_id"], current=stage)
        same = (cells, stage) == (entry["cells_json"], entry["stage_id"])
        self._change(builder, entry, {} if same else {"cells_json": cells, "stage_id": stage})

    # Applying

    def validate(self, ctx, plan, uow):
        """Checks the plan against the request and the rights and records of now."""
        self.crm.tables.validate_scope(ctx, plan, uow)
        args, ctx = plan.arguments, table_context(ctx, plan.arguments, uow)
        table = self.table(ctx, args["table_id"], uow)
        ours, theirs = _split(plan)
        entries = _of_type(ours, "crm_entries")
        if entries:
            _writable(table)
        require(all(change.resource.resource_id == table["id"] for change in _of_type(ours, "data_tables"))
                and all(change.values.get("table_id", table["id"]) == table["id"] for change in (*entries, *_of_type(ours, "table_versions"))),
                "A CRM change set can only change its own table", "invalid_plan")
        entry = next((change for change in entries if change.action in ("insert", "update")), None)
        if "create" in args:
            self.crm.tasks.validate_prepared(ctx, self._task_plan(ctx, plan, theirs, uow), uow)
            task = _created_task(theirs)
            require(task and entry and entry.action == "insert" and _record_of(entry.values) == record_ref(ctx.project_id, task.resource_id),
                    "The new entry must point at the Task this change creates", "invalid_plan")
            return
        require(not theirs, "Only creating an entry may change Tasks", "invalid_plan")
        if "record" in args:
            self.crm.access.require(ctx, args["record"], uow)
            # An update does not name the Task, which never changes.
            named = (("record_task_id", args["record"]["id"]), ("record_project_id", args["record"]["project_id"]))
            require(entry is None or all(entry.values.get(name, value) == value for name, value in named),
                    "The entry must point at the Task the request names", "invalid_plan")
        elif plan.operation_name == "crm_entries_update":
            requested = {entry_id: self.find(ctx, table["id"], entry_id, uow) for entry_id, _ in _asked_updates(args)}
            for current in requested.values():
                require("updates" not in args or not current["removed"], REMOVED)
                self.crm.access.require(ctx, _record_of(current), uow)
            changed = [change.resource.resource_id for change in entries]
            require(len({*changed}) == len(changed) and requested.keys() >= {*changed} and all(
                change.action == "update" and change.values.keys() <= UPDATE_FIELDS for change in entries),
                "The change must only edit the entries the request names" if "updates" in args else
                "The change must edit the entry the request names", "invalid_plan")
        else:
            current = self.find(ctx, table["id"], args["entry_id"], uow)
            require(entry is None or entry.resource.resource_id == current["id"], "The change must edit the entry the request names", "invalid_plan")

    def validate_replay(self, operation, ctx, args, saved, uow):
        """A saved answer shows the Task of an entry, so the caller must still be able to read that."""
        if saved.status != "ok":
            return
        ctx = table_context(ctx, args, uow)
        self.crm.recheck(ctx, operation, table_namespace(ctx, args), uow, *(["tasks_create"] if "create" in args else []))
        table = self.table(ctx, args["table_id"], uow)
        if "updates" in args:
            references = [_record_of(self.find(ctx, table["id"], entry_id, uow)) for entry_id, _ in _asked_updates(args)]
        else:
            entry = (plain(saved.data) or {}).get("entry") or {"unavailable": True}
            references = [] if entry.get("unavailable") else [entry["record_ref"]]
        for reference in references:
            self.crm.access.require(ctx, reference, uow)

    def apply(self, ctx, plan, uow):
        args, ctx, crm = plan.arguments, table_context(ctx, plan.arguments, uow), self.crm
        ours, theirs = _split(plan)
        entries = uow.repository("crm_entries", project_id=ctx.project_id)
        changed = [change.resource.resource_id for change in _of_type(ours, "crm_entries")]
        before = {identity: entries.get(identity) for identity in changed}
        if theirs:
            crm.tasks.apply(ctx, self._task_plan(ctx, plan, theirs, uow), uow)
        results, _ = crm.tables.apply_all(ctx, replace(plan, changes=ours), uow)
        for identity in changed:
            crm.threads.record_membership(ctx, uow, before[identity], entries.get(identity))
        table = crm.tables.table(ctx, args["table_id"], uow)
        job = {"job_id": results[0]["job_id"]} if results else {}
        if "updates" in args:
            return {"table_id": table["id"], "table_revision": table["revision"], "entries": [
                {"entry_id": identity, "revision": entries.get(identity)["revision"], "changed": identity in changed}
                for identity, _ in _asked_updates(args)], **job}
        answer = {"table": crm.tables.view(ctx, table, uow), **job}
        if plan.operation_name == "crm_entries_remove":
            identity = args["entry_id"]
            entry = entries.get(identity)
            closed = [(entry["record_project_id"], entry["record_task_id"])] if changed else []
            return OperationResult.ok({**answer, "entry_id": identity, "removed": True},
                                      warnings=open_outcome_warnings(crm.application, ctx, closed, uow))
        entry = entries.get(args["entry_id"]) if "entry_id" in args else entries.get(changed[0]) if changed else self.lookup(
            ctx, table["id"], args["record"], uow)
        [answer["entry"]] = self.views(Reader(crm, ctx, uow), table, [entry])
        return answer if plan.operation_name == "crm_entries_update" else {**answer, "created_record": bool(theirs)}
