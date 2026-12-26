from __future__ import annotations

from dataclasses import dataclass

from qorqut_operations.application.plans import prepare_job
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.documents.serialization import split_document

from ...input_modes import SOURCE_BYTES
from ..queue.queue import pending_control
from . import admission, completion, envelope
from .outcomes import discard_reason, find_filing, find_receipt
from .programs import FILE, INSTRUCT

DOCUMENT_KINDS = frozenset({"context_upload"})
# A dump shows its filing as an upload does, but no operation files, retries or retracts it.
PRESENTED_KINDS = DOCUMENT_KINDS | {"context_dump"}
TRANSCRIPT_TAG = "transcript"
# The stored metadata that is part of a document's source, sent under the same name except ``by``. Anything else, such
# as statuses, receipts and row revisions, must stay out: it would change the source's digest.
_SOURCE_FIELDS = (
    "title", "source", "date", "format", "by", "origin", "source_snapshot_hash", "learning_tag", "journal_source_id",
    "journal_source_kind", "journal_source_project_id", "journal_source_hash", "journal_source_date",
    "journal_uploader_id", "occurred_on", "participants")
_REFUSED = {
    "discarded": ("invalid_transition", "This Context input was discarded and cannot be retried; change the source to "
                  "submit a new version"),
    "stopped": ("invalid_transition", "The registered job was cancelled; cancellation is not undone by a retry"),
    "definition_changed": ("forbidden", "The registered program definition changed; this job can no longer apply its "
                           "completion")}


@dataclass(frozen=True)
class FilingPorts:
    queue: object
    source_bytes: int = SOURCE_BYTES

    def __post_init__(self):
        if not callable(getattr(self.queue, "prepare_control", None)):
            raise TypeError("Context filing needs the Context queue operations")
        if type(self.source_bytes) is not int or self.source_bytes < 1:
            raise ValueError("The Context source limit is a positive number of bytes")


def document_metadata(kind: str, metadata: dict, source_refs) -> dict:
    return {"document_kind": kind,
            **{"uploaded_by" if name == "by" else name: metadata[name] for name in _SOURCE_FIELDS
               if metadata.get(name) is not None},
            **({"tags": [TRANSCRIPT_TAG]} if TRANSCRIPT_TAG in (metadata.get("tags") or ()) else {}),
            **({"references": plain(source_refs)} if source_refs else {})}


def event_metadata(metadata: dict, identity: str) -> dict:
    return {"kind": "document", "title": str(metadata.get("title") or "Context upload"),
            "origin": str(metadata.get("source") or "upload"), "origin_ref": "document:" + identity}


class ContextFiling:
    def __init__(self, store, programs, ports: FilingPorts):
        if not isinstance(ports, FilingPorts):
            raise TypeError("Context filing needs its typed FilingPorts")
        self.store, self.programs, self.ports = store, programs, ports

    def document_source(self, *, kind, body, metadata, source_refs) -> str:
        return envelope.source_document(body, document_metadata(kind, metadata, source_refs))

    def _stored(self, uow, row):
        return {"kind": row["kind"], "body": split_document(self.store.read_bytes(row, uow))[1],
                "metadata": row["metadata_json"], "source_refs": row["source_refs_json"]}

    def current_digest(self, uow, row) -> str:
        return envelope.fingerprint(self.document_source(**self._stored(uow, row)))

    @staticmethod
    def _document(uow, bound):
        row = uow.repository("documents", project_id=bound["project_id"]).get(bound["source_id"])
        return None if row is None or row.get("archived") else row

    def digest_of(self, uow, bound) -> str | None:
        if bound["source_kind"] == "instruction":
            return bound["source_digest"]
        row = self._document(uow, bound)
        return row and self.current_digest(uow, row)

    def _admit(self, builder, uow, *, kind, source_id, program, document, event, retracts=None):
        filing_id = admission.new_filing_id()
        job_id = prepare_job(builder, uow, program, {"filing_id": filing_id}, programs=self.programs)
        return admission.admit(builder, uow, kind=kind, source_id=source_id or job_id, filing_id=filing_id, job_id=job_id,
                               document=document, event_metadata=event, retracts=retracts,
                               max_content_bytes=self.ports.source_bytes, project_id=builder.ctx.project_id)

    def admit_document(self, builder, uow, *, identity, kind, body, metadata, source_refs=(), retracts=None):
        document = self.document_source(
            kind=kind, body=body, metadata=metadata, source_refs=source_refs) if retracts is None else None
        return self._admit(builder, uow, kind="document", source_id=identity, program=FILE, document=document,
                           event=event_metadata(metadata, identity), retracts=retracts)

    def admit_current(self, builder, uow, row):
        return self.admit_document(builder, uow, identity=row["id"], **self._stored(uow, row))

    def admit_instruction(self, builder, uow, args, attribution: dict):
        title = "Context instruction"
        metadata = {"title": title, "document_kind": "instruction", "source": "instruction",
                    "instructed_by": plain(attribution), "scope": "project" if builder.ctx.project_id else "global",
                    **({"rationale": args["rationale"]} if args.get("rationale") else {}),
                    **({"people": list(args["people"])} if args.get("people") else {})}
        return self._admit(builder, uow, kind="instruction", source_id=None, program=INSTRUCT,
                           document=envelope.source_document(args["text"], metadata),
                           event={"kind": "instruction", "title": title, "origin": "instruction",
                                  "origin_ref": f"principal:{attribution['principal_id']}"})

    @staticmethod
    def _redact(ctx, shown, job):
        if shown["error"] and ctx.principal_kind == "agent" and not (
                job and job["initiated_by_principal_id"] == ctx.principal_id):
            return {**shown, "error": {"code": shown["error"]["code"]}}
        return shown

    def document_filing(self, uow, ctx, row) -> tuple[dict, str]:
        digest = None if row.get("archived") else self.current_digest(uow, row)
        shown = completion.applicable(uow, "document", row["id"], digest)
        job, status = completion.find_job(uow, shown["job_id"]), self.status_of(uow, shown)
        attempts = uow.connection.execute("SELECT COUNT(*) FROM context_input_attempts WHERE input_id=?",
                                          (shown["input_id"],)).fetchone()[0]
        # Only a hint: it promises no authority, and it is the decision that ``retry`` itself takes.
        retryable = (row["kind"] in DOCUMENT_KINDS and not row.get("archived")
                     and self.retry_branch(uow, shown, job)[0] in ("admit", "control", "requeue"))
        return self._redact(ctx, {
            **shown, "document_revision": row["revision"], "operation": self._operation(uow, shown), "status": status,
            "attempts": attempts, "job_state": job and job["state"], "retryable": retryable}, job), status

    def job_filing(self, uow, ctx, job) -> dict | None:
        bound = find_filing(uow, "job_id", job["id"])
        return bound and self._redact(
            ctx, completion.describe(uow, bound, current_digest=self.digest_of(uow, bound)), job)

    @staticmethod
    def _operation(uow, shown):
        bound = find_filing(uow, "id", shown["filing_id"])
        return bound and bound["operation"]

    @staticmethod
    def status_of(uow, shown: dict) -> str:
        state, completed = shown["state"], shown["completion_state"]
        if state == "discarded" or state == "published" and completed == "conflict":
            return "failed"
        if state == "published" and completed == "applied":
            return "retracted" if ContextFiling._operation(uow, shown) == "remove" else "processed"
        return "pending"

    def retry_branch(self, uow, shown: dict, job) -> tuple[str, object]:
        """What ``retry`` does with a document's current source, and the registered program where it requeues the job."""
        state = shown["state"]
        if state in ("unfiled", "discarded"):
            return "admit" if state == "unfiled" else state, None
        if job["state"] in completion.STOPPED_JOB_STATES:
            return "stopped", None
        if state == "blocked":
            return "pending_control" if pending_control(uow, shown["input_id"]) else "control", None
        stored = find_receipt(uow, "filing_id", shown["filing_id"])
        if job["state"] != "failed" or stored and stored["state"] == "applied":
            return "none", None
        program = self.programs.get(job["kind"])
        if program is None or program["digest"] != (job["definition_ref_json"] or {}).get("digest"):
            return "definition_changed", None
        return "requeue", program

    def retry(self, builder, uow, ctx, row, options, merge):
        """Add to the plan what moves the document's current source forward; ``merge(builder, plan, name)`` takes in the
        queue's own retry of a blocked input."""
        shown = completion.applicable(uow, "document", row["id"], self.current_digest(uow, row))
        job = completion.find_job(uow, shown["job_id"])
        branch, _ = self.retry_branch(uow, shown, job)
        if branch in _REFUSED:
            raise DomainError(*_REFUSED[branch])
        if branch == "admit":
            self.admit_current(builder, uow, row)
            builder.effects.append("The current document differs from every accepted version, so it is queued as a new source version.")
        elif branch == "control":
            merge(builder, self.ports.queue.prepare_control(
                "retry", ctx, {"input_id": shown["input_id"], "expected_state": "blocked"}, options, uow), "context_retry")
        elif branch == "requeue":
            self.programs.authority.require_worker(job["principal_id"], job["project_id"], uow)
            builder.record("jobs", job["id"], job, {
                "state": "queued", **dict.fromkeys(("error_json", "next_retry_at", "claimed_by", "lease_until"))},
                project_id=job["project_id"], label="Requeue the filing job")
            builder.effects.append("Requeues the same registered job; its frozen outputs and receipts are kept.")

    def prepare_receipt(self, builder, uow, args):
        state = completion.authorize(uow, builder.ctx, args["receipt_id"])
        stored, bound = state["receipt"], state["filing"]
        if stored["state"] == "applied":
            return
        application = {"outcome": stored["outcome"], "source_current": False, "document": None}
        filed = bound["source_kind"] == "document"
        row = self._document(uow, bound) if filed else None
        if filed and (row is None or row["kind"] not in DOCUMENT_KINDS):
            application["reason"] = "source_missing"
        else:
            digest = self.current_digest(uow, row) if filed else bound["source_digest"]
            application["source_current"] = completion.source_current(uow, bound, digest)
            if filed and application["source_current"]:
                application["document"] = self._settle_document(builder, uow, row, bound, stored)
            elif filed:
                application["reason"] = "superseded"
        completion.applied_marker(builder, uow, stored, application)

    def _settle_document(self, builder, uow, row, bound, stored):
        metadata = {name: value for name, value in row["metadata_json"].items() if name not in ("error", "last_attempt")}
        marker = {"filing_id": bound["id"], "source_revision": bound["source_revision"], "outcome": stored["outcome"],
                  "completed_at": builder.at}
        if stored["outcome"] == "published":
            status, facts = "retracted" if bound["operation"] == "remove" else "processed", {"processed": builder.at}
            marker.update({name: stored[name] for name in ("context_event_id", "published_commit")})
        else:
            status, reason = "failed", discard_reason(stored["reason_json"], "context")
            facts = {"error": f"Context input discarded: {reason}"[:300], "last_attempt": builder.at,
                     "attempts": int(metadata.get("attempts", 0)) + 1}
        metadata.update(status=status, **facts, context_filing=marker)
        self.store.write(builder, uow, kind=row["kind"], before=row, metadata=metadata, expected_revision=row["revision"])
        return status
