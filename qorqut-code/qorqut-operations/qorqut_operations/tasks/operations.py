"""The operations on Tasks. A write checks what the caller may do when it is prepared and again when it is applied, writes at most one
comment, and tells of itself in the Task's discussion and with one event, all in one transaction."""

from __future__ import annotations

from itertools import chain

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import (DATE, IDENTITY, PAGE, TEXT, UUID, PlanBuilder, apply_records, newest_page, page, ref,
                                                 require_revision, rows, schema, timestamp, utc_clock)
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.conversations import SUMMARY, participants
from qorqut_operations.discussion.follows import ThreadItem, auto_follow, can_follow, follow_state, plan_follow
from qorqut_operations.discussion.threads import (AUDIENCE, BODY, FOR_OWNER, RELAY, DiscussionReferences, plan_comment, read_messages,
                                                  relay_refusal)
from qorqut_operations.errors import require
from qorqut_operations.global_agents import global_agent_ids, is_global_agent
from qorqut_operations.items import ItemResolver
from qorqut_operations.near_spelling import HELP, PLACES, near_spellings, stands
from qorqut_operations.project_lifecycle import active_project_ids, installation_owner_of, owner_may_act
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.records.locate import ScopeReach, marks, named_record_scope
from qorqut_operations.records.references import Ref, References, _bound
from qorqut_operations.relationships import create_edge, related_rows
from qorqut_operations.storage.assembly import require as require_assembly
from qorqut_operations.tags.catalog import LABELS_SCHEMA, distinct_labels, label_key, plan_item_tags
from qorqut_operations.team_channel import reject_owner_team_write
from . import customers, events, lifecycle, links, progress
from . import search as search_reads
from .associated import OPERATION as ASSOCIATED, TaskAssociatedRecords
from .detail import task_views
from .history import HistoricalReferences
from .identity import in_use, new_task_id, register_public_id, taken
from .kinds import KIND_INPUT, normalize_arguments, project_result, public_task
from .lookup import LOCATED, TaskLookup
from .models import (DEFAULT_CONFIG, DEFAULT_STATE, full_config, normalize_snooze, stored_fields, validate_config, validate_dependencies,
                     validate_parent, validate_task)
from .outcomes import ENTRIES as OUTCOME_ENTRIES, OutcomeOperations, reconcile_outcomes
from .overview import TaskOverview, TaskRecordsList, cut_title
from .ports import TaskPorts
from .record_types import TYPE_ID, FixedRecordTypes
from .relocation import TaskRelocation, moved_location
from .schema import CLOSED_STATES, PAUSED_STATES, STATES
from .scope import COMMON, SCOPE, task_context, task_namespace
from .snooze import past_due, reconcile_snoozes
from .types import (KIND_SCHEMA, NEXT_STEP_SCHEMA, PROFILE_SCHEMA, RECORD_TYPE_SCHEMA, STATE_SCHEMA, STATUS_LINE_SCHEMA, TYPES,
                    apply_attributes, attributes)

TASK_ENTRIES = (
    *OUTCOME_ENTRIES,
    *(CatalogEntry(name, False, "read") for name in (
        "tasks_list", "tasks_get", "tasks_thread_get", "tasks_notes_list", "tasks_config_get", "assignees_list", "workers_list",
        "tasks_overview", "tasks_records_list", ASSOCIATED)),
    *(CatalogEntry(name, True, "records", proof=name not in ("tasks_comment", "tasks_config_update")) for name in (
        "tasks_create", "tasks_update", "tasks_assign", "tasks_comment", "tasks_complete", "tasks_config_update")),
    CatalogEntry("tasks_follow", False, "records"))


def _nullable(value):
    return {"anyOf": [value, {"type": "null"}]}


_BOOLEAN = {"type": "boolean"}
ASSIGNEES = {"type": "array", "items": UUID, "maxItems": 100}
TASK_FIELDS = {
    "task_type": {"enum": [*TYPES], "description": instruction_text("operations-task-for-an-actionable-step-story-for-an")},
    "overview": {"type": "string", "maxLength": 20000,
                 "description": instruction_text("operations-maintained-current-summary-and-next-steps-history-stays")},
    "email_conversation_id": {**_nullable(IDENTITY),
                              "description": instruction_text("operations-historical-binding-of-an-email-task-kept-read")},
    "customer_kind": KIND_SCHEMA, "customer_state": STATE_SCHEMA, "customer_profile": PROFILE_SCHEMA, "record_type": RECORD_TYPE_SCHEMA,
    "status_line": STATUS_LINE_SCHEMA, "next_step": NEXT_STEP_SCHEMA, "kind": KIND_INPUT,
    "title": {"type": "string", "minLength": 1, "maxLength": 1000}, "status": {"enum": [*STATES]}, "assignee_ids": ASSIGNEES,
    "worker_ids": {**ASSIGNEES, "uniqueItems": True}, "archived": _BOOLEAN, "tags": LABELS_SCHEMA, "due": _nullable(DATE),
    "blocked_by": {"type": "array", "items": IDENTITY, "maxItems": 100, "uniqueItems": True},
    "fields": {"type": "object", "maxProperties": 100},
    "snoozed_until": {"description": instruction_text("operations-one-shared-deferral-of-the-task-s-due"),
                      **_nullable({"type": "string", "maxLength": 64})},
    "parent_id": {"description": instruction_text("operations-the-parent-task-in-the-same-owning-scope"), **_nullable(IDENTITY)},
}

# Over ``tasks``. The lines are the Task's own text that a search reads besides its title and id, each after a space.
TYPED = "json_extract(fields_json, '$.\"$task\".{}')"
LINES = ("overview", "status_line", "next_step")
TASK_LINES = " || ".join(f"' ' || COALESCE({TYPED.format(name)}, '')" for name in LINES)
_RELATED = ("EXISTS (SELECT 1 FROM relationships r{} WHERE r.project_id IS tasks.project_id AND r.from_type='task' "
            "AND r.from_id=tasks.id AND {})")
_COMMENTS = ("FROM thread_messages m WHERE m.project_id IS {} AND m.item_type='task' AND m.kind='comment' "
             "AND instr(qorqut_casefold(m.body), ?) > 0")
# The arguments that lift a filter which a search ran under unasked. Any other filter is one that the call itself gave.
LIFTED = {"archived": {"include_archived": True}, "snoozed": {"snooze_filter": "all"}, "not snoozed": {"snooze_filter": "all"},
          "closed": {"include_closed": True}, "paused": {"include_paused": True}}
LEFT_OUT = 5  # places that a search names at most


class TaskOperations:
    def __init__(self, application, items: ItemResolver, ports: TaskPorts, *, clock=utc_clock):
        require_assembly(isinstance(items, ItemResolver), "Tasks need the frozen ItemResolver built by trusted assembly code")
        require_assembly(isinstance(ports, TaskPorts), "Tasks need the TaskPorts built by trusted assembly code")
        require_assembly(callable(clock), "The task clock is a callable returning an aware timestamp")
        unknown = sorted({*ports.references.types} - {*items.kinds, *ports.references.host_types})
        require_assembly(not unknown, "Note reference types are neither engine items nor host references: " + ", ".join(unknown))
        self.application, self.items, self.ports, self.clock = application, items, ports, clock
        self.note_ref_types = [*ports.references.types]
        self.overview, self.records_list = TaskOverview(self, application), TaskRecordsList(self, application)
        self.associated, self.relocation, self.history = TaskAssociatedRecords(self), TaskRelocation(self), HistoricalReferences(self)
        self.lookup, self.outcomes = TaskLookup(self), OutcomeOperations(self)
        # The host's ``on_change(ctx, uow, before, after)`` runs in the transaction of every Task write, with two ``events.state``
        # snapshots; ``before`` is None for a new Task. ``carried=True`` comes with a Task that only closed with its parent.
        self.on_change = None
        self.record_types = FixedRecordTypes()  # the host may set another provider

    def missing(self, ctx, uow, task_id) -> DomainError:
        """What to raise for a Task that is not in the selected scope. Where it moved to is only for who may read it there."""
        location = moved_location(uow, ctx.project_id, task_id)
        if location is not None:
            try:
                links.resolve(self, ctx, {"project_id": location, "task_id": task_id}, uow)
                project = uow.repository("projects").get(location)
            except DomainError:
                project = None
            if project is not None:
                return DomainError("record_moved", "This Task moved to another project", details={
                    "destination": {"id": project["id"], "name": project.get("name", project["slug"]), "slug": project["slug"]},
                    "task": {"type": "task", "id": task_id, "project_id": location}})
        return DomainError("not_found", "Task does not exist in this scope")

    def require(self, ctx, uow, task_id):
        row = uow.repository("tasks", project_id=ctx.project_id).get(task_id)
        if row is None:
            raise self.missing(ctx, uow, task_id)
        return row

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("tasks", TASK_ENTRIES, self.descriptors())

    def descriptors(self):
        manage = instruction_text("operations-manage-tasks-in-the-selected-project-or-use")
        tags = instruction_text("operations-tags-are-ordinary-labels-that-group-work-they")
        named = {"task_id": IDENTITY}

        def operation(name, properties, required, description, **options):
            if "task_id" in properties:
                options["locate_scope"] = self.lookup
            return OperationDescriptor(
                name, schema({**SCOPE, **properties}, required), description=description, project_result=project_result, **COMMON, **options)

        def read(name, properties, required=(), more=""):
            return operation(name, properties, required, manage + (LOCATED if "task_id" in properties else "") + more, effect_kind="read",
                             supports_signoff=False, read=lambda ctx, args, options, uow: self.read(name, ctx, args, uow))

        def change(name, properties, required, more=LOCATED, **options):
            if "relay" in properties:
                options["describe_refusal"] = relay_refusal
            return operation(
                name, {**properties, "rationale": TEXT}, required, manage + more, **options,
                prepare=lambda ctx, args, options, uow: self.prepare(name, ctx, args, options, uow), apply=self.apply,
                # Whatever else changed on a parent, a blocking Task or an assignee, they are checked again as they are.
                validate_targets=self.validate_prepared,
                rederived_basis=frozenset({"tasks", "principals", "agent_profiles", "installation"}))

        discussion = {**PAGE, **named, "audience": AUDIENCE}
        comment = {"note_refs": self.note_references().schema, "summary": SUMMARY, "relay": RELAY, "for_owner": FOR_OWNER}
        owner_requested = {"owner_requested": lifecycle.OWNER_REQUESTED}
        return (
            self.overview.descriptor(), self.records_list.descriptor(), self.associated.descriptor(), *self.outcomes.descriptors(),
            read("tasks_list", {
                **PAGE, "assignee_id": _nullable(UUID), "include_archived": _BOOLEAN, "task_type": {"enum": [*TYPES]},
                "record_type": {"type": "string", "pattern": TYPE_ID.pattern}, "email_conversation_id": IDENTITY,
                "statuses": {"type": "array", "items": {"enum": [*STATES]}}, "tags": LABELS_SCHEMA, "include_closed": _BOOLEAN,
                "include_paused": _BOOLEAN, "blocked": _BOOLEAN, "due_before": DATE,
                "search": {"type": "string", "maxLength": 500, "description": (
                    "One text, found anywhere in the title, id, overview, status line, next step, comments or what holds on a timeline "
                    "(goal, decision, fact, progress). match: where a hit holds it, of which date, the passage. projects: projects whose "
                    "own timeline holds it (this one and those above it; scope=global: all); search one of projects_not_shown with its "
                    "project_id. scope=global lists only the Global project's own Tasks. " + HELP)},
                "parent_id": {**_nullable(IDENTITY), "description": instruction_text("operations-children-of-this-parent-or-null-for-top")},
                "snooze_filter": {"enum": ["active", "snoozed", "all"], "default": "active", "description": instruction_text(
                    "operations-defaults-to-not-currently-snoozed-snoozed-tasks-are")}}),
            read("tasks_get", {
                **named, "related_cursor": PAGE["cursor"],
                "notes_limit": {"type": "integer", "minimum": 0, "maximum": 10, "default": 7,
                                "description": instruction_text("operations-comments-per-page-newest-first-0-omits-them")},
                "include_settled_outcomes": {**_BOOLEAN, "default": False,
                                             "description": "true also lists outcome checks already satisfied or waived"},
                "notes_cursor": PAGE["cursor"], "audience": AUDIENCE,
                "include": {"type": "array", "uniqueItems": True, "maxItems": 2, "items": {"enum": ["actions", "signoffs"]},
                            "description": instruction_text("operations-also-return-the-first-page-of-the-associated")}}, ("task_id",),
                 " If two things on the same item, or on a Task and its Project, contradict each other (decisions, facts, the Task's title "
                 "or next step), follow the one filed or changed later; every timeline entry shows its date."),
            read("tasks_thread_get", discussion, ("task_id",)), read("tasks_notes_list", discussion, ("task_id",)),
            read("tasks_config_get", {}, more=(
                " Its record_types lists the record types extensions add, each with its base type and its extra fields. "
                "Give one as record_type in tasks_create or tasks_update.")),
            read("assignees_list", {}), read("workers_list", {}),
            change("tasks_create", {
                **TASK_FIELDS, "id": {**IDENTITY, "description": instruction_text("operations-leave-out-a-short-task-id-is-generated")},
                "note": TEXT, **comment, "allow_duplicate": lifecycle.ALLOW_DUPLICATE, **owner_requested}, ("title",), tags,
                   locate_scope=self.locate_parent, normalize_arguments=normalize_arguments),
            change("tasks_update", {
                **named, "changes": {**schema({**TASK_FIELDS, "related_task": links.EDIT}), "minProperties": 1}, "note": TEXT, **comment,
                "evidence": progress.EVIDENCE, **owner_requested}, ("task_id",), tags + LOCATED, normalize_arguments=normalize_arguments,
                   complete_references=References(Ref(("changes", "related_task"), kind="task", id_key="task_id"))),
            change("tasks_assign", {**named, "assignee_ids": ASSIGNEES}, ("task_id", "assignee_ids")),
            change("tasks_comment", {**named, "text": BODY, **comment}, ("task_id", "text")),
            change("tasks_complete", {**named, "status": {"enum": [*CLOSED_STATES]}, "note": TEXT, **comment,
                                      "children": lifecycle.CHILDREN, "result": lifecycle.RESULT}, ("task_id",)),
            change("tasks_config_update", {"config": {"type": "object"}}, ("config",), ""),
            operation("tasks_follow", {**named, "following": _BOOLEAN}, ("task_id", "following"),
                      instruction_text("operations-follow-or-unfollow-a-task-s-discussion-for") + LOCATED, supports_signoff=False,
                      prepare=self.prepare_follow, apply=self.apply_follow))

    def locate_parent(self, ctx, arguments, uow):
        parent = arguments.get("parent_id")
        if not isinstance(parent, str):
            return arguments, None
        identity, places = self.lookup.find(ctx, uow, parent)
        bound, only = _bound(self.application, ctx, uow)
        place = next((place for place in places if not bound or place["project_id"] == only), None)
        if place is None:
            return arguments, None
        return named_record_scope(ctx, {**arguments, "parent_id": identity}, place["project_id"], "Task", identity, place["project_name"])

    @staticmethod
    def configuration(ctx, uow):
        row = uow.repository("project_configs", project_id=ctx.project_id).get("tasks")
        return full_config(stored_fields(row["config_json"] if row else DEFAULT_CONFIG)), row

    @staticmethod
    def graph(ctx, uow):
        graph = {task["id"]: set() for task in rows(uow, "tasks", ctx.project_id)}
        for edge in related_rows(uow, ctx.project_id, role="blocked_by"):
            if edge["from_type"] == edge["to_type"] == "task" and edge["from_id"] in graph:
                graph[edge["from_id"]].add(edge["to_id"])
        return graph

    @staticmethod
    def parents(ctx, uow):
        return {task["id"]: task["parent_id"] for task in rows(uow, "tasks", ctx.project_id)}

    def assignee(self, ctx, identity, uow, builder=None, *, worker=False):
        """Refuses a principal who cannot be an assignee here, or a Worker, and pins the plan to what that rests on."""
        rules, connection, project_id = self.ports.assignees, uow.connection, ctx.project_id
        if worker:
            require(not rules.worker_excluded(ctx, identity, uow), "This principal cannot be a Worker", "invalid_worker")
        else:
            rules.protect(ctx, identity, uow)
            require(not rules.owner_directed(ctx, identity, uow),
                    "Only the owner can assign work to Learning Applier or the Watcher", "invalid_assignee")
        actor, owns = uow.repository("principals").get(identity), installation_owner_of(connection) == identity
        kind, active = (actor["kind"], actor["active"]) if actor else (None, False)

        def pin(table, key, *place):
            if builder:
                builder.expect(ref(table, key, *(place or [None])), uow.repository(table).get(key))

        if project_id is None:
            require(active and (kind == "human" and owns or kind == "agent" and is_global_agent(connection, identity)),
                    "Global tasks may be assigned only to the owner or active global agents", "invalid_assignee")
            pin("principals", identity)
            pin("agent_profiles", identity)
            pin("installation", "service")
        elif kind == "agent":
            require(is_global_agent(connection, identity) and project_id in active_project_ids(connection),
                    "Agent assignees must be active global agents", "invalid_assignee")
            pin("principals", identity)
            pin("agent_profiles", identity, None, "ecosystem")
        else:
            if worker:
                require(kind == "human" and owns, "Only the installation owner or eligible agents may be Workers", "invalid_worker")
                pin("installation", "service")
            require(active and kind == "human" and owner_may_act(connection, identity, project_id),
                    "Assignee must be an active global agent or the installation owner", "invalid_assignee")
            pin("principals", identity, project_id)

    def note_refs(self, ctx, refs, uow, builder=None, *, strict=False):
        """The references with their labels. One that the caller may not read is ``unavailable``, or refused for a write."""
        found, seen, references = [], set(), self.ports.references
        for item in refs:
            kind = item["type"]
            require((kind, item["id"]) not in seen, "Use distinct note references")
            seen.add((kind, item["id"]))
            try:
                view = (references if kind in references.host_types else self.items).resolve(ctx, item, uow, builder)
            except DomainError as error:
                if builder or strict or error.code not in ("not_found", "forbidden", "policy_denied", "operation_unavailable"):
                    raise
                found.append({"unavailable": True})
                continue
            found.append({**item, "label": view["label"], "state": view.get("state"),
                          **({"resource_type": view["resource_type"]} if kind == "material" else {})})
        return found

    def note_references(self) -> DiscussionReferences:
        return DiscussionReferences(tuple(self.note_ref_types), self.note_refs, self.message_refs)

    def message_refs(self, ctx, uow):
        def resolve(message):
            refs = [*message["refs"]]
            shown = self.history.show(ctx, refs, uow, message.get("reference_namespace"))
            derived = self.ports.references.derived(ctx, uow, message) if message.get("item_type") == "task" else None
            if derived is None or derived in refs:
                return shown
            return shown + ([derived] if derived.get("unavailable") else self.history.show(ctx, [derived], uow))
        return resolve

    def handover_notes(self, ctx, notes, uow):
        """Which notes of an agent's Task read a handover left, beside the notes themselves, which stay as they are stored.
        The dashboard's reads stay as they are."""
        if self.ports.handovers is None or ctx.principal_kind != "agent":
            return {}
        found = self.ports.handovers.among(uow, notes)
        return {"handover_notes": sorted(found)} if found else {}

    def detail(self, ctx, task, uow, fields, now, *, notes=True, notes_page=None):
        """One Task as ``details`` shows it, with a page of its comments, the newest first."""
        asked, view = notes_page or {}, {**task_views(ctx, [task], uow, now)[0], "notes": [], "notes_next_cursor": None}
        if notes and asked.get("notes_limit", 7):
            given = {"limit": asked.get("notes_limit", 7), "cursor": asked.get("notes_cursor")}
            history = read_messages(uow, ThreadItem(task["project_id"], "task", task["id"]), given, "tasks_get", ctx.principal_id,
                                    resolve_refs=self.message_refs(ctx, uow), kinds=("comment",), audience=asked.get("audience"))
            view |= {"notes": history["messages"][::-1], "notes_next_cursor": history["next_cursor"],
                     **({"notes_hidden": history["hidden"]} if "hidden" in history else {})}
        return self._public(ctx, [view], uow)[0]

    def details(self, ctx, tasks, uow, now):
        return self._public(ctx, [{**view, "notes": [], "notes_next_cursor": None} for view in task_views(ctx, tasks, uow, now)], uow)

    def _public(self, ctx, views, uow):
        # A row of a list that was filtered by status already went through ``project_input``.
        projected = iter(self.project_input(ctx, [view for view in views if "input_version" not in view], uow))
        return [public_task(view if "input_version" in view else next(projected)) for view in views]

    def project_input(self, ctx, tasks, uow):
        signoffs = getattr(self.application, "signoffs", None)
        return signoffs.sources.project_tasks(ctx, tasks, uow) if signoffs else tasks

    def waiting(self):
        """SQL for the ids of every Task whose status a pending Signoff may change; None when none can."""
        signoffs = getattr(self.application, "signoffs", None)
        return signoffs.sources.waiting_ids("task") if signoffs else None

    def read(self, operation, ctx, arguments, uow):
        ctx = task_context(ctx, arguments, uow)
        if operation == ASSOCIATED:
            return self.associated.read(ctx, arguments, uow)
        if operation in ("assignees_list", "workers_list"):
            return self.assignees_list(ctx, uow, workers=operation == "workers_list")
        configuration, row = self.configuration(ctx, uow)
        if operation == "tasks_config_get":
            return {"config": configuration, "revision": row and row["revision"], "customer_states": customers.read(uow, ctx.project_id)[0],
                    "record_types": self.record_types.for_caller(ctx, uow).public()}
        now = timestamp(self.clock)
        if operation == "tasks_list":
            return self.list_tasks(ctx, arguments, uow, configuration, now)
        task = self.require(ctx, uow, arguments["task_id"])
        if operation == "tasks_get":
            detail = {**self.detail(ctx, task, uow, configuration["fields"], now, notes_page=arguments),
                      **links.read(self, ctx, task, uow, arguments.get("related_cursor"))}
            if arguments.get("include"):
                detail["associated"] = self.included(ctx, task, arguments, uow)
            return {"task": detail, **self.handover_notes(ctx, detail["notes"], uow)}
        thread = operation == "tasks_thread_get"
        history = read_messages(uow, ThreadItem(ctx.project_id, "task", task["id"]), arguments, operation, ctx.principal_id,
                                resolve_refs=self.message_refs(ctx, uow), audience=arguments.get("audience"),
                                kinds=("comment", "system") if thread else ("comment",))
        people = {task["created_by"], *(note["created_by"] for note in history["messages"]),
                  *events.assigned(uow, ctx.project_id, task["id"])} if thread else ()
        return {"thread_id": history["thread_id"], **({"participants": participants(uow, people)} if thread else {}),
                "notes": history["messages"], "next_cursor": history["next_cursor"],
                **({"hidden": history["hidden"]} if "hidden" in history else {})}

    # The refusals that leave out one type of record from ``tasks_get(include=...)``, and not the Task.
    INCLUDE_REFUSALS = frozenset({"forbidden", "policy_denied", "invalid_policy", "operation_unavailable"})

    def included(self, ctx, task, arguments, uow):
        """The first page of ``tasks_associated_records`` for each type asked for, under the rights that that call needs, and the
        call that continues it."""
        descriptor, found = self.application.registry.get(ASSOCIATED), {}
        for name in arguments["include"]:
            asked = {"task_id": task["id"], "record_type": name[:-1]}
            try:
                require(ctx.owner_session_project_id is None, "This operation is not in the owner-session catalog", "forbidden")
                self.application.authorize(ctx, descriptor, (), uow, namespace=task_namespace(ctx, {}))
                found[name] = self.associated.read(ctx, {**asked, "limit": 20}, uow)
            except DomainError as error:
                if error.code not in self.INCLUDE_REFUSALS:
                    raise
                found[name] = {"unavailable": error.code}
                continue
            if found[name]["next_cursor"]:
                call = {**asked, **({"project_id": ctx.project_id} if ctx.project_id else {}),
                        **({"scope": arguments["scope"]} if "scope" in arguments else {})}
                call = ", ".join(f'{key}="{value}"' for key, value in call.items())
                found[name]["more"] = f"{ASSOCIATED}({call}, limit=20, cursor=next_cursor)"
        return found

    def assignees_list(self, ctx, uow, *, workers=False):
        connection, rules = uow.connection, self.ports.assignees
        excluded, eligible = rules.worker_excluded if workers else rules.owner_directed, set()
        if ctx.project_id is None or ctx.project_id in active_project_ids(connection):
            eligible = {*global_agent_ids(connection), installation_owner_of(connection)}
        found = connection.execute(
            "SELECT p.id,p.kind,p.display_name,a.name FROM principals p LEFT JOIN agent_profiles a ON a.agent_id=p.id "
            "WHERE p.active=1 AND p.kind IN ('agent','human') ORDER BY p.kind,p.display_name,p.id")
        return {"workers" if workers else "assignees": [{**dict(row), "is_owner": row["kind"] == "human"} for row in found
                                                        if row["id"] in eligible and not excluded(ctx, row["id"], uow)]}

    def list_tasks(self, ctx, arguments, uow, configuration, now):
        search, project_id = arguments.get("search"), ctx.project_id
        # A Task's timeline entries, and passages of its texts, go to whoever may read the Task itself.
        reads = bool(search) and self.reach(ctx, uow, "tasks_get").can_read(project_id)
        filters = self.filters(arguments, now, reads)
        condition = {"where": " AND ".join(sql for _, sql, _ in filters), "parameters": [value for *_, values in filters for value in values]}
        states = [name for name in STATES if not self.state_filters(arguments, name)]
        if len(states) == len(STATES):
            selected, cursor = newest_page(uow, "tasks", project_id, arguments, "tasks_list", **condition)
        else:
            # The status depends on the pending Signoffs, so SQL only leaves out what no Signoff could bring into these states.
            waiting = self.waiting()
            possible = f"(status IN {marks(states)} OR status='needs_input'" + (f" OR id IN ({waiting})" if waiting else "") + ")"
            condition = {"where": " AND ".join(filter(None, (condition["where"], possible))),
                         "parameters": [*condition["parameters"], *states]}
            tasks = self.project_input(ctx, rows(uow, "tasks", project_id, **condition), uow)
            selected, cursor = page([task for task in tasks if task["status"] in states], arguments, project_id, "tasks_list")
        result = {"tasks": self.details(ctx, selected, uow, now), "next_cursor": cursor}
        if not search:
            return result
        if reads:
            search_reads.mark_tasks(uow, project_id, result["tasks"], search.casefold(),
                                    lambda ids: self.comments_with(search, project_id, uow, ids), self.ports.handovers)
        if not arguments.get("cursor"):
            names, readable = self.projects_searched(ctx, uow)
            result |= search_reads.project_rows(uow.connection, names, readable, search.casefold())
            if not self.holds(ctx, search, selected, uow, reads):
                result |= self.unfound(ctx, arguments, filters, selected, list(filter(readable, names)), uow)
        return result

    def reach(self, ctx, uow, operation):
        """The scopes the caller may enter and, per scope, whether it may use ``operation``, a Task read."""
        return ScopeReach(self.application, ctx, uow, operation, lambda ctx, uow: task_context(ctx, {"scope": "global"}, uow))

    def projects_searched(self, ctx, uow):
        """The projects whose own timelines a search reads, as ``{id: name}``: the selected one and those above it, from
        Global every one; and the test of whether the caller may read one of those timelines. An owner session stays in
        its project."""
        # The host registers the timeline read; without it there are no timelines to read.
        if not self.application.registry.known("timeline_get"):
            return {}, None
        reach = ScopeReach(self.application, ctx, uow, "timeline_get")
        if ctx.owner_session_project_id is not None:
            asked = [ctx.project_id]
        elif ctx.project_id:
            asked = [row["id"] for row in lineage(uow.connection, ctx.project_id)]
        else:
            asked = reach.names
        return {project: reach.names[project] for project in asked if project in reach.names}, reach.can_read

    @staticmethod
    def filters(arguments, now, timelines=False):
        """``(name, condition on tasks, its parameters)`` for each filter in force but those on the status. With ``timelines``
        a search also reads what holds on the Task's timeline."""
        found, given, snoozed = [], arguments.get, arguments.get("snooze_filter", "active")

        def add(name, sql, *values):
            found.append((name, sql, [*values]))

        if snoozed != "all":
            awake = "(snoozed_until IS NULL OR snoozed_until<=?)"
            add(*(("snoozed", awake) if snoozed == "active" else ("not snoozed", "NOT " + awake)), now)
        if "assignee_id" in arguments:
            assigned, wanted = _RELATED.format("", "r.role='assigned_to'{}"), given("assignee_id")
            if wanted:
                add("assignee_id", assigned.format(" AND r.to_id=?"), wanted)
            else:
                add("assignee_id", "NOT " + assigned.format(""))
        if "parent_id" in arguments:
            add("parent_id", "parent_id IS ?", given("parent_id"))
        if not given("include_archived"):
            add("archived", "archived=0")
        if given("due_before"):
            add("due_before", "due IS NOT NULL AND due<=?", given("due_before"))
        # A record type need not be active: the records of an extension that is gone are still found.
        for name, value in (("task_type", f"COALESCE({TYPED}, 'task')"), ("record_type", TYPED), ("email_conversation_id", TYPED)):
            if name in arguments:
                add(name, value.format(name) + " IS ?", given(name))
        for label in distinct_labels(given("tags") or ()):
            add("tags", "EXISTS (SELECT 1 FROM item_tags i JOIN tags t ON t.id=i.tag_id WHERE i.project_id IS tasks.project_id "
                "AND i.item_type='task' AND i.item_id=tasks.id AND t.label_key=?)", label_key(label))
        if given("search"):
            entries = f" OR {search_reads.TASK_ENTRY_HOLDS}" if timelines else ""
            add("search", f"(instr(qorqut_casefold(title || ' ' || id || {TASK_LINES}), ?) > 0{entries} OR EXISTS (SELECT 1 "
                f"{_COMMENTS.format('tasks.project_id')} AND m.item_id=tasks.id))",
                *[given("search").casefold()] * (3 if timelines else 2))
        if "blocked" in arguments:
            add("blocked", ("" if given("blocked") else "NOT ") + _RELATED.format(
                " JOIN tasks b ON b.project_id IS r.project_id AND b.id=r.to_id",
                "r.to_type='task' AND r.role='blocked_by' AND b.status NOT IN ('done','cancelled')"))
        return found

    @staticmethod
    def state_filters(arguments, status):
        hides = {"statuses": arguments.get("statuses") and status not in arguments["statuses"],
                 "closed": not arguments.get("include_closed", True) and status in CLOSED_STATES,
                 "paused": not arguments.get("include_paused", True) and status in PAUSED_STATES}
        return [name for name, hidden in hides.items() if hidden]

    def holds(self, ctx, search, tasks, uow, timelines):
        """Whether the text begins a word somewhere in one of the listed Tasks. The list itself also finds it inside words."""
        def lines(task):
            typed = attributes(task)
            return " ".join([task["title"], task["id"], *(typed[name] or "" for name in LINES)])
        if any(stands(search, lines(task)) for task in tasks):
            return True
        ids = [task["id"] for task in tasks]
        if not ids:
            return False
        said = (row["body"] for row in self.comments_with(search, ctx.project_id, uow, ids))
        filed = (row["text"] for row in search_reads.standing_entries(
            uow.connection, "task", f"e.project_id IS ? AND e.item_id IN {marks(ids)}", [ctx.project_id, *ids],
            search.casefold())) if timelines else ()
        return any(stands(search, text) for text in chain(said, filed))

    def unfound(self, ctx, arguments, filters, listed, projects, uow):
        """For a search without a Task that ``holds`` its text: ``left_out``, the Tasks that do but that the scope or the filters hide,
        and without any, ``near_spellings``. It looks in every scope where the caller may list Tasks, the selected one first.
        A word that the timeline of one of ``projects`` holds is not misspelled."""
        search, needle, own = arguments["search"], arguments["search"].casefold(), ctx.project_id
        scopes = {own: None}
        reach, reads = self.reach(ctx, uow, "tasks_list"), self.reach(ctx, uow, "tasks_get")
        if ctx.owner_session_project_id is None:
            scopes |= {scope: None for scope in (None, *reach.names) if reach.can_read(scope)}
        scopes = {scope: reach.names.get(scope, "this project") if scope else "Global" for scope in scopes}
        given = [entry for entry in filters if entry[0] != "search"]
        passes = "".join(f",({sql}) AS passes_{index}" for index, (_, sql, _) in enumerate(given))
        values = [value for *_, parameters in given for value in parameters]
        tasks, holding, inside, filed = [], [], [], {}
        for row in search_reads.standing_entries(uow.connection, "task"):
            scope = row["project_id"]
            if scope in scopes and reads.can_read(scope):
                filed[scope, row["item_id"]] = filed.get((scope, row["item_id"]), "") + "\n" + row["text"]
        for scope in scopes:
            said = {}
            for row in self.comments_with(search, scope, uow):
                said[row["item_id"]] = said.get(row["item_id"]) or stands(search, row["body"])
            for row in uow.connection.execute(f"SELECT id,title,project_id,status,{TASK_LINES} AS lines{passes} FROM tasks "
                                              "WHERE project_id IS ? ORDER BY created_at DESC,id DESC", [*values, scope]):
                task = dict(row)
                task["lines"] += filed.get((scope, task["id"]), "")  # its own lines, then what holds on its timeline
                text, comment = f"{task['title']} {task['id']}{task['lines']}", said.get(task["id"])
                tasks.append(task)
                if comment or stands(search, text):
                    holding.append(task)
                elif comment is not None or needle in text.casefold():
                    inside.append(task)
        result = {}
        if holding or inside and not listed:
            result["left_out"] = self.left_out(ctx, arguments, given, holding or inside, scopes, uow)
        on_projects = "\n".join(row["text"] for row in search_reads.project_entries(uow.connection, projects))
        if near := None if holding or stands(search, on_projects) else near_spellings(
                search, ((self.place(task, scopes), task["title"] + task["lines"]) for task in tasks)):
            # One word of a longer search may stand in a comment or on a project's timeline, and is then not misspelled.
            written = {asked for asked in {word["asked"] for word in near["words"]} - {search} if stands(asked, on_projects) or any(
                stands(asked, row["body"]) for scope in scopes for row in self.comments_with(asked, scope, uow))}
            if words := [word for word in near["words"] if word["asked"] not in written]:
                result["near_spellings"] = {**near, "words": words}
        return result

    @staticmethod
    def comments_with(text, scope, uow, task_ids=()):
        """The comments on one scope's Tasks, or on these Tasks of it, that hold the text anywhere."""
        only = f" AND m.item_id IN {marks(task_ids)}" if task_ids else ""
        return uow.connection.execute(f"SELECT m.id,m.item_id,m.author_id,m.created_at,m.body {_COMMENTS.format('?')}{only}",
                                      (scope, text.casefold(), *task_ids))

    @staticmethod
    def place(task, scopes):
        return {"id": task["id"], "title": cut_title(task["title"]), "project_id": task["project_id"],
                "project_name": scopes[task["project_id"]]}

    def left_out(self, ctx, arguments, filters, tasks, scopes, uow):
        """These Tasks by what hides them: in the selected scope each combination of filters, and then each other scope. Together
        ``with`` and ``without`` make the one call that shows them."""
        groups, own = {}, ctx.project_id
        for task in self.project_input(ctx, tasks, uow):
            scope = task["project_id"]
            hidden = dict.fromkeys([name for index, (name, *_) in enumerate(filters) if not task[f"passes_{index}"]]
                                   + self.state_filters(arguments, task["status"]))
            group = groups.setdefault((scope, tuple(hidden) if scope == own else None), {"hidden": {}, True: [], False: []})
            group["hidden"] |= hidden
            group[stands(arguments["search"], task["title"])].append({"id": task["id"], "title": cut_title(task["title"])})
        ordered = sorted(groups.items(), key=lambda entry: (entry[0][0] != own, -len(entry[1][True]), -len(entry[1][False])))
        entries = []
        for (scope, _), group in ordered[:LEFT_OUT]:
            hidden, found, shown = group["hidden"], group[True] + group[False], {}
            why = ", ".join(hidden) or "further down this list"
            if scope != own:
                why = f"in {'project ' if scope else ''}{scopes[scope]}"
                shown = {"project_id": scope} if scope else {"scope": "global"}
                if scope and arguments.get("scope") == "global":
                    shown["scope"] = "project"
            for name in hidden:
                shown |= LIFTED.get(name, {})
            dropped = [name for name in hidden if name not in LIFTED]
            entries.append({"why": why, "matches": len(found), **({"with": shown} if shown else {}),
                            **({"without": dropped} if dropped else {}), "in": found[:PLACES]})
        if rest := ordered[LEFT_OUT:]:
            entries.append({"why": f"in {len(rest)} more places", "matches": sum(len(group[True] + group[False]) for _, group in rest)})
        return entries

    def prepare(self, operation, ctx, arguments, options, uow, *, team_note=True):
        """``team_note=False``: the note is a record that the host makes, so the owner's private channel does not concern it."""
        if operation == "tasks_update":
            if "evidence" in arguments:
                progress.require_proof_check(self)
            require("evidence" in arguments or "changes" in arguments, "Give changes, evidence, or both",
                    field_errors={"changes": "required"})
        ctx = task_context(ctx, arguments, uow)
        builder = PlanBuilder(ctx, operation, arguments, operation.replace("_", " ").title(), clock=self.clock)
        configuration, config_row = self.configuration(ctx, uow)
        builder.expect(ref("project_configs", "tasks", ctx.project_id), config_row)
        if operation == "tasks_config_update":
            return self.prepare_config(ctx, arguments, options, uow, builder, config_row)
        creating, tasks = operation == "tasks_create", uow.repository("tasks", project_id=ctx.project_id)
        identity = (arguments.get("id") or new_task_id(uow.connection)) if creating else arguments["task_id"]
        before = tasks.get(identity)
        if creating:
            require(before is None, "Task identity already exists", "revision_conflict", current_revision=before and before["revision"])
            if "id" in arguments and taken(uow.connection, identity):
                raise in_use()
        elif before is None:
            raise self.missing(ctx, uow, identity)
        elif options.expected_revision is not None:  # without one, the write applies to the Task as it is
            require_revision(before, options.expected_revision)
        edits = self._edits(operation, arguments)
        current = dict(before) if before else {
            "id": identity, "title": arguments["title"], "status": DEFAULT_STATE, "due": None, "fields_json": {}, "archived": False,
            "created_by": ctx.principal_id, "created_at": builder.at, "updated_at": builder.at, "kind": "ordinary", "parent_id": None,
            "snoozed_until": None, "snooze_generation": 0, "worker_ids_json": [], "latest_completed_at": None}
        old_status, resource = before and before["status"], ref("tasks", identity, ctx.project_id)
        link, blockers, labels = (edits.pop(name, None) for name in ("related_task", "blocked_by", "tags"))
        assignees, workers = edits.pop("assignee_ids", None), edits.pop("worker_ids", None)
        if creating and assignees is None:
            assignees = [ctx.agent_id] if ctx.agent_id else []
            # What an agent makes for itself is also its own to work on, so that it shows on its board.
            if workers is None and ctx.agent_id and not self.ports.assignees.worker_excluded(ctx, ctx.agent_id, uow):
                workers = [ctx.agent_id]
        if workers is not None:
            require(len(workers) == len({*workers}) <= 100, "Workers must be unique and at most 100")
            for worker in workers:
                self.assignee(ctx, worker, uow, builder, worker=True)
            current["worker_ids_json"] = sorted(workers)
        if "snoozed_until" in edits:
            until = normalize_snooze(edits.pop("snoozed_until"), builder.at, current["snoozed_until"])
            if until is not None and until != current["snoozed_until"]:
                current["snooze_generation"] += 1
            current["snoozed_until"] = until
        old_typed, types = attributes(before or {}), self.record_types.active(uow)
        _follow_record_type(edits, old_typed, types)
        states, states_row = customers.read(uow, ctx.project_id) if "customer_state" in edits else ([], None)
        apply_attributes(current, edits, states)
        if link is not None:
            links.edit(self, ctx, current, identity, link, uow, builder)
        current |= edits
        typed, status, parent_id = attributes(current), current["status"], current["parent_id"]
        closes = status in CLOSED_STATES and old_status not in CLOSED_STATES
        require(not closes or ctx.principal_kind != "agent" or not uow.connection.execute(
            "SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json,'$.role.id')='session'",
            (ctx.principal_id,)).fetchone(), "Only the manager closes a Task; report to him with session_report", "forbidden")
        if status == "done" != old_status:
            current["latest_completed_at"] = builder.at
        validate_task(current, configuration["fields"], before, types=types)
        if typed["email_conversation_id"] != old_typed["email_conversation_id"]:
            self.email_reference(ctx, current, uow, builder)
        validate_parent(identity, parent_id, {identity: None, **self.parents(ctx, uow)})
        if parent_id and (before or {}).get("parent_id") != parent_id:
            builder.expect(ref("tasks", parent_id, ctx.project_id), tasks.get(parent_id, required=True))
        closing = lifecycle.check(ctx, uow, arguments, before, current, at=builder.at,
                                  blocked_by=events.blockers(uow, ctx.project_id, identity) if blockers is None else blockers)
        if creating and current["kind"] == "owner_request":
            require(installation_owner_of(uow.connection) in assignees,
                    "request_to_owner tasks must explicitly assign the installation owner")
        for assignee in assignees or ():
            self.assignee(ctx, assignee, uow, builder)
        if label := customers.introduced(old_typed["customer_state"], typed["customer_state"]):
            customers.append(builder, states_row, states, label)
        values, mark = {name: value for name, value in current.items() if name not in ("project_id", "revision")}, len(builder.changes)
        if creating:
            builder.record("tasks", identity, None, values, label=current["title"])
        else:
            values = {name: value for name, value in values.items()
                      if name not in ("created_at", "created_by") and before.get(name) != value}
        if assignees is not None:
            if operation not in ("tasks_assign", "tasks_create"):
                builder.policy_effect(resource, "tasks_assign", "Changes the responsible assignees")
            kinds = {assignee: uow.repository("principals").get(assignee)["kind"] for assignee in assignees}
            self.replace_edges(builder, uow, identity, "assigned_to", [
                {"type": "agent" if kind == "agent" else "person", "id": assignee} for assignee, kind in kinds.items()])
        if before and closes and operation != "tasks_complete":
            builder.policy_effect(resource, "tasks_complete", "Completes the task through a terminal state")
        if labels is not None:
            plan_item_tags(builder, uow, "task", identity, ctx.project_id, distinct_labels(labels), created=creating)
        if blockers is not None:
            validate_dependencies(identity, blockers, {identity: set(), **self.graph(ctx, uow)})
            for blocker in blockers:
                builder.expect(ref("tasks", blocker, ctx.project_id), tasks.get(blocker, required=True))
            self.replace_edges(builder, uow, identity, "blocked_by", [{"type": "task", "id": blocker} for blocker in blockers])
        self.plan_comment(ctx, uow, builder, operation, arguments, identity, team_note=team_note)
        if before:
            # Without a change the Task keeps its revision, so that a write can be repeated.
            if values or any(change.action != "policy_effect" for change in builder.changes[mark:]):
                builder.record("tasks", identity, before, {**values, "updated_at": builder.at}, label=current["title"])
            else:
                builder.expect(resource, before)
        # After the Task itself, which has to stay the first Task that the plan changes: see ``planned_task``.
        for child in closing:
            builder.record("tasks", child["id"], child, lifecycle.closed_values(status, builder.at), label=child["title"])
        builder.effects.append("Updates the task in its owning scope. No agent session is started, resumed, or notified through a terminal.")
        return builder.build()

    @staticmethod
    def _edits(operation, arguments):
        if operation == "tasks_create":
            edits = {name: value for name, value in arguments.items() if name in TASK_FIELDS}
        else:
            edits = plain(arguments.get("changes", {}))
        require(edits.get("status") != "needs_input", "Needs input is derived from pending Signoffs. Use signoffs_input_create with source, "
                "or signoffs_source_link for an existing approval.")
        if operation == "tasks_assign":
            edits["assignee_ids"] = arguments["assignee_ids"]
        if operation == "tasks_complete":
            edits["status"] = arguments.get("status", "done")
            require(edits["status"] in CLOSED_STATES, "Completion requires a terminal state (done or cancelled)")
            if arguments.get("result") is not None:
                edits["status_line"] = arguments["result"]
        return edits

    def email_reference(self, ctx, task, uow, builder=None):
        identity = attributes(task)["email_conversation_id"]
        require(identity is None or self.items.resolve(ctx, {"type": "material", "id": identity}, uow, builder)["resource_type"]
                == "email_conversations", "Select an email conversation in this Task's owning scope")

    def _check_config(self, ctx, uow, fields):
        """Every Task of the scope has to be valid under the new field definitions."""
        types = self.record_types.active(uow)
        for task in rows(uow, "tasks", ctx.project_id):
            # The values of a record whose type is not active stay as they are.
            record_type = attributes(task)["record_type"] if isinstance(task["fields_json"], dict) else None
            validate_task(task, fields, task if record_type is not None and types.get(record_type) is None else None, types=types)
            yield task

    def prepare_config(self, ctx, arguments, options, uow, builder, config_row):
        require_revision(config_row, options.expected_revision)
        fields = validate_config(arguments["config"])
        for task in self._check_config(ctx, uow, fields):
            builder.expect(ref("tasks", task["id"], ctx.project_id), task)
        values = {"config_json": {"v": 1, "fields": fields}}
        builder.record("project_configs", "tasks", config_row, values if config_row else {"domain": "tasks", **values})
        return builder.build()

    def plan_comment(self, ctx, uow, builder, operation, arguments, identity, *, team_note=True):
        commenting, completing = operation == "tasks_comment", operation == "tasks_complete"
        plan_comment(ctx, uow, builder, ThreadItem(ctx.project_id, "task", identity),
                     note=arguments.get("text" if commenting else "note") or (arguments.get("result") if completing else None),
                     summary=arguments.get("summary"), refs=arguments.get("note_refs", []), relay=arguments.get("relay"),
                     resolve=lambda refs: self.note_refs(ctx, refs, uow, builder),
                     guard=(lambda: reject_owner_team_write(ctx, uow, operation)) if team_note else None,
                     operation_name=None if commenting else "tasks_comment", for_owner=arguments.get("for_owner"), outcome=completing)

    def validate_prepared(self, ctx, plan, uow):
        arguments = plan.arguments
        ctx = task_context(ctx, arguments, uow)
        self.note_refs(ctx, arguments.get("note_refs", ()), uow, strict=True)
        if plan.operation_name == "tasks_config_update":
            stored = next(change.values["config_json"] for change in plan.changes if change.resource.resource_type == "project_configs")
            for _ in self._check_config(ctx, uow, plain(stored)["fields"]):
                pass
            return
        task_id, tasks = self.planned_task(plan), uow.repository("tasks", project_id=ctx.project_id)
        change = next((change for change in plan.changes if change.resource.resource_type == "tasks"), None)
        if change is not None and change.action == "insert" and taken(uow.connection, task_id):
            raise in_use() if arguments.get("id") else DomainError(
                "revision_conflict", "The new Task's id was taken meanwhile; prepare the change again", retryable=True)
        current = tasks.get(task_id) or {}
        proposed = {**current, **plain(change.values)} if change else current
        validate_task(proposed, self.configuration(ctx, uow)[0]["fields"], current, types=self.record_types.active(uow))
        edits = arguments if plan.operation_name == "tasks_create" else arguments.get("changes", {})
        for worker in edits.get("worker_ids") or ():
            self.assignee(ctx, worker, uow, worker=True)
        old, new = attributes(current), attributes(proposed)
        customers.check(plan, uow, ctx.project_id, old["customer_state"], new["customer_state"])
        if edits.get("related_task") is not None:
            links.resolve(self, ctx, edits["related_task"], uow)
        if new["email_conversation_id"] != old["email_conversation_id"]:
            self.email_reference(ctx, proposed, uow)
        parent_id = proposed.get("parent_id")
        validate_parent(task_id, parent_id, {**self.parents(ctx, uow), task_id: parent_id})
        graph = {task_id: set(), **self.graph(ctx, uow)}
        blockers, edges = {*graph[task_id]}, uow.repository("relationships", project_id=ctx.project_id)
        for change in plan.changes:
            if change.resource.resource_type != "relationships":
                continue
            removed = change.action == "delete"
            edge = edges.get(change.resource.resource_id) if removed else change.values
            if edge["role"] == "blocked_by":
                (blockers.discard if removed else blockers.add)(edge["to_id"])
            elif edge["role"] == "assigned_to" and not removed:
                self.assignee(ctx, edge["to_id"], uow)
        validate_dependencies(task_id, [*blockers], graph)

    @staticmethod
    def planned_task(plan):
        """A plan that changes nothing only names its Task in the arguments."""
        return next((change.resource.resource_id for change in plan.changes if change.resource.resource_type == "tasks"),
                    None) or plan.arguments["task_id"]

    @staticmethod
    def replace_edges(builder, uow, task_id, role, targets):
        source, held = {"type": "task", "id": task_id}, set()
        wanted = {(target["type"], target["id"]) for target in targets}
        for edge in related_rows(uow, builder.ctx.project_id, source=source, role=role):
            target = edge["to_type"], edge["to_id"]
            held.add(target)
            if target not in wanted:
                builder.record("relationships", edge["id"], edge, {}, action="delete")
        for kind, identity in sorted(wanted - held):
            create_edge(builder, source, {"type": kind, "id": identity}, role)

    def apply(self, ctx, plan, uow, *, announce=True):
        ctx, operation = task_context(ctx, plan.arguments, uow), plan.operation_name
        comments = [plain(change.values) for change in plan.changes if change.resource.resource_type == "thread_messages"]
        if comments:
            reject_owner_team_write(ctx, uow, operation)
        if operation == "tasks_config_update":
            apply_records(ctx, plan, uow)
            configuration, row = self.configuration(ctx, uow)
            return {"config": configuration, "revision": row["revision"]}
        identity = self.planned_task(plan)

        def state(task_id):
            return events.state(uow, ctx.project_id, task_id)

        before = state(identity)
        carried = {change.resource.resource_id: state(change.resource.resource_id) for change in plan.changes
                   if (change.resource.resource_type, change.action) == ("tasks", "update") and change.resource.resource_id != identity}
        apply_records(ctx, plan, uow)
        if operation == "tasks_create":
            register_public_id(uow.connection, identity)
        after = state(identity)
        self.announce(ctx, uow, plan, before, after, comments, emit=announce)
        # Those that closed with it get their history but no event.
        for child, earlier in carried.items():
            later = state(child)
            events.record_change(uow, ctx.project_id, earlier, later, ctx.principal_id)
            if self.on_change is not None:
                self.on_change(ctx, uow, earlier, later, carried=True)
        if operation == "tasks_update" and "evidence" in plan.arguments:
            answer = progress.record(self, ctx, identity, plain(plan.arguments["evidence"]), uow)
        else:
            answer = self.read("tasks_get", ctx, {"task_id": identity, **({} if ctx.project_id else {"scope": "global"})}, uow)
        late = past_due(before and before["row"], after["row"])
        return {**answer, "snoozed_past_due": late} if late else answer

    def announce(self, ctx, uow, plan, before, after, comments, *, emit=True, outcome_notice=None):
        """Adds the followers, the history and the one event that follow from two ``events.state`` snapshots. Returns the event's id."""
        row, change, notice = after["row"], events.change(before, after), outcome_notice or {}
        item = ThreadItem(ctx.project_id, "task", row["id"])
        if change["new_workers"] and self.ports.boards is not None:
            # Before the event, whose recipients may come from the board.
            self.ports.boards.workers_named(ctx, {"type": "task", "id": row["id"], "project_id": ctx.project_id}, row,
                                            change["new_workers"], uow)
        if before is None:
            auto_follow(uow, item, [row["created_by"]], "creator")
        auto_follow(uow, item, after["assignees"], "assignee")
        for comment in comments:
            auto_follow(uow, item, [comment["recorder_id"]], "commenter")
            if comment["author_id"] != comment["recorder_id"]:
                auto_follow(uow, item, [comment["author_id"]], "represented")
        entry = None if before is None else events.record_change(uow, ctx.project_id, before, after, ctx.principal_id)
        kinds = events.event_kinds(before, after, commented=bool(comments)) + (["outcome_decided"] if notice else [])
        event_id = None
        if kinds and emit:
            event_id = events.announce(
                uow, self.ports.routing, ctx.project_id, row, ctx.principal_id, kinds,
                responsibility=bool({"created", "updated", "assignment_changed"} & {*kinds}),
                targets=events.assignment_targets(uow, before, after) | notice.get("targets", set()),
                messages=[*([entry] if entry else []), *(comment["id"] for comment in comments)], change=change,
                summary=notice.get("summary"), marker=notice.get("marker"))
        if self.on_change is not None:
            self.on_change(ctx, uow, before, after)
        return event_id

    def reconcile_snoozes(self, uow, *, now=None, limit=500):
        """For the host to call from time to time: wakes for the snoozes that are over and the outcomes that are due."""
        reconcile_outcomes(uow, self.ports.routing, now=now, limit=limit)
        return reconcile_snoozes(uow, self.ports.routing, now=now, limit=limit, handovers=self.ports.handovers)

    def set_record_fields(self, uow, project_id, task_id, values, *, extension) -> bool:
        """Stores values that an extension measured in the fields that its own record type declares. Whether anything changed; it is no
        work on the Task, so nobody is told."""
        tasks = uow.repository("tasks", project_id=project_id)
        task = tasks.get(task_id)
        require(task, "Task does not exist in this scope", "not_found")
        types = self.record_types.active(uow)
        found = types.get(attributes(task)["record_type"])
        require(found is not None and found.extension_id == extension and {*values} <= found.fields.keys(),
                "An extension sets only the fields its own record type declares, on its own records", "forbidden")
        merged = {**task["fields_json"], **values}
        if merged == task["fields_json"]:
            return False
        config = uow.repository("project_configs", project_id=project_id).get("tasks")
        validate_task({**task, "fields_json": merged}, stored_fields(config["config_json"] if config else DEFAULT_CONFIG), task, types=types)
        tasks.update(task_id, {"fields_json": merged, "updated_at": timestamp(self.clock)}, expected_revision=task["revision"])
        return True

    def prepare_follow(self, ctx, arguments, options, uow):
        ctx, following = task_context(ctx, arguments, uow), arguments["following"]
        task = self.require(ctx, uow, arguments["task_id"])
        item = ThreadItem(ctx.project_id, "task", task["id"])
        require(can_follow(uow, item, ctx.principal_id),
                "Only an active participant of this namespace can follow its items", "forbidden")
        builder = PlanBuilder(ctx, "tasks_follow", arguments, "Follow task" if following else "Unfollow task", clock=self.clock)
        builder.expect(ref("tasks", task["id"], ctx.project_id), task)
        plan_follow(builder, uow, item, following)
        builder.effects.append("Changes only your own optional subscription to this task's discussion; responsibility updates are unaffected.")
        return builder.build()

    def apply_follow(self, ctx, plan, uow):
        ctx, task_id = task_context(ctx, plan.arguments, uow), plan.arguments["task_id"]
        apply_records(ctx, plan, uow)
        return {"task_id": task_id, **follow_state(uow, ThreadItem(ctx.project_id, "task", task_id), ctx.principal_id)}


def _follow_record_type(edits, old, types):
    """An active record type brings its base type along, and a new base type ends a record type that is not based on it. ``old`` are the
    typed attributes before."""
    found, held = types.get(edits.get("record_type")), types.get(old["record_type"])
    if found is not None:
        require(edits.setdefault("task_type", found.based_on) == found.based_on,
                f"A {found.label} is a {found.based_on} record; leave task_type out or give {found.based_on}")
    elif old["record_type"] is not None and edits.get("task_type", old["task_type"]) != old["task_type"] and (
            held is None or held.based_on != edits["task_type"]):
        edits.setdefault("record_type", None)
