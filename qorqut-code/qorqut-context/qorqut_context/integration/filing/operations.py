from __future__ import annotations

import hashlib

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application.plans import TEXT, UUID, apply_records, ref, require_revision
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import OperationResult, new_id
from qorqut_operations.documents.journal_access import JOURNAL_KINDS, require_owner
from qorqut_operations.documents.note_snapshot import filing_snapshot, snapshot_hash
from qorqut_operations.documents.operations import GLOBAL_NOTE_OPS, DocumentSources, append_plan, own_namespace
from qorqut_operations.documents.project_notes import KIND as PROJECT_NOTE, TARGET
from qorqut_operations.documents.serialization import BODY, HASH, split_document
from qorqut_operations.records.associations import TASK_IDS
from qorqut_operations.team_channel import is_installation_owner

from ..queue.queue import require
from .admission import versions
from .filing import DOCUMENT_KINDS, TRANSCRIPT_TAG
from .outcomes import find_receipt
from .programs import RECEIPT

JOURNAL = "journal_upload_to_filer"
MUTATIONS = {
    "notes_upload": ({"document_id": UUID, "expected_content_hash": HASH, "task_ids": TASK_IDS, TARGET: UUID}, ("document_id",)),
    JOURNAL: ({"document_id": UUID, "expected_content_hash": HASH}, ("document_id", "expected_content_hash")),
    "context_upload": ({"body": BODY, "title": TEXT, "source": TEXT, "task_ids": TASK_IDS, "transcript": {"type": "boolean"}},
                       ("body",)),
    **dict.fromkeys(("context_retry", "context_retract"), ({"upload_id": UUID}, ("upload_id",))),
    RECEIPT: ({"receipt_id": UUID}, ("receipt_id",))}
_DESCRIPTIONS = {
    RECEIPT: instruction_text("operations-apply-the-terminal-outcome-of-one-registered-context"),
    "context_retry": instruction_text("operations-retry-the-current-source-of-an-unfiled-upload"),
    "context_retract": instruction_text("operations-owner-only-queue-the-removal-of-the-exact")}
# The authority of each operation, for the host's registry too.
ENTRIES = (
    CatalogEntry("notes_upload", True, "records"),
    CatalogEntry(JOURNAL, True, "compound", frozenset({"dashboard"}), True),
    CatalogEntry("context_upload", True, "records"),
    CatalogEntry("context_retry", True, "records"),
    CatalogEntry("context_retract", True, "records", frozenset({"dashboard", "worker"}), True),
    CatalogEntry(RECEIPT, True, "records", frozenset({"worker"})))
GLOBAL_NOTES = GLOBAL_NOTE_OPS | {JOURNAL}


def upload_tags(args) -> dict:
    return {"tags": [TRANSCRIPT_TAG]} if args.get("transcript") is True else {}


def project_namespace(ctx, args):
    return f"project:{ctx.project_id}" if ctx.project_id else "global"


def _reference(row):
    return [{"resource_type": "documents", "resource_id": row["id"]}]


class FilingOperations:
    """``filing`` None registers the operations but refuses them. ``global_upload_agent(uow)`` gives the one agent that
    may upload Global context besides the owner."""

    def __init__(self, sources, filing, *, global_upload_agent=None):
        self.sources, self.store, self.filing = sources, sources.store, filing
        self.global_upload_agent = global_upload_agent

    def require_global_upload(self, ctx, uow):
        if is_installation_owner(ctx, uow):
            return
        agent = self.global_upload_agent(uow) if ctx.principal_kind == "agent" and self.global_upload_agent else None
        require(agent is not None and agent == ctx.principal_id,
                "Only the owner or the authorized Global coordinator can upload Global context", "forbidden")

    def require_filing(self):
        require(self.filing is not None, "Context filing is not composed on this installation", "operation_unavailable")
        return self.filing

    def register(self, registry):
        capability = "read_global_context"
        for entry in ENTRIES:
            name = entry.name
            scopes, namespace, reach = {
                "notes_upload": ({"project", "agent_workspace"}, own_namespace, None),
                JOURNAL: ({"global"}, None, capability)}.get(name, ({"project", "global"}, project_namespace, capability))
            registry.register(DocumentSources.mutation_descriptor(
                name, *MUTATIONS[name], apply=self.apply,
                prepare=lambda ctx, args, options, uow, name=name: self.prepare(name, ctx, args, options, uow),
                validate_targets=self.validate_targets, description=_DESCRIPTIONS.get(name, ""), scope_kinds=scopes,
                resolve_namespace=namespace, global_capability=reach, exposure=set(entry.exposure),
                owner_only=entry.owner_only))
        return self

    def _upload(self, builder, uow, *, body, title, source, metadata=None, source_refs=()):
        identity, day = new_id(), builder.at[:10]
        self.store.write(
            builder, uow, identity=identity, kind="context_upload", path=f"context/_inbox/{day}-{identity}.md", body=body,
            metadata={"title": title, "date": day, "status": "pending", "source": source, "by": builder.ctx.principal_id,
                      **(metadata or {})}, source_refs=list(source_refs), operation_name="context_upload")
        # The store adds its own classification, which is part of the source: file what it is about to write.
        written = next(change.values for change in builder.changes if
                       (change.resource.resource_type, change.resource.resource_id) == ("documents", identity))
        self.require_filing().admit_document(builder, uow, identity=identity, kind="context_upload", body=body,
                                             metadata=written["metadata_json"], source_refs=written["source_refs_json"])
        return identity

    def prepare_learning_intake(self, ctx, args, uow, *, metadata, source_refs):
        """For trusted callers only: ``(plan, document id, job id)`` of an upload with structured metadata."""
        builder = self.sources.builder("context_upload", ctx, args)
        identity = self._upload(builder, uow, **args, metadata=metadata, source_refs=source_refs)
        self.sources.add_indexes(builder, uow)
        job = next(change.values["id"] for change in builder.changes if change.resource.resource_type == "jobs")
        return builder.build(), identity, job

    def prepare(self, operation, ctx, args, options, uow):
        if operation == "context_retry" and ctx.project_id is None:
            require_owner(ctx, uow)
        self.require_filing()
        require(operation != "context_retract" or ctx.principal_kind == "human", "Only the owner retracts a Context source",
                "forbidden")
        if operation == "context_upload" and ctx.project_id is None:
            self.require_global_upload(ctx, uow)
            require(not args.get("task_ids"), "Task associations are per project")
        self.sources.check_global_notes(operation, ctx, args, uow, GLOBAL_NOTES)
        builder = self.sources.builder(operation, ctx, args, namespace="global" if operation == JOURNAL else None)
        step = {"notes_upload": self._upload_note, JOURNAL: self._upload_journal, "context_upload": self._upload_text,
                "context_retry": self._retry, "context_retract": self._retract, RECEIPT: self._complete}.get(operation)
        require(step, "Document operation is not implemented", "operation_unavailable")
        step(builder, ctx, args, options, uow)
        # A receipt touches no document that needs its indexes, and a retry may have nothing to do.
        if operation == RECEIPT or not builder.changes:
            return builder.build()
        return self.sources.finalize(builder, uow, operation, args)

    def _upload_text(self, builder, ctx, args, options, uow):
        self._upload(builder, uow, body=args["body"], title=args.get("title", "Context upload"),
                     source=args.get("source", "upload"), metadata=upload_tags(args))

    def _note(self, source, raw):
        written, body = split_document(raw)
        metadata = {**source["metadata_json"], **written}
        return body, metadata, filing_snapshot(body, metadata)

    def _upload_journal(self, builder, ctx, args, options, uow):
        require_owner(ctx, uow)
        source = self.store.get(ctx, args["document_id"], uow, kinds=JOURNAL_KINDS, write=True)
        require_revision(source, options.expected_revision)
        raw = self.store.read_bytes(source, uow)
        digest = hashlib.sha256(raw).hexdigest()
        require({digest} == {value.removeprefix("sha256:") for value in (source["content_hash"], args["expected_content_hash"])},
                "Journal entry changed; save and reload it before uploading", "revision_conflict")
        _, note, snapshot = self._note(source, raw)
        self._upload(builder, uow, body=snapshot, title=note.get("title") or "Daily", source="global-journal", metadata={
            "format": "notes-v1", "journal_source_id": source["id"], "journal_source_kind": source["kind"],
            "journal_source_project_id": source["project_id"], "journal_source_revision": source["revision"],
            "journal_source_hash": digest, "journal_source_date": note.get("date"),
            "journal_uploader_id": ctx.principal_id, "journal_uploaded_at": builder.at}, source_refs=_reference(source))

    def _upload_note(self, builder, ctx, args, options, uow):
        source = self.store.get(ctx, args["document_id"], uow, kinds={"project_note", "journal", PROJECT_NOTE}, write=True)
        self.sources.note_target(ctx, args, source)
        require_revision(source, options.expected_revision)
        body, note, snapshot = self._note(source, self.store.read_bytes(source, uow))
        digest = snapshot_hash(body, note)
        require(note.get("upload_snapshot_hash") != digest,
                "This version is already submitted; use Retry if filing failed", "conflict")
        identity = self._upload(
            builder, uow, body=snapshot, title=note.get("title", "Untitled"), source=args.get("source", "notes"),
            metadata={"format": "notes-v1", "source_revision": source["revision"], "source_snapshot_hash": digest},
            source_refs=_reference(source))
        self.store.write(
            builder, uow, kind=PROJECT_NOTE if source["kind"] == PROJECT_NOTE else "project_note", before=source,
            metadata={**note, "uploaded": builder.at, "upload_id": identity, "upload_snapshot_hash": digest},
            expected_revision=options.expected_revision, expected_content_hash=args.get("expected_content_hash"))

    def _filed(self, ctx, args, options, uow):
        row = self.store.get(ctx, args["upload_id"], uow)
        require(row["kind"] in DOCUMENT_KINDS, "Only context uploads are filed into the shared Context")
        if options.expected_revision is not None:
            require_revision(row, options.expected_revision)
        return row

    def _retract(self, builder, ctx, args, options, uow):
        row = self._filed(ctx, args, options, uow)
        published = [item["source_revision"] for item in versions(uow, "document", row["id"])
                     if item["operation"] != "remove" and item["input_state"] == "published"]
        require(published, "This upload has no published source version to retract; a pending input is discarded with "
                "context_queue_discard", "invalid_transition")
        self.filing.admit_document(builder, uow, identity=row["id"], kind=row["kind"], body=None,
                                   metadata=row["metadata_json"], retracts=published[-1])

    def _retry(self, builder, ctx, args, options, uow):
        row = self._filed(ctx, args, options, uow)
        builder.expect(ref("documents", row["id"], ctx.project_id), row)
        self.filing.retry(builder, uow, ctx, row, options, append_plan)

    def _complete(self, builder, ctx, args, options, uow):
        self.filing.prepare_receipt(builder, uow, args)

    def validate_targets(self, ctx, plan, uow):
        if plan.operation_name == "context_upload" and ctx.project_id is None:
            self.require_global_upload(ctx, uow)
        self.sources.validate_targets(ctx, plan, uow, global_note_operations=GLOBAL_NOTES)

    def apply(self, ctx, plan, uow):
        if plan.operation_name == RECEIPT:
            apply_records(ctx, plan, uow)
            self.sources.refresh(plan, uow)
            stored = find_receipt(uow, "id", plan.arguments["receipt_id"])
            return {"receipt": {name: stored[name] for name in ("id", "filing_id", "outcome", "state")},
                    "application": stored["application_json"]}
        result = self.sources.apply(ctx, plan, uow)
        job = next(({"id": change.resource.resource_id, "state": "queued"} for change in reversed(plan.changes)
                    if change.resource.resource_type == "jobs"), None)
        if plan.operation_name in ("context_retry", "context_retract"):
            # A new upload has no file before its effect runs, so only these can show their filing now.
            row = uow.repository("documents", project_id=ctx.project_id).get(plan.arguments["upload_id"], required=True)
            result["filing"], _ = self.filing.document_filing(uow, ctx, row)
            bound = result["filing"]["job_id"]
            if bound and not job:
                job = {"id": bound, "state": uow.repository("jobs", project_id=ctx.project_id).get(bound, required=True)["state"]}
        if job is None:
            return result
        result["job"] = job
        return OperationResult("", "accepted", data=result, job=job)
