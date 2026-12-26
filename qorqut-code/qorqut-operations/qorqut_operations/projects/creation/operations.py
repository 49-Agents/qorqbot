from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import TEXT, UUID, PlanBuilder, schema
from qorqut_operations.errors import require
from qorqut_operations.documents.serialization import SLUG
from .creation import Creation

COORDINATION_CAPABILITY = "coordinate_projects"
VERSION = 2
STRING = {"type": "string"}
PROJECT = schema({"id": STRING, "slug": STRING, "name": STRING, "summary": STRING, "workspace_path": STRING,
                  "parent_id": {"anyOf": [STRING, {"type": "null"}]}}, ("id", "slug", "name", "summary", "workspace_path"))


class ProjectCreationOperations:
    """``operations_root`` and ``staging_root``, where folders are made before they are published, are directories of the host.
    ``project_root(row)`` checks and returns the folder of a project with this ``slug`` and ``folder``, ``relative_path(path)`` is a path
    relative to ``operations_root``, and ``projects_directory`` is the name of the projects directory. ``creator_actor(uow, identity)`` is
    None for whoever may not create projects."""

    def __init__(self, application, *, operations_root, staging_root, project_root, relative_path, projects_directory, creator_actor):
        self.application, self.operations_root, self.staging_root = application, operations_root, staging_root
        self.project_root, self.relative_path = project_root, relative_path
        self.projects_directory, self.creator_actor = projects_directory, creator_actor
        self.creation = Creation(self)

    def register(self, registry):
        registry.register(OperationDescriptor(
            "project_create", schema({
                "name": {**STRING, "minLength": 1, "maxLength": 1000}, "slug": SLUG, "summary": {**STRING, "maxLength": 2000},
                "rationale": TEXT,
                "parent_project_id": {**UUID, "description": instruction_text("operations-the-active-parent-project-of-a-new-subproject")}},
                ("name",)),
            schema({"project": PROJECT, "project_id": STRING, "slug": STRING}, ("project", "project_id", "slug")), version=VERSION,
            scope_kinds=frozenset({"global"}), global_capability=COORDINATION_CAPABILITY, effect_kind="compound",
            description=instruction_text("operations-create-a-new-project-an-empty-container-for"), prepare=self.prepare, apply=self.apply,
            validate_targets=self.validate))
        self.creation.register_targets()

    def access(self, ctx, uow):
        """Holding the capability is not enough: only the configured Ordubashy creates projects, not even the owner."""
        require(ctx.project_id is None, "Project creation is a Global operation; do not select a project", "forbidden")
        require(ctx.principal_kind == "agent" and self.creator_actor(uow, ctx.principal_id) is not None,
                "Only the configured Ordubashy can create projects; ask Ordubashy to create it", "forbidden")

    def prepare(self, ctx, args, opts, uow):
        self.access(ctx, uow)
        return self.creation.prepare(PlanBuilder(ctx, "project_create", args, "Project Create", version=VERSION), args, uow)

    def validate(self, ctx, plan, uow):
        self.access(ctx, uow)
        self.creation.validate(ctx, plan, uow)

    def apply(self, ctx, plan, uow):
        self.access(ctx, uow)
        return self.creation.apply(ctx, plan, uow)
