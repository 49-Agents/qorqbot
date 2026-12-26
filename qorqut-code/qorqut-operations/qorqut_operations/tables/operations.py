"""Tables of a project or of Global: typed rows, or the entries of a CRM, which the host's CRM service keeps."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
import json
import math

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import (PAGE, TEXT, UUID, PlanBuilder, apply_records, page, prepare_job, require_revision, rows,
                                                 schema, utc_clock)
from qorqut_operations.contracts import canonical_bytes, new_id, plain
from qorqut_operations.errors import DomainError, require
from qorqut_operations.discussion.follows import ThreadItem, auto_follow
from qorqut_operations.near_spelling import HELP, PLACES, near_spellings, stands
from qorqut_operations.records.associations import TASK_IDS, link_new_resource
from qorqut_operations.records.locate import LOCATED, Family, RecordLookup
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.team_channel import installation_owner_id
from . import crm_model
from .history import TableHistory, children_of, snapshot

KEY = {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"}
LABEL = {"type": "string", "minLength": 1, "maxLength": 200}
COLUMNS = {"type": "array", "items": schema({
    "id": KEY, "name": LABEL, "type": {"enum": ["text", "number", "boolean", "date", "json"]},
    "record_field": {"type": "string", "minLength": 1, "maxLength": 100}}, ("id", "name", "type")), "minItems": 1, "maxItems": 100}
STAGE = schema({"id": KEY, "name": LABEL, "archived": {"type": "boolean"}}, ("id", "name"))
FIELDS = {"title": LABEL, "description": {"type": "string", "maxLength": 10000}, "columns": COLUMNS,
          "tags": schema({"topics": {"type": "array", "items": LABEL, "uniqueItems": True, "maxItems": 100}}),
          "archived": {"type": "boolean"},
          "crm_config": schema({"stages": {"type": "array", "items": STAGE, "maxItems": crm_model.MAX_STAGES}})}
TABLE_KIND = {"table_kind": {"enum": [*crm_model.KINDS]}}
CELLS = {"type": "object", "maxProperties": 100, "propertyNames": KEY}
ROW_ID = {"anyOf": [UUID, {"type": "string", "pattern": "^[0-9A-HJKMNP-TV-Z]{26}$"}]}
ROW = schema({"id": ROW_ID, "cells": CELLS, "source_upload_id": {"anyOf": [UUID, {"type": "null"}]}}, ("cells",))
SCOPE = {"scope": {"enum": ["project", "global"]}}
MAX_ROWS = 50000
MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024
MAX_ROW_BYTES = 200000
ARCHIVE = "tables_archive"
CAPTURE = "capture_table_version"
STORED = {"columns": "columns_json", "tags": "tags_json", "crm_config": "crm_config_json"}
PUBLIC = {column: name for name, column in STORED.items()}
SCOPED_RESOURCES = frozenset({"data_tables", "data_rows", "crm_entries", "table_versions", "jobs"})

READS = {
    "tables_list": ({**PAGE, "query": TEXT, "include_archived": {"type": "boolean"}, "topic": LABEL, **TABLE_KIND}, ()),
    "tables_get": ({"table_id": UUID}, ("table_id",)),
    "tables_rows_list": ({**PAGE, "table_id": UUID, "query": {**TEXT, "description": HELP}, "equals": CELLS, "order_by": KEY,
                          "descending": {"type": "boolean"},
                          "columns": {"type": "array", "items": KEY, "minItems": 1, "maxItems": 100,
                                      "description": "Return only the cells of these columns."}}, ("table_id",)),
    "tables_history": ({**PAGE, "table_id": UUID}, ("table_id",)),
}
WRITES = {
    "tables_create": ({**FIELDS, **TABLE_KIND, "task_ids": TASK_IDS}, ("title",)),
    "tables_update": ({"table_id": UUID, "changes": {**schema(FIELDS), "minProperties": 1}}, ("table_id", "changes")),
    "tables_rows_write": ({"table_id": UUID, "rows": {"type": "array", "items": ROW, "maxItems": 1000},
                           "delete_ids": {"type": "array", "items": ROW_ID, "maxItems": 1000, "uniqueItems": True}}, ("table_id",)),
    "tables_history_retry": ({"version_id": UUID}, ("version_id",)),
    ARCHIVE: ({"table_id": UUID}, ("table_id",)),
}
DESCRIPTIONS = {
    "tables_list": "Find shared project tables by title, topic or table_kind (general or crm). All agents use the same tables. Use "
                   "scope=global for Global tables.",
    "tables_get": "Read a table's kind (general or crm), columns, CRM stages, revision, associations and Git history status before editing "
                  "it. Global tables need scope=global.",
    "tables_rows_list": "Read paginated table rows, optionally searching values or matching cells exactly. Pagination restarts if the table "
                        "changes. For a CRM table the rows are its entries (same as crm_entries_list).",
    "tables_history": "Read the saved Git commit or pending snapshot for each table revision. Does not return raw upload contents.",
    "tables_create": "Create a shared project table, or with scope=global a Global table (owner and authorized global agents; no Task "
                     "associations or uploads). table_kind is general (default; typed data rows) or crm (memberships that point at existing "
                     "Task records; fixed at creation; optional crm_config stages and columns, with default name/roles/email columns). "
                     "Choose stable column IDs, display names and text/number/boolean/date/json types. A CRM column with record_field shows "
                     "a live Task field instead of storing a value. No formulas execute. Creating an archived Global table needs owner "
                     "approval.",
    "tables_update": "Update title, description, tags, archive state or the full column list with expected_revision; a CRM also updates "
                     "crm_config (a stage that entries still use cannot be removed; retire it with archived=true). The table kind never "
                     "changes. Rename a column by keeping its ID. Removing a column deletes its cells. Type changes must fit existing "
                     "values. Archiving a Global table needs owner approval; restoring one does not.",
    "tables_rows_write": "Atomically insert rows without IDs, patch existing rows by ID, or remove rows with delete_ids. Supply the table's "
                         "expected_revision. Omitted cells are preserved; null clears a cell. Every batch gets one Git snapshot. Reuse the "
                         "idempotency key after a lost response. Refused for a CRM table: use crm_entries_add, crm_entries_update and "
                         "crm_entries_remove.",
    "tables_history_retry": "Queue publication of a pending table version and any earlier pending versions in this project, or in Global "
                            "with scope=global. Never modifies table data.",
    ARCHIVE: "Archive a table with expected_revision. For Global tables an agent's request always needs the installation owner's approval; "
             "restore with tables_update archived=false. Archived tables keep their data but reject row edits.",
}


def table_namespace(ctx, args):
    scope = args.get("scope")
    if scope == "global" or not ctx.project_id and scope != "project":
        return "global"
    return f"project:{ctx.project_id or ''}"


def table_context(ctx, args, uow):
    """The caller in the scope that ``args`` selects; for Global without a project, if it may enter."""
    if table_namespace(ctx, args) != "global":
        return ctx
    if ctx.principal_kind == "human":
        allowed = installation_owner_id(uow) == ctx.principal_id
    else:
        profile = uow.repository("agent_profiles", project_id=None).get(ctx.principal_id)
        allowed = ctx.principal_kind == "agent" and profile and profile["status"] == "active"
    require(allowed and "read_global_context" in ctx.global_capabilities,
            "Global tables require the owner or an authorized global agent", "forbidden")
    return replace(ctx, project_id=None, review_project_id=None)


def table_lookup():
    """The ``locate_scope`` of operations with a ``table_id``."""
    return RecordLookup(Family("data_tables", "table_id", "tables_get", "Table",
                               global_gate=lambda ctx, uow: table_context(ctx, {"scope": "global"}, uow)))


def version_program(project_id):
    return "tables.global-version" if project_id is None else "tables.version"


def plan_project(plan):
    return None if plan.target_namespace == "global" else plan.target_namespace.removeprefix("project:")


def archives(before, values):
    return values.get("archived") is True and not (before and before["archived"])


def columns_checked(columns):
    """The columns by id."""
    names = {column["name"].strip().casefold() for column in columns}
    by_id = {column["id"]: column for column in columns}
    require("" not in names and len(names) == len(by_id) == len(columns), "Column IDs and names must be non-empty and unique")
    return by_id


def _iso_date(value):
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


FITS = {"json": lambda value: True, "text": lambda value: isinstance(value, str), "boolean": lambda value: type(value) is bool,
        "number": lambda value: type(value) is int or type(value) is float and math.isfinite(value), "date": _iso_date}


def cells_checked(cells, columns):
    """``columns`` as from ``columns_checked``."""
    unknown = sorted(cells.keys() - columns.keys())
    require(not unknown, "Cells name an unknown column", details={"columns": unknown})
    for key, value in cells.items():
        kind = columns[key]["type"]
        if value is not None and not FITS[kind](value):
            raise DomainError("validation_error", f"Column {key} expects {kind} or null; values are never silently converted")
    try:
        size = len(json.dumps(plain(cells), ensure_ascii=False, allow_nan=False).encode())
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise DomainError("validation_error", "Cells must contain finite JSON values") from exc
    require(size <= MAX_ROW_BYTES, "A row must be at most 200 KB")


def cell_text(cells):
    return "\n".join(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) for value in cells.values()
                     if value is not None)


def _title(value):
    title = value.strip()
    require(title, "Table title must not be blank")
    return title


def _rows_of(ctx, table_id, uow, children):
    return rows(uow, children, ctx.project_id, where="table_id=?", parameters=(table_id,), maximum=MAX_ROWS)


def _job(applied, kind, wanted):
    return next(row for row in applied if isinstance(row, dict) and row.get("kind") == kind and wanted(row["arguments_json"]))


class TableOperations:
    """``project_root(project_row)`` is the folder of a project, and ``job_programs`` the registry with the two ``version_program``s,
    which run ``history.run``."""

    def __init__(self, database, operations_root, project_root, *, clock=utc_clock, job_programs=None):
        self.database, self.clock, self.job_programs = database, clock, job_programs
        self.history = TableHistory(database, operations_root, project_root)
        self.crm = None

    def bind_crm(self, crm):
        """Once, before the catalog is frozen."""
        if self.crm is not None:
            raise AssemblyError("The Table service is already bound to its CRM operations")
        missing = [name for name in ("list_entries", "field_definitions") if not callable(getattr(crm, name, None))]
        if missing:
            raise AssemblyError("CRM operations must provide " + ", ".join(missing))
        self.crm = crm
        return self

    def crm_service(self):
        require(self.crm is not None, "CRM tables are not installed in this composition", "operation_unavailable")
        return self.crm

    def register(self, registry):
        lookup = table_lookup()
        for name, (fields, required) in {**READS, **WRITES}.items():
            located = {"locate_scope": lookup} if "table_id" in fields else {}
            if name in READS:
                handlers = {"effect_kind": "read", "supports_signoff": False,
                            "read": lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)}
            else:
                fields = {**fields, "rationale": TEXT}
                handlers = {"prepare": lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                            "apply": self.apply, "validate_targets": self.validate_scope}
            registry.register(OperationDescriptor(
                name, schema({**SCOPE, **fields}, required), description=DESCRIPTIONS[name] + (LOCATED if located else ""),
                scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context", resolve_namespace=table_namespace,
                **located, **handlers))

    @staticmethod
    def table(ctx, identity, uow):
        return uow.repository("data_tables", project_id=ctx.project_id).get(identity, required=True)

    @staticmethod
    def table_rows(ctx, identity, uow):
        return _rows_of(ctx, identity, uow, "data_rows")

    @classmethod
    def table_children(cls, ctx, table, uow):
        """The rows, or for a CRM all entries with the removed ones."""
        return _rows_of(ctx, table["id"], uow, children_of(table))

    @staticmethod
    def row_view(row):
        return {"cells" if name == "cells_json" else name: value for name, value in row.items()}

    def view(self, ctx, row, uow):
        def first(columns, table, more=""):
            return uow.connection.execute(f"SELECT {columns} FROM {table} WHERE project_id IS ? AND table_id=? {more}",
                                          (ctx.project_id, row["id"])).fetchone()

        count = first("count(*)", children_of(row), "AND removed=0" if row["table_kind"] == "crm" else "")[0]
        version = first("id,git_commit", "table_versions", "ORDER BY sequence DESC LIMIT 1") or {"id": None, "git_commit": None}
        return {**{PUBLIC.get(name, name): value for name, value in row.items()}, "archived": bool(row["archived"]), "row_count": count,
                "versioning": {"state": "saved" if version["git_commit"] else "pending", "version_id": version["id"],
                               "commit": version["git_commit"]}}

    def read(self, operation, ctx, args, uow):
        ctx = table_context(ctx, args, uow)

        def paged(found, arguments=args, **ordering):
            selected, cursor = page(found, arguments, ctx.project_id, operation, **ordering)
            return selected, {"next_cursor": cursor}

        if operation == "tables_list":
            query = (args.get("query") or "").casefold()
            selected, following = paged([
                row for row in rows(uow, "data_tables", ctx.project_id)
                if (args.get("include_archived") or not row["archived"]) and query in f"{row['title']} {row['description']}".casefold()
                and (not args.get("topic") or args["topic"] in row["tags_json"].get("topics", []))
                and args.get("table_kind") in (None, row["table_kind"])])
            return {"items": [self.view(ctx, row, uow) for row in selected], **following}
        table = self.table(ctx, args["table_id"], uow)
        if operation == "tables_history":
            selected, following = paged([dict(row) for row in uow.connection.execute(
                "SELECT id,table_id,table_revision,sequence,actor_id,operation,path,snapshot_hash,git_commit,created_at "
                "FROM table_versions WHERE project_id IS ? AND table_id=?", (ctx.project_id, table["id"]))],
                key=lambda row: (row["sequence"], row["id"]))
            return {"items": selected, **following}
        if operation == "tables_get":
            return {"table": self.view(ctx, table, uow)}
        columns = columns_checked(table["columns_json"])
        if args.get("columns"):
            unknown = set(args["columns"]) - columns.keys()
            if unknown:
                raise DomainError("validation_error", "columns names an unknown column", details={"columns": sorted(unknown)})
            found = self.read(operation, ctx, {key: value for key, value in args.items() if key != "columns"}, uow)
            for item in found["items"]:
                if "cells" in item:             # a CRM entry this reader may not see has none
                    item["cells"] = {key: value for key, value in item["cells"].items() if key in args["columns"]}
            return found
        if table["table_kind"] == "crm":
            return self.crm_service().list_entries(ctx, table, args, uow, operation)
        equals, order_by = args.get("equals", {}), args.get("order_by")
        cells_checked(equals, columns)
        query = (args.get("query") or "").casefold()

        def comparable(key, value):
            # As numbers 1 and 1.0 are equal; in JSON values 1 and true are not.
            return value if columns[key]["type"] == "number" else canonical_bytes(value)

        wanted = {key: comparable(key, value) for key, value in equals.items()}

        def equal(row):
            cells = row["cells_json"]
            return all(key in cells and comparable(key, cells[key]) == value for key, value in wanted.items())

        def order(row):
            place = (row["position"], row["id"])
            if not order_by:
                return place
            value = row["cells_json"].get(order_by)
            return value is not None, "" if value is None else value, *place

        require(not order_by or columns.get(order_by, {"type": "json"})["type"] != "json",
                "Sort by a known text, number, boolean or date column")
        table_rows, found, left = self.table_rows(ctx, table["id"], uow), [], []
        for row in table_rows:
            if not query or query in json.dumps([*row["cells_json"].values()], ensure_ascii=False).casefold():
                (found if equal(row) else left).append(row)
        revision = {"table_revision": table["revision"]}
        selected, following = paged(found, {**args, **revision}, key=order, reverse=args.get("descending", False))
        result = {"items": [self.row_view(row) for row in selected], **following, **revision}
        if query and not args.get("cursor") and not any(stands(args["query"], cell_text(row["cells_json"])) for row in found):
            result.update(self.unfound(args["query"], columns, table_rows, found, left))
        return result

    @staticmethod
    def unfound(query, columns, table_rows, found, left):
        """For a search that found the text only inside of words, or not at all: the rows with the word that ``equals`` left out, or
        else words of the Table that are spelled alike."""
        def place(row):
            texts = (row["cells_json"].get(key) for key in columns)
            return {"id": row["id"], "title": next((text[:180] for text in texts if isinstance(text, str) and text.strip()), "")}

        holding, answer = [row for row in left if stands(query, cell_text(row["cells_json"]))], {}
        if not holding and (near := near_spellings(query, ((place(row), cell_text(row["cells_json"])) for row in table_rows))):
            answer["near_spellings"] = near
        if shown := holding or ([] if found else left):
            answer["left_out"] = [{"why": "equals", "matches": len(shown), "without": ["equals"],
                                   "in": [place(row) for row in shown[:PLACES]]}]
        return answer

    def prepare(self, operation, ctx, args, options, uow):
        ctx = table_context(ctx, args, uow)
        builder = PlanBuilder(ctx, operation, args, operation.replace("_", " ").title(), clock=self.clock)
        if operation == "tables_history_retry":
            version = uow.repository("table_versions", project_id=ctx.project_id).get(args["version_id"], required=True)
            self._publish(builder, version["id"], uow)
            return builder.build()
        if operation == "tables_create":
            identity = self._create(builder, args, uow)
        else:
            identity = args["table_id"]
            self._change(builder, operation, self.table(ctx, identity, uow), args, options, uow)
        self.plan_version(builder, identity, uow)
        return builder.build()

    def _create(self, builder, args, uow):
        ctx, identity, columns = builder.ctx, new_id(), args.get("columns")
        require(ctx.project_id is not None or not args.get("task_ids"), "Global tables have no Task associations")
        kind, extra = args.get("table_kind", crm_model.GENERAL), {}
        crm_model.require(kind in crm_model.KINDS, "A table kind is general or crm")
        crm = kind == crm_model.CRM
        definitions = self.crm_service().field_definitions(ctx, uow) if crm else None
        if crm and columns is None:
            columns = crm_model.default_columns()
        require(columns is not None, "A general table needs its columns")
        require(crm or "crm_config" not in args, "crm_config belongs to a CRM table")
        columns = crm_model.columns_validated(columns, definitions, crm=crm)
        if crm:
            extra = {"table_kind": kind, "crm_config_json": crm_model.config_checked(args.get("crm_config", {}))}
        values = {"id": identity, "title": _title(args["title"]), "description": args.get("description", ""), "columns_json": columns,
                  "tags_json": args.get("tags", {}), "archived": args.get("archived", False), "created_by": ctx.principal_id,
                  "created_at": builder.at, "updated_at": builder.at, **extra}
        resource = builder.record("data_tables", identity, None, values, label=values["title"])
        if ctx.project_id is not None:
            link_new_resource(builder, uow, "data_tables", identity, args.get("task_ids", ()))
        elif archives(None, values):
            builder.policy_effect(resource, ARCHIVE, "Archives the new Global table")
        return identity

    def _change(self, builder, operation, current, args, options, uow):
        ctx, identity, values = builder.ctx, current["id"], {}
        crm, archived = current["table_kind"] == crm_model.CRM, current["archived"]
        require_revision(current, options.expected_revision)
        if operation == "tables_rows_write":
            require(not crm, "A CRM table holds memberships, not data rows; use crm_entries_add, crm_entries_update or crm_entries_remove")
            require(not archived, "Unarchive the table before editing rows")
            updates, deletes = args.get("rows", []), {*args.get("delete_ids", [])}
            require(updates or deletes, "Supply rows or delete_ids")
            self.append_rows(builder, uow, current, self.table_rows(ctx, identity, uow), updates, deletes)
        else:
            require(operation != ARCHIVE or not archived, "The table is already archived")
            changes = {"archived": True} if operation == ARCHIVE else args["changes"]
            values = {STORED.get(name, name): value for name, value in changes.items()}
            if "title" in values:
                values["title"] = _title(values["title"])
            require(not (crm and archived and values.keys() & {"columns_json", "crm_config_json"}) or values.get("archived") is False,
                    "Unarchive the table before changing its schema")
            if "crm_config_json" in values:
                require(crm, "crm_config belongs to a CRM table")
                values["crm_config_json"] = crm_model.config_checked(values["crm_config_json"])
                used = uow.connection.execute("SELECT DISTINCT stage_id FROM crm_entries WHERE project_id IS ? AND table_id=? AND "
                                              "stage_id IS NOT NULL", (ctx.project_id, identity))
                crm_model.stage_removal_checked(current["crm_config_json"], values["crm_config_json"], [stage for stage, in used])
            if "columns_json" in values:
                definitions = self.crm_service().field_definitions(ctx, uow) if crm else None
                values["columns_json"] = crm_model.columns_validated(values["columns_json"], definitions, crm=crm)
                if crm:
                    crm_model.bindings_checked(current["columns_json"], values["columns_json"])
                self._fit_cells(builder, current, values["columns_json"], uow)
        resource = builder.record("data_tables", identity, current, {**values, "updated_at": builder.at}, label=current["title"])
        if archives(current, values) and (ctx.project_id is None or operation == ARCHIVE):
            builder.policy_effect(resource, ARCHIVE, "Archives the table; its data stays available to restore")

    def _fit_cells(self, builder, table, columns, uow):
        """Drops the cells of columns that are gone; the others must fit the types that their columns have now."""
        local = {column["id"]: column for column in columns if column.get("record_field") is None}
        for row in self.table_children(builder.ctx, table, uow):
            cells = {key: value for key, value in row["cells_json"].items() if key in local}
            cells_checked(cells, local)
            if cells != row["cells_json"]:
                builder.record(children_of(table), row["id"], row, {"cells_json": cells, "updated_by": builder.ctx.principal_id})

    def _publish(self, builder, version_id, uow):
        prepare_job(builder, uow, version_program(builder.ctx.project_id), {"version_id": version_id}, programs=self.job_programs)

    def plan_version(self, builder, table_id, uow):
        """Has the plan save the Table as it will be, and commit that in the background."""
        version_id = new_id()
        self.history.prepare(builder, table_id, version_id, uow)
        self._publish(builder, version_id, uow)

    def append_rows(self, builder, uow, table, all_rows, updates, deletes):
        ctx, identity, columns = builder.ctx, table["id"], columns_checked(table["columns_json"])
        existing, author = {row["id"]: row for row in all_rows}, ctx.principal_id
        position = max((row["position"] for row in all_rows), default=-1)
        if deletes - existing.keys():
            raise DomainError("not_found", "A row to delete does not belong to this table")
        for key in deletes:
            builder.record("data_rows", key, existing[key], {}, action="delete")
        seen = {*deletes}
        for item in updates:
            key, source = item.get("id") or new_id(), item.get("source_upload_id")
            require(ctx.project_id is not None or source is None, "Global table rows cannot reference a Data Upload")
            require(key not in seen, "A batch cannot change a row more than once")
            seen.add(key)
            before = existing.get(key)
            require("id" not in item or before is not None, "A row to update does not belong to this table; omit id to insert", "not_found")
            cells = {**(before["cells_json"] if before else {}), **item["cells"]}
            cells_checked(cells, columns)
            values = {"cells_json": cells, "updated_by": author, "updated_at": builder.at}
            if source:
                upload = uow.repository("documents", project_id=ctx.project_id).get(source, required=True)
                require((upload["kind"], upload["availability"]) == ("data_upload", "ready"),
                        "Source must be a ready Data Upload in this project")
            if "source_upload_id" in item:
                values["source_upload_id"] = source
            if before is None:
                position += 1
                values.update(id=key, table_id=identity, position=position, created_by=author, created_at=builder.at)
            builder.record("data_rows", key, before, values)
        require(len(existing.keys() | seen) - len(deletes) <= MAX_ROWS, f"A table supports up to {MAX_ROWS} rows")

    def apply_all(self, ctx, plan, uow):
        """``(what the operation answers for each changed Table, the applied records)``; also for plans of the CRM service."""
        applied = apply_records(ctx, replace(plan, changes=tuple(change for change in plan.changes if change.action != CAPTURE)), uow)
        deleted = {change.resource.resource_id for change in plan.changes
                   if (change.resource.resource_type, change.action) == ("data_rows", "delete")}
        written = [row for row in applied if isinstance(row, dict) and "cells_json" in row and "record_task_id" not in row
                   and row["id"] not in deleted]
        return [{"table": self.view(ctx, table, uow), "rows": [self.row_view(row) for row in written if row["table_id"] == table["id"]],
                 "deleted_ids": sorted(deleted), "job_id": job["id"]} for table, job in self.capture_all(ctx, plan, applied, uow)], applied

    def capture_all(self, ctx, plan, applied, uow):
        """Saves the version of each Table that ``plan`` changes; ``[(table, the job that commits it)]``. ``applied`` has the jobs."""
        captured, kind = [], version_program(plan_project(plan))
        for change in plan.changes:
            if change.action != CAPTURE:
                continue
            table = self.table(ctx, change.values["table_id"], uow)
            state = snapshot(table, sorted(self.table_children(ctx, table, uow), key=lambda row: row["id"]))
            require(len(canonical_bytes(state)) <= MAX_SNAPSHOT_BYTES,
                    "A table snapshot must be at most 10 MiB; split this dataset into tables")
            self.history.capture(ctx, table, state, change, uow)
            captured.append((table, _job(applied, kind, lambda job: job["version_id"] == change.values["id"])))
        return captured

    @staticmethod
    def validate_scope(ctx, plan, uow):
        project_id, archived = plan_project(plan), []
        resources = [entry.resource for entry in (*plan.expected_targets, *plan.changes)]
        require(not any(resource.resource_type in SCOPED_RESOURCES and resource.project_id != project_id for resource in resources),
                "Prepared table effects must stay in the operation's scope", "invalid_plan")
        if project_id is not None:
            return
        for change in plan.changes:
            resource = change.resource
            if resource.resource_type == "data_tables" and change.action in ("insert", "update"):
                before = uow.repository("data_tables", project_id=None).get(resource.resource_id) if change.action == "update" else None
                if archives(before, change.values):
                    archived.append(resource)
        approved = [change.resource for change in plan.changes if (change.action, change.operation_name) == ("policy_effect", ARCHIVE)]
        require(not any(resource not in approved for resource in archived),
                "Archiving a Global table requires its archive approval effect", "invalid_plan")

    def apply(self, ctx, plan, uow):
        if plan.target_namespace == "global":
            ctx = table_context(ctx, {"scope": "global"}, uow)
        results, applied = self.apply_all(ctx, plan, uow)
        if plan.operation_name == "tables_history_retry":
            job = _job(applied, version_program(plan_project(plan)), lambda arguments: True)
            return {"job_id": job["id"], "version_id": job["arguments_json"]["version_id"]}
        if plan.operation_name == "tables_create":
            created = results[0]["table"]
            auto_follow(uow, ThreadItem(ctx.project_id, "table", created["id"]), [created["created_by"]], "creator")
        return results[0]
