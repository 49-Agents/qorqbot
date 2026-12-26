"""CRM Tables: entries that point at existing Tasks, the discussion of any Table, and the activity around a Task. The host makes the
service after those of the Tasks and the items, and binds it with ``TableOperations.bind_crm``."""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import IDENTITY, PAGE, TEXT, UUID, schema, utc_clock
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import plain
from qorqut_operations.discussion.threads import BODY, RELAY
from qorqut_operations.errors import require
from qorqut_operations.items import ItemResolver
from qorqut_operations.records.locate import LOCATED as TABLE_LOCATED
from qorqut_operations.records.references import Ref, References
from qorqut_operations.storage.assembly import require as require_assembly
from qorqut_operations.tables.operations import CELLS, KEY, SCOPE, TableOperations, table_context, table_lookup, table_namespace
from qorqut_operations.tasks.lookup import LOCATED as TASK_LOCATED
from qorqut_operations.tasks.operations import TaskOperations
from qorqut_operations.tasks.scope import COMMON
from .access import RecordAccess
from .activity import EVENT_KINDS, KEY_LIMIT, RECORD, SOURCE, Activity
from .entries import LIST, MAX_UPDATES, Entries
from .schema import CLASSIFICATIONS, TABLES, storage_contribution
from .threads import Threads

CATALOG_ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in (LIST, "tables_thread_get")),
    *(CatalogEntry(name, True, "records", proof=True) for name in ("crm_entries_add", "crm_entries_update", "crm_entries_remove")),
    *(CatalogEntry(name, name != "tables_follow", "records") for name in (RECORD, "tables_comment", "tables_follow")))
_BOOLEAN = {"type": "boolean"}
_SUMMARY = {"type": "string", "minLength": 1, "maxLength": 500, "pattern": r"\S"}
_LIMIT = {"limit": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": PAGE["cursor"]}
_TABLE, _ENTRY = {"table_id": UUID}, {"entry_id": UUID}
RECORD_REF = schema({"type": {"const": "task"}, "id": IDENTITY, "project_id": {"anyOf": [UUID, {"type": "null"}]}}, ("type", "id"))


class CRMOperations:
    def __init__(self, application, tables, tasks, items, *, clock=utc_clock):
        for value, kind, message in (
                (application, Application, "the Application whose registry and policy authorize their reads"),
                (tables, TableOperations, "the Table service built by trusted assembly code"),
                (tasks, TaskOperations, "the Task service built by trusted assembly code"),
                (items, ItemResolver, "the frozen ItemResolver built by trusted assembly code")):
            require_assembly(isinstance(value, kind), f"CRM operations need {message}")
        require_assembly(callable(clock), "The CRM clock is a callable returning an aware timestamp")
        self.application, self.tables, self.tasks, self.items, self.clock = application, tables, tasks, items, clock
        self.access, self.entries, self.threads, self.activity = RecordAccess(self), Entries(self), Threads(self), Activity(self)

    def register(self, registry):
        lookup, on_rows = table_lookup(), ("tables_rows_write",)

        def operation(name, properties, required, text, **options):
            """On a Table, unless the options say otherwise."""
            registry.register(OperationDescriptor(name, schema({**SCOPE, **properties}, required), **{
                **COMMON, "resolve_namespace": table_namespace, "locate_scope": lookup,
                "description": instruction_text(text) + TABLE_LOCATED, **options}))

        def read(name, properties, text):
            operation(name, {**_TABLE, **properties, **_LIMIT}, _TABLE, text, effect_kind="read", supports_signoff=False,
                      read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow))

        def write(name, properties, required, text, **options):
            operation(name, {**_TABLE, **properties, "rationale": TEXT}, required, text, derived_effects=on_rows,
                      prepare=lambda ctx, args, options, uow: self.entries.prepare(name, ctx, args, options, uow),
                      apply=self.entries.apply, validate_targets=self.entries.validate,
                      replay_validator=lambda ctx, args, saved, uow: self.entries.validate_replay(name, ctx, args, saved, uow), **options)

        def discussed(name):
            return lambda ctx, args, saved, uow: self.threads.validate_replay(name, ctx, args, saved, uow)

        read(LIST, {"query": TEXT, "stage_id": KEY, "include_archived": _BOOLEAN, "include_removed": _BOOLEAN, "order_by": KEY,
                    "descending": _BOOLEAN, "equals": CELLS}, "operations-read-a-crm-table-s-entries-memberships-of")
        read("tables_thread_get", {}, "operations-read-one-bounded-page-of-a-table-s")
        # A new entry takes what ``tasks_create`` takes. The scope and the reason are those of the entry.
        [creation] = [descriptor for descriptor in self.tasks.descriptors() if descriptor.name == "tasks_create"]
        create = {name: value for name, value in plain(creation.input_schema)["properties"].items() if name not in ("scope", "rationale")}
        cells = {"cells": CELLS, "stage_id": {"anyOf": [KEY, {"type": "null"}]}}
        changes = {"changes": {**schema(cells), "minProperties": 1}}
        write("crm_entries_add", {"record": RECORD_REF, "create": schema(create, ("title",)), **cells}, _TABLE,
              "operations-add-an-entry-to-a-crm-table-with", complete_references=References(Ref(("record",), kind="task")))
        write("crm_entries_update", {**_ENTRY, **changes, "updates": {
            "type": "array", "minItems": 1, "maxItems": MAX_UPDATES, "items": schema({**_ENTRY, **changes}, ("entry_id", "changes"))}}, _TABLE,
              "operations-change-an-entry-s-local-cells-omitted-keys")
        write("crm_entries_remove", _ENTRY, ("table_id", "entry_id"), "operations-remove-an-entry-from-a-crm-table-with")
        threads, activity = self.threads, self.activity
        operation("tables_comment", {**_TABLE, "text": BODY, "note_refs": self.tasks.note_references().schema, "summary": _SUMMARY,
                                     "relay": RELAY, "rationale": TEXT}, ("table_id", "text"),
                  "operations-add-a-message-to-a-table-s-shared", derived_effects=on_rows, prepare=threads.prepare_comment,
                  apply=threads.apply_comment, validate_targets=threads.validate_comment, replay_validator=discussed("tables_comment"))
        operation("tables_follow", {**_TABLE, "following": _BOOLEAN}, ("table_id", "following"),
                  "operations-follow-or-unfollow-a-table-s-discussion-for", derived_effects=("tables_get",), supports_signoff=False,
                  prepare=threads.prepare_follow, apply=threads.apply_follow, replay_validator=discussed("tables_follow"))
        text = "operations-record-an-email-message-or-development-you-observed"
        observed = {"task_id": IDENTITY, "kind": {"enum": [*EVENT_KINDS]}, "summary": _SUMMARY, "body": BODY,
                    "occurred_at": {"type": "string", "minLength": 1, "maxLength": 64}, "source": SOURCE,
                    "event_key": {"type": "string", "minLength": 1, "maxLength": KEY_LIMIT}}
        operation(RECORD, {**observed, "corrects_event_id": UUID, "rationale": TEXT}, observed, text, **COMMON,
                  description=instruction_text(text) + TASK_LOCATED, derived_effects=("tasks_comment",), locate_scope=self.tasks.lookup,
                  prepare=activity.prepare_record, apply=activity.apply_record, validate_targets=activity.validate_record,
                  replay_validator=activity.validate_replay)
        return self

    def recheck(self, ctx, operation, namespace, uow, *extra):
        """Judges again the effects that a plan of ``operation`` composes, with the ``extra`` ones, before a saved answer is returned."""
        registry = self.application.registry
        for effect in map(registry.get, (*registry.get(operation).derived_effects, *extra)):
            require(namespace != "global" or not effect.global_capability or effect.global_capability in ctx.global_capabilities,
                    "Composed effect requires an ungranted global capability", "forbidden")
            self.application.authorize(ctx, effect, (), uow, namespace=namespace)

    def read(self, operation, ctx, args, uow):
        if operation == "tables_thread_get":
            return self.threads.read(ctx, args, uow)
        ctx = table_context(ctx, args, uow)
        return self.list_entries(ctx, self.entries.table(ctx, args["table_id"], uow), args, uow)

    def list_entries(self, ctx, table, args, uow, operation=LIST):
        """``operation`` is the one that the caller invoked: ``tables_rows_list`` of a CRM Table is this list too."""
        return self.entries.list_entries(ctx, table, args, uow, operation)

    def field_definitions(self, ctx, uow):
        """The custom fields of Tasks in the scope of the context."""
        return self.tasks.configuration(ctx, uow)[0]["fields"]

    def local_activity(self, ctx, task_id, args, uow):
        return self.activity.local(ctx, task_id, args, uow)

    def resolve_record(self, ctx, ref, uow, builder=None):
        """The Task that the reference names, as the caller may read it where it is; pinned on ``builder``."""
        return self.access.resolve(ctx, ref, uow, builder)
