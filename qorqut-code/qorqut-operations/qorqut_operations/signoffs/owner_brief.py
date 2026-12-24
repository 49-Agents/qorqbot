"""A portable reading guide for the owner; a Signoff input, never an executable effect."""
import json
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
BRIEF_LIMIT = 20_000
TASK = {**SOURCE, "properties": {**SOURCE["properties"], "type": {"const": "task"}}}
LAYERS = {"operations": "Operations", "context": "Context"}
SOURCE_ITEM = schema({"layer": {"enum": list(LAYERS)},
                      "label": {**TEXT, "maxLength": 150}, "reference": {**TEXT, "maxLength": 500},
                      "location": {**TEXT, "maxLength": 240}, "purpose": {**TEXT, "maxLength": 400},
                      "status": {"enum": ["inspected", "located_only"]},
                      "excerpt": {**TEXT, "maxLength": 4800},
                      "access": {"enum": ["excerpt_in_brief", "owner_must_attach", "recipient_can_open", "unverified"]}},
                     ("label", "reference", "location", "purpose", "status"))
ARGS = schema({
    "scope": {"enum": ["project", "global"]}, "source": TASK,
    "request_key": {**TEXT, "maxLength": 160}, "kind": {"enum": ["research", "spec", "general"]},
    "title": {**TEXT, "maxLength": 150}, "prompt": {**TEXT, "maxLength": 6000},
    "owner_ask": {**TEXT, "maxLength": 1500}, "summary": {**TEXT, "maxLength": 3000},
    "sources": {"type": "array", "maxItems": 48, "items": SOURCE_ITEM},
    "missing_sources": {"type": "array", "maxItems": 12, "items": {**TEXT, "maxLength": 240}},
}, ("source", "request_key", "kind", "title", "owner_ask", "summary", "prompt", "sources", "missing_sources"))


def _task_pointer(source):
    # Older Task IDs can look like ordinary words. Give the reader the actual
    # lookup, including its scope, even if the card's source link is later removed.
    lookup = {"task_id": source["id"], "response_detail": "full"}
    if source.get("project_id"):
        lookup["project_id"] = source["project_id"]
    else:
        lookup["scope"] = "global"
    arguments = json.dumps(lookup, ensure_ascii=False).replace("`", "\\u0060")
    return f"Source Task · `tasks_get` `{arguments}`"


def form_for(args, *, legacy=False, previous_text=None):
    if not args["sources"] and not args["missing_sources"]:
        raise DomainError("validation_error", "List the source references or explicitly name the missing evidence.")
    noun = {"research": "Research brief", "spec": "Spec brief", "general": "General brief"}[args["kind"]]
    title = noun + ": " + args["title"].strip()
    prompt = args["prompt"].strip()
    sources = args["sources"]
    gaps = [s.strip() for s in args["missing_sources"]]
    if legacy:
        # Keep historical retries byte-identical, even without layer metadata.
        lines = ["## Owner request", args["owner_ask"].strip(), "", "## Factual summary", args["summary"].strip(),
                 "", "## Handoff prompt", prompt, "", "## Raw sources and reading guide"]
        if not sources:
            lines.append("None available.")
    else:
        lines = ["## Owner's request", args["owner_ask"].strip(), "", "## Background and developments"]
        summary_at = len(lines)
        lines.extend([args["summary"].strip(), "", "## Where to start", prompt])
        if any(s.get("layer") not in LAYERS for s in sources):
            raise DomainError("validation_error", "Give each pointer a layer: operations or context.")
        sources = [s for layer in LAYERS for s in sources if s["layer"] == layer]
        if not any(s["status"] == "inspected" for s in sources):
            lines.append("No original inspected. Check the originals before relying on this guide.")
        for layer, title_case in LAYERS.items():
            if not any(s["layer"] == layer for s in sources) and not any(
                    g.startswith(title_case + ":") and g.split(":", 1)[1].strip() for g in gaps):
                raise DomainError("validation_error", f"Add a {title_case} pointer or explain the gap in "
                                  f"missing_sources with '{title_case}: ' followed by the reason.")
    previous_layer = None
    for source in sources:
        if not legacy and source["layer"] != previous_layer:
            previous_layer = source["layer"]
            lines.extend(["", "## " + LAYERS[previous_layer]])
        access = source.get("access", "owner_must_attach")
        excerpt = source.get("excerpt")
        if excerpt and source["status"] != "inspected":
            raise DomainError("validation_error", "An uninspected source cannot carry a verified verbatim excerpt.")
        if access == "excerpt_in_brief" and not excerpt:
            raise DomainError("validation_error", "Provide the exact excerpt or mark the original as needing attachment.")
        sharing = {"excerpt_in_brief": "Quoted below; attach the original if more context is needed.",
                   "owner_must_attach": "Owner must include the original before handing off.",
                   "recipient_can_open": "Recipient can open this reference.",
                   "unverified": "Reader access unconfirmed. Try the cited source."}[access]
        if legacy:
            lines += [f"- {source['label']} ({source['status']}): {source['reference']}",
                      f"  Read: {source['location']}. Why: {source['purpose']}", f"  Access: {sharing}"]
        else:
            status = "Inspected" if source["status"] == "inspected" else "Located only"
            lines.extend(["", f"### {source['label']}", source["purpose"], "",
                          f"- {source['reference']} · {source['location']}", f"- {status}. {sharing}"])
        if excerpt:
            # Use a fence longer than any run of backticks in the supplied text. Preserve the excerpt verbatim.
            fence = "`" * max(3, max((len(s) + 1 for s in re.findall(r"`+", excerpt)), default=0))
            lines.extend(["  Verbatim source:", fence, excerpt, fence])
    if legacy:
        lines.extend(["", "Missing sources:"] + ([s.strip() for s in args["missing_sources"]] or ["None identified."]))
    elif gaps:
        lines.extend(["", "## Gaps and access limits", *("- " + gap for gap in gaps)])
    # A retry of a layered brief written before Task pointers must still match
    # its exact stored text, including a guide already at the character limit.
    if not legacy and (previous_text is None or previous_text != "\n".join(lines)):
        lines[summary_at:summary_at] = [_task_pointer(args["source"]), ""]
    explanation = "\n".join(lines)
    if len(explanation) > BRIEF_LIMIT:
        raise DomainError("validation_error", f"The rendered brief is {len(explanation)} characters "
                          f"(limit {BRIEF_LIMIT}). Link a verified companion index for the full list.")
    return {"kind": "request", "title": title, "explanation": explanation, "selection_mode": "none",
            "selection_required": False, "choices": [], "notes_required": True, "response_policy": "owner_only"}


class OwnerBrief:
    def __init__(self, inputs):
        self.inputs, self.service = inputs, inputs.service

    def descriptor(self):
        return OperationDescriptor(NAME, ARGS, supports_signoff=False, scope_kinds=frozenset({"project", "global"}),
            global_capability="read_global_context", resolve_namespace=self.inputs.create_namespace,
            complete_references=References(Ref(("source",), kind="task")), locate_scope=self.inputs.locate_source,
            description="Ordubashy only: use owner-brief for work handoffs requested in chat, Tasks or review replies. "
                        "Give a reading order and source pointers with layer operations or context. For a missing "
                        "layer explain why in missing_sources prefixed Operations: or Context:. Reader access is "
                        "separate from author inspection; mark unconfirmed access as unverified. "
                        f"Up to {BRIEF_LIMIT} rendered characters. No dispatch or execution.",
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
        # Use named Task identity, not title or body. All states count: an answered brief must not be reissued.
        key = "brief:" + canonical_hash([args["source"]["id"], args["request_key"]])
        row = decode_row(uow.connection.execute(
            "SELECT * FROM signoffs WHERE proposer_principal_id=? AND request_key=? "
            "ORDER BY created_at DESC LIMIT 1", (ctx.principal_id, key)).fetchone())
        if row and row["review_project_id"] != ctx.project_id:
            raise DomainError("request_conflict", "A brief already exists for this Task and key in its previous scope.")
        previous = row["preview_json"].get("input") if row else None
        legacy = bool(previous and previous.get("explanation", "").startswith("## Owner request\n"))
        form = form_for(args, legacy=legacy, previous_text=previous.get("explanation") if previous else None)
        if row and (row["operation_name"] != NAME or previous != form):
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
