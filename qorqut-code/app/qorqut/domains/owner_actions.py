import json

from qorqut.agents.engineering import validate_authority
from qorqut.agents.global_scope import reaches_project
from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, require_revision, schema, utc_clock
from qorqut_operations.contracts import DomainError, plain

OPERATION = "owner_action_propose"
ENGINEERING = "engineering_update"  # the one delegated action; another needs its own review of effects and checks


class OwnerActions:
    def __init__(self, paths, *, clock=utc_clock):
        self.paths, self.clock = paths, clock

    def register(self, registry):
        fields = ("github_organizations", "repositories", "deployment_targets")
        names = {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 300}, "maxItems": 100,
                 "uniqueItems": True}
        arguments = schema({"action": {"enum": [ENGINEERING]}, "parameters": {"type": "object"},
                            "rationale": {"type": "string", "minLength": 1, "maxLength": 4000}},
                           ("action", "parameters", "rationale"))
        arguments["oneOf"] = [{"properties": {"action": {"const": ENGINEERING},
                                              "parameters": schema(dict.fromkeys(fields, names), fields)}}]
        registry.register(OperationDescriptor(
            OPERATION, arguments, prepare=self.prepare, apply=self.apply, validate_targets=self.guard,
            description=instruction_text("owner-actions-ordubashy-only-propose-engineering-update-in-an")))

    def guard(self, ctx, plan, uow):
        role = ctx.role_artifact_ref
        if (ctx.principal_kind != "agent" or role is None or role.id != "ordubashy"
                or not ctx.project_id or ctx.project_id not in ctx.allowed_project_ids):
            raise DomainError("forbidden", "Only scoped Global Ordubashy can propose delegated owner actions")
        if not reaches_project(uow.connection, ctx.principal_id, ctx.project_id):
            raise DomainError("forbidden", "Delegated owner actions require current project reach")

    def prepare(self, ctx, args, options, uow):
        self.guard(ctx, None, uow)
        if not args["rationale"].strip():
            raise DomainError("validation_error", "Explain the requested owner action")
        project = uow.repository("projects").get(ctx.project_id, required=True)
        require_revision(project, options.expected_revision)
        if args["action"] != ENGINEERING:
            raise DomainError("validation_error", "Unsupported delegated owner action")
        config, wanted = plain(project["config_json"]), plain(args["parameters"])
        validate_authority(wanted)
        builder = PlanBuilder(ctx, OPERATION, args, f"Update {project['name']} engineering settings", clock=self.clock)
        builder.record("projects", ctx.project_id, project, {"config_json": {**config, "engineering": wanted}},
                       label=project["name"])
        prior = config.get("engineering") or {}
        shown = lambda value: json.dumps(value, ensure_ascii=False)
        # The Signoff shows effects, not the field diff, so the exact values have to stand among them.
        builder.effects += [
            "GitHub organizations authorize all repositories in each listed organization. "
            "Repository entries authorize those explicit repositories. Empty deployment targets grant no standing deployment authority.",
            *(f"{field}: {shown(prior.get(field))} → {shown(value)}" for field, value in wanted.items() if prior.get(field) != value)]
        return builder.build()

    def apply(self, ctx, plan, uow):
        self.guard(ctx, plan, uow)
        apply_records(ctx, plan, uow)
        project = uow.repository("projects").get(ctx.project_id, required=True)
        return {"action": plan.arguments["action"], "project_id": ctx.project_id, "revision": project["revision"],
                "engineering": project["config_json"]["engineering"]}
