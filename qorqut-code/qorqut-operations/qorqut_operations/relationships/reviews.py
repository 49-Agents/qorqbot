"""The decisions about related context that everybody who works on an item shares. Reading an edge or its source decides nothing."""

from __future__ import annotations

from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import PAGE, UUID, PlanBuilder, apply_records, page, ref, require_revision, rows, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, new_id, plain
from qorqut_operations.items import UNAVAILABLE, item_revision
from .edges import endpoints, related_rows

EXPLANATION = {"type": "string", "minLength": 1, "maxLength": 4000}
# The versions that the reviewer saw.
OBSERVED = {"relationship_id": UUID, "relationship_revision": {"type": "integer", "minimum": 1},
            "review_revision": {"type": "integer", "minimum": 0}, "source_token": {"type": "string", "minLength": 1, "maxLength": 100}}
REVIEW_TABLES = {"context_reviews", "context_review_states"}


def available(read, *arguments):
    """What ``read`` returns, or None for an item that the caller cannot have."""
    try:
        return read(*arguments)
    except DomainError as error:
        if error.code not in UNAVAILABLE:
            raise


class ContextReviews:
    def __init__(self, relationships):
        self.relationships, self.items = relationships, relationships.items
        self.application = self.items.application

    @property
    def edits(self):
        return self.relationships.ports.review_edits

    def descriptors(self):
        item, flag = {"item": self.items.item_schema}, {"type": "boolean"}

        def read(name, properties, *required):
            return OperationDescriptor(name, schema({**PAGE, **item, **properties}, ("item", *required)), effect_kind="read",
                                       supports_signoff=False, read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow),
                                       description=instruction_text("reviews-read-shared-pending-context-or-immutable-review-decisions"))

        def write(name, properties, required, description, reopen):
            return OperationDescriptor(name, schema({**item, **properties}, ("item", *required)), description=description,
                                       prepare=lambda ctx, args, options, uow: self.prepare(ctx, args, options, uow, reopen),
                                       apply=self.apply, validate_targets=self.validate_prepared)

        decision = {**OBSERVED, "result": {"enum": ["incorporated", "no_change"]}, "explanation": EXPLANATION}
        edit = {"operation": {"enum": [*self.edits]}, "arguments": {"type": "object"}}
        return (
            read("context_reviews_list", {"include_reviewed": flag, "include_archived": flag}),
            read("context_reviews_history", {"relationship_id": UUID}, "relationship_id"),
            write("context_review", {"items": {"type": "array", "items": schema(decision, decision), "minItems": 1, "maxItems": 50},
                                     "edit": schema(edit, edit)}, ("items",),
                  instruction_text("reviews-explicitly-incorporate-related-context-or-explain-why-no"), False),
            write("context_review_reopen", {**OBSERVED, "explanation": EXPLANATION}, (*OBSERVED, "explanation"),
                  instruction_text("reviews-reopen-this-item-s-shared-review-of-a"), True))

    @staticmethod
    def state_key(item, edge):
        return {"relationship_id": edge["id"], "item_type": item["type"], "item_id": item["id"]}

    @staticmethod
    def other(item, edge):
        ends = endpoints(edge)
        if item not in ends:
            raise DomainError("not_found", "Relationship does not involve this context item")
        return ends[1] if ends[0] == item else ends[0]

    @staticmethod
    def attribution(uow, review):
        if not review:
            return None
        actor = uow.repository("principals").get(review["actor_id"]) or {"display_name": "Unknown", "kind": "unknown"}
        return {**review, "actor": {"id": review["actor_id"], "name": actor["display_name"], "kind": actor["kind"]}}

    def status(self, ctx, item, edge, uow):
        source = self.other(item, edge)
        state = uow.repository("context_review_states", project_id=ctx.project_id).get(self.state_key(item, edge))
        latest = state and uow.repository("context_reviews", project_id=ctx.project_id).get(state["review_id"], required=True)
        value = {"id": edge["id"], "relationship_id": edge["id"], "relationship_revision": edge["revision"],
                 "review_revision": state["revision"] if state else 0, "item": item, "source": source, "source_token": None,
                 "available": False, "pending": True, "latest_review": None,
                 **{name: edge[name] for name in ("role", "context", "created_at", "updated_at")},
                 "direction": "outgoing" if endpoints(edge)[0] == item else "incoming"}
        shown = available(self.items.resolve, ctx, source, uow)
        if shown is None:
            return value
        value["source_item"], token = shown, available(self.items.fingerprint, ctx, source, uow)
        if token is None:
            return value
        settled = latest and latest["result"] != "pending" and (
            (latest["source_token"], latest["relationship_revision"]) == (token, edge["revision"]))
        return {**value, "source_token": token, "available": True, "latest_review": self.attribution(uow, latest), "pending": not settled}

    def read(self, operation, ctx, args, uow):
        history, item = operation == "context_reviews_history", args["item"]
        resolved, found = self.items.resolve(ctx, item, uow, allow_busy=history), []
        if history:
            found = rows(uow, "context_reviews", ctx.project_id, where="item_type=? AND item_id=? AND relationship_id=?",
                         parameters=(resolved["type"], resolved["id"], args["relationship_id"]))
            for review in found:
                self.items.resolve(ctx, {"type": review["source_type"], "id": review["source_id"]}, uow, allow_busy=True)
            selected, cursor = page(found, args, ctx.project_id, operation)
            return {"reviews": [self.attribution(uow, review) for review in selected], "next_cursor": cursor}
        edges = {edge["id"]: edge for end in ("source", "target") for edge in related_rows(uow, ctx.project_id, **{end: item})}
        for edge in edges.values():
            status = self.status(ctx, item, edge, uow)
            archived = status.get("source_item", {}).get("archived") and not args.get("include_archived")
            if not archived and (status["pending"] or args.get("include_reviewed")):
                found.append(status)
        selected, cursor = page(found, args, ctx.project_id, operation)
        return {"items": selected, "next_cursor": cursor, "item_revision": resolved["revision"]}

    def nested_plan(self, ctx, args, options, uow):
        """The plan of the edit that comes with the decisions; None without one."""
        edit, item = args.get("edit"), args["item"]
        if not edit:
            return None
        spec, (table, _) = self.edits[edit["operation"]], self.items.resource(ctx, item, uow)
        if (edit["arguments"].get(spec.argument) != item["id"] or spec.resource_type not in (None, table)
                or spec.item_kind not in (None, item["type"])):
            raise DomainError("validation_error", "An atomic review edit must change the item being reviewed")
        registry = self.application.registry
        arguments = registry.bind_arguments(edit["operation"], edit["arguments"])
        return registry.get(edit["operation"]).prepare(ctx, arguments, options, uow)

    def prepare(self, ctx, args, options, uow, reopen=False):
        item, project_id = args["item"], ctx.project_id
        builder = PlanBuilder(ctx, "context_review_reopen" if reopen else "context_review", args, "Review related context",
                              clock=self.relationships.clock)
        self.items.resolve(ctx, item, uow, builder)
        require_revision({"revision": item_revision(self.items.resource(ctx, item, uow)[1])}, options.expected_revision)
        if nested := self.nested_plan(ctx, args, options, uow):
            for target in nested.expected_targets:
                if builder.targets.setdefault(target.resource, target) != target:
                    raise DomainError("invalid_plan", "Atomic review edits disagree on the current item")
            builder.changes += (replace(change, operation_name=change.operation_name or nested.operation_name) for change in nested.changes)
            builder.resources += nested.preview["resources"]
            builder.previews += nested.preview["changes"]
            builder.effects += nested.preview["effects"]
        decisions = [{**args, "result": "pending"}] if reopen else args["items"]
        if len({decision["relationship_id"] for decision in decisions}) < len(decisions):
            raise DomainError("validation_error", "Review each relationship once per batch")
        for decision in decisions:
            edge = uow.repository("relationships", project_id=project_id).get(decision["relationship_id"], required=True)
            require_revision(edge, decision["relationship_revision"], argument="relationship_revision")
            source = self.other(item, edge)
            token = self.items.fingerprint(ctx, source, uow, builder)
            if token != decision["source_token"]:
                raise DomainError("revision_conflict", "Related content changed; review the current source first")
            current = self.status(ctx, item, edge, uow)
            if current["review_revision"] != decision["review_revision"]:
                raise DomainError("revision_conflict", "Another participant changed this shared review")
            if reopen == current["pending"]:
                raise DomainError("conflict", "This context is already pending" if reopen
                                  else "This context was already reviewed; reopen it explicitly")
            if not decision["explanation"].strip():
                raise DomainError("validation_error", "Explain the review decision")
            builder.expect(ref("relationships", edge["id"], project_id), edge)
            identity, key = new_id(), self.state_key(item, edge)
            builder.record("context_reviews", identity, None, {
                "id": identity, **key, "source_type": source["type"], "source_id": source["id"], "source_token": token,
                "relationship_revision": edge["revision"], "result": decision["result"], "explanation": decision["explanation"],
                "actor_id": ctx.principal_id, "prepared_at": builder.at}, action="append_context_review")
            state = uow.repository("context_review_states", project_id=project_id).get(key)
            builder.record("context_review_states", key, state, {"review_id": identity} if state else {
                **key, "review_id": identity, "created_at": builder.at, "updated_at": builder.at})
        return builder.build()

    def validate_prepared(self, ctx, plan, uow):
        for change in plan.changes:
            review = change.values
            if change.resource.resource_type == "context_reviews" and review["source_token"] != self.items.fingerprint(
                    ctx, {"type": review["source_type"], "id": review["source_id"]}, uow):
                raise DomainError("revision_conflict", "Related source changed before review was applied")
        if edit := plan.arguments.get("edit"):
            if validate := self.application.registry.get(edit["operation"]).validate_targets:
                validate(ctx, replace(plan, operation_name=edit["operation"], arguments=edit["arguments"], changes=tuple(
                    change for change in plan.changes if change.resource.resource_type not in REVIEW_TABLES)), uow)

    def apply(self, ctx, plan, uow):
        edit = plan.arguments.get("edit")
        if edit and self.edits[edit["operation"]].apply_through_domain:
            self.application.registry.get(edit["operation"]).apply(
                ctx, replace(plan, operation_name=edit["operation"], arguments=edit["arguments"]), uow)
        else:
            apply_records(ctx, plan, uow)
        return {"item": self.items.resolve(ctx, plain(plan.arguments["item"]), uow, allow_busy=True), "review_ids": [
            change.resource.resource_id for change in plan.changes if change.resource.resource_type == "context_reviews"]}
