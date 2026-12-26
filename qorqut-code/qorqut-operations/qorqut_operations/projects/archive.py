"""Archives a project with the subprojects that are still active, and restores it with those that went with it. Ordubashy proposes an
archival and the owner decides."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import TEXT, UUID, PlanBuilder, apply_records, require_revision, schema
from qorqut_operations.contracts import PolicyDecision
from qorqut_operations.errors import require
from qorqut_operations.policy.rules import PolicyRules
from qorqut_operations.project_lifecycle import owner_may_act
from qorqut_operations.roles import ORDUBASHY_ROLE
from . import hierarchy

OPERATION = "project_archive"
RESTORE = "project_restore"


def archive_approval_rule(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Always the owner decides, even where the operation is allowed."""
    if name == OPERATION:
        granted = role_id == ORDUBASHY_ROLE and overrides.get(name, defaults.get(name, "deny")) != "deny"
        return PolicyDecision("signoff" if granted else "deny", "project_archive_owner_approval")


POLICY_RULES = PolicyRules(before_override=(archive_approval_rule,))


def _plural(rows):
    return "" if len(rows) == 1 else "s"


def _names(rows):
    return ", ".join(row["name"] for row in rows)


class ProjectArchive:
    """``release_todos(uow, project_id, actor_id)``, if set, takes the Tasks of a project off the Todo boards of the host."""

    def __init__(self, application, *, release_todos=None):
        self.application, self.release_todos = application, release_todos

    def register(self, registry):
        common = {"scope_kinds": frozenset({"global"}), "global_capability": "read_global_context"}
        owner = {"owner_only": True, "supports_signoff": False, "exposure": frozenset({"dashboard"}), **common}
        registry.register(OperationDescriptor(OPERATION, schema(
            {"project_id": {**UUID, "description": instruction_text("archive-project-to-archive-the-invocation-and-human-review")},
             "rationale": TEXT}, ("project_id", "rationale")), prepare=self.prepare, apply=self.apply, validate_targets=self.guard,
            description=instruction_text("archive-ordubashy-propose-archiving-an-owner-project-in-global"), **common))
        registry.register(OperationDescriptor(
            RESTORE, schema({"project_id": UUID, "rationale": TEXT}, ("project_id",)), prepare=self.prepare_restore, apply=self.apply_restore,
            description=instruction_text("archive-owner-restore-an-archived-project-s-resources-to"), **owner))
        registry.register(OperationDescriptor(
            "project_archived_list", schema(), effect_kind="read", read=self.archived,
            description=instruction_text("archive-owner-list-archived-projects-that-can-be-restored"), **owner))

    @staticmethod
    def archived(ctx, args, options, uow):
        return {"items": [dict(row) for row in uow.connection.execute(
            "SELECT id AS project_id,slug,name,revision,archived_at,parent_id,archived_with FROM projects WHERE archived_at IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM installation WHERE id='service') ORDER BY archived_at DESC, slug")]}

    @staticmethod
    def guard(ctx, plan, uow):
        require(ctx.project_id is None, "Project archival is proposed and reviewed in Global", "forbidden")
        owner = uow.repository("installation").get("service", required=True)["owner_principal_id"]
        ordubashy = ctx.role_artifact_ref is not None and ctx.role_artifact_ref.id == ORDUBASHY_ROLE
        require(ctx.principal_id == owner if ctx.principal_kind == "human" else ctx.principal_kind == "agent" and ordubashy,
                "Only the installation owner or Ordubashy can propose archival", "forbidden")
        if plan is not None:
            project_id = plan.arguments["project_id"]
            require(owner_may_act(uow.connection, owner, project_id), "Archive only an active project of the installation owner", "forbidden")
            require(not ordubashy or project_id in ctx.allowed_project_ids, "Project is outside Ordubashy's current scope", "forbidden")

    @staticmethod
    def _plan(ctx, operation, args, before, below, uow):
        """Plans for the project and the rows ``below`` it that they are archived, or by ``RESTORE`` no longer."""
        project_id, archived = before["id"], operation == OPERATION
        builder = PlanBuilder(ctx, operation, args, f"{'Archive' if archived else 'Restore'} project: {before['name']}", namespace="global",
                              affected_scope={"kind": "project", "project_id": project_id})
        for identity in (project_id, *(row["id"] for row in below)):
            row = uow.repository("projects").get(identity, required=True)
            values = {"archived_at": builder.at, "archived_by": ctx.principal_id,
                      "archived_with": None if identity == project_id else project_id}
            builder.record("projects", identity, row, values if archived else dict.fromkeys(values), project_id=None, namespace="global",
                           label=row["name"])
        return builder

    def prepare(self, ctx, args, options, uow):
        self.guard(ctx, None, uow)
        require(args["rationale"].strip(), "Explain why the project should be archived")
        before = uow.repository("projects").get(args["project_id"], required=True)
        require_revision(before, options.expected_revision)
        require(before["archived_at"] is None, "This project is already archived", "project_archived")
        below, name = [row for row in hierarchy.descendants(uow.connection, before["id"]) if row["archived_at"] is None], before["name"]
        builder = self._plan(ctx, OPERATION, args, before, below, uow)
        builder.effects.append(f"Remove {name} ({before['slug']}) from the active project menu and normal project discovery.")
        if below:
            builder.effects.append(f"Archive its {len(below)} active subproject{_plural(below)} with it: {_names(below)}. "
                                   f"Restoring {name} restores them.")
        builder.effects += ["Take this project's tasks off every agent's Todo board. Restoring the project does not put them back.",
                            "Retain project records and files. No domain, mailbox or external-service changes."]
        plan = builder.build()
        self.guard(ctx, plan, uow)
        return plan

    def apply(self, ctx, plan, uow):
        self.guard(ctx, plan, uow)
        project_id = plan.arguments["project_id"]
        apply_records(ctx, plan, uow)
        if self.release_todos is not None:
            archived = (change.resource.resource_id for change in plan.changes if change.resource.resource_type == "projects")
            for identity in dict.fromkeys([project_id, *archived]):
                self.release_todos(uow, identity, ctx.principal_id)
        saved = uow.repository("projects").get(project_id, required=True)
        return {"project_id": project_id, "archived": True, "revision": saved["revision"]}

    def restore(self, ctx, arguments, options):
        return self.application.invoke(ctx, RESTORE, arguments, options)

    def prepare_restore(self, ctx, args, options, uow):
        require(ctx.project_id is None and ctx.principal_kind == "human", "Project restore is an owner action in Global", "forbidden")
        before = uow.repository("projects").get(args["project_id"], required=True)
        require_revision(before, options.expected_revision)
        require(before["archived_at"] is not None, "This project is not archived", "project_not_archived")
        require(not any(row["archived_at"] is not None for row in hierarchy.ancestors(uow.connection, before["id"])),
                "Its parent project is archived; restore the parent first", "project_archived")
        below = [row for row in hierarchy.descendants(uow.connection, before["id"]) if row["archived_with"] == before["id"]]
        builder = self._plan(ctx, RESTORE, args, before, below, uow)
        builder.effects.append(
            f"Return {before['name']} ({before['slug']}) and its records, files and integrations to the active project menu.")
        if below:
            builder.effects.append(f"Also restore the {len(below)} subproject{_plural(below)} archived with it: {_names(below)}.")
        builder.effects += ["No agent is created or prepared and no session starts.",
                            "Every active global agent reaches the project again through derived access."]
        return builder.build()

    def apply_restore(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {"project_id": plan.arguments["project_id"], "restored": True}
