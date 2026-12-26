from __future__ import annotations

from dataclasses import replace

from qorqut_operations.application.plans import PlanBuilder, apply_records, require_revision, utc_clock
from qorqut_operations.contracts import DomainError, OperationResult, plain
from qorqut_operations.documents.materials import FILTERS, MATERIAL_TYPES, RAW_KINDS, TAGS, classification, matches
from qorqut_operations.relationships import ReviewEdit
from qorqut_operations.relationships.edges import endpoints, related_rows
from qorqut_operations.relationships.relocation import current_place
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from .vocabulary import DOCUMENT_READS

# The label of a relationship seen from its source, and from its target.
ROLES = {
    "manages": ("Manages", "Managed by"),
    "participates_in": ("Participates in", "Participants"),
    "assigned_to": ("Assigned to", "Assigned work"),
    "executes": ("Executes", "Executed by"),
    "part_of": ("Part of", "Includes"),
    "continues": ("Continues", "Continued by"),
    "blocked_by": ("Blocked by", "Blocks"),
    "concerns": ("Concerns", "Relevant material"),
    "mentions": ("Mentions", "Mentioned in"),
    "extracted_from": ("Extracted from", "Source for"),
    "related_to": ("Related to", "Related from"),
}
# The operations that a review can carry out together with its decision, on the reviewed item only.
REVIEW_EDITS = {
    "tasks_update": ReviewEdit("task", "task_id"),
    "tables_update": ReviewEdit("table", "table_id", apply_through_domain=True),
    "tables_rows_write": ReviewEdit("table", "table_id", apply_through_domain=True),
    "context_document_update": ReviewEdit(None, "document_id", resource_type="documents"),
    "context_people_update": ReviewEdit("person", "document_id"),
    "notes_update": ReviewEdit("material", "document_id"),
}
NOT_A_MATERIAL = "Use the item's dedicated tools to classify it"
ARCHIVED_THROUGH = {"tasks": ("tasks_update", "task_id"), "data_tables": ("tables_update", "table_id")}


class RecordMaterials:
    """``materials_update``. ``host`` has ``validate_material(ctx, table, row, material, uow)``, which refuses a record that the
    host keeps out of it, and ``fixed_material(table, row)``, which tells whether its material type is fixed."""

    filters = FILTERS
    material_types = MATERIAL_TYPES
    tags = TAGS

    def __init__(self, items, *, host, clock=utc_clock):
        if host is None:
            raise ValueError("Material classification needs the material host")
        self.items, self.host, self.clock = items, host, clock

    @staticmethod
    def matches(value, args):
        return matches(value, args)

    def prepare(self, ctx, args, options, uow):
        item = {"type": "material", "id": args["material_id"]}
        self.items.resolve(ctx, item, uow)
        table, row = self.items.resource(ctx, item, uow)
        material = classification(row, table)
        if not material:
            raise DomainError("workflow_required", NOT_A_MATERIAL)
        self.host.validate_material(ctx, table, row, material, uow)
        require_revision(row, options.expected_revision)
        changes, current = plain(args["changes"]), material["material_type"]
        if ((self.host.fixed_material(table, row) or row.get("kind") in RAW_KINDS | {"content"})
                and changes.get("material_type", current) != current):
            raise DomainError("validation_error", "This source has a fixed material type")
        builder = PlanBuilder(ctx, "materials_update", args, "Update Material classification", clock=self.clock)
        values = {"updated_at": builder.at}
        if table == "documents":
            values["metadata_json"] = {**row["metadata_json"], **material, **changes}
        elif "tags" in changes:
            values["tags_json"] = changes["tags"]
        builder.record(table, row["id"], row, values)
        return builder.build()

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {"item": self.items.resolve(ctx, {"type": "material", "id": plan.arguments["material_id"]}, uow)}


class RecordArchive:
    """``context_items_archive``. The operation of the item's own domain prepares the change, under its own policy, where there is
    one. ``direct_record_tables`` are the host's tables where archiving only sets the ``archived`` column."""

    def __init__(self, items, documents, *, direct_record_tables, clock=utc_clock):
        if direct_record_tables is None:
            raise ValueError("Composed archive needs the direct record tables")
        self.items, self.documents, self.clock = items, documents, clock
        self.direct_record_tables = frozenset(direct_record_tables)

    def prepare(self, ctx, args, options, uow):
        item, archived = args["item"], args["archived"]
        self.items.resolve(ctx, item, uow)
        table, row = self.items.resource(ctx, item, uow)
        require_revision(row, options.expected_revision)
        if table in ARCHIVED_THROUGH:
            operation, key = ARCHIVED_THROUGH[table]
            plan = self.items.application.registry.get(operation).prepare(
                ctx, {key: item["id"], "changes": {"archived": archived}}, options, uow)
            return replace(plan, operation_name="context_items_archive", arguments=args, changes=tuple(
                replace(change, operation_name=change.operation_name or operation) for change in plan.changes))
        builder = PlanBuilder(ctx, "context_items_archive", args, "Archive context item" if archived else "Restore context item",
                              clock=self.clock)
        if table == "documents":
            store = self.documents.store
            row = store.get(ctx, item["id"], uow, write=True)
            if row["kind"] in ("plan", "shared_instruction", "shared_instructions", "context_index"):
                raise DomainError("workflow_required", "Manage instructions and plans with their dedicated tools")
            operation = {"notes_get": "notes_update", "assets_get": "assets_update"}.get(
                DOCUMENT_READS.get(row["kind"]), "context_document_update")
            store.archive(builder, uow, row, expected_revision=options.expected_revision, archived=archived, operation_name=operation)
        elif table in self.direct_record_tables:
            builder.record(table, item["id"], row, {"archived": archived, "updated_at": builder.at})
        else:
            raise DomainError("workflow_required", "Use the item's dedicated lifecycle tool")
        return builder.build()

    def apply(self, ctx, plan, uow):
        item, application = plain(plan.arguments["item"]), self.items.application
        # Archiving anything but a Task, which has refusals of its own, warns of the open outcomes of the Tasks related to it.
        closing = plan.arguments["archived"] and item["type"] != "task" and not self.items.resolve(ctx, item, uow)["archived"]
        if item["type"] == "table":
            application.registry.get("tables_update").apply(ctx, plan, uow)
        else:
            apply_records(ctx, plan, uow)
        data = {"item": self.items.resolve(ctx, item, uow)}
        related = [(current_place(uow, "task", ctx.project_id, other["id"]), other["id"])
                   for end in ("source", "target") for edge in related_rows(uow, ctx.project_id, **{end: item})
                   for other in endpoints(edge) if other["type"] == "task"] if closing else []
        return OperationResult.ok(data, warnings=open_outcome_warnings(application, ctx, related, uow))
