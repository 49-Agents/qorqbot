from __future__ import annotations

from dataclasses import dataclass, replace
import threading
from typing import Any

from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, PreviewResource, canonical_hash, plain

from ... import Conflict, ContextError, PropagationError, supervised_edits as library
from ...schema import pick
from ..driver import writer_busy
from ..queue.operations import closed
from ..queue.queue import require, scope_of
from . import binding
from .graph_edit import (COMMIT_SCHEMA, EDGE_SCHEMA, ID_SCHEMA, NODE_SCHEMA, OUTPUT_SCHEMA, PLAN_SCHEMA, TEXT_SCHEMA,
                         GraphEdits, namespace_name, namespaces, put_operation, remove_operation, targets_of)

FORMAT = library.FORMAT
RESOURCE = "context_supervised_edit"
OUTCOMES_KEPT = 64
_LINKS = {"type": "array", "items": closed(kind={"enum": ["node", "edge"]}, id=ID_SCHEMA)}
_RECORDS = {"node": NODE_SCHEMA, "edge": EDGE_SCHEMA, "note": closed(id=ID_SCHEMA, text=TEXT_SCHEMA, objects=_LINKS)}
_SUPERVISED_PLAN = closed(
    format={"const": FORMAT}, expected_revision=COMMIT_SCHEMA, rationale=TEXT_SCHEMA,
    operations={"type": "array", "minItems": 1, "items": {"oneOf": [
        *(put_operation(f"put_{kind}", record) for kind, record in _RECORDS.items()),
        *(remove_operation(f"remove_{kind}") for kind in _RECORDS)]}})
INPUT = schema({
    "edit": {"type": "object", "if": {"properties": {"format": {"const": FORMAT}}, "required": ["format"]},
             "then": _SUPERVISED_PLAN, "else": PLAN_SCHEMA},
    "document": TEXT_SCHEMA, "event_id": ID_SCHEMA, "preview_only": {"type": "boolean"}}, ("edit",))
_PREVIEW = {"type": "object", "required": ["status", "event_id", "plan_digest", "document_digest", "submission_digest"],
            "properties": {"status": {"enum": ["ready", "pending", "published"]}, "event_id": ID_SCHEMA}}
_RECEIPT = {
    "status": {"const": "published"}, "event_id": ID_SCHEMA, "source_id": ID_SCHEMA, "base_revision": COMMIT_SCHEMA,
    "published_commit": COMMIT_SCHEMA, "input_mode": {"type": "string"}, "handoff_disposition": {"type": "string"},
    "execution": {"type": "object"}, "result_counts": {"type": "object"}, "model": {"type": "null"},
    "recovered": {"type": "boolean"}}
OUTPUT = {"type": "object", "anyOf": [OUTPUT_SCHEMA, _PREVIEW, schema(
    _RECEIPT, tuple(name for name in _RECEIPT if name != "handoff_disposition"))]}
_INCOMPLETE = "A supervised edit requires its exact document and a five-character event_id"


def is_supervised(arguments: Any) -> bool:
    edit = arguments.get("edit") if hasattr(arguments, "get") else None
    return hasattr(edit, "get") and edit.get("format") == FORMAT


def require_variant(arguments: Any) -> None:
    """The fields besides ``edit`` belong to a supervised plan, which needs its document and event ID."""
    if is_supervised(arguments):
        wrong, message = [name for name in ("document", "event_id") if name not in arguments], _INCOMPLETE
        reason = "required for a supervised edit"
    else:
        wrong = [name for name in ("document", "event_id", "preview_only") if name in arguments]
        message = f"document, event_id and preview_only belong to a {FORMAT} plan"
        reason = "not accepted with a qorqut-graph-edit-v1 plan"
    require(not wrong, message, field_errors=dict.fromkeys(wrong, reason))


@dataclass(frozen=True)
class Request:
    plan: dict
    document: bytes
    event_id: str
    preview_only: bool
    marker: dict  # the execution marker of the event, which holds the digests


def build_request(arguments: Any, source_bytes: int) -> Request:
    arguments = plain(arguments)
    try:
        plan, document = library.normalize(arguments["edit"], source_bytes), arguments["document"].encode()
        library.document(document, source_bytes)
        if len(library.canonical(plan)) > source_bytes:
            raise ContextError(f"The supervised edit plan exceeds the configured source limit of {source_bytes} bytes")
        return Request(plan, document, arguments["event_id"], bool(arguments.get("preview_only")),
                       library.marker(plan, document))
    except KeyError:
        raise DomainError("validation_error", _INCOMPLETE) from None
    except (ContextError, UnicodeEncodeError) as error:
        raise DomainError("validation_error", str(error)) from None


def refused(error: Exception) -> DomainError:
    message = str(error)
    if isinstance(error, Conflict):
        busy = ("The Context writer is busy; retry the same supervised edit shortly" if writer_busy(error) else
                "Another Context job is pending; retry the same supervised edit after it has completed"
                if "Complete, retry, or discard the pending event" in message else None)
        if busy:
            return DomainError("busy", busy, retryable=True)
        if message.startswith("Stale expected revision"):
            message += ". Read the Context again and submit a newly reviewed plan; an edit is never rebased"
        return DomainError("conflict", message)
    if isinstance(error, ContextError) and not isinstance(error, PropagationError):
        return DomainError("validation_error", message)
    return DomainError("operation_unavailable", "The supervised edit could not be completed; retry the same edit"
                       if isinstance(error, PropagationError) else
                       "The Context cannot be reached now; retry the same supervised edit", retryable=True)


def needed_namespaces(targets: list[dict], admission: str | None) -> set:
    """A note without a subject also needs the Global namespace, which is None."""
    return namespaces(targets, admission) | {None for item in targets if item.get("unattached")}


def _checked_receipt(request, receipt):
    require(receipt.get("status") == "published" and receipt.get("event_id") == request.event_id
            and receipt.get("execution") == request.marker and receipt.get("model") is None,
            "The Context receipt is not this exact deterministic supervised edit", "invalid_result")
    return receipt


class SupervisedEdits:
    """The variant of ``context_edit`` that is published directly: ``prepare`` freezes the request in the plan, ``external``
    publishes it outside any write transaction, and ``apply`` returns what ``external`` kept."""

    def __init__(self, edits: GraphEdits):
        if not isinstance(edits, GraphEdits):
            raise TypeError("Supervised edits need the composed GraphEdits")
        self.edits, self.outcomes, self.guard = edits, {}, threading.Lock()

    @property
    def pipeline(self):
        pipeline = self.edits.ports.supervised_pipeline
        require(pipeline is not None, "Supervised Context edits are not composed on this installation",
                "operation_unavailable")
        return pipeline

    def _context(self, method, request, attribution, admission):
        """Call ``preview_supervised``, which changes nothing, or ``submit_supervised`` of the pipeline."""
        call = getattr(self.pipeline, method)
        try:
            return call(request.plan, content=request.document, submitted_by=attribution["principal_id"],
                        event_id=request.event_id, record_context={"scope": scope_of(admission), "provenance": {
                            "submitted_by": attribution["principal_id"], "attribution": attribution,
                            "operation": "context_edit", "variant": "supervised"}})
        except (ContextError, OSError) as error:
            raise refused(error) from error

    def _evaluate(self, uow, caller, request, attribution, admission, arguments):
        """The preview and the targets, once the caller's authority holds. An event that is already published is only
        reported, so it needs no authority over its targets and has None for them."""
        authority, preview = self.edits.authority, self._context("preview_supervised", request, attribution, admission)
        if preview["status"] == "published":
            authority.check(uow, caller, {admission}, arguments)
            return preview, None
        snapshot, targets = self.edits._evidence(uow, request.plan, admission, targets_of)
        authority.check_personal(uow, caller, snapshot, request.plan)
        authority.check(uow, caller, needed_namespaces(targets, admission), arguments)
        return preview, targets

    @staticmethod
    def _bound(request, source_bytes):
        """What a prepared plan holds of its request; its arguments must give the same again."""
        return {"kind": RESOURCE, "event_id": request.event_id, "preview_only": request.preview_only,
                "expected_revision": request.plan["expected_revision"],
                **pick(request.marker, "plan_digest", "document_digest"), "document_bytes": len(request.document),
                "source_bytes": source_bytes}

    def prepare(self, ctx, arguments, options, uow, clock):
        edits, admission = self.edits, ctx.project_id
        edits._actor(ctx)
        require_variant(arguments)
        request = build_request(arguments, edits.ports.source_bytes)
        caller, attribution = edits.application_context(ctx, uow), edits.attribution(ctx, uow, admission)
        _, targets = self._evaluate(uow, caller, request, attribution, admission, arguments)
        require(targets is None or request.event_id not in binding.taken_event_ids(uow),
                "This event_id is reserved by a queued Context edit; choose another five-character ID", "conflict")
        value = plain({**self._bound(request, edits.ports.source_bytes), "project_id": admission,
                       "attribution": attribution, "targets": targets})
        builder = PlanBuilder(ctx, "context_edit", arguments, "Supervised Context Edit", clock=clock,
                              namespace=namespace_name(admission), affected_scope=scope_of(admission))
        builder.resources.append(PreviewResource(RESOURCE, canonical_hash(value), f"Supervised Context edit {request.event_id}"))
        builder.effects.append(
            "Previews this exact supervised edit; no Context file, event or question is changed." if request.preview_only else
            "Publishes exactly this reviewed plan and document directly, with no model, as one new immutable Context event if your "
            "current authority and the published base still hold. An identical already published event is only reported.")
        plan = builder.build()
        return replace(plan, preview={**plain(plan.preview), "context_supervised": value})

    def _prepared(self, plan):
        """The request, derived from the plan's own arguments, and the bound value, which must match it."""
        preview = plain(plan.preview)
        value = preview.get("context_supervised")
        hashes = [item["resource_id"] for item in preview.get("resources", ()) if item.get("resource_type") == RESOURCE]
        source_bytes, incomplete = self.edits.ports.source_bytes, "A prepared supervised edit must carry its complete bound request"
        require(isinstance(value, dict) and hashes == [canonical_hash(value)], incomplete, "invalid_plan")
        request = build_request(plan.arguments, source_bytes)
        bound = self._bound(request, source_bytes)
        require(set(value) == {*bound, "project_id", "attribution", "targets"}, incomplete, "invalid_plan")
        attribution, admission = value["attribution"], value["project_id"]
        require(pick(value, *bound) == bound and isinstance(attribution, dict)
                and pick(attribution, "principal_id", "operation", "project_id") == {
                    "principal_id": plan.principal_id, "operation": "context_edit", "project_id": admission}
                and plan.target_namespace == namespace_name(admission) and isinstance(value["targets"], (list, type(None))),
                "The prepared supervised edit no longer matches its arguments", "invalid_plan")
        return request, value

    def external(self, ctx, plan) -> None:
        edits = self.edits
        edits._actor(ctx)
        request, value = self._prepared(plan)
        attribution, admission = value["attribution"], value["project_id"]
        with edits.authority.application.database.read() as uow:
            require(edits.attribution(ctx, uow, admission) == attribution,
                    "The caller's registration changed since this edit was prepared; prepare it again", "revision_conflict")
            caller = edits.authority.caller(uow, attribution, admission)
            outcome, targets = self._evaluate(uow, caller, request, attribution, admission, plain(plan.arguments))
            require(targets is None or targets == value["targets"] and request.event_id not in binding.taken_event_ids(uow),
                    "The records this edit changes were re-owned, re-linked or removed since preparation; prepare it again",
                    "revision_conflict")
        if not request.preview_only:
            receipt = self._context("submit_supervised", request, attribution, admission)
            outcome = _checked_receipt(request, pick(receipt, *_RECEIPT))
        with self.guard:
            while len(self.outcomes) >= OUTCOMES_KEPT:
                del self.outcomes[next(iter(self.outcomes))]
            self.outcomes[plan.payload_hash] = outcome

    def apply(self, ctx, plan, uow) -> dict:
        self.edits._actor(ctx)
        request, value = self._prepared(plan)
        attribution = value["attribution"]
        require((attribution["principal_id"], attribution["principal_kind"], attribution.get("delegation"), value["project_id"])
                == (ctx.principal_id, ctx.principal_kind, None, ctx.project_id),
                "A prepared supervised edit belongs to the caller and scope that prepared it", "forbidden")
        with self.guard:
            outcome = self.outcomes.pop(plan.payload_hash, None)
        require(outcome is not None, "The supervised edit was not executed; retry the same edit", "operation_unavailable",
                retryable=True)
        if not request.preview_only:
            return _checked_receipt(request, outcome)
        require(outcome.get("event_id") == request.event_id
                and pick(outcome, "plan_digest", "document_digest") == pick(request.marker, "plan_digest", "document_digest"),
                "The Context preview is not this exact supervised edit", "invalid_result")
        return outcome
