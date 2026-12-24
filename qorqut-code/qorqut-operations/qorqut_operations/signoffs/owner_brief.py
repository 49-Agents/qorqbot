"""A portable research/spec brief for the owner; a Signoff input, never an executable effect."""
import re
from dataclasses import replace

from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.records.references import Ref, References
from qorqut_operations.storage.repositories import decode_row

from .questions import TEXT
from .sources import SOURCE

NAME = "brief_submit"
TASK = {**SOURCE, "properties": {**SOURCE["properties"], "type": {"const": "task"}}}
SOURCE_ITEM = schema({"label": {**TEXT, "maxLength": 150}, "reference": {**TEXT, "maxLength": 500},
                      "location": {**TEXT, "maxLength": 240}, "purpose": {**TEXT, "maxLength": 400},
                      "status": {"enum": ["inspected", "located_only"]},
                      "excerpt": {**TEXT, "maxLength": 4800},
                      "access": {"enum": ["excerpt_in_brief", "owner_must_attach", "recipient_can_open"]}},
                     ("label", "reference", "location", "purpose", "status"))
ARGS = schema({
    "scope": {"enum": ["project", "global"]}, "source": TASK,
    "request_key": {**TEXT, "maxLength": 160}, "kind": {"enum": ["research", "spec", "general"]},
    "title": {**TEXT, "maxLength": 150}, "prompt": {**TEXT, "maxLength": 6000},
    "owner_ask": {**TEXT, "maxLength": 1500}, "summary": {**TEXT, "maxLength": 3000},
    "sources": {"type": "array", "maxItems": 12, "items": SOURCE_ITEM},
    "missing_sources": {"type": "array", "maxItems": 12, "items": {**TEXT, "maxLength": 240}},
}, ("source", "request_key", "kind", "title", "owner_ask", "summary", "prompt", "sources", "missing_sources"))


def form_for(args):
    if not args["sources"] and not args["missing_sources"]:
        raise DomainError("validation_error", "List the source references or explicitly name the missing evidence.")
    noun = {"research": "Research brief", "spec": "Spec brief", "general": "General brief"}[args["kind"]]
    title = noun + ": " + args["title"].strip()
    lines = ["## Owner request", args["owner_ask"].strip(), "", "## Factual summary", args["summary"].strip(),
             "", "## Handoff prompt", args["prompt"].strip(), "", "## Raw sources and reading guide"]
    if not args["sources"]:
        lines.append("None available.")
    for source in args["sources"]:
        access = source.get("access", "owner_must_attach")
        excerpt = source.get("excerpt")
        if excerpt and source["status"] != "inspected":
            raise DomainError("validation_error", "An uninspected source cannot carry a verified verbatim excerpt.")
        if access == "excerpt_in_brief" and not excerpt:
            raise DomainError("validation_error", "Provide the exact excerpt or mark the original as needing attachment.")
        sharing = {"excerpt_in_brief": "Quoted below; attach the original if more context is needed.",
                   "owner_must_attach": "Owner must include the original before handing off.",
                   "recipient_can_open": "Recipient can open this reference."}[access]
        lines += [f"- {source['label']} ({source['status']}): {source['reference']}",
                  f"  Read: {source['location']}. Why: {source['purpose']}", f"  Access: {sharing}"]
        if excerpt:
            # Use a fence longer than any run of backticks in the supplied text. Preserve the excerpt verbatim.
            fence = "`" * max(3, max((len(s) + 1 for s in re.findall(r"`+", excerpt)), default=0))
            lines.extend(["  Verbatim source:", fence, excerpt, fence])
    lines.extend(["", "Missing sources:"] + ([s.strip() for s in args["missing_sources"]] or ["None identified."]))
    explanation = "\n".join(lines)
    if len(explanation) > 8000:
        raise DomainError("validation_error", "The combined portable brief exceeds 8000 characters; link the evidence.")
    return {"kind": "request", "title": title, "explanation": explanation, "selection_mode": "none",
            "selection_required": False, "choices": [], "notes_required": True, "response_policy": "owner_only"}


class OwnerBrief:
    def __init__(self, inputs):
        self.inputs, self.service = inputs, inputs.service

    def descriptor(self):
        return OperationDescriptor(NAME, ARGS, supports_signoff=False, scope_kinds=frozenset({"project", "global"}),
            global_capability="read_global_context", resolve_namespace=self.inputs.create_namespace,
            complete_references=References(Ref(("source",), kind="task")), locate_scope=self.inputs.locate_source,
            description="Ordubashy only: submit a portable research, specification, or general brief as an owner-only input "
                        "Signoff linked to the original Task. No dispatch or execution. Use the owner-brief skill.",
            prepare=self.prepare, apply=self.apply, replay_validator=self.validate_replay)

    def caller(self, ctx, args, uow):
        if args.get("scope") == "global":
            ctx = replace(ctx, project_id=None, review_project_id=None)
        ctx = self.service._context(ctx, uow)
        if (ctx.delegation_assignment_id is not None or ctx.principal_kind != "agent"
                or not is_coordinator(uow.connection, ctx.principal_id)):
            raise DomainError("forbidden", "Only the configured Ordubashy may submit a handoff brief.")
        self.service.sources.check_source(ctx, args["source"], uow)
        return ctx

    def validate_replay(self, ctx, args, result, uow):
        ctx = self.caller(ctx, args, uow)
        if result.data and result.data.get("signoff"):
            self.service._row(ctx, result.data["signoff"]["id"], uow)

    def prepare(self, ctx, args, options, uow):
        ctx = self.caller(ctx, args, uow)
        form = form_for(args)
        # Use named Task identity, not title or body. All states count: an answered brief must not be reissued.
        key = "brief:" + canonical_hash([args["source"]["id"], args["request_key"]])
        row = decode_row(uow.connection.execute(
            "SELECT * FROM signoffs WHERE proposer_principal_id=? AND request_key=? "
            "ORDER BY created_at DESC LIMIT 1", (ctx.principal_id, key)).fetchone())
        if row and row["review_project_id"] != ctx.project_id:
            raise DomainError("request_conflict", "A brief already exists for this Task and key in its previous scope.")
        if row and (row["operation_name"] != NAME or row["preview_json"].get("input") != form):
            raise DomainError("request_conflict", "The same handoff key already names a different brief.")
        scope = {"kind": "project", "project_id": ctx.project_id} if ctx.project_id else {"kind": "global"}
        plan = PlanBuilder(ctx, NAME, args, "Submit an owner-only brief",
                           namespace="project:" + ctx.project_id if ctx.project_id else "global", affected_scope=scope)
        if row:
            plan.record("signoffs", row["id"], row, {}, action="brief_replay")
        else:
            from .inputs import normalize_attention
            plan.record("signoffs", new_id(), None, {"form": form, "request_key": key,
                        "attention": normalize_attention({"notify": True})}, action="input_create")
        return plan.build()

    def apply(self, ctx, plan, uow):
        ctx = self.caller(ctx, plain(plan.arguments), uow)
        change = plan.changes[0]
        if change.action == "brief_replay":
            # Do not reopen, renew notifications or resurrect a source link the owner has removed.
            row = self.service._row(ctx, change.resource.resource_id, uow)
            return {"signoff": self.service._dto(row, uow, ctx=ctx), "replayed": True}
        return self.inputs.apply(ctx, plan, uow)
