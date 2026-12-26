from __future__ import annotations

from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import (PAGE, UUID, PlanBuilder, apply_records, page, require_revision, rows, schema,
                                                 utc_clock)
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, OperationResult, new_id, plain
from qorqut_operations.items import UNAVAILABLE, ItemResolver
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup
from qorqut_operations.storage.assembly import require
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from qorqut_operations.tasks.relocation import proven_journey
from qorqut_operations.tasks.scope import task_context, task_namespace
from .edges import edge_values, endpoints, related_rows
from .ports import ROLE, RelationshipPorts
from .relocation import current_place
from .reviews import ContextReviews, available

# These also work in Global; every other operation here belongs to a project.
SCOPED_READS = ("relationship_roles_list", "relationships_list", "relationships_get", "context_items_list", "context_items_get")
SCOPED_WRITES = ("relationships_create", "relationships_update", "relationships_remove")
GLOBAL_NOTE = (" With scope=global it works in the Global namespace (owner and authorized global agents only); both endpoints and "
               "the link stay in that one namespace.")
RELATIONSHIP_ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in (*SCOPED_READS, "context_navigation_get", "context_graph_get",
                                                     "context_reviews_list", "context_reviews_history")),
    *(CatalogEntry(name, True, "records", proof=True) for name in (*SCOPED_WRITES, "context_items_archive", "materials_update")),
    *(CatalogEntry(name, True, "records") for name in ("context_review", "context_review_reopen")))
_HERE = object()  # the ``origin`` of an edge that belongs to the selected scope


def _key(item):
    return item["type"], item["id"]


class RelationshipOperations:
    def __init__(self, items: ItemResolver, ports: RelationshipPorts, *, clock=utc_clock):
        require(isinstance(items, ItemResolver), "Relationships need the frozen ItemResolver built by trusted assembly code")
        require(isinstance(ports, RelationshipPorts), "Relationships need the RelationshipPorts built by trusted assembly code")
        require(callable(clock), "The relationship clock is a callable returning an aware timestamp")
        unknown = sorted({edit.item_kind for edit in ports.review_edits.values()} - {None, *items.kinds})
        require(not unknown, "Review edits name unregistered item kinds: " + ", ".join(unknown))
        self.items, self.ports, self.clock = items, ports, clock
        self.reviews = ContextReviews(self)

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("relationships", RELATIONSHIP_ENTRIES, self.descriptors())

    def descriptors(self):
        lookup = RecordLookup(Family("relationships", "relationship_id", "relationships_get", "Relationship",
                                     global_gate=lambda ctx, uow: task_context(ctx, {"scope": "global"}, uow)))

        def describe(name, properties, required, description, **fields):
            if name in SCOPED_READS + SCOPED_WRITES:
                properties, description = {"scope": {"enum": ["project", "global"]}, **properties}, description + GLOBAL_NOTE
                fields |= {"scope_kinds": frozenset({"project", "global"}), "global_capability": "read_global_context",
                           "resolve_namespace": task_namespace}
            if "relationship_id" in properties:
                fields["locate_scope"], description = lookup, description + LOCATED
            return OperationDescriptor(name, schema(properties, required), description=description, **fields)

        def read(name, properties, required, description):
            return describe(name, properties, required, description, effect_kind="read", supports_signoff=False,
                            read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow))

        def write(name, properties, required, description):
            return describe(name, properties, required, description, apply=self.apply, validate_targets=self.validate_prepared,
                            prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, options, uow))

        item, flag, materials, archive = self.items.item_schema, {"type": "boolean"}, self.ports.materials, self.ports.archive
        kind, edge, query = item["properties"]["type"], {"relationship_id": UUID}, {"type": "string", "maxLength": 500}
        fields = {"source": item, "target": item, "role": ROLE, "context": {"type": "string", "maxLength": 20000}}

        def changes(properties):
            return {"changes": {**schema(properties), "minProperties": 1}}

        return (
            read("relationship_roles_list", {}, (),
                 instruction_text("operations-list-preferred-relationship-roles-custom-snake-case-names")),
            read("relationships_list", {**PAGE, "source": item, "target": item, "source_type": kind, "target_type": kind, "item": item,
                                        "direction": {"enum": ["incoming", "outgoing", "both"]}, "role": ROLE, "query": query,
                                        "include_archived": flag}, (),
                 instruction_text("operations-find-directional-relationships-by-source-target-role-or")),
            read("relationships_get", edge, ("relationship_id",),
                 instruction_text("operations-read-one-relationship-including-direction-role-explanation-and")),
            read("context_items_list", {**PAGE, **plain(materials.filters), "type": kind, "query": query, "include_archived": flag,
                                        "include_sources": flag}, (),
                 instruction_text("operations-find-existing-context-items-before-linking-them-filter")),
            read("context_items_get", {"item": item}, ("item",),
                 instruction_text("operations-resolve-a-context-item-to-its-current-title")),
            read("context_navigation_get", {}, (), instruction_text("operations-read-authorized-table-product-and-people-counts-without")),
            read("context_graph_get", {"item": item, "include_archived": flag}, (),
                 instruction_text("operations-read-the-project-context-map-or-one-item")),
            write("relationships_create", fields, ("source", "target", "role"),
                  instruction_text("operations-create-a-directional-relationship-prefer-predefined-roles-custom")),
            write("relationships_update", {**edge, **changes(fields)}, ("relationship_id", "changes"),
                  instruction_text("operations-edit-a-relationship-s-endpoints-role-or-explanation")),
            write("relationships_remove", edge, ("relationship_id",),
                  instruction_text("operations-remove-only-this-relationship-using-its-expected-revision")),
            describe("context_items_archive", {"item": item, "archived": flag}, ("item", "archived"),
                     instruction_text("operations-archive-or-restore-an-item-without-deleting-its"),
                     prepare=archive.prepare, apply=archive.apply),
            describe("materials_update", {"material_id": UUID, **changes({
                "material_type": {"enum": [*materials.material_types]}, "tags": plain(materials.tags)})}, ("material_id", "changes"),
                     instruction_text("operations-classify-a-project-material-or-replace-its-descriptive"),
                     prepare=materials.prepare, apply=materials.apply),
            *self.reviews.descriptors())

    def edge_view(self, edge):
        source, target = endpoints(edge)
        return {**{name: value for name, value in edge.items() if name not in ("from_type", "from_id", "to_type", "to_id")},
                "source": source, "target": target, "predefined": edge["role"] in self.ports.roles}

    def generic_role(self, role):
        if tool := self.ports.workflow_roles.get(role):
            raise DomainError("workflow_required", f"Use {tool} to change {role} relationships")

    def visible_edge(self, ctx, edge, uow, origin=_HERE):
        """The edge with both of its items as the caller may read them. ``origin`` is the scope where the edge was written."""
        view = self.edge_view(edge)
        return {**view, **{f"{end}_item": self.endpoint(ctx, view[end], uow, origin) for end in ("source", "target")}}

    def endpoint(self, ctx, item, uow, origin=_HERE):
        """The item in the scope of its edge, or else where a recorded move took it, read with the caller's rights there."""
        here = ctx.project_id if origin is _HERE else origin
        if item["type"] == "task" and here != ctx.project_id and self.task_here(ctx, item, uow):
            return self.items.resolve(ctx, item, uow)
        try:
            return self.items.resolve(self.scoped(ctx, here, uow), item, uow)
        except DomainError as error:
            location = current_place(uow, item["type"], here, item["id"]) if error.code in UNAVAILABLE else here
            if location == here:
                raise
        return {**self.items.resolve(self.scoped(ctx, location, uow), item, uow), "project_id": location, "moved": True}

    @staticmethod
    def task_here(ctx, item, uow):
        return bool(uow.connection.execute("SELECT 1 FROM tasks WHERE project_id IS ? AND id=?", (ctx.project_id, item["id"])).fetchone())

    def scoped(self, ctx, scope, uow):
        if scope == ctx.project_id:
            return ctx
        try:
            return self.items.application.current_context(replace(ctx, project_id=scope, review_project_id=scope), uow)
        except DomainError:
            raise DomainError("not_found", "Reference scope is unavailable") from None

    def stay_edges(self, ctx, args, uow):
        """``(edge, origin)`` of the edges that the named Tasks left in the scopes where they were before. Only those written while that
        very Task was there count, since another Task may have had its id."""
        wanted = [args.get(name) for name in ("source", "target")]
        role = {"role": args["role"]} if args.get("role") is not None else {}
        found = []
        for task_id in sorted({item["id"] for item in (*wanted, args.get("item")) if item and item["type"] == "task"}):
            for scope, since, until in (proven_journey(uow, ctx.project_id, task_id) or ())[1:]:
                of_task = "(from_type='task' AND from_id=? OR to_type='task' AND to_id=?)" + " AND role=?" * len(role)
                for edge in rows(uow, "relationships", scope, where=of_task, parameters=(task_id, task_id, *role.values())):
                    named = all(item in (None, end) for item, end in zip(wanted, endpoints(edge)))
                    if named and since <= edge["created_at"] and (until is None or edge["created_at"] < until):
                        found.append((edge, scope))
        return found

    def read(self, operation, ctx, args, uow):
        if operation in SCOPED_READS:
            ctx = task_context(ctx, args, uow)
        if operation == "context_navigation_get":
            return self.ports.navigation.read(ctx, args, uow)
        if operation == "context_graph_get":
            return self.graph(ctx, args, uow)
        if operation == "relationship_roles_list":
            return {"roles": [{"role": name, "label": label, "inverse_label": inverse, "workflow_tool": self.ports.workflow_roles.get(name)}
                              for name, (label, inverse) in self.ports.roles.items()]}
        if operation == "context_items_get":
            return {"item": self.items.resolve(ctx, args["item"], uow)}
        if operation == "relationships_get":
            edge = uow.repository("relationships", project_id=ctx.project_id).get(args["relationship_id"], required=True)
            return {"relationship": self.visible_edge(ctx, edge, uow)}
        found = self._items(ctx, args, uow) if operation == "context_items_list" else self._edges(ctx, args, uow)
        query = args.get("query", "").casefold()
        selected, cursor = page([value for value, text in found if query in text.casefold()], args, ctx.project_id, operation)
        return {"items": selected, "next_cursor": cursor}

    def _shown_items(self, ctx, args, uow, kind=None):
        """The readable candidates, and no raw source unless ``args`` ask for them."""
        for item in self.items.candidates(ctx, uow, kind):
            value = available(self.items.resolve, ctx, item, uow)
            if (value and (args.get("include_archived") or not value["archived"])
                    and (args.get("include_sources") or not value["raw_source"])):
                yield item, value

    def _items(self, ctx, args, uow):
        for _, value in self._shown_items(ctx, args, uow, args.get("type")):
            if self.ports.materials.matches(value, args):
                yield value, value["label"] + " " + value["summary"]

    def _edges(self, ctx, args, uow):
        source, target, item, direction = args.get("source"), args.get("target"), args.get("item"), args.get("direction", "both")
        for named in filter(None, (source, target, item)):
            self.items.resolve(ctx, named, uow)
        current = [(edge, _HERE) for edge in related_rows(uow, ctx.project_id, source=source, target=target, role=args.get("role"))]
        for edge, origin in current + self.stay_edges(ctx, args, uow):
            start, end = endpoints(edge)
            if (args.get("source_type", start["type"]) != start["type"] or args.get("target_type", end["type"]) != end["type"]
                    or item and not (direction != "incoming" and start == item or direction != "outgoing" and end == item)):
                continue
            value = available(self.visible_edge, ctx, edge, uow, origin)
            if value and (args.get("include_archived") or not (value["source_item"]["archived"] or value["target_item"]["archived"])):
                yield value, " ".join((edge["context"], edge["role"], value["source_item"]["label"], value["target_item"]["label"]))

    def graph(self, ctx, args, uow):
        item = args.get("item")
        if item:
            self.items.resolve(ctx, item, uow)
        nodes = {_key(node): value for node, value in self._shown_items(ctx, {**args, "include_sources": False}, uow)}
        edges = [self.edge_view(edge) for edge in related_rows(uow, ctx.project_id) if nodes.keys() >= {*map(_key, endpoints(edge))}]
        if item:
            edges = [edge for edge in edges if item in (edge["source"], edge["target"])]
            near = {_key(item), *(_key(edge[end]) for edge in edges for end in ("source", "target"))}
            nodes = {key: value for key, value in nodes.items() if key in near}
        return {"nodes": [*nodes.values()], "edges": edges}

    def prepare(self, operation, ctx, args, options, uow):
        ctx = task_context(ctx, args, uow)
        builder = PlanBuilder(ctx, operation, args, "Update context relationship", clock=self.clock, namespace=task_namespace(ctx, args))
        before, identity = None, args.get("relationship_id")
        if operation != "relationships_create":
            before = uow.repository("relationships", project_id=ctx.project_id).get(identity, required=True)
            require_revision(before, options.expected_revision)
            self.generic_role(before["role"])
            for item in endpoints(before):
                self.items.resolve(ctx, item, uow, builder)
        if operation == "relationships_remove":
            builder.record("relationships", identity, before, {}, action="delete")
            return builder.build()
        proposed = {**self.edge_view(before), **args["changes"]} if before else args
        self.generic_role(proposed["role"])
        ends = []
        for item in (proposed["source"], proposed["target"]):
            self.items.resolve(ctx, item, uow, builder)
            ends.append(self.items.relationship_item(ctx, item, uow))
            self.items.resolve(ctx, ends[-1], uow, builder)
        values = {**edge_values(*ends, proposed["role"], proposed.get("context", "")), "updated_at": builder.at}
        if not before:
            identity = new_id()
            values |= {"id": identity, "created_at": builder.at}
        builder.record("relationships", identity, before, values)
        return builder.build()

    def validate_prepared(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        for change in plan.changes:
            if change.resource.resource_type != "relationships":
                continue
            before = uow.repository("relationships", project_id=ctx.project_id).get(change.resource.resource_id) or {}
            for edge in filter(None, (before, {**before, **change.values})):
                self.generic_role(edge["role"])
                for item in endpoints(edge):
                    self.items.resolve(ctx, item, uow)

    def apply(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        identity = next(change.resource.resource_id for change in plan.changes if change.resource.resource_type == "relationships")
        edges = uow.repository("relationships", project_id=ctx.project_id)
        before = edges.get(identity)
        apply_records(ctx, plan, uow)
        row = edges.get(identity)
        # The Tasks that this edge no longer names may have open outcomes to tell of.
        replaced = zip(endpoints(before), endpoints(row) if row else (None, None)) if before else ()
        closed = [(current_place(uow, "task", ctx.project_id, old["id"]), old["id"])
                  for old, new in replaced if old["type"] == "task" and old != new]
        return OperationResult.ok({"relationship": self.visible_edge(ctx, row, uow)} if row else {"removed_id": identity},
                                  warnings=open_outcome_warnings(self.items.application, ctx, closed, uow))
