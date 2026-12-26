from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, TEXT, PlanBuilder, apply_records, ref, schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects import hierarchy
from qorqut_operations.storage.directories import move_directory

from qorqut.composition.locations import project_root

from . import access

MOVE = "project_move"


class ProjectMove:
    def __init__(self, application, paths):
        self.application, self.paths = application, paths

    def register(self, registry=None):
        fields = {"project_id": {**UUID, "description": instruction_text('move-the-project-to-move-with-its-subprojects')},
                  "parent_project_id": {"anyOf": [UUID, {"type": "null"}],
                                        "description": instruction_text('move-the-new-parent-project-or-null-for-the-top')},
                  "rationale": TEXT}
        (registry or self.application.registry).register(OperationDescriptor(
            MOVE, schema(fields, ("project_id", "parent_project_id")), scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", supports_signoff=False,
            description=instruction_text('move-owner-and-configured-ordubashy-place-a-project-under-another'),
            prepare=self.prepare, apply=self.apply, validate_targets=self.validate))
        self.application.project_move = self
        return self

    def checked(self, ctx, args, uow):
        """``(current context, project row, new parent or None)`` once identity, reach and destination are proven."""
        if ctx.project_id is not None:
            raise DomainError("forbidden", "Moving a project is a Global operation; do not select a project")
        current, connection = self.application.current_context(ctx, uow), uow.connection
        access.role(current, uow)
        row, parent = access.project_row(current, args["project_id"], uow), None
        target = args.get("parent_project_id")

        def depth(identity):
            return len(hierarchy.ancestors(connection, identity))

        if target is not None:
            if not access.project_participant(current, target, uow):
                raise DomainError("not_found", "The parent project does not exist or is outside your current access")
            parent = hierarchy.require_parent(connection, target, moving=row["id"])
            deepest = max([depth(row["id"]), *(depth(below["id"]) for below in hierarchy.descendants(connection, row["id"]))])
            if depth(target) + 1 + deepest - depth(row["id"]) >= hierarchy.MAX_DEPTH:
                raise DomainError("validation_error", "Projects cannot be nested this deep")
        if target == (row.get("parent_id") or None):
            raise DomainError("validation_error", "The project is already there")
        return current, row, parent

    def root(self, row, folder=None):
        return project_root(self.paths, {"slug": row["slug"], "folder": row.get("folder") if folder is None else folder})

    def prepare(self, ctx, args, options, uow):
        _, row, parent = self.checked(ctx, args, uow)
        projects, name = uow.repository("projects"), row["name"]
        folder, source = hierarchy.stored_folder(parent, row["slug"]), self.root(row)
        destination = self.root(row, folder or "")
        if destination.is_symlink() or destination.exists():
            raise DomainError("revision_conflict", "Something already exists where the project's folder would move to")
        if not source.is_dir():
            raise DomainError("invalid_configuration", "The project's folder is missing")
        where = f"under {parent['name']}" if parent else "to the top level"
        builder = PlanBuilder(ctx, MOVE, args, f"Move project {name} {where}", namespace="global",
                              affected_scope={"kind": "project", "project_id": row["id"]})
        if parent:
            builder.expect(ref("projects", parent["id"], None, "global"), projects.get(parent["id"]))

        def record(before, **values):
            builder.record("projects", before["id"], before, values, project_id=None, namespace="global", label=before["name"])

        record(row, parent_id=parent["id"] if parent else None, folder=folder, workspace=str(destination))
        prefix, below = len(hierarchy.folder_of(row)), hierarchy.descendants(uow.connection, row["id"])
        for found in below:
            child = projects.get(found["id"], required=True)
            inside = (folder or row["slug"]) + hierarchy.folder_of(child)[prefix:]
            record(child, folder=inside, workspace=str(self.root(child, inside)))
        carried = f", with its {len(below)} subproject{'' if len(below) == 1 else 's'}" if below else ""
        builder.effects += [f"Move {name} {where}{carried}.",
                            f"Move its folder from {self.relative(source)} to {self.relative(destination)}.",
                            "Its Tasks, documents, tables and every other record stay in the project; nothing else moves."]
        return builder.build()

    def relative(self, path):
        return path.relative_to(self.paths.operations).as_posix()

    def validate(self, ctx, plan, uow):
        self.checked(ctx, plan.arguments, uow)

    def apply(self, ctx, plan, uow):
        _, before, _ = self.checked(ctx, plan.arguments, uow)
        identity, source = before["id"], self.root(before)
        apply_records(ctx, plan, uow)
        after = uow.repository("projects").get(identity, required=True)
        # Last, so that a failed rename rolls the row changes back.
        move_directory(source, self.root(after))
        return {"project_id": identity, "parent_id": after["parent_id"], "revision": after["revision"],
                "path": hierarchy.path_view(uow.connection, identity)}
