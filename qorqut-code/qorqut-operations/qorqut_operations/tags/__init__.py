from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import PAGE, PlanBuilder, apply_records, page, ref, schema, utc_clock
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import StorageContribution
from qorqut_operations.storage.specs import TableSpec
from .catalog import LABEL_SCHEMA, add_label, catalog_row, display_label, label_key

SCHEMA = (
    """CREATE TABLE tags (
 id TEXT PRIMARY KEY CHECK(length(id)=36),
 label_key TEXT NOT NULL UNIQUE CHECK(length(label_key) BETWEEN 1 AND 64),
 label TEXT NOT NULL CHECK(length(label) BETWEEN 1 AND 64),
 created_by TEXT NOT NULL REFERENCES principals(id),
 created_at TEXT NOT NULL
)""",
    """CREATE TABLE item_tags (
 project_id TEXT REFERENCES projects(id),
 item_type TEXT NOT NULL CHECK(item_type IN ('task','action')),
 item_id TEXT NOT NULL,
 tag_id TEXT NOT NULL REFERENCES tags(id),
 applied_by TEXT NOT NULL REFERENCES principals(id),
 applied_at TEXT NOT NULL,
 PRIMARY KEY (project_id, item_type, item_id, tag_id)
)""",
    "CREATE UNIQUE INDEX item_tags_global_key ON item_tags(item_type,item_id,tag_id) WHERE project_id IS NULL",
    "CREATE INDEX item_tags_tag ON item_tags(tag_id,project_id,item_type,item_id)",
    """CREATE TRIGGER tags_immutable_update BEFORE UPDATE ON tags
BEGIN SELECT RAISE(ABORT,'Tag labels are immutable: no rename or merge'); END""",
    """CREATE TRIGGER tags_keep_history BEFORE DELETE ON tags
BEGIN SELECT RAISE(ABORT,'Previously used tags remain in the catalog'); END""",
)
TABLES = {"tags": TableSpec(("id",), mutable=False, revision_column=None),
          "item_tags": TableSpec(("project_id", "item_type", "item_id", "tag_id"), "project_id", revision_column=None)}
TAG_ENTRIES = (CatalogEntry("tags_list", False, "read"), CatalogEntry("tags_create", True, "records"))


def storage_contribution() -> StorageContribution:
    return StorageContribution("tags", TABLES, schema=SCHEMA)


def _view(row):
    return {"id": row["id"], "label": row["label"], "created_at": row["created_at"]}


class TagOperations:
    def __init__(self, *, clock=utc_clock):
        self.clock = clock

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("tags", TAG_ENTRIES, self.descriptors())

    def descriptors(self):
        common = {"scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context",
                  "resolve_namespace": lambda ctx, arguments: "project:" + ctx.project_id if ctx.project_id else "global"}
        return (
            OperationDescriptor("tags_list", schema({**PAGE, "query": {"type": "string", "maxLength": 64}}), effect_kind="read",
                                supports_signoff=False, read=self.list_tags, **common,
                                description=instruction_text('operations-list-the-shared-tag-catalog-every-label-ever')),
            OperationDescriptor("tags_create", schema({"label": LABEL_SCHEMA, "rationale": {
                "type": "string", "minLength": 1, "maxLength": 2000}}, ("label",)), prepare=self.prepare, apply=self.apply, **common,
                                description=instruction_text('operations-add-a-label-to-the-shared-tag-catalog')))

    def list_tags(self, ctx, arguments, options, uow):
        query = label_key(arguments["query"]) if arguments.get("query") else ""
        rows = [row for row in uow.connection.execute("SELECT * FROM tags") if query in row["label_key"]]
        selected, cursor = page(rows, arguments, None, "tags_list", key=lambda row: (row["label_key"], row["id"]), reverse=False)
        return {"tags": [_view(row) for row in selected], "next_cursor": cursor}

    def prepare(self, ctx, arguments, options, uow):
        label = display_label(arguments["label"])
        builder = PlanBuilder(ctx, "tags_create", arguments, "Add tag " + label, clock=self.clock)
        existing = catalog_row(uow, label.casefold())
        if existing is None:
            add_label(builder, label.casefold(), label)
            builder.effects.append("Adds the label to the shared catalog. A label grants no access and owns nothing.")
        else:
            builder.expect(ref("tags", existing["id"], None), dict(existing))
            builder.effects.append("The label already exists in the shared tag catalog; nothing changes.")
        return builder.build()

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        row = catalog_row(uow, label_key(plan.arguments["label"]))
        if row is None:
            raise DomainError("invalid_plan", "The prepared label is missing")
        return {"tag": _view(row)}
