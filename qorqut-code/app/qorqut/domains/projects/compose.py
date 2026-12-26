from __future__ import annotations

from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, PlanBuilder, ref, schema, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.projects.links import ProjectItemLinks, ProjectTarget, view as link_view
from qorqut_operations.records.references import KINDS, Kind, Ref, References
from qorqut_operations.signoffs.lookup import reference_kind

from . import access
from .inventory import SECTIONS, Inventory, owned, target_key

READ = "project_record_get"
LIST = "project_items_list"
CANDIDATES = "project_items_candidates"
ITEM = "project_item_get"
LINK = "project_items_link"
UNLINK = "project_items_unlink"
OPERATIONS = (READ, LIST, CANDIDATES, ITEM, LINK, UNLINK)

SCOPE_FIELDS = {
    "project_id": {**UUID, "description": instruction_text('compose-the-actual-project-uuid-on-a-project-route')},
    "scope": {"enum": ["project", "global"],
              "description": instruction_text('compose-project-on-the-project-route-global-from-the')}}
SCOPE_OF_ITEM = {"anyOf": [UUID, {"type": "null"}]}
TYPE = {"type": "string", "minLength": 1, "maxLength": 64}
ITEM_FIELDS = {**SCOPE_FIELDS, "item": {
    "type": "object", "additionalProperties": False, "required": ["type", "id"],
    "properties": {"type": TYPE, "id": {"type": "string", "minLength": 1, "maxLength": 300}, "project_id": SCOPE_OF_ITEM},
    "description": instruction_text('compose-one-existing-readable-item-keeping-its-own-scope')}}
PAGE_FIELDS = {"cursor": {"type": "string", "maxLength": 2000}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}
FLAG = {"type": "boolean"}


class ProjectRecords:
    """The ``project_*`` operations. Every handler, a replay included, passes ``access.allow`` in the named Project's scope."""

    def __init__(self, application, items, *, clock=utc_clock):
        self.application, self.items, self.clock = application, items, clock
        self.inventory = Inventory(application, items)
        self.links = application.project_links = ProjectItemLinks(application, clock=clock)

    def register(self, registry=None):
        registry = registry or self.application.registry
        common = dict(supports_signoff=False, scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context",
                      resolve_namespace=lambda ctx, args: "project:" + args["project_id"])

        def add(name, fields, description, *required, **handlers):
            registry.register(OperationDescriptor(name, schema(fields, ("project_id", *required)), **common, **handlers,
                                                  description=instruction_text(description)))

        def reading(read):
            return dict(effect_kind="read", read=lambda ctx, args, options, uow: read(ctx, args, uow))

        # An item's project is looked up from its type and id; a kind not listed reads as Global unless its project is stated.
        item = dict(complete_references=References(Ref(("item",)), kinds={
            **KINDS, "signoff": reference_kind(self.application.signoffs),
            "reminder": Kind("reminders", "schedules_get", scope_stated=False)}))
        add(READ, SCOPE_FIELDS, 'compose-owner-and-configured-ordubashy-one-existing-project-s', **reading(self.record_get))
        add(LIST, {**SCOPE_FIELDS, **PAGE_FIELDS, "include_closed": FLAG, "include_archived": FLAG, "root_tasks_only": FLAG,
                   "section": {"enum": list(SECTIONS)}},
            'compose-owner-and-configured-ordubashy-one-project-s-accessible', **reading(self.items_list))
        source = {**SCOPE_OF_ITEM, "description": instruction_text('compose-the-chosen-source-scope-a-project-uuid-or')}
        add(CANDIDATES, {**SCOPE_FIELDS, "source_project_id": source, "query": {"type": "string", "maxLength": 200}, "type": TYPE,
                         **PAGE_FIELDS, "include_archived": FLAG},
            'compose-owner-and-configured-ordubashy-actual-readable-records-of', **reading(self.candidates))
        add(ITEM, ITEM_FIELDS, 'compose-owner-and-configured-ordubashy-one-authorized-project-item', "item", **item, **reading(self.item_get))
        add(LINK, ITEM_FIELDS, 'compose-owner-and-configured-ordubashy-explicitly-associate-one-currently', "item", **item,
            prepare=self.prepare_link, apply=self.apply_link, replay_validator=self.validate_link_replay)
        add(UNLINK, {**SCOPE_FIELDS, "link_id": UUID, "expected_revision": {"type": "integer", "minimum": 1}},
            'compose-owner-and-configured-ordubashy-remove-exactly-this-explicit', "link_id",
            prepare=self.prepare_unlink, apply=self.apply_unlink)
        self.application.projects = self
        return self

    def _allow(self, ctx, args, uow, operation, **options):
        """``(project_id, context of that project, its row)``."""
        project_id = access.project_id_from(args)
        return project_id, *access.allow(ctx, args, self.application, uow, project_id=project_id, operation=operation, **options)

    def record_get(self, ctx, args, uow):
        return {"project": access.project_view(self._allow(ctx, args, uow, READ, include_archived=True)[2], uow)}

    def items_list(self, ctx, args, uow):
        project_id, selected, _ = self._allow(ctx, args, uow, LIST)
        items, cursor = self.inventory.page(selected, project_id, args, uow, scan=project_id, include_links=True)
        return {"items": items, "next_cursor": cursor}

    def item_get(self, ctx, args, uow):
        project_id, selected, _ = self._allow(ctx, args, uow, ITEM)
        item = self.inventory.target_spec(selected, project_id, args["item"], uow, allow_self=True)
        self.inventory.associate(selected, uow, item, project_id)
        return {"item": item, "record": self.inventory.record(selected, item, uow)}

    def candidates(self, ctx, args, uow):
        project_id, selected, _ = self._allow(ctx, args, uow, CANDIDATES)
        source = args.get("source_project_id")
        items, cursor = self.inventory.page(self.scan_context(selected, project_id, source, uow), project_id, args, uow,
                                            scan=source, include_links=False, projects=True)
        itself = (access.PROJECT_TYPE, project_id)
        return {"items": [item for item in items if (item["type"], item["id"]) != itself], "next_cursor": cursor}

    def related(self, ctx, project_id, args, uow):
        """The inventory under the offset paging of the private thread pane."""
        ctx = self.application.current_context(ctx, uow)
        access.role(ctx, uow)
        access.guard(ctx, self.application, uow, project_id=project_id, operation=READ, include_archived=True)
        offset, end = args.get("offset", 0), args.get("offset", 0) + args.get("limit", 50)
        wanted = {"section": "all", "limit": 100, "include_closed": args.get("include_closed", True),
                  "include_archived": args.get("include_archived", False)}
        found, cursor, seen = [], args.get("cursor"), set()
        # An empty page with a cursor is not the end: everything it examined was hidden.
        while len(found) < end and cursor not in seen:
            if cursor:
                seen.add(cursor)
                wanted["cursor"] = cursor
            items, cursor = self.inventory.page(ctx, project_id, wanted, uow, scan=project_id, include_links=True)
            found += items
            if not cursor:
                break
        return {"items": found[offset:end], "next_offset": end if cursor or len(found) > end else None}

    def _builder(self, ctx, operation, args, title, project_id, row):
        builder = PlanBuilder(ctx, operation, args, title, namespace="project:" + project_id, clock=self.clock)
        builder.expect(ref("projects", project_id, None), row)
        return builder

    def prepare_link(self, ctx, args, options, uow):
        project_id, selected, row = self._allow(ctx, args, uow, LINK)
        target, _, _, pin = self.resolve_link_target(selected, project_id, args["item"], uow)
        # In place: the engine requires the plan's arguments to equal the invocation's, and no alias may retarget the plan.
        canonical = {"type": target.type, "id": target.id, "project_id": target.project_id}
        if args.get("item") != canonical:
            args["item"] = canonical
        builder = self._builder(ctx, LINK, args, "Link project record", project_id, row)
        if pin is not None:
            builder.expect(ref("action_logs", pin["id"], pin["project_id"], pin["namespace"]), pin["row"])
        return builder.build()

    def apply_link(self, ctx, plan, uow):
        project_id, selected, _ = self._allow(ctx, plan.arguments, uow, LINK)
        target, item, is_owned, pin = self.resolve_link_target(selected, project_id, plan.arguments["item"], uow)
        if pin is not None:
            pinned = _expected(plan, "action_logs")
            if pinned is None or tuple(getattr(pinned.resource, name) for name in ("resource_id", "project_id", "namespace")) != (
                    pin["id"], pin["project_id"], pin["namespace"]):
                raise DomainError("revision_conflict", "The action resolved to another target; read it again")
        if is_owned:
            stored, present = self.links.find(ctx, project_id, target, uow), True
        else:
            stored, present = self.links.link(ctx, project_id, target, uow)
        self.inventory.associate(ctx, uow, item, project_id)
        return {"item": item, "link": link_view(stored) if stored else None, "already_present": bool(present)}

    def prepare_unlink(self, ctx, args, options, uow):
        project_id, _, row = self._allow(ctx, args, uow, UNLINK)
        expected = args.get("expected_revision") if options.expected_revision is None else options.expected_revision
        if type(expected) is not int or expected < 1:
            raise DomainError("validation_error", "expected_revision is required")
        stored = self.require_link(ctx, project_id, args, expected, uow)
        builder = self._builder(ctx, UNLINK, args, "Unlink project record", project_id, row)
        builder.expect(ref("project_item_links", stored["id"], project_id), stored)
        return builder.build()

    def apply_unlink(self, ctx, plan, uow):
        project_id, _, _ = self._allow(ctx, plan.arguments, uow, UNLINK)
        pinned = _expected(plan, "project_item_links")
        if pinned is None or pinned.revision is None:
            raise DomainError("invalid_plan", "The unlink plan lost its association revision")
        self.links.unlink(ctx, project_id, plan.arguments["link_id"], pinned.revision, uow)
        return {"removed": True}

    def require_link(self, ctx, project_id, args, expected, uow):
        stored = self.links.get(ctx, project_id, args["link_id"], uow)
        if stored is None:
            raise DomainError("not_found", "No such association in this project")
        if stored["revision"] != expected:
            raise DomainError("revision_conflict", "The association changed; read the project again", current_revision=stored["revision"])
        return stored

    def resolve_link_target(self, ctx, project_id, spec, uow):
        """``(target, item, whether the project owns it, the Action row the plan pins or None)``."""
        item, pin = self.inventory.target_spec(ctx, project_id, spec, uow), None
        if item["type"] == "action":
            row = self.inventory.action_storage(ctx, item["id"], uow)[1]
            scope = row["project_id"]
            pin = {"id": row["id"], "project_id": scope, "namespace": "global" if scope is None else None, "row": row}
        return ProjectTarget(*target_key(item)), item, owned(uow, item, project_id), pin

    def validate_link_replay(self, ctx, args, saved, uow):
        project_id, selected, _ = self._allow(ctx, args, uow, LINK)
        target = self.resolve_link_target(selected, project_id, args["item"], uow)[0]
        data = saved.data or {}
        link = data.get("link")
        bound = (link or {}).get("item")
        if bound is None:
            bound = data.get("item") or {}
        if tuple(map(bound.get, ("type", "id", "project_id"))) != (target.type, target.id, target.project_id):
            raise DomainError("revision_conflict", "The saved association no longer names this target")
        if link is not None:
            current = self.links.get(ctx, project_id, link["id"], uow)
            if current is None or current["revision"] != link["revision"]:
                raise DomainError("revision_conflict", "The association changed; read the project again")

    def scan_context(self, ctx, project_id, source, uow):
        """The context of the scope candidates are listed from; ``source`` None is Global."""
        if source is not None and not access.project_participant(ctx, source, uow):
            raise DomainError("not_found", "That project is outside your current access")
        selected = replace(ctx, project_id=source, review_project_id=source)
        self.application.authorize(selected, self.application.registry.get(CANDIDATES), (), uow,
                                   namespace=f"project:{source}" if source else "global")
        return selected


def _expected(plan, table):
    return next((target for target in plan.expected_targets if target.resource.resource_type == table), None)
