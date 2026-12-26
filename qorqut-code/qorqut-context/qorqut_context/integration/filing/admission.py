from __future__ import annotations

from dataclasses import dataclass

from qorqut_operations.contracts import new_id, plain

from ..queue.queue import TERMINAL_STATES, general_arguments, general_values, require
from . import envelope
from .schema import FILING_KINDS, PROGRAMS


@dataclass(frozen=True)
class Admission:
    version_id: str
    filing_id: str
    input_id: str
    source_revision: int
    operation: str
    path: str
    digest: str


def new_filing_id() -> str:
    return new_id()


def versions(uow, kind: str, source_id: str) -> list[dict]:
    return [dict(row) for row in uow.connection.execute(
        "SELECT v.*, f.id AS filing_id, f.input_id, f.job_id, i.state AS input_state FROM context_source_versions v "
        "LEFT JOIN context_filings f ON f.source_version_id = v.id LEFT JOIN context_inputs i ON i.id = f.input_id "
        "WHERE v.source_kind=? AND v.source_id=? ORDER BY v.source_revision", (kind, source_id))]


def _retracted(accepted, revision, document):
    target = next((item for item in reversed(accepted) if item["input_state"] == "published"), None)
    require(document is None and target and target["source_revision"] == revision and target["operation"] != "remove",
            "Only the exact published version of a source can be retracted; a pending input is discarded with its own control",
            "invalid_transition")
    require(all(item["input_state"] in TERMINAL_STATES for item in accepted[accepted.index(target):]),
            "A newer version of this source is still pending; finish or discard it first", "invalid_transition")
    return target["source_digest"]


def _frozen(latest, document, limit):
    require(document is not None, "A new source version supplies its frozen source document")
    envelope.parse(document)
    envelope.check_size(document, limit)
    digest = envelope.fingerprint(document)
    if latest and latest["source_digest"] == digest and latest["operation"] != "remove":
        require(latest["input_state"] == "discarded", "This exact source version is already accepted; use its existing filing",
                "conflict", details={name: latest[name] for name in ("filing_id", "source_revision")})
    return digest


def _prepared_job(builder, job_id, filing_id):
    job = next((plain(change.values) for change in builder.changes if change.action == "insert"
                and (change.resource.resource_type, change.resource.resource_id) == ("jobs", job_id)), None)
    require(job, "A filing binds a registered job prepared in the same operation", "invalid_plan")
    require(job.get("kind") in PROGRAMS and job.get("arguments_json") == {"filing_id": filing_id},
            "The prepared job is not the registered program for this filing", "invalid_plan")
    definition = job["definition_ref_json"]
    return {"program_id": job["kind"], "program_version": definition["version"], "definition_digest": definition["digest"],
            "worker_id": job["principal_id"], "initiated_by": job.get("initiated_by_principal_id")}


def admit(builder, uow, *, kind: str, source_id: str, filing_id: str, job_id: str, document: str | None,
          event_metadata: dict, retracts: int | None = None, max_content_bytes: int | None = None,
          project_id: str | None) -> Admission:
    """``document`` is the frozen ``envelope`` text, or None for a retraction of the published revision ``retracts``. The
    job must already be prepared in ``builder`` for ``filing_id``."""
    ctx = builder.ctx
    require(project_id == ctx.project_id, "A source is filed in the caller's selected scope", "forbidden")
    require(kind != "instruction" or source_id == job_id, "An instruction's source is its own registered job",
            "invalid_plan")
    require(kind in FILING_KINDS, "Unknown Context filing source kind")
    path, accepted = f"{FILING_KINDS[kind]}{source_id}.txt", versions(uow, kind, source_id)
    require(not accepted or accepted[0]["project_id"] == project_id, "This source belongs to another scope", "forbidden")
    latest = accepted[-1] if accepted else None
    if retracts is None:
        # A discarded first version is still followed by an edit.
        operation = "edit" if latest and latest["operation"] != "remove" else "add"
        digest = _frozen(latest, document, max_content_bytes)
    else:
        operation, digest = "remove", _retracted(accepted, retracts, document)
    program = _prepared_job(builder, job_id, filing_id)
    unknown = set(event_metadata) - {"kind", "title", "origin", "origin_ref", "created_at"}
    require(not unknown, "Unknown Context source metadata: " + ", ".join(sorted(unknown)))
    change = general_arguments(operation, path, document, None if operation == "remove" else event_metadata,
                               max_content_bytes, controlled=True)
    version_id, input_id, revision, project = new_id(), new_id(), len(accepted) + 1, {"project_id": project_id}
    builder.record("context_source_versions", version_id, None, {
        "id": version_id, **project, "source_kind": kind, "source_id": source_id, "source_revision": revision,
        "operation": operation, "source_path": path, "source_digest": digest, "retracts_revision": retracts,
        "created_by": ctx.principal_id}, label=f"{path} v{revision}", **project)
    builder.record("context_filings", filing_id, None, {
        "id": filing_id, **project, "source_version_id": version_id, "request_id": ctx.request_id, "job_id": job_id,
        **program, "input_id": input_id}, label=f"Filing of {path} v{revision}", **project)
    builder.record("context_inputs", input_id, None, {
        **general_values(input_id, change, ctx.principal_id, builder.at), **project}, label=path, **project)
    builder.effects.append(f"Queues source version {revision} of {path} for the shared Context; it is processed later by the "
                           "backend driver and the source is not filed until its authorized completion applies.")
    return Admission(version_id, filing_id, input_id, revision, operation, path, digest)
