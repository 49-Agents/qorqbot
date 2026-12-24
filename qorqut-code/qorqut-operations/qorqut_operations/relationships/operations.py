"""Directional, many-to-many relationships between typed items: the generic operations of v1.

Everything here is the deployed v1 flow with its operation ids, authority metadata, revisions, cursor binding, errors
and result shapes unchanged. The only things it does not know are the host's: the role vocabulary, the Material and
archive adapters, the navigation counts and the reviewable edit operations arrive
through ``RelationshipPorts``, and items are resolved through the frozen ``ItemResolver``.

Construction is inert. The descriptors go into a frozen catalog through ``contribution()`` and the application calls
their handlers; relationship rows are written only by the prepared plans of the three ``relationships_*`` writes
(and by the domains that build their own plans with ``create_edge``)."""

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
from qorqut_operations.relationships.edges import (CONTEXT, ROLE, edge_values, edge_view, endpoints, related_rows)
from qorqut_operations.relationships.ports import RelationshipPorts
from qorqut_operations.relationships.reviews import ContextReviews
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.relationships.relocation import DOCUMENT_ENDS, current_place
from qorqut_operations.tasks.outcomes import open_outcome_warnings
from qorqut_operations.tasks.relocation import proven_journey
from qorqut_operations.tasks.scope import task_context, task_namespace

SCOPE = {"scope": {"enum": ["project", "global"]}}
# The edge's own scope is the selected one (the default ``origin`` of an endpoint read).
_HERE = object()
# Edge end types whose record a relocation can take out of the edge's scope.
MOVABLE_ENDS = frozenset({"task", "table", *DOCUMENT_ENDS})
# The eight operations whose owning namespace is the project or, for the owner and an authorized global agent, Global. This is
# the Task namespace contract (``task_namespace`` / ``task_context``) and nothing else: graph, navigation, archive, Material and
# review operations stay project-only.
SCOPED = ("relationship_roles_list", "relationships_list", "relationships_get", "context_items_list", "context_items_get",
          "relationships_create", "relationships_update", "relationships_remove")
GLOBAL_SCOPE = dict(scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context",
                    resolve_namespace=task_namespace)
GLOBAL_NOTE = (" With scope=global it works in the Global namespace (owner and authorized global agents only); both endpoints and "
               "the link stay in that one namespace.")

RELATIONSHIP_READS = ("relationship_roles_list", "relationships_list", "relationships_get", "context_items_list",
                      "context_items_get", "context_navigation_get", "context_graph_get")
RELATIONSHIP_MUTATIONS = ("relationships_create", "relationships_update", "relationships_remove",
                          "context_items_archive", "materials_update")
# The deployed v1 catalog lines of the operations installed here, review operations included (unchanged).
RELATIONSHIP_ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in (*RELATIONSHIP_READS, "context_reviews_list", "context_reviews_history")),
    *(CatalogEntry(name, True, "records", proof=True) for name in RELATIONSHIP_MUTATIONS),
    *(CatalogEntry(name, True, "records") for name in ("context_review", "context_review_reopen")),
)


class RelationshipOperations:
    def __init__(self, items: ItemResolver, ports: RelationshipPorts, *, clock=utc_clock):
        if not isinstance(items, ItemResolver):
            raise AssemblyError("Relationships need the frozen ItemResolver built by trusted assembly code")
        if not isinstance(ports, RelationshipPorts):
            raise AssemblyError("Relationships need the RelationshipPorts built by trusted assembly code")
        if not callable(clock):
            raise AssemblyError("The relationship clock is a callable returning an aware timestamp")
        unknown = sorted({edit.item_kind for edit in ports.review_edits.values() if edit.item_kind} - set(items.kinds))
        if unknown:
            raise AssemblyError("Review edits name unregistered item kinds: " + ", ".join(unknown))
        self.items, self.ports, self.clock = items, ports, clock
        self.reviews = ContextReviews(self)

    # -- registration ----------------------------------------------------------------------------------------------

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("relationships", RELATIONSHIP_ENTRIES, self.descriptors())

    def descriptors(self):
        item = self.items.item_schema
        materials = self.ports.materials
        fields = {"source": item, "target": item, "role": ROLE, "context": CONTEXT}
        filters = {"source": item, "target": item, "source_type": item["properties"]["type"],
                   "target_type": item["properties"]["type"], "item": item,
                   "direction": {"enum": ["incoming", "outgoing", "both"]}, "role": ROLE,
                   "query": {"type": "string", "maxLength": 500}, "include_archived": {"type": "boolean"}}
        reads = {
            "relationship_roles_list": ({}, (), instruction_text('operations-list-preferred-relationship-roles-custom-snake-case-names')),
            "relationships_list": ({**PAGE, **filters}, (), instruction_text('operations-find-directional-relationships-by-source-target-role-or')),
            "relationships_get": ({"relationship_id": UUID}, ("relationship_id",), instruction_text('operations-read-one-relationship-including-direction-role-explanation-and')),
            "context_items_list": ({**PAGE, **plain(materials.filters), "type": item["properties"]["type"], "query": filters["query"], "include_archived": filters["include_archived"], "include_sources": {"type": "boolean"}}, (), instruction_text('operations-find-existing-context-items-before-linking-them-filter')),
            "context_items_get": ({"item": item}, ("item",), instruction_text('operations-resolve-a-context-item-to-its-current-title')),
            "context_navigation_get": ({}, (), instruction_text('operations-read-authorized-table-product-and-people-counts-without')),
            "context_graph_get": ({"item": item, "include_archived": filters["include_archived"]}, (), instruction_text('operations-read-the-project-context-map-or-one-item')),
        }
        descriptors = []
        # An edge named by its own id runs where it is (both its endpoints stay in that one scope).
        lookup = RecordLookup(Family("relationships", "relationship_id", "relationships_get", "Relationship",
                                     global_gate=lambda ctx, uow: task_context(ctx, {"scope": "global"}, uow)))
        located = lambda properties: dict(locate_scope=lookup) if "relationship_id" in properties else {}
        for name, (properties, required, description) in reads.items():
            scoped = {**GLOBAL_SCOPE, "description": description + GLOBAL_NOTE} if name in SCOPED else {"description": description}
            if "relationship_id" in properties:
                scoped = {**scoped, **located(properties), "description": scoped["description"] + LOCATED}
            descriptors.append(OperationDescriptor(name, schema({**SCOPE, **properties} if name in SCOPED else properties, required),
                effect_kind="read", supports_signoff=False, **scoped,
                read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)))
        writes = {
            "relationships_create": (fields, ("source", "target", "role"), instruction_text('operations-create-a-directional-relationship-prefer-predefined-roles-custom')),
            "relationships_update": ({"relationship_id": UUID, "changes": {**schema(fields), "minProperties": 1}}, ("relationship_id", "changes"), instruction_text('operations-edit-a-relationship-s-endpoints-role-or-explanation')),
            "relationships_remove": ({"relationship_id": UUID}, ("relationship_id",), instruction_text('operations-remove-only-this-relationship-using-its-expected-revision')),
        }
        for name, (properties, required, description) in writes.items():
            descriptors.append(OperationDescriptor(name, schema({**SCOPE, **properties}, required),
                description=description + GLOBAL_NOTE + (LOCATED if "relationship_id" in properties else ""),
                **GLOBAL_SCOPE, **located(properties), prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                apply=self.apply, validate_targets=self.validate_prepared))
        descriptors.append(OperationDescriptor("context_items_archive", schema({"item": item, "archived": {"type": "boolean"}}, ("item", "archived")),
            description=instruction_text('operations-archive-or-restore-an-item-without-deleting-its'),
            prepare=self.ports.archive.prepare, apply=self.ports.archive.apply))
        descriptors.append(OperationDescriptor("materials_update", schema({"material_id": UUID,
            "changes": {**schema({"material_type": {"enum": list(materials.material_types)}, "tags": plain(materials.tags)}), "minProperties": 1}}, ("material_id", "changes")),
            description=instruction_text('operations-classify-a-project-material-or-replace-its-descriptive'),
            prepare=materials.prepare, apply=materials.apply))
        descriptors.extend(self.reviews.descriptors())
        return tuple(descriptors)

    # -- helpers ---------------------------------------------------------------------------------------------------

    def edge_view(self, edge):
        return edge_view(edge, self.ports.roles)

    def generic_role(self, role):
        if role in self.ports.workflow_roles:
            raise DomainError("workflow_required", f"Use {self.ports.workflow_roles[role]} to change {role} relationships")

    def visible_edge(self, ctx, edge, uow, origin=_HERE):
        """An edge with both endpoints as the caller may read them. ``origin`` is the scope the edge was written in when that
        is not the selected one (a link a moved Task left behind, see ``stay_edges``): its other endpoint is read there."""
        source, target = endpoints(edge)
        return {**self.edge_view(edge), "source_item": self.endpoint(ctx, source, uow, origin),
                "target_item": self.endpoint(ctx, target, uow, origin)}

    def endpoint(self, ctx, item, uow, origin=_HERE):
        """One endpoint, resolved in its own scope. A Task, Table or project document that a relocation took out of the edge's
        scope is read where its audited move record says it is now, with the caller's authority there; anything else
        unavailable stays unavailable."""
        here = ctx.project_id if origin is _HERE else origin
        if item["type"] == "task" and here != ctx.project_id and self.task_here(ctx, item, uow):
            return self.items.resolve(ctx, item, uow)
        try:
            return self.items.resolve(self.scoped(ctx, here, uow), item, uow)
        except DomainError as error:
            if error.code not in UNAVAILABLE or item["type"] not in MOVABLE_ENDS:
                raise
            location = current_place(uow, item["type"], here, item["id"])
            if location == here:
                raise
        return {**self.items.resolve(self.scoped(ctx, location, uow), item, uow), "project_id": location, "moved": True}

    @staticmethod
    def task_here(ctx, item, uow):
        return uow.connection.execute("SELECT 1 FROM tasks WHERE project_id IS ? AND id=?", (ctx.project_id, item["id"])).fetchone() is not None

    def scoped(self, ctx, scope, uow):
        """``ctx`` selected on ``scope`` with the caller's current reach there; a scope they cannot enter is unavailable."""
        if scope == ctx.project_id:
            return ctx
        try:
            return self.items.application.current_context(replace(ctx, project_id=scope, review_project_id=scope), uow)
        except DomainError:
            raise DomainError("not_found", "Reference scope is unavailable") from None

    def stay_edges(self, ctx, args, uow):
        """``(edge, origin)`` for the links a moved Task left in the scopes it stayed in before (a relocation never carries
        a link whose other end stays behind). Only a listing that names a Task of the selected scope sees them, and only the
        links written during that very Task's stay there (``proven_journey``); another Task that reused the id elsewhere,
        before it arrived or after it left, links nothing."""
        tasks = {item["id"] for item in (args.get("source"), args.get("target"), args.get("item")) if item and item["type"] == "task"}
        found = []
        for task_id in sorted(tasks):
            stays = proven_journey(uow, ctx.project_id, task_id) or []
            for scope, since, until in stays[1:]:
                role = args.get("role")
                for edge in rows(uow, "relationships", scope, where="((from_type='task' AND from_id=?) OR (to_type='task' AND to_id=?))"
                                 + (" AND role=?" if role is not None else ""), parameters=(task_id, task_id, *((role,) if role is not None else ()))):
                    source, target = endpoints(edge)
                    if ((args.get("source") and source != args["source"]) or (args.get("target") and target != args["target"])
                            or not (since <= edge["created_at"] and (until is None or edge["created_at"] < until))):
                        continue
                    found.append((edge, scope))
        return found

    # -- reads -----------------------------------------------------------------------------------------------------

    def read(self, operation, ctx, args, uow):
        if operation in SCOPED:
            ctx = task_context(ctx, args, uow)
        if operation == "context_navigation_get":
            return self.ports.navigation.read(ctx, args, uow)
        if operation == "context_graph_get":
            return self.graph(ctx, args, uow)
        if operation == "relationship_roles_list":
            return {"roles": [{"role": name, "label": labels[0], "inverse_label": labels[1],
                               "workflow_tool": self.ports.workflow_roles.get(name)} for name, labels in self.ports.roles.items()]}
        if operation == "context_items_get":
            return {"item": self.items.resolve(ctx, args["item"], uow)}
        if operation == "relationships_get":
            edge = uow.repository("relationships", project_id=ctx.project_id).get(args["relationship_id"], required=True)
            return {"relationship": self.visible_edge(ctx, edge, uow)}
        found = []
        if operation == "context_items_list":
            for item in self.items.candidates(ctx, uow, args.get("type")):
                try:
                    value = self.items.resolve(ctx, item, uow)
                except DomainError as exc:
                    if exc.code not in UNAVAILABLE:
                        raise
                    continue
                if value["archived"] and not args.get("include_archived"):
                    continue
                if value["raw_source"] and not args.get("include_sources"):
                    continue
                if not self.ports.materials.matches(value, args):
                    continue
                if args.get("query") and args["query"].casefold() not in (value["label"] + " " + value["summary"]).casefold():
                    continue
                found.append(value)
        else:
            for item in (args.get("source"), args.get("target"), args.get("item")):
                if item:
                    self.items.resolve(ctx, item, uow)
            current = [(edge, _HERE) for edge in related_rows(uow, ctx.project_id, source=args.get("source"), target=args.get("target"), role=args.get("role"))]
            for edge, origin in current + self.stay_edges(ctx, args, uow):
                source, target = endpoints(edge)
                if args.get("source_type") and source["type"] != args["source_type"]:
                    continue
                if args.get("target_type") and target["type"] != args["target_type"]:
                    continue
                if args.get("item"):
                    direction = args.get("direction", "both")
                    if not ((direction != "incoming" and source == args["item"]) or (direction != "outgoing" and target == args["item"])):
                        continue
                try:
                    value = self.visible_edge(ctx, edge, uow, origin)
                except DomainError as exc:
                    if exc.code not in UNAVAILABLE:
                        raise
                    continue
                if not args.get("include_archived") and (value["source_item"]["archived"] or value["target_item"]["archived"]):
                    continue
                if args.get("query") and args["query"].casefold() not in (edge["context"] + " " + edge["role"] + " " + value["source_item"]["label"] + " " + value["target_item"]["label"]).casefold():
                    continue
                found.append(value)
        selected, cursor = page(found, args, ctx.project_id, operation)
        return {"items": selected, "next_cursor": cursor}

    def graph(self, ctx, args, uow):
        key = lambda item: (item["type"], item["id"])
        nodes = {}
        if args.get("item"):
            self.items.resolve(ctx, args["item"], uow)
        for item in self.items.candidates(ctx, uow):
            try:
                value = self.items.resolve(ctx, item, uow)
            except DomainError as error:
                if error.code not in UNAVAILABLE:
                    raise
                continue
            if value["raw_source"] or (value["archived"] and not args.get("include_archived")):
                continue
            nodes[key(item)] = value
        edges = [self.edge_view(edge) for edge in related_rows(uow, ctx.project_id)
                 if all(key(endpoint) in nodes for endpoint in endpoints(edge))]
        if args.get("item"):
            edges = [edge for edge in edges if args["item"] in (edge["source"], edge["target"])]
            chosen = {key(args["item"]), *[key(endpoint) for edge in edges for endpoint in (edge["source"], edge["target"])]}
            nodes = {identity: value for identity, value in nodes.items() if identity in chosen}
        return {"nodes": list(nodes.values()), "edges": edges}

    # -- writes ----------------------------------------------------------------------------------------------------

    def prepare(self, operation, ctx, args, options, uow):
        ctx = task_context(ctx, args, uow)
        builder = PlanBuilder(ctx, operation, args, "Update context relationship", clock=self.clock,
                              namespace=task_namespace(ctx, args))
        creating = operation == "relationships_create"
        identity = new_id() if creating else args["relationship_id"]
        before = None if creating else uow.repository("relationships", project_id=ctx.project_id).get(identity, required=True)
        if before:
            require_revision(before, options.expected_revision)
            self.generic_role(before["role"])
            for item in endpoints(before):
                self.items.resolve(ctx, item, uow, builder)
        if operation == "relationships_remove":
            builder.record("relationships", identity, before, {}, action="delete")
        else:
            proposed = {**(self.edge_view(before) if before else {}), **plain(args if creating else args["changes"])}
            self.generic_role(proposed["role"])
            for key in ("source", "target"):
                self.items.resolve(ctx, proposed[key], uow, builder)
                proposed[key] = self.items.relationship_item(ctx, proposed[key], uow)
                self.items.resolve(ctx, proposed[key], uow, builder)
            values = edge_values(proposed["source"], proposed["target"], proposed["role"], proposed.get("context", ""))
            values["updated_at"] = builder.at
            if creating:
                values.update(id=identity, created_at=builder.at)
            builder.record("relationships", identity, before, values)
        return builder.build()

    def validate_prepared(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        for change in plan.changes:
            if change.resource.resource_type != "relationships":
                continue
            before = uow.repository("relationships", project_id=ctx.project_id).get(change.resource.resource_id)
            for edge in (before, {**(before or {}), **plain(change.values)}):
                if not edge:
                    continue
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
        data = {"relationship": self.visible_edge(ctx, row, uow)} if row else {"removed_id": identity}
        closed = []
        if before:  # a removal closes both ends; an update closes only the ends it replaced
            kept = endpoints(row) if row else (None, None)
            closed = [(current_place(uow, "task", ctx.project_id, old["id"]), old["id"])
                      for old, new in zip(endpoints(before), kept) if old["type"] == "task" and old != new]
        return OperationResult.ok(data, warnings=open_outcome_warnings(self.items.application, ctx, closed, uow))
