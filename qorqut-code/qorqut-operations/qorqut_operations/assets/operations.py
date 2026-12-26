from __future__ import annotations

import base64
import mimetypes
from pathlib import PurePosixPath
import re

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PAGE, TEXT, UUID, PlanBuilder, apply_records, page, rows, schema, utc_clock
from qorqut_operations.errors import DomainError, require
from qorqut_operations.documents.serialization import HASH, SLUG
from qorqut_operations.documents.store import expected, first_document
from qorqut_operations.records.associations import TASK_IDS, link_new_resource

MAX_BYTES = 100 * 1024 * 1024
META = {"notes": {"type": "string", "maxLength": 300}, "batch": {"type": "string", "maxLength": 40}}


def filename(value):
    """The safe form of an uploaded file's name."""
    base = PurePosixPath(str(value).replace("\\", "/").strip().rpartition("/")[2])
    stem, extension = re.sub(r"[^a-z0-9]+", "-", base.stem.lower()).strip("-"), re.sub(r"[^a-z0-9]", "", base.suffix.lower())
    require(not base.name.startswith(".") and stem, "Invalid asset filename")
    return stem[:160] + (f".{extension[:20]}" if extension else "")


def base64_schema(maximum):
    return {"type": "string", "maxLength": (maximum + 2) // 3 * 4}


def decoded(content, maximum, noun, plural):
    try:
        data = base64.b64decode(content, validate=True)
    except ValueError as exc:
        raise DomainError("validation_error", f"{noun} content must be valid base64") from exc
    require(0 < len(data) <= maximum, f"{plural} must contain 1 byte to {maximum >> 20} MiB")
    return data


def free_file(store, builder, uow, folder, name):
    name = PurePosixPath(name)
    return store.free_path(uow, builder.ctx.project_id, folder, name.stem, suffix=name.suffix, builder=builder)


def media_type(name):
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


class AssetOperations:
    """``additional_references(row, ctx, uow)`` lists the ``used_by`` entries of an asset that the host knows."""

    def __init__(self, document_store, *, additional_references, clock=utc_clock):
        if not callable(additional_references):
            raise TypeError("Asset operations require a callable additional_references(row, ctx, uow)")
        self.store, self.additional_references, self.clock = document_store, additional_references, clock

    def register(self, registry, application=None):
        for name, fields, required in (("assets_list", {**PAGE, "group": TEXT, "topic": SLUG, "batch": META["batch"]}, ()),
                                       ("assets_get", {"asset_id": UUID}, ("asset_id",))):
            registry.register(OperationDescriptor(name, schema(fields, required), effect_kind="read", supports_signoff=False,
                                                  read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)))
        for name, fields, required, description in (
                ("assets_upload", {
                    "filename": TEXT, "content_b64": base64_schema(MAX_BYTES),
                    "media_type": {"type": "string", "pattern": "^[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+$", "maxLength": 150},
                    "group": {"enum": ["polished", "drafted"]}, "topic": SLUG, "task_ids": TASK_IDS, **META},
                 ("filename", "content_b64", "group"), ""),
                ("assets_update", {"asset_id": UUID, "changes": {**schema(META), "minProperties": 1}, "expected_content_hash": HASH},
                 ("asset_id", "changes"), ""),
                ("assets_delete", {"asset_id": UUID, "expected_content_hash": HASH}, ("asset_id",),
                 instruction_text("operations-archive-an-asset-while-preserving-its-bytes-and"))):
            registry.register(OperationDescriptor(
                name, schema({**fields, "rationale": TEXT}, required), effect_kind="files", description=description, apply=self.apply,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow)))

    def references(self, row, ctx, uow):
        found = []
        for document in rows(uow, "documents", ctx.project_id):
            metadata = document["metadata_json"]
            if row["id"] in metadata.get("asset_ids", []) or row["path"] in metadata.get("assets", []):
                found.append({"resource_type": "documents", "resource_id": document["id"], "title": metadata.get("title", document["path"])})
        return [*found, *self.additional_references(row, ctx, uow)]

    def view(self, row, ctx, uow):
        return {**self.store.view(row, uow, include_body=False), "used_by": self.references(row, ctx, uow)}

    def read(self, operation, ctx, args, uow):
        if operation == "assets_get":
            return {"asset": self.view(self.store.get(ctx, args["asset_id"], uow, kinds={"asset"}), ctx, uow)}
        found = [row for row in self.store.collection(ctx, uow, kinds={"asset"})
                 if all(row["metadata_json"].get(name) == args[name] for name in ("group", "topic", "batch") if name in args)]
        selected, cursor = page(found, args, ctx.project_id, operation)
        return {"items": [self.view(row, ctx, uow) for row in selected], "next_cursor": cursor,
                "groups": sorted({row["metadata_json"].get("group", "") for row in found})}

    def prepare(self, operation, ctx, args, options, uow):
        builder = PlanBuilder(ctx, operation, args, operation.replace("_", " ").title(), clock=self.clock)
        if operation == "assets_upload":
            data, name = decoded(args["content_b64"], MAX_BYTES, "Asset", "Assets"), filename(args["filename"])
            path = free_file(self.store, builder, uow, "/".join(filter(None, ("assets", args["group"], args.get("topic")))), name)
            identity = self.store.write(builder, uow, kind="asset", path=path, data=data, metadata={
                **{field: value for field, value in args.items() if field in ("group", "topic", "notes", "batch")},
                "filename": PurePosixPath(path).name, "media_type": args.get("media_type") or media_type(name), "size": len(data),
                "at": builder.at, "by": ctx.principal_id})
            link_new_resource(builder, uow, "documents", identity, args.get("task_ids", ()))
            return builder.build()
        row = self.store.get(ctx, args["asset_id"], uow, kinds={"asset"})
        if operation == "assets_delete":
            self.store.archive(builder, uow, row, **expected(args, options))
        else:
            self.store.write(builder, uow, kind="asset", before=row, data=self.store.read_bytes(row, uow),
                             metadata={**row["metadata_json"], **args["changes"]}, **expected(args, options))
        return builder.build()

    def apply(self, ctx, plan, uow):
        apply_records(ctx, plan, uow)
        row = first_document(ctx, plan, uow)
        view = self.store.view({**row, "availability": "ready"}, uow, include_body=False)
        return {"asset": {"id": row["id"], "path": row["path"], "revision": row["revision"], "archived": bool(row["archived"]),
                          "content_hash": row["content_hash"], "metadata": row["metadata_json"], "file_resource": view["file_resource"]}}
