"""The records of given extension record types, across every scope the caller may read, in one call.

The cross-scope model is ``overview``'s: Global and each readable project are read under the same authorization a
``tasks_list`` call by this caller in that scope would get, so the list is never a route around a read denial, and a
scope the caller may not read is skipped. The page and its cursor are bound to the caller, the readable scopes and the
filters. A record is an ordinary Task holding ``record_type`` among its typed attributes (``record_types``); the type
ids are not checked against the active types, so a record of a type whose extension is switched off is still found,
exactly as ``tasks_list`` finds it. Only the record's own summary is read here: no discussions and no notes."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

import calendar
from dataclasses import replace
from datetime import datetime, timezone
import json

from qorqut_operations.application.plans import PAGE, page, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import DomainError
from qorqut_operations.global_agents import effective_project_ids, is_global_agent
from qorqut_operations.roles import ORDUBASHY_ROLE
from qorqut_operations.tasks.overview import MAX_MATCHES
from qorqut_operations.tasks.record_types import TYPE_ID
from qorqut_operations.tasks.types import custom_fields

OPERATION = "tasks_records_list"
# A Task title is cut like the overview's; a custom field's string value is cut without a marker.
TITLE_LENGTH = 180
FIELD_TEXT = 500
RECORD_KEYS = ("id", "revision", "title", "status", "task_type", "record_type", "parent_id", "due", "updated_at")
FORBIDDEN = "Task records require the installation owner or an active ecosystem Ordubashy"
# What makes a scope one the caller may not read, as ``tasks_list`` itself would refuse it: not theirs, denied by policy,
# or archived. Anything else authorize raises is a defect of the call, not a scope to skip.
UNREADABLE = frozenset({"forbidden", "policy_denied", "project_archived"})


def instant(value):
    """A stored ISO-8601 instant as whole microseconds, so its negation sorts the newest change first."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return calendar.timegm(parsed.utctimetuple()) * 1_000_000 + parsed.microsecond


def shown_fields(values):
    """A record's own custom values: the engine's typed attributes are left out, and only a stored scalar is shown."""
    if isinstance(values, (str, bytes, bytearray)):
        try:
            values = json.loads(values)
        except ValueError:
            return {}
    if not isinstance(values, dict):
        return {}
    shown = {}
    for name, value in custom_fields({"fields_json": values}).items():
        if type(value) is str:
            shown[name] = value[:FIELD_TEXT]
        elif type(value) in (int, float, bool):
            shown[name] = value
    return shown


def record(row):
    """One matched Task as the list shows it: its own summary and field values, without its discussion."""
    shown = {key: row[key] for key in RECORD_KEYS}
    if len(shown["title"]) > TITLE_LENGTH:
        shown["title"] = shown["title"][:TITLE_LENGTH - 1] + "…"
    shown["fields"] = shown_fields(row["fields_json"])
    return shown


class TaskRecordsList:
    def __init__(self, tasks, application):
        self.tasks, self.app = tasks, application

    def descriptor(self):
        return OperationDescriptor(
            OPERATION, schema({"record_types": {"type": "array", "minItems": 1, "maxItems": 8, "uniqueItems": True,
                                                "items": {"type": "string", "pattern": TYPE_ID.pattern}},
                               "include_closed": {"type": "boolean", "default": False},
                               **PAGE, "limit": {**PAGE["limit"], "default": 100}},
                              ("record_types",)),
            effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"global"}), global_capability="read_global_context",
            description=instruction_text('records-list-list-the-records-of-given-extension-record-types'), read=self.read)

    def read(self, ctx, args, options, uow):
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        installation = uow.repository("installation").get("service")
        profile = uow.repository("agent_profiles", project_id=None).get(ctx.principal_id)
        if ctx.principal_kind == "human":
            allowed = bool(installation and installation["owner_principal_id"] == ctx.principal_id)
        else:
            allowed = bool(ctx.principal_kind == "agent" and profile and is_global_agent(uow.connection, ctx.principal_id)
                           and profile["profile_json"]["role"]["id"] == ORDUBASHY_ROLE)
        if not allowed:
            raise DomainError("forbidden", FORBIDDEN)
        record_types = sorted(args["record_types"])
        include_closed = args.get("include_closed", False)
        # The aggregate must not become an alternate route around task read denials.
        descriptor = self.app.registry.get("tasks_list")
        # An active global agent's projects are the active directory; the owner's are the active projects it may act in.
        readable = (sorted(ctx.allowed_project_ids) if ctx.principal_kind == "human"
                    else sorted(ctx.allowed_project_ids & effective_project_ids(uow.connection, ctx.principal_id)))
        matches, scopes = [], {}
        for project_id in [None, *readable]:
            selected = replace(ctx, project_id=project_id, review_project_id=project_id)
            try:
                self.app.authorize(selected, descriptor, (), uow, namespace="project:" + project_id if project_id else "global")
            except DomainError as error:
                # A scope this caller may not read is theirs to skip, not an error of the whole list.
                if error.code not in UNREADABLE:
                    raise
                continue
            project = uow.repository("projects").get(project_id) if project_id else None
            if project_id and not project:
                continue
            scopes[project_id] = project["name"] if project else "Global"
            found = uow.connection.execute(
                "SELECT t.id,t.revision,t.title,t.status,t.parent_id,t.due,t.updated_at,t.fields_json,"
                "COALESCE(json_extract(t.fields_json,'$.\"$task\".task_type'),'task') AS task_type,"
                "json_extract(t.fields_json,'$.\"$task\".record_type') AS record_type FROM tasks t "
                "WHERE t.project_id IS ? AND t.archived=0 AND "
                "json_extract(t.fields_json,'$.\"$task\".record_type') IN (" + ",".join("?" * len(record_types)) + ")"
                + ("" if include_closed else " AND t.status NOT IN ('done','cancelled')")
                + " LIMIT ?", [project_id, *record_types, MAX_MATCHES + 1 - len(matches)]).fetchall()
            matches.extend({**record(row), "project_id": project_id} for row in found)
            if len(matches) > MAX_MATCHES:
                raise DomainError("result_too_large", f"Task records list exceeds {MAX_MATCHES:,} matches; narrow record_types")
        # Bind continuation to identity, the readable scopes and the filters, as the overview binds its own.
        filters = {"record_types": record_types, "include_closed": include_closed, "principal_id": ctx.principal_id,
                   "scopes": sorted(project or "" for project in scopes)}
        selected, cursor = page(matches, {**filters, "limit": args.get("limit", 100),
                                          **({"cursor": args["cursor"]} if "cursor" in args else {})},
                                None, OPERATION, reverse=False, key=self.position(scopes))
        groups = {}
        for match in selected:
            group = groups.setdefault(match["project_id"], {"project_id": match["project_id"],
                                                            "name": scopes[match["project_id"]], "records": []})
            group["records"].append({key: match[key] for key in (*RECORD_KEYS, "fields")})
        return {"groups": list(groups.values()), **({"cursor": cursor} if cursor else {})}

    @staticmethod
    def position(scopes):
        """Global first, then the projects by name, and inside a group the newest change first."""
        def key(match):
            project_id = match["project_id"]
            group = (0, "", "") if project_id is None else (1, scopes[project_id], project_id)
            return (*group, -instant(match["updated_at"]), match["id"])
        return key