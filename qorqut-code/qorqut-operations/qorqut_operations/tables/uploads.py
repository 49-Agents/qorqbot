from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PAGE, TEXT, UUID, PlanBuilder, apply_records, page, schema, utc_clock
from qorqut_operations.assets.operations import base64_schema, decoded, filename, free_file, media_type
from qorqut_operations.errors import require
from qorqut_operations.documents.store import bare, first_document, sha256
from qorqut_operations.records.associations import TASK_IDS, link_new_resource

MAX_BYTES = 20 * 1024 * 1024
KINDS = {"data_upload"}


class DataUploadOperations:
    """The original files that Tables are made from."""

    def __init__(self, store, *, clock=utc_clock):
        self.store, self.clock = store, clock

    def register(self, registry):
        for name, fields, required in (("data_uploads_list", {**PAGE, "query": TEXT}, ()),
                                       ("data_uploads_get", {"upload_id": UUID}, ("upload_id",))):
            registry.register(OperationDescriptor(
                name, schema(fields, required), effect_kind="read", supports_signoff=False,
                description=instruction_text("uploads-find-original-shared-data-uploads-and-their-registered"),
                read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)))
        registry.register(OperationDescriptor("data_uploads_upload", schema({
            "filename": TEXT, "content_b64": base64_schema(MAX_BYTES), "notes": {"type": "string", "maxLength": 10000},
            "task_ids": TASK_IDS}, ("filename", "content_b64")), effect_kind="files", prepare=self.prepare, apply=self.apply,
            description=instruction_text("uploads-preserve-an-original-csv-spreadsheet-or-other-data")))

    def view(self, row, uow):
        tables = uow.connection.execute(
            "SELECT DISTINCT t.id,t.title FROM data_tables t JOIN data_rows r ON r.project_id=t.project_id AND r.table_id=t.id "
            "WHERE r.project_id=? AND r.source_upload_id=? ORDER BY t.title,t.id", (row["project_id"], row["id"]))
        return {**self.store.view(row, uow, include_body=False), "local_path": str(self.store._row_path(row, uow)),
                "tables": [dict(table) for table in tables]}

    def read(self, operation, ctx, args, uow):
        if operation == "data_uploads_get":
            return {"upload": self.view(self.store.get(ctx, args["upload_id"], uow, kinds=KINDS), uow)}
        query = args.get("query", "").casefold()
        found = [row for row in self.store.collection(ctx, uow, kinds=KINDS)
                 if query in " ".join(row["metadata_json"].get(name, "") for name in ("filename", "notes")).casefold()]
        selected, cursor = page(found, args, ctx.project_id, operation)
        return {"items": [self.view(row, uow) for row in selected], "next_cursor": cursor}

    def prepare(self, ctx, args, options, uow):
        data = decoded(args["content_b64"], MAX_BYTES, "Upload", "Data uploads")
        builder = PlanBuilder(ctx, "data_uploads_upload", args, "Upload project data", clock=self.clock)
        name = filename(args["filename"])
        identity = self.store.write(
            builder, uow, kind="data_upload", path=free_file(self.store, builder, uow, "data-uploads", name), data=data, metadata={
                "filename": args["filename"].replace("\\", "/").split("/")[-1], "media_type": media_type(name), "size": len(data),
                "notes": args.get("notes", ""), "by": ctx.principal_id, "at": builder.at})
        link_new_resource(builder, uow, "documents", identity, args.get("task_ids", ()))
        return builder.build()

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        return {"upload": self.view({**first_document(ctx, plan, uow), "availability": "ready"}, uow)}

    def download(self, ctx, identity, uow):
        """The original name and the bytes."""
        row = self.store.get(ctx, identity, uow, kinds=KINDS)
        data = self.store.read_bytes(row, uow)
        require(sha256(data) == bare(row["content_hash"]), "Original upload was changed outside the service", "revision_conflict")
        return row["metadata_json"]["filename"], data
