"""The configuration of a project. ``host`` knows the sections and rules of its own:

* ``require_patch_authority(ctx, uow)`` refuses a caller who may not patch;
* ``prepare(ctx, value, before_config, args, operation, uow)`` checks the new configuration ``value`` and may change it in place;
* ``validate_targets(ctx, plan, uow)`` checks a plan again in the transaction that applies it."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, apply_records, require_revision, schema, utc_clock
from qorqut_operations.contracts import plain
from qorqut_operations.errors import require
from qorqut_operations.documents.operations import DocumentSources
from .settings import merge_settings

EXPOSURE = frozenset({"mcp", "dashboard", "worker"})
MUTATIONS = {
    "project_config_update": ({"config": {"type": "object"}}, ("config",),
                              "settings-operations-replace-editable-settings-in-the-selected-project"),
    "project_config_patch": ({"changes": {"type": "object", "minProperties": 1}}, ("changes",),
                             "settings-operations-patch-editable-settings-in-the-selected-project"),
}
PROTECTED_KEYS = ("id", "slug", "workspace", "owner_principal_id")


def _valid_aliases(aliases):
    return isinstance(aliases, list) and len(aliases) <= 20 and all(
        isinstance(alias, str) and alias.strip() and len(alias) <= 60 for alias in aliases)


class ProjectConfigOperations:
    def __init__(self, *, host, clock=utc_clock):
        if host is None:
            raise ValueError("Project settings need the settings host")
        self.host, self.clock = host, clock

    def register(self, registry):
        registry.register(OperationDescriptor("project_config_get", schema(), effect_kind="read", supports_signoff=False, exposure=EXPOSURE,
                                              read=lambda ctx, args, options, uow: self.read(ctx, args, uow)))
        for name, (properties, required, description) in MUTATIONS.items():
            registry.register(DocumentSources.mutation_descriptor(
                name, properties, required, prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_targets, description=instruction_text(description),
                scope_kinds={"project"}, resolve_namespace=None, global_capability=None, exposure=EXPOSURE))
        return self

    def read(self, ctx, args, uow):
        row = uow.repository("projects").get(ctx.project_id, required=True)
        return {"config": row["config_json"], "revision": row["revision"]}

    def prepare(self, operation, ctx, args, options, uow):
        builder = PlanBuilder(ctx, operation, args, operation.replace("_", " ").title(), clock=self.clock)
        before = uow.repository("projects").get(ctx.project_id, required=True)
        old = before["config_json"]
        require_revision(before, options.expected_revision)
        if operation == "project_config_patch":
            self.host.require_patch_authority(ctx, uow)
            value = merge_settings(old, plain(args["changes"]))
        else:
            value = plain(args["config"])
        self.host.prepare(ctx, value, old, args, operation, uow)
        name = value.get("name", before["name"])
        require(isinstance(name, str) and name.strip(), "Project name must be nonempty text")
        require(_valid_aliases(value.get("aliases", [])), "Project aliases must be a list of at most 20 names of 1-60 characters")
        require(not any(value.get(key) != old.get(key) for key in PROTECTED_KEYS),
                "Registered identity, owner, and paths are not editable project settings")
        builder.record("projects", ctx.project_id, before, {"config_json": value, "name": name})
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self.host.validate_targets(ctx, plan, uow)

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return self.read(ctx, {}, uow)
