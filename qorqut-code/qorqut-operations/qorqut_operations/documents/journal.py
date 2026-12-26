"""The journal of the owner for the configured coordinator, which sees only the entries that the owner leaves visible to it."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import DATE, PAGE, UUID, PlanBuilder, page, schema
from qorqut_operations.errors import require
from qorqut_operations.discussion.threads import OWNER_RELAYS, RELAY, attribution
from .journal_access import JOURNAL_KINDS, entries, require_writer
from .store import bare, sha256

TEXT = {"type": "string", "minLength": 1, "maxLength": 200000}
ENTRY = {"document_id": UUID, "expected_revision": {"type": "integer", "minimum": 1},
         "expected_content_hash": {"type": "string", "minLength": 1}}
WRITES = {
    "journal_entry_create": ({"title": TEXT, "body": TEXT, "date": DATE}, ("title", "body")),
    "journal_entry_update": ({**ENTRY, "title": TEXT, "body": TEXT}, (*ENTRY, "body")),
    "journal_entry_archive": (ENTRY, (*ENTRY,)),
}


def _visible(row, ctx):
    return (row["metadata_json"].get("ordubashy_visible", True) is True
            and (not row["project_id"] or row["project_id"] in ctx.allowed_project_ids))


def _heading(metadata, row):
    return {"title": metadata.get("title") or "Daily", "date": metadata.get("date") or row["created_at"][:10]}


class JournalOperations:
    """``coordinator_id(uow)`` is the host's. ``sources`` is the ``DocumentSources`` that applies the writes; without it there are only
    the reads."""

    def __init__(self, store, coordinator_id, *, sources=None):
        if not callable(coordinator_id):
            raise TypeError("The journal operations need the host's coordinator_id(uow)")
        self.store, self._coordinator_id, self.sources = store, coordinator_id, sources

    def register(self, registry):
        shared = {"scope_kinds": {"global"}, "global_capability": "read_global_context", "supports_signoff": False,
                  "resolve_namespace": lambda ctx, args: "global", "exposure": {"mcp"}}
        for name, fields, required, description, read in (
                ("journal_entries_list", PAGE, (), "journal-when-the-owner-asks-list-visible-journal-entry", self.read_list),
                ("journal_entry_get", {"document_id": UUID}, ("document_id",),
                 "journal-when-the-owner-asks-return-the-complete-current", self.read_entry)):
            registry.register(OperationDescriptor(
                name, schema(fields, required), effect_kind="read", description=instruction_text(description),
                read=lambda ctx, args, options, uow, read=read: read(ctx, args, uow), **shared))
        for name, (fields, required) in WRITES.items() if self.sources is not None else ():
            registry.register(OperationDescriptor(
                name, schema({**fields, "relay": RELAY}, (*required, "relay")), effect_kind="compound", proof=True,
                description=instruction_text(name.replace("_", "-")),
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, uow),
                apply=self.sources.apply, validate_targets=self.validate, **shared))
        return self

    def _require_coordinator(self, ctx, uow):
        coordinator = self._coordinator_id(uow)
        require(ctx.principal_kind == "agent" and ctx.principal_id == coordinator and ctx.project_id is None,
                "Journal management belongs to the configured Global Ordubashy", "forbidden")

    def writer(self, ctx, args, operation, uow):
        """The owner, whose words the entry holds, and what to store about that."""
        self._require_coordinator(ctx, uow)
        require_writer(ctx, uow, operation)
        speaker, relay = attribution(ctx, uow, args["relay"])
        require(relay["kind"] in OWNER_RELAYS, "Journal management requires owner attribution")
        return speaker, relay

    def prepare(self, operation, ctx, args, uow):
        speaker, relay = self.writer(ctx, args, operation, uow)
        builder = PlanBuilder(ctx, operation, args, "Maintain owner journal", namespace="global")
        at, recorded = builder.at, {"recorded_by": ctx.principal_id, "attribution": relay}
        if operation == "journal_entry_create":
            path = self.store.free_path(uow, None, "notes", at[:10] + "-journal", builder=builder)
            self.store.write(builder, uow, kind="global_note", path=path, project_id=None, namespace="global", body=args["body"], metadata={
                "title": args["title"], "date": args.get("date", at[:10]), "created": at, "updated": at, "by": speaker, **recorded,
                "ordubashy_visible": True})
            return builder.build()
        row = self._entry(ctx, args["document_id"], uow)
        require(args["expected_revision"] == row["revision"],
                "Journal entry changed; read it again", "revision_conflict", current_revision=row["revision"])
        common = {"namespace": "global" if row["project_id"] is None else None, "expected_revision": args["expected_revision"],
                  "expected_content_hash": args["expected_content_hash"]}
        if operation == "journal_entry_archive":
            self.store.archive(builder, uow, row, **common)
        else:
            title = {"title": args["title"]} if "title" in args else {}
            self.store.write(builder, uow, kind=row["kind"], before=row, body=args["body"], project_id=row["project_id"],
                             metadata={**row["metadata_json"], "updated": at, **recorded, **title}, **common)
        return builder.build()

    def validate(self, ctx, plan, uow):
        self.writer(ctx, plan.arguments, plan.operation_name, uow)
        if plan.arguments.get("document_id"):
            # Its file may already be the new one here; the engine checks files on its own.
            self._entry(ctx, plan.arguments["document_id"], uow, verify_content=False)

    def _entry(self, ctx, document_id, uow, *, verify_content=True):
        saved = uow.connection.execute("SELECT project_id FROM documents WHERE id=?", (document_id,)).fetchone()
        row = saved and uow.repository("documents", project_id=saved["project_id"]).get(document_id)
        require(row and row["kind"] in JOURNAL_KINDS and not row["archived"] and _visible(row, ctx),
                "Journal entry is unavailable", "not_found")
        require(not verify_content or sha256(self.store.read_bytes(row, uow)) == bare(row["content_hash"]),
                "Journal entry is unavailable because its registered revision is stale", "revision_conflict")
        return row

    def read_list(self, ctx, args, uow):
        self._require_coordinator(ctx, uow)
        items = [{"document_id": row["id"], **_heading(row["metadata_json"], row)} for row in entries(uow) if _visible(row, ctx)]
        selected, cursor = page(items, args, None, "journal_entries_list", key=lambda item: (item["date"], item["document_id"]))
        return {"items": selected, "next_cursor": cursor, "instruction": instruction_text("journal-list-next-step")}

    def read_entry(self, ctx, args, uow):
        self._require_coordinator(ctx, uow)
        row = self._entry(ctx, args["document_id"], uow)
        view = self.store.view(row, uow)
        metadata = view["metadata"]
        return {"entry": {"document_id": row["id"], **_heading(metadata, row), "body": view.get("body", ""),
                          "statuses": metadata.get("statuses", {}), "document_revision": row["revision"],
                          "content_hash": view["content_hash"]}}
