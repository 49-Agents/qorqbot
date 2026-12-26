from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import datetime

from qorqut_operations.actions import links as action_links
from qorqut_operations.contracts import DomainError, InvocationOptions, canonical_bytes
from qorqut_operations.documents.journal_access import JOURNAL_KINDS
from qorqut_operations.items import UNAVAILABLE as ITEM_UNAVAILABLE
from qorqut_operations.projects.links import ProjectTarget
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.tasks.schema import CLOSED_STATES

from . import access

SECTIONS = ("all", "work", "signoffs", "actions", "documents", "tables", "automation", "other")
DOCUMENT_TYPES = frozenset({"material", "person", "topic"})
# The types an explicit link may have in each section. An owned ``entity`` reads as a document, a resolved one is ``other``.
LINK_TYPES = {"work": ("task",), "signoffs": ("signoff",), "actions": ("action",), "documents": (*sorted(DOCUMENT_TYPES), "entity"),
              "tables": ("table",), "automation": ("routine",), "other": ("project", "reminder")}
SECTION_OF = {kind: section for section, kinds in LINK_TYPES.items() for kind in kinds} | {"entity": "other"}
KNOWN_TYPES = frozenset(SECTION_OF)
SKIPPED_DOCUMENTS = tuple(sorted({"context_upload", "context_map", "context_index", "working_memory", "shared_instruction",
                                  "shared_instructions", "legacy_request", "email_message", *JOURNAL_KINDS}))
# Where the change time of a linked target is read: its table and, where the target's own scope selects it, the scope column.
LINK_TIMES = {"task": ("tasks", "project_id"), "signoff": ("signoffs", "review_project_id"), "action": ("action_logs", None),
              **dict.fromkeys(("material", "person", "topic"), ("documents", "project_id")),
              "entity": ("context_entities", "project_id"), "table": ("data_tables", "project_id"), "project": ("projects", None)}
OWNER = "(SELECT owner_principal_id FROM installation WHERE id='service')"
DOCUMENT_READS = {
    "asset": ("assets_get", "asset_id"), "data_upload": ("data_uploads_get", "upload_id"),
    "context_person": ("context_people_get", "document_id"), "content": ("content_get", "document_id"),
    **dict.fromkeys(("context_topic", "context_note", "context", "pillar", "context_dump"), ("context_get", "document_id")),
    **dict.fromkeys(("agent_note", "project_owned_note", "legacy_agent_document"), ("notes_get", "document_id"))}
DEFAULT_LIMIT, MAX_LIMIT = 25, 100
# One page examines more identities than it returns: ``PAGE_EXAMINE`` per item are fetched at a time and at most
# ``AUTHORIZATION_BUDGET`` read. A page that ends on the budget is not the last: its cursor goes on from there.
PAGE_EXAMINE = 4
AUTHORIZATION_BUDGET = 500
# A candidate refused with one of these is left out, and nobody is told.
SKIP = access.UNAVAILABLE | ITEM_UNAVAILABLE


def normalized(**values) -> dict:
    return {key: value for key, value in values.items() if key == "project_id" or value is not None}


def association(owned, link=None) -> dict:
    linked = {} if link is None else {"link_id": link["id"], "link_revision": link["revision"]}
    return {"owned": bool(owned), "linked": link is not None, **linked}


def owned(uow, item, project_id):
    """Whether the item's own scope is the project or, for an Action, the project is one of its own."""
    if item["type"] == "action":
        return project_id in action_links(uow, item["id"])
    return item["type"] != access.PROJECT_TYPE and item.get("project_id") == project_id


def target_key(item) -> tuple:
    return item["type"], item["id"], item.get("project_id")


def order_key(key) -> tuple:
    """Sorts ``(timestamp, type, scope, id)`` newest first, then by the rest ascending; a scope of "" is Global."""
    try:
        instant = datetime.fromisoformat(key[0].replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        instant = 0.0
    return -instant, *key[1:]


def is_after(key, after) -> bool:
    return after is None or order_key(key) > order_key(after)


def section_of(item) -> str:
    return SECTION_OF.get(item["type"], "other")


def not_here(what):
    return DomainError("not_found", f"{what} does not exist in this scope")


def _marks(values):
    return ",".join("?" * len(values))


def _metadata_key(row):
    return row["updated_at"], row["type"], row.get("project_id") or "", row["id"]


class _Stream:
    """The rows of one source not yet examined, as ``(key, row)``. ``load(after)`` answers ``(rows, more)``."""

    def __init__(self, load, more=True):
        self.load, self.more, self.rows = load, more, []

    def head(self, after):
        if not self.rows and self.more:
            self.rows, self.more = self.load(after)
        return self.rows[0][0] if self.rows else None


class Inventory:
    """One Project's owned and linked items. SQL answers identities and sort keys only; every item shown was read through its
    own domain's authorized read."""

    def __init__(self, application, items):
        self.application, self.items = application, items

    def read(self, ctx, operation, arguments, uow):
        """One registered read, authorized as an ordinary call of it would be."""
        app = self.application
        descriptor = app.registry.get(operation)
        app.authorize(ctx, descriptor, (), uow, namespace=app.namespace(ctx, descriptor, arguments))
        return descriptor.read(ctx, arguments, InvocationOptions(), uow)

    def _get(self, ctx, kind, identity, uow):
        """``<kind>s_get`` in the scope ``ctx`` selects."""
        return self.read(ctx, f"{kind}s_get", {f"{kind}_id": identity, **({"scope": "global"} if ctx.project_id is None else {})}, uow)

    def _script(self, ctx, identity, arguments, uow):
        app = self.application
        app.authorize(ctx, app.registry.get("schedules_get"), (), uow,
                      namespace="global" if arguments.get("scope") == "global" else f"project:{ctx.project_id or ''}")
        row = uow.connection.execute(
            "SELECT r.*, s.revision, s.status, s.paused_reason, s.when_json, s.next_at, s.updated_at FROM routines r "
            "JOIN schedules s ON s.id = r.id WHERE r.id = ?", (identity,)).fetchone()
        if row is None:
            raise not_here("Routine")
        value = decode_row(row)
        if value["project_id"] is None and "manage_global_routines" not in ctx.global_capabilities:
            raise DomainError("forbidden", "Global routines need the manage_global_routines capability")
        when = value.pop("when_json")
        return {**value, "when": when, "schedule": when.get("cron"), "timezone": when.get("timezone"),
                "program": value["job_kind"], "arguments": value["arguments_json"]}

    @staticmethod
    def scope_context(ctx, scope):
        return replace(ctx, project_id=scope, review_project_id=scope)

    @staticmethod
    def scope_names(uow, project_id):
        return access.scope_name(uow, project_id)

    def base(self, uow, *, type, id, project_id, label, revision, resource_type, state=None, summary=None,
             task_type=None, parent_id=None, created_at=None, updated_at=None, at=None, archived=False):
        """One item in its public field order. A page drops ``_archived``; a single item keeps it."""
        slug, name = self.scope_names(uow, project_id)
        return {**normalized(
            type=type, id=id, project_id=project_id, project_slug=slug, project_name=name, label=label, revision=revision,
            state=state, task_type=task_type, parent_id=parent_id, summary=summary, resource_type=resource_type,
            can_thread=type in access.THREAD_KINDS, created_at=created_at, updated_at=updated_at, at=at), "_archived": bool(archived)}

    def _from(self, uow, type, row, **fields):
        same = {name: row.get(name) for name in ("id", "project_id", "created_at", "updated_at")}
        return self.base(uow, **{"type": type, **same, "revision": row.get("revision") or 1, **fields})

    def from_neutral(self, ctx, item, view, uow):
        return self._from(uow, item["type"], view, id=item["id"], project_id=view.get("project_id", ctx.project_id),
                          label=view.get("label") or item["id"], resource_type=view.get("resource_type") or item["type"],
                          state=view.get("state"), summary=view.get("summary"), task_type=view.get("task_type"),
                          archived=view.get("archived"))

    def from_task(self, uow, row):
        return self._from(uow, "task", row, label=row["title"], resource_type="tasks", state=row.get("status"),
                          summary=row.get("overview"), task_type=row.get("task_type") or "task",
                          parent_id=row.get("parent_id"), archived=row.get("archived"))

    def from_signoff(self, uow, row):
        return self._from(uow, "signoff", row, project_id=row.get("review_project_id"), label=row.get("title") or "Signoff",
                          revision=row.get("status_revision") or 1, resource_type="signoffs", state=row.get("state"),
                          summary=row.get("category"))

    def from_action(self, uow, row):
        return self._from(uow, "action", row, id=row["action_id"], label=row.get("summary") or row.get("text") or row["action_id"],
                          resource_type="action_logs", state="withdrawn" if row.get("withdrawn") else None,
                          summary=row.get("text"), created_at=row.get("recorded_at"))

    def from_routine(self, uow, row):
        return self._from(uow, "routine", row, label=row.get("name") or row["id"], resource_type="routines",
                          state=row.get("status"), summary=row.get("schedule"),
                          archived=row.get("status") == "ended" or (row.get("metadata_json") or {}).get("retired"))

    def from_reminder(self, uow, row, project_id):
        return self.base(uow, type="reminder", id=row["reminder_id"], project_id=project_id, label=row.get("text") or "Reminder",
                         revision=row.get("revision") or 1, resource_type="owner_reminders", state=row.get("state"),
                         summary=row.get("text"), at=row.get("at"))

    def from_project(self, row, uow):
        return self._from(uow, "project", row, project_id=row["id"], label=row["name"], resource_type="projects",
                          summary=access.project_view(row)["summary"], archived=row.get("archived_at") is not None)

    def _selects(self, ctx, scan, args, *, include_links=False, projects=False):
        """``(selects, parameters)`` of the identities the arguments ask for, owned by the scope ``scan`` or linked to it."""
        wanted = args.get("type")
        section = section_of({"type": wanted}) if wanted else args.get("section", "all")
        selects, params = [], []

        def add(kind, source, *values, where="project_id IS ?", scope="project_id", ts="updated_at", type=None, id="id", owned=1):
            """``kind`` is the wanted type that selects these rows, ``type`` the SQL of the type they have."""
            selects.append(f"SELECT {ts} ts,{type or repr(kind)} type,COALESCE({scope},'') scope,{id} id,{owned} owned,0 linked,"
                           f"NULL link_id,NULL link_revision FROM {source} WHERE {where}")
            params.extend(values)

        def enabled(name, *kinds):
            return section in ("all", name) and (not wanted or wanted in kinds)

        if enabled("work", "task"):
            add("task", "tasks", scan, where="project_id IS ?" + self._task_narrowing(args))
        if enabled("signoffs", "signoff"):
            add("signoff", "signoffs", scan, "global" if scan is None else "project", scope="review_project_id",
                where="review_project_id IS ? AND review_scope_kind=?")
        if enabled("actions", "action"):
            if scan is None:
                add("action", "action_logs", where="project_id IS NULL")
            else:
                add("action", "action_logs a", scan,
                    where="EXISTS (SELECT 1 FROM action_projects ab WHERE ab.action_id=a.id AND ab.project_id=?)")
        if enabled("documents", *DOCUMENT_TYPES):
            add("material", "documents", scan, *SKIPPED_DOCUMENTS, where=f"project_id IS ? AND kind NOT IN ({_marks(SKIPPED_DOCUMENTS)})",
                type="CASE kind WHEN 'context_topic' THEN 'topic' WHEN 'context_person' THEN 'person' ELSE 'material' END")
            add("entity", "context_entities", scan)
        if enabled("tables", "table"):
            add("table", "data_tables", scan)
        if enabled("automation", "routine"):
            add("routine", "routines r JOIN schedules s ON s.id=r.id", scan, where="r.project_id IS ?", scope="r.project_id",
                ts="s.updated_at", id="r.id")
        if enabled("other", "reminder"):
            add("reminder", "reminders", scan, where=f"project_id IS ? AND recipient_id={OWNER}", ts="created_at")
        if projects and wanted in (None, "", access.PROJECT_TYPE):
            add("project", "projects", where="archived_at IS NULL", scope="id", owned=0)
        if include_links and section in ("all", *LINK_TYPES):
            clause, values = "", [scan]
            if section != "all":
                clause, known = f" AND (target_type IN ({_marks(LINK_TYPES[section])})", sorted(KNOWN_TYPES)
                values += LINK_TYPES[section]
                if section == "other":
                    clause += f" OR target_type NOT IN ({_marks(known)})"
                    values += known
                clause += ")"
            # A link to an extension's type comes from that extension's own metadata window.
            core = sorted(KNOWN_TYPES)
            selects.append(f"SELECT COALESCE(({self._link_ts_sql()}),l.updated_at) ts,l.target_type type,"
                           "COALESCE(l.target_project_id,'') scope,l.target_id id,0 owned,1 linked,l.id link_id,l.revision link_revision "
                           f"FROM project_item_links l WHERE l.project_id=?{clause} AND l.target_type IN ({_marks(core)})")
            params += [*values, *core]
        return selects, params

    @staticmethod
    def _task_narrowing(args):
        """SQL that drops early the Tasks ``visible`` would drop after their read, so that they do not use up the page's budget."""
        sql = "" if args.get("include_archived", False) else " AND archived=0"
        if not args.get("include_closed", False):
            closed = ",".join(f"'{state}'" for state in CLOSED_STATES)
            sql += (f" AND (status NOT IN ({closed}) OR "
                    "json_extract(fields_json,'$.\"$task\".task_type') IN ('story','customer'))")
        return sql

    @staticmethod
    def _link_ts_sql():
        """When the linked target itself last changed; a type with no time here falls back to the link's own."""
        cases = "".join(
            f" WHEN '{kind}' THEN (SELECT COALESCE(x.updated_at,x.created_at) FROM {table} x WHERE "
            + (f"x.{scope} IS l.target_project_id AND " if scope else "") + "x.id=l.target_id)"
            for kind, (table, scope) in LINK_TIMES.items())
        return (f"CASE l.target_type{cases} WHEN 'routine' THEN (SELECT COALESCE(s.updated_at,x.created_at) FROM routines x JOIN "
                "schedules s ON s.id=x.id WHERE x.project_id IS l.target_project_id AND x.id=l.target_id) "
                "WHEN 'reminder' THEN (SELECT x.created_at FROM reminders x WHERE x.id=l.target_id) ELSE NULL END")

    @staticmethod
    def _window(uow, selects, params, after, limit):
        """The next ``limit`` identities after the key ``after``, each once, whether owned, linked or both."""
        where, values = "", list(params)
        if after is not None:
            # A row value would compare all four in one direction; the time descends and the rest ascends.
            where = " WHERE ts<? OR (ts=? AND (type,scope,id)>(?,?,?))"
            values += [after[0], *after]
        return [dict(row) for row in uow.connection.execute(
            "SELECT * FROM (SELECT type,scope,id,MAX(ts) ts,MAX(owned) owned,MAX(linked) linked,MAX(link_id) link_id,"
            f"MAX(link_revision) link_revision FROM ({' UNION ALL '.join(selects)}) GROUP BY type,scope,id){where} "
            "ORDER BY ts DESC,type,scope,id LIMIT ?", (*values, limit))]

    def resolve_target(self, ctx, project_id, kind, identity, scope, uow, *, reader_ctx=None, allow_self=False):
        """The item as its own domain's read in its true ``scope`` returns it; ``not_found`` when it is in another."""
        reader = reader_ctx or ctx
        if kind == access.PROJECT_TYPE:
            access.validate_public_reference({"type": kind, "id": identity, "project_id": identity})
            row = access.guard(reader, self.application, uow, project_id=identity)[1]
            if identity == project_id and not allow_self:
                raise DomainError("validation_error", "A project cannot be linked to itself")
            return self.from_project(row, uow)
        own = self.scope_context(reader, scope)
        if kind in ("task", "signoff", "table"):
            row = self._get(own, kind, identity, uow)[kind]
            if row.get("review_project_id" if kind == "signoff" else "project_id") != scope:
                raise not_here(kind.capitalize())
            if kind == "table":
                return self._from(uow, kind, row, label=row.get("title") or row["id"], resource_type="data_tables",
                                  summary=row.get("description"), archived=row.get("archived"))
            return (self.from_task if kind == "task" else self.from_signoff)(uow, row)
        if kind == "action":
            source, stored = self.action_storage(reader, identity, uow)
            row = scope == stored["project_id"] and self.read(source, "actions_get", {"action_id": stored["id"]}, uow)["action"]
            if not row or row.get("project_id") != scope:
                raise not_here("Action")
            return self.from_action(uow, row)
        if kind == "routine":
            namespace = "global" if scope is None else scope
            row = self._script(own, identity, {"routine_id": identity, "scope": "global" if scope is None else "project"}, uow)
            if (row.get("project_id"), row.get("namespace")) != (scope, namespace):
                raise not_here("Routine")
            return self.from_routine(uow, row)
        if kind == "reminder":
            return self.from_reminder(uow, self._reminder(identity, scope, uow), scope)
        item = {"type": kind, "id": identity}
        if kind in DOCUMENT_TYPES or kind == "entity":
            # The owner may read the private journal, but it is never inventory.
            table, stored = self.items.resource(own, item, uow)
            if table == "documents" and stored.get("kind") in JOURNAL_KINDS:
                raise not_here("Item")
        view = self.items.resolve(own, dict(item), uow, allow_busy=True)
        if view.get("project_id", scope) != scope:
            raise not_here("Item")
        return self.from_neutral(own, item, view, uow)

    def action_context(self, ctx, identity, uow):
        """The caller, refreshed, in the Action's own scope."""
        stored = uow.connection.execute("SELECT project_id FROM action_logs WHERE id=?", (identity,)).fetchone()
        if stored is None:
            raise DomainError("not_found", "Action does not exist")
        current = self.application.current_context(self.scope_context(ctx, stored["project_id"]), uow)
        if stored["project_id"] is not None and stored["project_id"] not in current.allowed_project_ids:
            raise not_here("Action")
        return current

    def action_storage(self, ctx, identity, uow):
        """``(context of the Action's own scope, its row)``."""
        source = self.action_context(ctx, identity, uow)
        table, stored = self.items.resource(source, {"type": "action", "id": identity}, uow)
        if table != "action_logs":
            raise DomainError("not_found", "Action does not exist")
        return source, stored

    @staticmethod
    def reminder_row(uow, identity, scope):
        """The owner's reminder in exactly this scope, or None. It checks no caller: the project operations already did."""
        row = uow.connection.execute(
            "SELECT r.id,r.text,r.due_at,r.current_occurrence_id,s.revision,s.status,s.next_at FROM reminders r "
            f"JOIN schedules s ON s.id=r.id WHERE r.id=? AND r.project_id IS ? AND r.recipient_id={OWNER}", (identity, scope)).fetchone()
        if row is None:
            return None
        due = row["current_occurrence_id"] is not None
        return {"reminder_id": row["id"], "revision": row["revision"], "text": row["text"],
                "state": "ended" if row["status"] == "ended" else "due" if due else "scheduled",
                "at": row["due_at"] if due else row["next_at"]}

    def _reminder(self, identity, scope, uow):
        row = self.reminder_row(uow, identity, scope)
        if row is None:
            raise not_here("Reminder")
        return row

    @staticmethod
    def visible(item, args):
        if item.get("_archived") and not args.get("include_archived", False):
            return False
        if args.get("include_closed", False):
            return True
        kind, state = item["type"], item.get("state")
        if kind == "task":  # a Story or Customer is a container and stays when closed
            return state not in CLOSED_STATES or item.get("task_type") in ("story", "customer")
        return state in ("pending", "answered") if kind == "signoff" else kind != "action" or state != "withdrawn"

    def represented_parent(self, ctx, project_id, item, args, uow):
        """Whether the Task's parent is itself shown in this inventory."""
        parent, scope = item.get("parent_id"), item.get("project_id")
        if not parent or scope != project_id and self.store(ctx, project_id, uow).find(
                ctx, project_id, ProjectTarget("task", parent, scope), uow) is None:
            return False
        found = self._readable(ctx, project_id, "task", parent, scope, uow)
        return found is not None and self.visible(found, args)

    def _readable(self, ctx, project_id, kind, identity, scope, uow):
        try:
            return self.resolve_target(ctx, project_id, kind, identity, scope, uow, allow_self=True)
        except DomainError as error:
            if error.code in SKIP:
                return None
            raise

    def store(self, ctx, project_id, uow):
        store = getattr(self.application, "project_links", None)
        if store is None:
            raise DomainError("operation_unavailable", "Project links are not installed")
        return store

    def extension_sources(self, args):
        """``(kind, lookup)`` of each installed extension type the arguments ask for."""
        wanted = args.get("type")
        section = section_of({"type": wanted}) if wanted else args.get("section", "all")
        if section not in ("all", "other") or wanted in KNOWN_TYPES:
            return []
        sources = [(kind, contribution.lookup) for contribution in self.items.contributions for kind in contribution.kinds
                   if kind not in KNOWN_TYPES and (not wanted or kind == wanted)]
        for kind, lookup in sources:
            if not callable(getattr(lookup, "project_inventory_window", None)):
                raise DomainError("operation_unavailable", f"Project inventory metadata is unavailable for {kind}")
        return sources

    def metadata_window(self, ctx, uow, sources, project_id, scan, include_links, after, limit):
        """``(rows, more)`` of the extensions' identities, checked and in inventory order."""
        rows, more = [], False
        for kind, lookup in sources:
            result = lookup.project_inventory_window(ctx, uow, kind=kind, project_id=project_id, source_project_id=scan,
                                                     include_links=include_links, after=after, limit=limit)
            found = result.get("rows") if isinstance(result, dict) else None
            if not isinstance(found, list) or any(
                    row.get("type") != kind or not isinstance(row.get("id"), str) or not isinstance(row.get("updated_at"), str)
                    for row in found):
                raise DomainError("operation_unavailable", f"Project inventory metadata is invalid for {kind}")
            more = more or bool(result.get("has_more"))
            rows += [{name: row.get(name) for name in ("type", "id", "project_id", "updated_at")} for row in found]
        return sorted(rows, key=lambda row: order_key(_metadata_key(row))), more

    def page(self, ctx, project_id, args, uow, *, scan, include_links, projects=False):
        """``(items, cursor)``: the SQL rows and the extensions' merged in one order, each read before it is shown."""
        limit, section, kind = args.get("limit", DEFAULT_LIMIT), args.get("section", "all"), args.get("type")
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise DomainError("validation_error", "limit must be between 1 and 100")
        binding = {"operation": "project_items_list" if include_links else "project_items_candidates", "project_id": project_id,
                   "scan": scan, "section": section, "type": kind, "query": args.get("query"), "projects": projects,
                   **{name: bool(args.get(name)) for name in ("root_tasks_only", "include_closed", "include_archived")}}
        after = self._decode(args.get("cursor"), binding)
        selects, params = self._selects(ctx, scan, args, include_links=include_links, projects=projects)
        size = max(limit * PAGE_EXAMINE, 50)

        def core(after):
            rows = self._window(uow, selects, params, after, size)
            return [((row["ts"], row["type"], row["scope"], row["id"]), row) for row in rows], bool(rows)

        def extension(source, after, limit):
            return self.metadata_window(ctx, uow, [source], project_id, scan, include_links, after, limit)

        def provided(source):
            def load(after):
                rows, more = extension(source, after, min(100, size))
                keyed = [(_metadata_key(row), row) for row in rows]
                return [pair for pair in keyed if is_after(pair[0], after)], more
            return load

        sources = self.extension_sources(args)
        sql, extensions = _Stream(core, bool(selects)), [_Stream(provided(source)) for source in sources]
        seen, items, budget = set(), [], AUTHORIZATION_BUDGET
        while len(items) < limit and budget > 0:
            heads = [(key, stream) for stream in (sql, *extensions) if (key := stream.head(after)) is not None
                     and (stream is sql or is_after(key, after))]
            if not heads:
                break
            key, stream = min(heads, key=lambda head: order_key(head[0]))
            row = stream.rows.pop(0)[1]
            previous, after = after, list(key)
            budget -= 1
            item = self._readable(ctx, project_id, row["type"], row["id"], key[2] or None, uow)
            if item is None or target_key(item) in seen:
                continue
            seen.add(target_key(item))
            if stream is sql and include_links:
                item["association"] = association(row["owned"], {"id": row["link_id"], "revision": row["link_revision"]}
                                                  if row["link_id"] else None)
            else:
                self.associate(ctx, uow, item, project_id)
            if not (self.visible(item, args) and section in ("all", section_of(item)) and kind in (None, "", item["type"])
                    and self._matches(item, args.get("query"))):
                continue
            if args.get("root_tasks_only") and item["type"] == "task" and item.get("parent_id"):
                if budget <= 0:  # no read is left to check its parent: the next page examines it again
                    after = previous
                    break
                budget -= 1
                if self.represented_parent(ctx, project_id, item, args, uow):
                    continue
            del item["_archived"]
            items.append(item)
        more = after is not None and (
            bool(selects and self._window(uow, selects, params, after, 1))
            or any(stream.rows or any(extension(source, after, 1)) for source, stream in zip(sources, extensions)))
        return items, self._encode(binding, after) if more else None

    def associate(self, ctx, uow, item, project_id):
        item["association"] = self.association_for(ctx, uow, item, project_id)
        return item

    def association_for(self, ctx, uow, item, project_id):
        link = self.store(ctx, project_id, uow).find(ctx, project_id, ProjectTarget(*target_key(item)), uow)
        return association(owned(uow, item, project_id), link)

    @staticmethod
    def _matches(item, query):
        return not query or query.casefold() in " ".join(str(item.get(name)) for name in ("label", "id", "project_name")).casefold()

    @staticmethod
    def _encode(binding, after):
        return base64.urlsafe_b64encode(canonical_bytes({"version": 1, "binding": binding, "after": after})).decode("ascii").rstrip("=")

    @staticmethod
    def _decode(cursor, binding):
        if cursor is None:
            return None
        try:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2000:
                raise ValueError(cursor)
            value = json.loads(base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii")))
        except ValueError as error:
            raise DomainError("validation_error", "Invalid project inventory cursor") from error
        after = value.get("after") if isinstance(value, dict) and value.get("version") == 1 and value.get("binding") == binding else None
        if not isinstance(after, list) or [type(part) for part in after] != [str] * 4:
            raise DomainError("validation_error", "The cursor belongs to another project or filter")
        return after

    def target_spec(self, ctx, project_id, spec, uow, *, allow_self=False):
        """The item one public ``{type, id, project_id}`` names, which must be its true scope."""
        spec = access.validate_public_reference(dict(spec))
        if spec["type"] not in KNOWN_TYPES and spec["type"] not in self.items.kinds:
            raise DomainError("validation_error", "This item kind does not exist")
        item = self.resolve_target(ctx, project_id, *target_key(spec), uow, allow_self=allow_self)
        if spec["type"] != access.PROJECT_TYPE and item.get("project_id") != spec.get("project_id"):
            raise DomainError("not_found", "Choose the item's actual scope")
        return item

    def record(self, ctx, item_row, uow):
        """The full read of one resolved item by its own domain."""
        kind, identity, scope = target_key(item_row)
        own = self.scope_context(ctx, scope)
        if kind in ("task", "signoff", "table"):
            return self._get(own, kind, identity, uow)
        if kind == "action":
            return self.read(self.action_context(ctx, identity, uow), "actions_get", {"action_id": identity}, uow)
        if kind == "routine":
            return {kind: self._script(own, identity, {"scope": "global" if scope is None else "project"}, uow)}
        if kind == "reminder":
            return {kind: self._reminder(identity, scope, uow)}
        if kind == access.PROJECT_TYPE:
            return {kind: access.project_view(access.guard(ctx, self.application, uow, project_id=identity)[1], uow)}
        item = {"type": kind, "id": identity}
        if kind in KNOWN_TYPES:
            return self.document_record(own, item, uow)
        return {"item": self.items.resolve(own, item, uow)}

    def document_record(self, ctx, item, uow):
        table, row = self.items.resource(ctx, item, uow)
        kind, identity = row.get("kind"), item["id"]
        if table == "documents" and kind in JOURNAL_KINDS:
            raise DomainError("not_found", "This private journal entry is not Project inventory")
        if table == "principals":
            people = self.read(ctx, "assignees_list", {}, uow).get("assignees", [])
            person = next((value for value in people if value.get("id") == identity), None)
            if person is None:
                raise DomainError("not_found", "Person is not available")
            return {"person": person}
        if table == "context_entities":
            return self.read(ctx, "context_items_get", {"item": item}, uow)
        if kind not in DOCUMENT_READS:
            raise DomainError("operation_unavailable", "This document has no read operation")
        operation, name = DOCUMENT_READS[kind]
        # The bounded reader of the library the document belongs to, whose cursor the document pane goes on with.
        library = {"scope": "project" if ctx.project_id else "shared"} if operation == "context_get" else {}
        return self.read(ctx, operation, {name: identity, **library}, uow)
