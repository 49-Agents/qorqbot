"""What a caller may read of the Tasks behind the entries of a CRM. The caller's rights in the scope of the Task decide, never those in
the scope of the Table: a Task that it may not read there is unavailable, and nothing is told of it."""

from __future__ import annotations

from dataclasses import replace

from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError
from qorqut_operations.records.locate import namespace
from qorqut_operations.tables.crm_model import CUSTOM_TYPES, local_ids
from qorqut_operations.tables.operations import FITS, table_context
from qorqut_operations.tags.catalog import labels_by_item
from qorqut_operations.tasks import links
from qorqut_operations.tasks.scope import task_context
from qorqut_operations.tasks.types import attributes, custom_fields

HIDDEN = links.HIDDEN | {"scope_required", "project_archived"}
MISMATCH = "type_mismatch"


def record_ref(project_id, task_id):
    return {"type": "task", "id": task_id, "project_id": project_id}


def in_scope(ctx, project_id, uow, enter):
    """The caller in another scope, and the arguments that select it. ``enter`` is the ``task_context`` or ``table_context`` that
    guards Global."""
    if project_id is not None:
        return ctx.select_project(project_id), {}
    args = {"scope": "global"}
    return enter(replace(ctx, project_id=None, review_project_id=None), args, uow), args


def shown(record, column, definitions):
    """What a column shows of a Task: ``(value, None)``, or ``(None, "type_mismatch")`` for a value that does not fit the column.

    ``definitions`` are the custom fields where the Task is, which can differ from those of the Table and change later."""
    field, kind = column["record_field"], column["type"]
    group, _, name = field.partition(".")
    if group == "fields":
        if name not in definitions:
            return None, None
        if kind not in ("json", CUSTOM_TYPES.get(definitions[name]["type"])):
            return None, MISMATCH
        value = (record.get("fields") or {}).get(name)
    elif group.startswith("customer_") and record.get("task_type") != "customer":
        value = None
    else:
        value = (record.get(group) or {}).get(name) if name else record.get(field)
    return (value, None) if value is None or FITS[kind](value) else (None, MISMATCH)


def own_cells(entry, columns):
    local = local_ids(columns)
    return {key: value for key, value in entry["cells_json"].items() if key in local}


def render(entry, columns, record, definitions):
    """The cells of an entry, first its own and then those that show the Task, and the errors by column."""
    cells, errors = own_cells(entry, columns), {}
    for column in columns:
        if column.get("record_field") is not None:
            cells[column["id"]], error = shown(record, column, definitions)
            if error:
                errors[column["id"]] = error
    return cells, errors


class RecordAccess:
    def __init__(self, crm):
        self.crm = crm

    def authorize(self, ctx, project_id, uow):
        """The caller in the scope of a Task with the arguments that select it, if it may read Tasks there."""
        scoped, args = in_scope(ctx, project_id, uow, task_context)
        self._allowed(scoped, project_id, uow, "tasks_get", "Reading Tasks in this scope is not permitted")
        return scoped, args

    def _allowed(self, scoped, project_id, uow, operation, refusal):
        application = self.crm.application
        decision = application.authorize(scoped, application.registry.get(operation), (), uow, namespace=namespace(project_id))
        if decision.mode != "allow":
            raise DomainError("policy_denied", refusal)

    def authorize_table(self, ctx, project_id, uow):
        """Raises unless the caller may read Tables and their discussions in this scope."""
        scoped, _ = in_scope(ctx, project_id, uow, table_context)
        for operation in ("tables_get", "tables_thread_get"):
            self._allowed(scoped, project_id, uow, operation, "Reading Tables in this scope is not permitted")

    def require(self, ctx, reference, uow, builder=None):
        """The row of the Task, pinned on ``builder``."""
        project_id, task_id = reference["project_id"], reference["id"]
        self.authorize(ctx, project_id, uow)
        row = uow.repository("tasks", project_id=project_id).get(task_id)
        if row is None:
            raise DomainError("not_found", "Task does not exist in this scope")
        if builder is not None:
            builder.expect(task_resource(project_id, task_id), row)
        return row

    def resolve(self, ctx, reference, uow, builder=None):
        """The Task as ``tasks_get`` shows it to the caller."""
        self.require(ctx, reference, uow, builder)
        scoped, args = in_scope(ctx, reference["project_id"], uow, task_context)
        return self.crm.tasks.read("tasks_get", scoped, {"task_id": reference["id"], **args}, uow)["task"]


def task_resource(project_id, task_id):
    # A plan in a project can depend on a Global Task only when that names its namespace.
    return ref("tasks", task_id, project_id, "global" if project_id is None else None)


class Reader:
    """The reads of one caller during one call. Each scope is judged once."""

    def __init__(self, crm, ctx, uow):
        self.crm, self.ctx, self.uow = crm, ctx, uow
        self._scopes, self._tables, self._fields, self._labels, self._types = {}, {}, {}, {}, None

    def _judged(self, known, project_id, judge):
        if project_id not in known:
            try:
                known[project_id] = judge(self.ctx, project_id, self.uow) or True
            except DomainError as error:
                if error.code not in HIDDEN:
                    raise
                known[project_id] = None
        return known[project_id]

    def reads_tasks(self, project_id):
        return self._judged(self._scopes, project_id, self.crm.access.authorize) is not None

    def reads_discussion(self, project_id):
        """Of the Tables in this scope."""
        return self._judged(self._tables, project_id, self.crm.access.authorize_table) is not None

    def task(self, project_id, task_id):
        """The row, or None when the caller may not read it or it does not exist."""
        return self.uow.repository("tasks", project_id=project_id).get(task_id) if self.reads_tasks(project_id) else None

    def definitions(self, project_id, record_type):
        """The custom fields of such a record in this scope, where the caller reads Tasks."""
        if self._types is None:
            self._types = self.crm.tasks.record_types.active(self.uow)
        if project_id not in self._fields:
            scoped, _ = self._scopes[project_id]
            self._fields[project_id] = self.crm.tasks.configuration(scoped, self.uow)[0]["fields"]
        return self._types.fields_for(record_type, self._fields[project_id])

    def searched(self, row):
        """The fields of a Task that a column can show, without the cost of the full view."""
        project_id = row["project_id"]
        if project_id not in self._labels:
            self._labels[project_id] = labels_by_item(self.uow, project_id, "task")
        return {"title": row["title"], "status": row["status"], **attributes(row), "fields": custom_fields(row),
                "tags": self._labels[project_id].get(row["id"], [])}
