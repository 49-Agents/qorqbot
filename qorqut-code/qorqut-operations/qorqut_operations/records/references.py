from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from operator import is_not
from typing import Callable

from qorqut_operations.contracts import DomainError
from .locate import ScopeReach
from .vocabulary import DOCUMENT_READS, document_type


@dataclass(frozen=True)
class Kind:
    table: str
    # Its name, or (ctx, uow, row) -> the name, or None when the row is no record of this kind to the caller.
    read_operation: str | Callable
    scope_column: str = "project_id"
    scope_stated: bool = True
    visible: Callable | None = None  # (ctx, uow, identity, project_id)

    def reads(self, ctx, uow, row):
        return self.read_operation(ctx, uow, row) if callable(self.read_operation) else self.read_operation


def _linked(ctx, uow, identity, project_id):
    return uow.connection.execute("SELECT 1 FROM action_projects WHERE action_id=? AND project_id=?",
                                  (identity, project_id)).fetchone() is not None


def _document_read(kind, ctx, uow, row):
    from qorqut_operations.documents.journal_access import JOURNAL_KINDS, is_owner
    stored = row["kind"]
    if document_type(row) != kind or stored == "working_memory" or stored in JOURNAL_KINDS and not is_owner(ctx, uow):
        return None
    return DOCUMENT_READS.get(stored, "context_get")


KINDS = {
    "task": Kind("tasks", "tasks_get"),
    "table": Kind("data_tables", "tables_get"),
    "signoff": Kind("signoffs", "signoffs_get", scope_column="review_project_id"),
    "action": Kind("action_logs", "actions_get", visible=_linked),
    "routine": Kind("routines", "schedules_get"),
    "entity": Kind("context_entities", "context_items_get"),
    **{kind: Kind("documents", partial(_document_read, kind), scope_stated=False) for kind in ("person", "topic", "material")},
}


@dataclass(frozen=True)
class Ref:
    path: tuple  # the keys down to the reference; "*" is every element of a list
    kind: str | None = None  # None: the reference states its own under ``type_key``
    id_key: str = "id"
    project_key: str = "project_id"
    type_key: str = "type"
    absent: str = "global"  # without a project found: "global" writes null, "keep" leaves the key out

    def __post_init__(self):
        if self.absent not in ("global", "keep"):
            raise ValueError("Unknown completion of a reference without a project")


def rewritten(value, path, change):
    """``value`` with ``change`` applied to each mapping at the ``Ref`` path. Nothing changes in place, and a part without a
    change stays the same object."""
    if not path:
        return change(value) if isinstance(value, Mapping) else value
    head, rest = path[0], path[1:]
    if head == "*":
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            return value
        items = [rewritten(item, rest, change) for item in value]
        return items if any(map(is_not, items, value)) else value
    if not isinstance(value, Mapping) or head not in value:
        return value
    item = rewritten(value[head], rest, change)
    return value if item is value[head] else {**value, head: item}


def _bound(application, ctx, uow):
    """Whether the caller is tied to one scope, as an owner session is to its project, and the project."""
    return ctx.owner_session_project_id is not None, ctx.owner_session_project_id


class References:
    """The ``complete_references`` of an operation: a reference without its project key gets the project that holds the record,
    if the caller could have named that project. It never tells why it found none."""

    def __init__(self, *refs, kinds=None):
        self.refs = refs
        self.kinds = dict(KINDS if kinds is None else kinds)

    def __call__(self, application, ctx, arguments, uow):
        reaches = {}
        for ref in self.refs:
            def complete(holder):
                if ref.project_key in holder:
                    return holder
                project = self.project_of(application, ctx, uow, ref.kind or holder.get(ref.type_key), holder.get(ref.id_key), reaches)
                return holder if project is None and ref.absent == "keep" else {**holder, ref.project_key: project}
            arguments = rewritten(arguments, ref.path, complete)
        return arguments

    def project_of(self, application, ctx, uow, kind, identity, reaches=None):
        """``reaches`` keeps the ``ScopeReach`` of each read operation between the calls for one request."""
        if not isinstance(kind, str) or not isinstance(identity, str):
            return None
        known, project, operation = self.kinds.get(kind), None, None
        if kind == "project":
            project = identity
        elif known is not None:
            row = uow.connection.execute(f"SELECT * FROM {known.table} WHERE id=?", (identity,)).fetchone()
            if row is not None and row[known.scope_column] is not None:
                operation = known.reads(ctx, uow, row)
                project = operation and row[known.scope_column]
        bound, only = _bound(application, ctx, uow)
        if project is None or bound and project != only:
            return None
        reaches = {} if reaches is None else reaches
        if operation not in reaches:
            reaches[operation] = ScopeReach(application, ctx, uow, operation)
        if project not in reaches[operation].names:
            return None
        if known is None:
            return project
        try:
            readable = reaches[operation].can_read(project, known.scope_stated)
        except DomainError:  # the read operation is not installed
            return None
        return project if readable and (known.visible is None or known.visible(ctx, uow, identity, project)) else None
