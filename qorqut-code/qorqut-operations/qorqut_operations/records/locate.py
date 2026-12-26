"""Finds the scope of a record by its id for a caller that names none. A caller learns and does nothing here that it could not
by selecting the scope of the record itself."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.contracts import DomainError

# Ends the description of every operation that has ``RecordLookup`` as its ``locate_scope``.
LOCATED = instruction_text('operations-pass-a-record-id-alone-its-project-is-found')


def namespace(project_id) -> str:
    return "global" if project_id is None else "project:" + project_id


def marks(values) -> str:
    """The parameters of an SQL ``IN``."""
    return f"({','.join('?' * len(values))})"


def named_record_scope(ctx, arguments, project_id, noun, identity, project_name):
    """The arguments and namespace (None when the caller selected the project) with which a new record joins the record it names."""
    selected, arguments = ctx.project_id, dict(arguments)
    if selected not in (None, project_id):
        where = f"project {project_id} ({project_name})" if project_id else "Global"
        raise DomainError("validation_error", f"{noun} {identity} is in {where}; select that project or none")
    if project_id is None:
        arguments["scope"] = "global"
    elif arguments.get("scope") == "global":
        del arguments["scope"]
    return arguments, namespace(project_id) if selected is None else None


class ScopeReach:
    """The active projects a caller may enter, and in which scopes ``read_operation`` is allowed to it. None is Global, where
    ``global_gate(ctx, uow)`` may refuse first."""

    def __init__(self, application, ctx, uow, read_operation, global_gate=None):
        self.application, self.ctx, self.uow = application, ctx, uow
        self.read_operation, self.global_gate, self.readable = read_operation, global_gate, {}
        allowed = sorted(ctx.allowed_project_ids)
        self.names = {project_id: name or slug for project_id, name, slug in uow.connection.execute(
            f"SELECT id, name, slug FROM projects WHERE archived_at IS NULL AND id IN {marks(allowed)}", allowed)}

    def can_read(self, project_id, scope_stated=True):
        """``scope_stated``: the read operation has a ``scope`` argument."""
        if project_id not in self.readable:
            self.readable[project_id] = self.decide(project_id, scope_stated)
        return self.readable[project_id]

    def decide(self, project_id, scope_stated):
        if project_id is not None and project_id not in self.names:
            return False
        application = self.application
        try:
            if project_id is None and self.global_gate is not None:
                self.global_gate(self.ctx, self.uow)
        except DomainError:
            return False
        descriptor = application.registry.get(self.read_operation)
        selected = replace(self.ctx, project_id=project_id, review_project_id=project_id)
        arguments = {"scope": "project" if project_id else "global"} if scope_stated else {}
        try:
            application.authorize(selected, descriptor, (), self.uow, namespace=application.namespace(selected, descriptor, arguments))
        except DomainError:
            return False
        return True

    def name(self, project_id):
        return self.names[project_id] if project_id else "Global"


@dataclass(frozen=True)
class Family:
    table: str
    id_argument: str
    read_operation: str
    noun: str
    scope_column: str = "project_id"
    # The argument that states Global; None when the operations have none and selecting no project means Global.
    scope_argument: str | None = "scope"
    state_global: bool = False  # a record found in Global runs with that argument added
    global_gate: Callable | None = None  # (ctx, uow): raises where the caller may not enter Global
    refuses_elsewhere: bool = True
    global_serves_selected: bool = False  # operations in a project also reach the Global records
    named_project: Callable | None = None  # (arguments) -> a project that they select by themselves


class RecordLookup:
    """The ``locate_scope`` of the operations that name one record of ``family``."""

    def __init__(self, family):
        self.family = family
        self.application = None

    def attach(self, application):
        self.application = application
        return self

    def __call__(self, ctx, arguments, uow):
        family, unlocated = self.family, (arguments, None)
        record_id = arguments.get(family.id_argument)
        if not isinstance(record_id, str) or self.application is None or ctx.owner_session_project_id is not None:
            return unlocated
        selected, here = self.selection(ctx, arguments)
        if selected:
            if here is not False:
                self.elsewhere(ctx, arguments, record_id, here, uow)
            return unlocated
        found, place = self.place(record_id, uow)
        if not found or not self.reach(ctx, uow).can_read(place, family.scope_argument is not None):
            return unlocated
        if place is not None:
            return arguments, namespace(place)
        return ({**arguments, family.scope_argument: "global"}, "global") if family.state_global else unlocated

    def selection(self, ctx, arguments):
        """Whether the call selects a scope, and which: a project, None for Global, or False for one without records."""
        family = self.family
        stated = family.scope_argument is not None and family.scope_argument in arguments
        if stated and arguments[family.scope_argument] == "global":
            return True, None
        here = ctx.project_id
        if here is None and family.named_project:
            here = family.named_project(arguments)
        if here is not None:
            return True, here
        return stated, False if stated else None

    def reach(self, ctx, uow):
        return ScopeReach(self.application, ctx, uow, self.family.read_operation, self.family.global_gate)

    def place(self, record_id, uow):
        """Whether the record exists, and its project (None for Global)."""
        row = uow.connection.execute(f'SELECT "{self.family.scope_column}" FROM {self.family.table} WHERE id=?', (record_id,)).fetchone()
        return row is not None, row and row[0]

    def elsewhere(self, ctx, arguments, record_id, here, uow):
        """Refuses a record that is not in the selected scope ``here`` but in another one that the caller may read."""
        family = self.family
        if not family.refuses_elsewhere:
            return
        found, place = self.place(record_id, uow)
        if not found or place == here or place is None and family.global_serves_selected:
            return
        reach = self.reach(ctx, uow)
        if reach.can_read(place, family.scope_argument is not None):
            name = reach.name(place)
            raise DomainError("not_found", f"{family.noun} is not in the selected scope; it is in {name}. "
                              "Call again without project_id and scope, or select that scope",
                              details={"id": record_id, "project_id": place, "project_name": name})
