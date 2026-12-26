from __future__ import annotations

import json

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, TEXT, PlanBuilder, apply_records, schema
from qorqut_operations.application.registry import CatalogEntry

from ..graph_edits import personal_edit, supervised_edit
from ..graph_edits.graph_edit import namespace_name
from ..queue.queue import decode, require, scope_of

PERSONAL = personal_edit.NAME
_OWNER = frozenset({"dashboard", "worker"})
ENTRIES = (
    *(CatalogEntry(name, False, "read", _OWNER, True) for name in ("context_filings", "context_upload_map")),
    *(CatalogEntry(name, False, "compound", _OWNER | {"mcp"}) for name in ("context_instruct", "context_edit")),
    # Not for the dashboard: only the configured Ordubashy maintains the owner's record.
    CatalogEntry(PERSONAL, False, "compound", frozenset({"mcp", "worker"}), proof=True))
_DESCRIPTIONS = {
    "context_filings": "source-operations-owner-view-recent-context-filings-or-every",
    "context_upload_map": "source-operations-owner-view-the-source-to-publication-chain",
    "context_instruct": "source-operations-focused-attributed-correction-to-context-you-are",
    "context_edit": "source-operations-explicit-typed-edit-of-the-published-context",
    PERSONAL: "source-operations-add-correct-or-remove-facts-in-the-owner"}
_UPLOAD = "AND v.source_kind='document' AND v.source_id=?"


class ContextSourceOperations:
    """``filing`` or ``graph_edits`` None registers their operations but refuses them. A role in ``instruct_roles`` still
    needs the ordinary permission."""

    def __init__(self, *, filing, clock, graph_edits, instruct_roles):
        self.filing, self.clock, self.graph_edits = filing, clock, graph_edits
        self.instruct_roles = frozenset(instruct_roles)
        self.supervised = graph_edits and supervised_edit.SupervisedEdits(graph_edits)
        self.personal = graph_edits and personal_edit.PersonalEdits(graph_edits)

    @staticmethod
    def _composed(part, noun="Graph edits are"):
        require(part is not None, f"{noun} not composed on this installation", "operation_unavailable")
        return part

    def require_filing(self):
        return self._composed(self.filing, "Context filing is")

    def register(self, registry):
        bodies = {
            "context_filings": {"input_schema": schema({
                "upload_id": IDENTITY, "limit": {"type": "integer", "minimum": 1, "maximum": 100}})},
            "context_upload_map": {"input_schema": schema({"upload_id": IDENTITY}, ("upload_id",))},
            "context_instruct": {
                "input_schema": schema({
                    "text": {"type": "string", "minLength": 1, "maxLength": 20000},
                    "people": {"type": "array", "items": TEXT, "maxItems": 20}, "rationale": TEXT}, ("text",)),
                "owner_session": True, "prepare": self.prepare, "apply": self.apply},
            "context_edit": {
                "input_schema": supervised_edit.INPUT, "output_schema": supervised_edit.OUTPUT,
                "prepare": self.prepare_edit, "external": self.external_edit, "apply": self.apply_edit},
            PERSONAL: {"input_schema": personal_edit.INPUT, "output_schema": personal_edit.OUTPUT,
                       "prepare": self.prepare_personal, "apply": self.apply_personal}}
        for entry in ENTRIES:
            if entry.effect_kind == "read":
                bodies[entry.name]["read"] = lambda ctx, args, options, uow, name=entry.name: self.read(name, ctx, args, uow)
            registry.register(OperationDescriptor(
                entry.name, **bodies[entry.name], effect_kind=entry.effect_kind, supports_signoff=False,
                exposure=set(entry.exposure), owner_only=entry.owner_only,
                description=instruction_text(_DESCRIPTIONS[entry.name]), scope_kinds={"project", "global"},
                global_capability="read_global_context",
                resolve_namespace=lambda ctx, args: namespace_name(ctx.project_id or None)))
        return self

    def read(self, operation, ctx, args, uow):
        require(operation in ("context_filings", "context_upload_map"), "Context operation is not implemented",
                "operation_unavailable")
        require(ctx.principal_kind == "human", "Filing facts are an owner view", "forbidden")
        if operation == "context_filings":
            return self.filings(ctx, uow, upload_id=args.get("upload_id"), limit=args.get("limit", 20))
        return self.upload_map(ctx, uow, args["upload_id"])

    def _facts(self, uow, ctx, where, parameters, limit):
        """The filings of the selected scope, newest first."""
        rows = uow.connection.execute(
            "SELECT v.*, f.id AS filing_id, f.request_id, f.job_id, f.program_id, f.program_version, i.id AS input_id, "
            "i.sequence, i.state, i.attempt, i.created_at AS queued_at, i.error_json, i.context_event_id, "
            "j.state AS job_state, c.id AS receipt_id, c.outcome, c.published_commit, c.state AS receipt_state, "
            "c.application_json FROM context_filings f JOIN context_source_versions v ON v.id = f.source_version_id "
            "JOIN context_inputs i ON i.id = f.input_id LEFT JOIN jobs j ON j.id = f.job_id "
            f"LEFT JOIN context_completions c ON c.filing_id = f.id WHERE f.project_id IS ? {where} "
            "ORDER BY i.sequence DESC LIMIT ?", (ctx.project_id, *parameters, limit)).fetchall()
        return [{
            "filing_id": row["filing_id"], "request_id": row["request_id"],
            "source": {"kind": row["source_kind"], "id": row["source_id"], "revision": row["source_revision"],
                       "operation": row["operation"], "path": row["source_path"], "digest": row["source_digest"]},
            "job": {"id": row["job_id"], "program": row["program_id"], "version": row["program_version"],
                    "state": row["job_state"]},
            "input": {"id": row["input_id"], **{name: row[name] for name in ("sequence", "state", "attempt", "queued_at")},
                      "error": decode(row["error_json"] or None)},
            "attempts": [{**{name: item[name] for name in ("attempt", "context_event_id", "cause", "started_at", "outcome",
                                                           "finished_at")}, "error": decode(item["error_json"] or None)}
                         for item in uow.connection.execute(
                             "SELECT * FROM context_input_attempts WHERE input_id=? ORDER BY attempt", (row["input_id"],))],
            "publication": {name: row[name] for name in ("context_event_id", "published_commit")}
            if row["outcome"] == "published" else None,
            "completion": row["receipt_id"] and {
                "receipt_id": row["receipt_id"], "outcome": row["outcome"], "state": row["receipt_state"],
                "application": decode(row["application_json"] or None)}} for row in rows]

    def filings(self, ctx, uow, *, upload_id, limit):
        """Recent filings, or every version of one upload."""
        return {"filings": self._facts(uow, ctx, *((_UPLOAD, (upload_id,)) if upload_id else ("", ())), limit)}

    def upload_map(self, ctx, uow, upload_id):
        """The versions of one upload, oldest first, and what was published of them."""
        versions = self._facts(uow, ctx, _UPLOAD, (upload_id,), 100)[::-1]
        require(versions, "No Context filing is recorded for this upload", "not_found")
        return {"upload_id": upload_id, "versions": versions, "published": [
            {**item["publication"], "source_revision": item["source"]["revision"]} for item in versions if item["publication"]]}

    def prepare(self, ctx, args, options, uow):
        if ctx.principal_kind == "agent":
            require(getattr(ctx.role_artifact_ref, "id", None) in self.instruct_roles,
                    "This role cannot issue context corrections", "forbidden")
        else:
            require(ctx.principal_kind == "human",
                    "Only an owner or an authorized context role may instruct the context base", "forbidden")
            owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
            require(owner and owner[0] == ctx.principal_id,
                    "Only the installation owner may issue human context instructions", "forbidden")
        project_id = ctx.project_id or None
        builder = PlanBuilder(ctx, "context_instruct", args, "Context Instruct", clock=self.clock,
                              namespace=namespace_name(project_id), affected_scope=scope_of(project_id))
        self.require_filing().admit_instruction(builder, uow, args, self.attribution(ctx, uow))
        builder.effects.append("Files an attributed, focused context correction; it does not launch tasks or approve external actions.")
        return builder.build()

    @staticmethod
    def attribution(ctx, uow):
        """Who instructed, as registered now and whatever the text says."""
        identity = ctx.initiated_by_principal_id or ctx.principal_id
        row = uow.connection.execute(
            "SELECT p.kind, p.display_name, a.profile_json FROM principals p LEFT JOIN agent_profiles a "
            "ON a.agent_id = p.id AND p.kind = 'agent' WHERE p.id=?", (identity,)).fetchone()
        kind, name, profile = row or ("unknown", None, None)
        return {"principal_id": identity, "principal_kind": kind, "display_name": name,
                "role_id": (json.loads(profile or "{}").get("role") or {}).get("id")}

    def apply(self, ctx, plan, uow):
        records = [record for record in apply_records(ctx, plan, uow) if isinstance(record, dict)]
        job = next((record for record in records if {"kind", "state"} <= set(record)), None)
        filing = next((record for record in records if "source_version_id" in record), None)
        return {"job": job and {name: job[name] for name in ("id", "kind", "state")},
                "filing": filing and {"filing_id": filing["id"], "input_id": filing["input_id"]}}

    def require_edits(self):
        return self._composed(self.graph_edits)

    def require_supervised(self):
        return self._composed(self.supervised, "Supervised Context edits are")

    def require_personal(self):
        return self._composed(self.personal)

    def prepare_personal(self, ctx, args, options, uow):
        return self.require_personal().prepare(ctx, args, options, uow, self.clock)

    def apply_personal(self, ctx, plan, uow):
        return self.require_personal().apply(ctx, plan, uow)

    def _edits(self, arguments):
        return self.require_supervised() if supervised_edit.is_supervised(arguments) else self.require_edits()

    def prepare_edit(self, ctx, args, options, uow):
        supervised_edit.require_variant(args)
        return self._edits(args).prepare(ctx, args, options, uow, self.clock)

    def external_edit(self, ctx, plan):
        if supervised_edit.is_supervised(plan.arguments):
            self.require_supervised().external(ctx, plan)

    def apply_edit(self, ctx, plan, uow):
        return self._edits(plan.arguments).apply(ctx, plan, uow)
