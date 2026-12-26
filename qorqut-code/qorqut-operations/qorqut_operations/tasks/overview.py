"""Lists of Tasks from every scope that the caller may read: the assignments of the owner and the coordinator, all open work by who
must act next, and the records of the types that extensions add. A scope counts only where the caller could call ``tasks_list``, and
a cursor is bound to the caller, the filters and mostly to those scopes."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import PAGE, page, schema, timestamp
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError, utc_text
from qorqut_operations.errors import require
from qorqut_operations.global_agents import effective_project_ids, global_profile
from qorqut_operations.project_lifecycle import is_installation_owner, owner_may_act
from qorqut_operations.records.locate import marks, namespace
from qorqut_operations.roles import ORDUBASHY_ROLE
from qorqut_operations.tags.catalog import labels_by_item
from .models import snooze_view
from .record_types import TYPE_ID
from .scope import task_context
from .types import custom_fields
from .workers import People

MAX_MATCHES = 20_000
TITLE_LENGTH = 180
FIELD_TEXT = 500
# A Task that has not changed for so long in one of these states is shown as stale.
STALE_AFTER = {"working": timedelta(days=1), "blocked": timedelta(days=3), "waiting": timedelta(days=7)}
HOLDER_STATES = ("open", "working", "blocked", "waiting")
RECORD_KEYS = ("id", "revision", "title", "status", "task_type", "record_type", "parent_id", "due", "updated_at")
_TYPED = "json_extract(t.fields_json,'$.\"$task\".{}')"
TASK_TYPE = f"COALESCE({_TYPED.format('task_type')},'task')"
RECORD_TYPE = _TYPED.format("record_type")
OPEN = "t.status NOT IN ('done','cancelled')"
_COMMON = {"effect_kind": "read", "supports_signoff": False, "scope_kinds": frozenset({"global"}),
           "global_capability": "read_global_context"}
_PAGE = {**PAGE, "limit": {**PAGE["limit"], "default": 100}}


def cut_title(title):
    return title if len(title) <= TITLE_LENGTH else title[:TITLE_LENGTH - 1] + "…"


def _brief(task, names, optional):
    """These fields of the Task, the optional ones where it has them, with a short title."""
    brief = {**{name: task[name] for name in names}, **{name: task[name] for name in optional if name in task}}
    if len(brief["title"]) > TITLE_LENGTH:
        brief |= {"title": cut_title(brief["title"]), "title_truncated": True}
    return brief


def _is_ordubashy(ctx, uow):
    found = global_profile(uow.connection, ctx.principal_id) if ctx.principal_kind == "agent" else None
    return found is not None and found["profile"]["role"]["id"] == ORDUBASHY_ROLE


def _scopes(app, ctx, uow, projects, skipped=()):
    """``(project or None, its name)`` of Global and each of ``projects`` where ``tasks_list`` is allowed. A refusal whose code is not
    in ``skipped`` refuses the whole list."""
    descriptor = app.registry.get("tasks_list")
    for project_id in [None, *sorted(projects)]:
        try:
            app.authorize(replace(ctx, project_id=project_id, review_project_id=project_id), descriptor, (), uow,
                          namespace=namespace(project_id))
        except DomainError as error:
            if error.code not in skipped:
                raise
            continue
        project = uow.repository("projects").get(project_id) if project_id else {"name": "Global"}
        if project:
            yield project_id, project["name"]


def _select(uow, columns, conditions, parameters, seen, message):
    """The matching Tasks of one scope, unless they and the ``seen`` ones are too many."""
    found = uow.connection.execute(f"SELECT {columns} FROM tasks t WHERE {' AND '.join(conditions)} LIMIT ?",
                                   [*parameters, MAX_MATCHES + 1 - seen]).fetchall()
    require(seen + len(found) <= MAX_MATCHES, message.format(f"{MAX_MATCHES:,}"), "result_too_large")
    return found


def _paged(found, filters, args, operation, key):
    given = {"limit": args.get("limit", 100), **({"cursor": args["cursor"]} if "cursor" in args else {})}
    return page(found, {**filters, **given}, None, operation, reverse=False, key=key)


class TaskOverview:
    def __init__(self, tasks, application):
        self.tasks, self.app = tasks, application

    def descriptor(self):
        return OperationDescriptor("tasks_overview", schema({
            **_PAGE, "assignee": {"enum": ["both", "owner", "self"], "default": "both"},
            "snooze_filter": {"enum": ["all", "active", "snoozed"], "default": "all"}, "include_closed": {"type": "boolean", "default": False},
            "view": {"enum": ["assigned", "holders"], "default": "assigned"},
            "updated_since": {"type": "string", "minLength": 1, "maxLength": 40}}), **_COMMON,
            description=instruction_text("overview-ordubashy-only-brief-owner-self-task-overview-across"), read=self.read)

    def read(self, ctx, args, options, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        require(_is_ordubashy(ctx, uow), "Task overview requires an active ecosystem Ordubashy", "forbidden")
        ctx = task_context(ctx, {"scope": "global"}, uow)
        installation = uow.repository("installation").get("service")
        owner = installation and uow.repository("principals").get(installation["owner_principal_id"])
        require(owner and owner["kind"] == "human" and owner["active"], "An active installation owner is required", "unavailable")
        if args.get("view") == "holders":
            return self.holders(ctx, args, uow, self.app.registry.get("tasks_list"), owner)
        require("updated_since" not in args, "updated_since applies to view=holders")
        now, matches, names = timestamp(self.tasks.clock), [], {}
        filters = {"assignee": args.get("assignee", "both"), "snooze_filter": args.get("snooze_filter", "all"),
                   "include_closed": args.get("include_closed", False)}
        assigned = ("EXISTS (SELECT 1 FROM relationships r WHERE r.project_id IS t.project_id AND r.from_type='task' AND r.from_id=t.id "
                    "AND r.role='assigned_to' AND r.to_type=? AND r.to_id=?)")
        conditions = ["t.project_id IS ?", "t.archived=0", *([] if filters["include_closed"] else [OPEN])]
        if filters["snooze_filter"] != "all":
            conditions.append(("NOT " if filters["snooze_filter"] == "snoozed" else "") + "(t.snoozed_until IS NULL OR t.snoozed_until<=?)")
        conditions.append({"both": "(owner_assigned OR self_assigned)", "owner": "owner_assigned", "self": "self_assigned"}[filters["assignee"]])
        for project_id, name in self._readable(ctx, uow):
            names[project_id] = name
            responsible = project_id is None or owner_may_act(uow.connection, owner["id"], project_id)
            found = _select(
                uow, "t.id,t.revision,t.title,t.status,t.due,t.snoozed_until,t.snooze_generation,"
                f"{TASK_TYPE} AS task_type,{assigned if responsible else '0'} AS owner_assigned,{assigned} AS self_assigned", conditions,
                [*(["person", owner["id"]] if responsible else []), "agent", ctx.principal_id, project_id,
                 *([] if filters["snooze_filter"] == "all" else [now])],
                len(matches), "Task overview exceeds {} matches; narrow assignee or snooze_filter")
            labels = labels_by_item(uow, project_id, "task")
            matches += [{**dict(row), "tags": labels.get(row["id"], []), "project_id": project_id, **snooze_view(dict(row), now)}
                        for row in found]
        snoozed = sum(task["snoozed"] for task in matches)
        selected, cursor = _paged(
            matches, {**filters, "principal_id": ctx.principal_id, "owner_id": owner["id"], "scopes": sorted(project or "" for project in names)},
            args, "tasks_overview",
            lambda task: (int(task["snoozed"]), task["due"] or "9999-12-31", task["project_id"] or "", task["id"]))
        groups = {}
        for task in self.tasks.project_input(ctx, selected, uow):
            project_id, part = task["project_id"], "snoozed" if task["snoozed"] else "active"
            group = groups.setdefault(project_id, {"project_id": project_id, "name": names[project_id], "active": [], "snoozed": []})
            group[part].append({
                **_brief(task, ("id", "revision", "title", "status", "due", "task_type"),
                         ("work_status", "input_needed", "input_requests", "input_version", "input_request_missing")),
                "assignees": [name for name in ("owner", "self") if task[name + "_assigned"]], "tags": task["tags"],
                **({"snoozed_until": task["snoozed_until"]} if task["snoozed"] else {})})
        return {"assignees": {"owner": owner["id"], "self": ctx.principal_id},
                "counts": {"active": len(matches) - snoozed, "snoozed": snoozed}, "scopes": [*groups.values()], "next_cursor": cursor}

    def _readable(self, ctx, uow, skipped=()):
        return _scopes(self.app, ctx, uow, ctx.allowed_project_ids & effective_project_ids(uow.connection, ctx.principal_id), skipped)

    def holders(self, ctx, args, uow, descriptor, owner):
        """All open work but Customers under each of its Workers, or under ``unassigned``. Each holder has the counts of all matches;
        the Tasks are one page, the longest untouched first."""
        for name in ("assignee", "snooze_filter", "include_closed"):
            require(name not in args, f"{name} applies to view=assigned")
        since, clock, seen, names, people = None, self.tasks.clock(), 0, {}, People(uow)
        if "updated_since" in args:
            try:
                since = datetime.fromisoformat(args["updated_since"].strip())
            except ValueError:
                raise DomainError("validation_error", "updated_since must be an ISO-8601 timestamp") from None
            require(since.tzinfo is not None, "updated_since must carry a UTC offset")
            since = utc_text(since)
        limits = {status: utc_text(clock - age) for status, age in STALE_AFTER.items()}
        groups, pairs = {}, []
        for project_id, project_name in self._readable(ctx, uow, {"project_archived"}):
            names[project_id] = project_name
            found = _select(uow, "t.id,t.revision,t.title,t.status,t.due,t.updated_at,t.worker_ids_json",
                            ["t.project_id IS ?", "t.archived=0", OPEN, f"{TASK_TYPE}!='customer'", *(["t.updated_at>=?"] if since else [])],
                            [project_id, *([since] if since else [])], seen, "Task overview exceeds {} matches; narrow updated_since")
            seen += len(found)
            for row in found:
                task = dict(row)
                workers, status, updated = json.loads(task.pop("worker_ids_json") or "[]"), task["status"], task["updated_at"] or ""
                stale = status in limits and updated < limits[status]
                for identity in workers or [None]:
                    if identity not in groups:
                        groups[identity] = self._holder(ctx, uow, identity, owner, people)
                    counts = groups[identity]["counts"]
                    for name in (status, "total", *(["stale"] if stale else [])):
                        if name in counts:
                            counts[name] += 1
                    pairs.append({**task, "project_id": project_id, "holder": identity, "stale": stale})
        selected, cursor = _paged(
            pairs, {"view": "holders", "updated_since": since, "principal_id": ctx.principal_id}, args, "tasks_overview",
            lambda pair: (groups[pair["holder"]]["rank"], pair["holder"] or "", pair["updated_at"] or "", pair["project_id"] or "", pair["id"]))
        for pair, task in zip(selected, self.tasks.project_input(ctx, selected, uow)):
            brief = _brief({**task, "project_name": names[task["project_id"]]}, (
                "id", "project_id", "revision", "title", "status", "due", "updated_at", "project_name"), ("work_status", "input_needed"))
            groups[pair["holder"]]["tasks"].append({**brief, **({"stale": True} if pair["stale"] else {})})
        ordered = sorted(groups.values(), key=lambda group: (group.pop("rank"), group["holder"]["id"] or ""))
        return {"view": "holders", "holders": ordered,
                "counts": {"tasks": seen, "stale": sum(group["counts"]["stale"] for group in ordered),
                           "unassigned": groups[None]["counts"]["total"] if None in groups else 0},
                "stale_after_days": {status: age.days for status, age in STALE_AFTER.items()}, "next_cursor": cursor}

    @staticmethod
    def _holder(ctx, uow, identity, owner, people):
        principal = uow.repository("principals").get(identity) if identity else None
        if identity is None:
            name, kind, rank = "Unassigned", "unassigned", 4
        else:
            name = principal["display_name"] if principal else identity
            kind, rank = (("person", 3) if not principal else ("self", 0) if identity == ctx.principal_id
                          else ("agent", 1) if principal["kind"] == "agent" else ("owner", 2) if identity == owner["id"] else ("person", 3))
        return {"holder": {"id": identity, "name": name, "kind": kind, **({"ended": True} if principal and people.ended(identity) else {})},
                "counts": {**dict.fromkeys(HOLDER_STATES, 0), "stale": 0, "total": 0}, "tasks": [], "rank": rank}


def _microseconds(value):
    """0 for what is no instant."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0
    return (parsed.replace(tzinfo=parsed.tzinfo or timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


def _shown_fields(text):
    """The plain values among the custom fields, long texts cut."""
    values = json.loads(text)
    fields = custom_fields({"fields_json": values}) if isinstance(values, dict) else {}
    return {name: value[:FIELD_TEXT] if isinstance(value, str) else value for name, value in fields.items()
            if isinstance(value, (str, int, float))}


class TaskRecordsList:
    def __init__(self, tasks, application):
        self.tasks, self.app = tasks, application

    def descriptor(self):
        return OperationDescriptor("tasks_records_list", schema({
            "record_types": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
                             "items": {"type": "string", "pattern": TYPE_ID.pattern}},
            "include_closed": {"type": "boolean", "default": False}, **_PAGE}, ("record_types",)), **_COMMON,
            description=instruction_text("records-list-list-the-records-of-given-extension-record-types"), read=self.read)

    def read(self, ctx, args, options, uow):
        """The types need not be active, so that the records of an extension that is switched off are still found."""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        projects = ctx.allowed_project_ids
        if ctx.principal_kind == "human":
            allowed = is_installation_owner(uow.connection, ctx.principal_id)
        else:
            allowed, projects = _is_ordubashy(ctx, uow), projects & effective_project_ids(uow.connection, ctx.principal_id)
        require(allowed, "Task records require the installation owner or an active ecosystem Ordubashy", "forbidden")
        record_types, include_closed = sorted(args["record_types"]), args.get("include_closed", False)
        conditions = ["t.project_id IS ?", "t.archived=0", f"{RECORD_TYPE} IN {marks(record_types)}", *([] if include_closed else [OPEN])]
        matches, names = [], {}
        for project_id, name in _scopes(self.app, ctx, uow, projects, {"forbidden", "policy_denied", "project_archived"}):
            names[project_id] = name
            for row in _select(uow, "t.id,t.revision,t.title,t.status,t.parent_id,t.due,t.updated_at,t.fields_json,"
                               f"{TASK_TYPE} AS task_type,{RECORD_TYPE} AS record_type", conditions, [project_id, *record_types],
                               len(matches), "Task records list exceeds {} matches; narrow record_types"):
                matches.append({**{name: row[name] for name in RECORD_KEYS}, "title": cut_title(row["title"]),
                                "fields": _shown_fields(row["fields_json"]), "project_id": project_id})

        def position(match):
            # Global, the projects by name, and in each the newest change first.
            project_id = match["project_id"]
            return (int(project_id is not None), names[project_id] if project_id else "", project_id or "", -_microseconds(match["updated_at"]),
                    match["id"])

        selected, cursor = _paged(matches, {
            "record_types": record_types, "include_closed": include_closed, "principal_id": ctx.principal_id,
            "scopes": sorted(project or "" for project in names)}, args, "tasks_records_list", position)
        groups = {}
        for match in selected:
            project_id = match.pop("project_id")
            groups.setdefault(project_id, {"project_id": project_id, "name": names[project_id], "records": []})["records"].append(match)
        return {"groups": [*groups.values()], **({"cursor": cursor} if cursor else {})}
