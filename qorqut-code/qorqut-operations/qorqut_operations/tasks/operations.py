"""Task records, configuration, discussion, assignment and follows: the v1 operations on the new Task model.

Every operation keeps its v1 name, namespace rule (one owning project, or Global for the owner and granted global
agents), prepare/apply authority, revision checks and idempotency. What changed is the model underneath: five fixed
states, one shared ``snoozed_until``, a parent Task, labels from the shared catalog, and a single discussion writer
(``thread_messages``) for comments, summaries, typed references and the system entries that describe a change. Events
are written by the operation that changed the Task, in its own transaction; see ``events``.

The Task is the one record of a piece of work, so the rules that keep it true are checked where it is written (see
``lifecycle``), and ``on_change`` lets the host update the records that point at a Task in the same transaction.

Host-specific behaviour (who may be assigned, Focus presentation, host note
references, owner-work routing) arrives through ``TaskPorts``."""

from __future__ import annotations

from itertools import chain

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.plans import (DATE, IDENTITY, PAGE, TEXT, UUID, PlanBuilder, apply_records, newest_page, page, ref,
                                                 require_revision, rows, schema, timestamp, utc_clock)
from qorqut_operations.application.registry import CatalogEntry, OperationDescriptor
from qorqut_operations.project_lifecycle import active_project_ids, owner_may_act
from qorqut_operations.contracts import DomainError, plain
from qorqut_operations.conversations import SUMMARY, participants
from qorqut_operations.discussion.follows import ThreadItem, auto_follow, can_follow, follow_state, plan_follow
from qorqut_operations.discussion.threads import (AUDIENCE, BODY, FOR_OWNER, RELAY, DiscussionReferences, plan_comment,
                                                  read_messages, relay_refusal)
from qorqut_operations.global_agents import global_agent_ids, is_global_agent
from qorqut_operations.items import ItemResolver
from qorqut_operations.near_spelling import HELP, PLACES, near_spellings, stands
from qorqut_operations.projects.hierarchy import lineage
from qorqut_operations.relationships import create_edge, related_rows
from qorqut_operations.records.references import Ref, References
from qorqut_operations.records.references import _bound
from qorqut_operations.records.locate import ScopeReach, named_record_scope
from qorqut_operations.storage.assembly import AssemblyError
from qorqut_operations.tags.catalog import LABELS_SCHEMA, distinct_labels, label_key, plan_item_tags
from qorqut_operations.tasks import customers, events, lifecycle, links, progress
from qorqut_operations.tasks import search as search_reads
from qorqut_operations.tasks.kinds import KIND_INPUT, normalize_arguments, project_result, public_task
from qorqut_operations.tasks.associated import TaskAssociatedRecords
from qorqut_operations.tasks.detail import task_views
from qorqut_operations.tasks.history import HistoricalReferences
from qorqut_operations.tasks.identity import in_use, new_task_id, register_public_id, taken
from qorqut_operations.tasks.lookup import LOCATED, TaskLookup
from qorqut_operations.tasks.models import (DEFAULT_CONFIG, DEFAULT_STATE, full_config, normalize_snooze, stored_fields,
                                            validate_config, validate_dependencies, validate_parent, validate_task)
from qorqut_operations.tasks.overview import TaskOverview
from qorqut_operations.tasks.outcomes import ENTRIES as OUTCOME_ENTRIES, OutcomeOperations, reconcile_outcomes
from qorqut_operations.tasks.ports import TaskPorts
from qorqut_operations.tasks.record_types import TYPE_ID, FixedRecordTypes
from qorqut_operations.tasks.records_list import TaskRecordsList
from qorqut_operations.tasks.relocation import TaskRelocation, moved_location
from qorqut_operations.tasks.scope import task_context, task_namespace
from qorqut_operations.tasks.schema import CLOSED_STATES, PAUSED_STATES, STATES
from qorqut_operations.tasks.snooze import past_due, reconcile_snoozes
from qorqut_operations.tasks.types import (KIND_SCHEMA, NEXT_STEP_SCHEMA, PROFILE_SCHEMA, STATE_SCHEMA,
                                           RECORD_TYPE_SCHEMA, STATUS_LINE_SCHEMA, TYPES, apply_attributes, attributes)
from qorqut_operations.team_channel import reject_owner_team_write

TASK_READS = ("tasks_list", "tasks_get", "tasks_thread_get", "tasks_notes_list", "tasks_config_get", "assignees_list", "workers_list", "tasks_overview",
              "tasks_records_list", "tasks_associated_records")
TASK_MUTATIONS = ("tasks_create", "tasks_update", "tasks_assign", "tasks_comment", "tasks_complete",
                  "tasks_config_update")
TASK_FOLLOW = "tasks_follow"
TASK_ENTRIES = (
    *OUTCOME_ENTRIES,
    *(CatalogEntry(name, False, "read") for name in TASK_READS),
    *(CatalogEntry(name, True, "records", proof=name not in {"tasks_comment", "tasks_config_update"})
      for name in TASK_MUTATIONS),
    CatalogEntry(TASK_FOLLOW, False, "records"),
)

ASSIGNEES = {"type": "array", "items": UUID, "maxItems": 100}
SCOPE = {"scope": {"enum": ["project", "global"]}}
TASK_FIELDS = {
    "task_type": {"enum": list(TYPES), "description": instruction_text('operations-task-for-an-actionable-step-story-for-an')},
    "overview": {"type": "string", "maxLength": 20000, "description": instruction_text('operations-maintained-current-summary-and-next-steps-history-stays')},
    "email_conversation_id": {"anyOf": [IDENTITY, {"type": "null"}], "description": instruction_text('operations-historical-binding-of-an-email-task-kept-read')},
    "customer_kind": KIND_SCHEMA, "customer_state": STATE_SCHEMA, "customer_profile": PROFILE_SCHEMA,
    "record_type": RECORD_TYPE_SCHEMA,
    "status_line": STATUS_LINE_SCHEMA, "next_step": NEXT_STEP_SCHEMA,
    "kind": KIND_INPUT, "title": {"type": "string", "minLength": 1, "maxLength": 1000},
    "status": {"enum": list(STATES)}, "assignee_ids": ASSIGNEES, "worker_ids": {**ASSIGNEES, "uniqueItems": True}, "archived": {"type": "boolean"}, "tags": LABELS_SCHEMA,
    "due": {"anyOf": [DATE, {"type": "null"}]}, "blocked_by": {"type": "array", "items": IDENTITY, "maxItems": 100, "uniqueItems": True},
    "fields": {"type": "object", "maxProperties": 100},
    "snoozed_until": {"description": instruction_text('operations-one-shared-deferral-of-the-task-s-due'), "anyOf": [{"type": "string", "maxLength": 64}, {"type": "null"}]},
    "parent_id": {"description": instruction_text('operations-the-parent-task-in-the-same-owning-scope'),
                  "anyOf": [IDENTITY, {"type": "null"}]},
}
# The record type sentence of ``tasks_config_get``. Literal, as the record type schema's own description is.
CONFIG_RECORD_TYPES = (" Its record_types lists the record types extensions add, each with its base type and its extra fields. "
                       "Give one as record_type in tasks_create or tasks_update.")
FOLLOW = schema({"task_id": IDENTITY, "following": {"type": "boolean"}}, ("task_id", "following"))

# A typed attribute of a stored Task in SQL, and the Task's own lines a search reads besides its title and id, each after a space.
ATTRIBUTE = """COALESCE(json_extract(fields_json, '$."$task".{}'), '{}')"""
LINES = {name: "' ' || " + ATTRIBUTE.format(name, "") for name in ("overview", "status_line", "next_step")}
TASK_LINES = " || ".join(LINES.values())
# The arguments that lift a filter a search ran under without being asked to narrow. Any other filter is one the caller
# gave, lifted by calling again without it.
LIFTED = {"archived": {"include_archived": True}, "snoozed": {"snooze_filter": "all"}, "not snoozed": {"snooze_filter": "all"},
          "closed": {"include_closed": True}, "paused": {"include_paused": True}}
# What a search that found nothing names at most: places with a match it left out, and a title's length.
LEFT_OUT = 5
TITLE_LENGTH = 180


class TaskOperations:
    def __init__(self, application, items: ItemResolver, ports: TaskPorts, *, clock=utc_clock):
        if not isinstance(items, ItemResolver):
            raise AssemblyError("Tasks need the frozen ItemResolver built by trusted assembly code")
        if not isinstance(ports, TaskPorts):
            raise AssemblyError("Tasks need the TaskPorts built by trusted assembly code")
        if not callable(clock):
            raise AssemblyError("The task clock is a callable returning an aware timestamp")
        self.application, self.items, self.ports, self.clock = application, items, ports, clock
        self.overview = TaskOverview(self, application)
        self.records_list = TaskRecordsList(self, application)
        self.associated = TaskAssociatedRecords(self)
        # The host adds the adapters for the references it owns; a Task move itself is a host-registered operation.
        self.relocation = TaskRelocation(self)
        self.history = HistoricalReferences(self)
        # The ``locate_scope`` hook of every operation that names one Task by ``task_id`` (here and in the host).
        self.lookup = TaskLookup(self)
        self.outcomes = OutcomeOperations(self)
        unknown = sorted(set(ports.references.types) - set(items.kinds) - set(ports.references.host_types))
        if unknown:
            raise AssemblyError("Note reference types are neither engine items nor host references: " + ", ".join(unknown))
        self.note_ref_types = list(ports.references.types)
        # ``on_change(ctx, uow, before, after)``: the host's one hook on every committed Task write, called inside the
        # writing transaction with the stored state before (``None`` for a new Task) and after. The host uses it to keep the
        # records that point at a Task (board entries, Focus cards, reminders) in step with it. A Task closed along with
        # its parent (``children: close``) is passed with ``carried=True``: it was not the write the caller made.
        self.on_change = None
        # ``record_types``: the host's provider of the record types extensions add (see ``record_types``), asked at each
        # operation: ``active(uow)`` for what writes are judged against, ``for_caller(ctx, uow)`` for what
        # ``tasks_config_get`` lists. Without the host there are none.
        self.record_types = FixedRecordTypes()

    # -- moved Tasks -----------------------------------------------------------------------------------------------

    def missing(self, ctx, uow, task_id) -> DomainError:
        """The refusal for a Task absent from the selected scope: a plain ``not_found``, or ``record_moved`` when the Task
        was relocated and this caller may read it where it is now (nothing is disclosed otherwise, and nothing is written)."""
        location = moved_location(uow, ctx.project_id, task_id)
        if location is not None:
            try:
                links.resolve(self, ctx, {"project_id": location, "task_id": task_id}, uow)
                project = uow.repository("projects").get(location)
            except DomainError:
                project = None
            if project is not None:
                return DomainError("record_moved", "This Task moved to another project",
                                   details={"destination": {"id": project["id"], "name": project.get("name", project["slug"]),
                                                            "slug": project["slug"]},
                                            "task": {"type": "task", "id": task_id, "project_id": location}})
        return DomainError("not_found", "Task does not exist in this scope")

    def require(self, ctx, uow, task_id):
        """The Task of the selected scope, or the ``missing`` refusal."""
        row = uow.repository("tasks", project_id=ctx.project_id).get(task_id)
        if row is None:
            raise self.missing(ctx, uow, task_id)
        return row

    # -- registration ----------------------------------------------------------------------------------------------

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("tasks", TASK_ENTRIES, self.descriptors())

    def descriptors(self):
        refs = self.note_references().schema
        common = dict(scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context",
                      project_result=project_result,
                      resolve_namespace=task_namespace,
                      description=instruction_text('operations-manage-tasks-in-the-selected-project-or-use'))
        reads = {
            "tasks_list": {**PAGE, "assignee_id": {"anyOf": [UUID, {"type": "null"}]}, "include_archived": {"type": "boolean"},
                           "task_type": {"enum": list(TYPES)},
                           "record_type": {"type": "string", "pattern": TYPE_ID.pattern},
                           "email_conversation_id": IDENTITY,
                           "statuses": {"type": "array", "items": {"enum": list(STATES)}}, "tags": LABELS_SCHEMA,
                           "include_closed": {"type": "boolean"}, "include_paused": {"type": "boolean"}, "blocked": {"type": "boolean"},
                           "due_before": DATE,
                           "search": {"type": "string", "maxLength": 500, "description": "One text, found anywhere in the title, id, overview, "
                                      "status line, next step, comments or what holds on a timeline (goal, decision, fact, progress). match: "
                                      "where a hit holds it, of which date, the passage. projects: projects whose own timeline holds it (this "
                                      "one and those above it; scope=global: all); search one of projects_not_shown with its project_id. "
                                      "scope=global lists only the Global project's own Tasks. " + HELP},
                           "parent_id": {"anyOf": [IDENTITY, {"type": "null"}], "description": instruction_text('operations-children-of-this-parent-or-null-for-top')},
                           "snooze_filter": {"enum": ["active", "snoozed", "all"], "default": "active",
                                             "description": instruction_text('operations-defaults-to-not-currently-snoozed-snoozed-tasks-are')}},
            "tasks_get": {"task_id": IDENTITY, "related_cursor": PAGE["cursor"],
                          "notes_limit": {"type": "integer", "minimum": 0, "maximum": 10, "default": 7,
                                          "description": instruction_text('operations-comments-per-page-newest-first-0-omits-them')},
                          "include_settled_outcomes": {"type": "boolean", "default": False,
                                                       "description": "true also lists outcome checks already satisfied or waived"},
                          "notes_cursor": PAGE["cursor"], "audience": AUDIENCE,
                          "include": {"type": "array", "uniqueItems": True, "maxItems": 2, "items": {"enum": ["actions", "signoffs"]},
                                      "description": instruction_text('operations-also-return-the-first-page-of-the-associated')}},
            "tasks_thread_get": {**PAGE, "task_id": IDENTITY, "audience": AUDIENCE},
            "tasks_notes_list": {**PAGE, "task_id": IDENTITY, "audience": AUDIENCE},
            "tasks_config_get": {}, "assignees_list": {}, "workers_list": {},
        }
        # An operation that names one Task finds its project from the id when the caller selects none.
        located = dict(locate_scope=self.lookup, description=common["description"] + LOCATED)
        descriptors = [self.overview.descriptor(), self.records_list.descriptor(), self.associated.descriptor(), *self.outcomes.descriptors()]
        for name, properties in reads.items():
            options = {**common, **located} if "task_id" in properties else common
            if name == "tasks_get":
                options = {**options, "description": options["description"] +
                           " If two things on the same item, or on a Task and its Project, contradict each other (decisions, "
                           "facts, the Task's title or next step), follow the one filed or changed later; every timeline "
                           "entry shows its date."}
            if name == "tasks_config_get":
                options = {**common, "description": common["description"] + CONFIG_RECORD_TYPES}
            descriptors.append(OperationDescriptor(
                name, schema({**SCOPE, **properties}, ("task_id",) if name in {"tasks_get", "tasks_notes_list", "tasks_thread_get"} else ()),
                **options, effect_kind="read", supports_signoff=False,
                read=lambda ctx, args, options, uow, op=name: self.read(op, ctx, args, uow)))
        comment = {"note_refs": refs, "summary": SUMMARY, "relay": RELAY, "for_owner": FOR_OWNER}
        mutations = {
            "tasks_create": ({**TASK_FIELDS, "id": {**IDENTITY, "description": instruction_text('operations-leave-out-a-short-task-id-is-generated')},
                              "note": TEXT, **comment,
                              "allow_duplicate": lifecycle.ALLOW_DUPLICATE, "owner_requested": lifecycle.OWNER_REQUESTED}, ("title",)),
            "tasks_update": ({"task_id": IDENTITY, "changes": {**schema({**TASK_FIELDS, "related_task": links.EDIT}), "minProperties": 1}, "note": TEXT, **comment,
                              "evidence": progress.EVIDENCE, "owner_requested": lifecycle.OWNER_REQUESTED}, ("task_id",)),
            "tasks_assign": ({"task_id": IDENTITY, "assignee_ids": ASSIGNEES}, ("task_id", "assignee_ids")),
            "tasks_comment": ({"task_id": IDENTITY, "text": BODY, **comment}, ("task_id", "text")),
            "tasks_complete": ({"task_id": IDENTITY, "status": {"enum": list(CLOSED_STATES)}, "note": TEXT, **comment,
                                "children": lifecycle.CHILDREN, "result": lifecycle.RESULT}, ("task_id",)),
            "tasks_config_update": ({"config": {"type": "object"}}, ("config",)),
        }
        for name, (properties, required) in mutations.items():
            options = common
            if name in {"tasks_create", "tasks_update"}:
                options = {**common, "description": common["description"] +
                           instruction_text('operations-tags-are-ordinary-labels-that-group-work-they')}
            if name == "tasks_create":
                options = {**options, "locate_scope": self.locate_parent}
            if "task_id" in properties:
                options = {**options, "locate_scope": self.lookup, "description": options["description"] + LOCATED}
            if name == "tasks_update":
                # The linked Task is named by its id; its project is found from the id.
                options = {**options, "complete_references": References(
                    Ref(("changes", "related_task"), kind="task", id_key="task_id"))}
            if "relay" in properties:
                # A refused relay names the field to fix and shows the shape it takes, on one line.
                options = {**options, "describe_refusal": relay_refusal}
            descriptors.append(OperationDescriptor(
                name, schema({**SCOPE, **properties, "rationale": TEXT}, required), **options,
                normalize_arguments=normalize_arguments if name in {"tasks_create", "tasks_update"} else None,
                prepare=lambda ctx, args, options, uow, op=name: self.prepare(op, ctx, args, options, uow),
                # A parent, a blocking Task and an assignee are checked again as they are now, whatever else changed on them.
                apply=self.apply, validate_targets=self.validate_prepared,
                rederived_basis=frozenset({"tasks", "principals", "agent_profiles", "installation"})))
        descriptors.append(OperationDescriptor(
            TASK_FOLLOW, schema({**SCOPE, **FOLLOW.get("properties", {})}, ("task_id", "following")),
            **{**common, "locate_scope": self.lookup,
               "description": instruction_text('operations-follow-or-unfollow-a-task-s-discussion-for') + LOCATED},
            supports_signoff=False, prepare=self.prepare_follow, apply=self.apply_follow))
        return tuple(descriptors)

    def locate_parent(self, ctx, arguments, uow):
        parent = arguments.get("parent_id")
        if not isinstance(parent, str):
            return arguments, None
        identity, places = self.lookup.find(ctx, uow, parent)
        bound, only = _bound(self.application, ctx, uow)
        places = [place for place in places if not bound or place["project_id"] == only]
        if not places:
            return arguments, None
        place = places[0]
        return named_record_scope(ctx, {**arguments, "parent_id": identity}, place["project_id"],
                                  "Task", identity, place["project_name"])

    # -- configuration ---------------------------------------------------------------------------------------------

    @staticmethod
    def configuration(ctx, uow):
        """``(config, row)``: the fixed states, the catalog reference and the scope's custom field definitions."""
        row = uow.repository("project_configs", project_id=ctx.project_id).get("tasks")
        return full_config(stored_fields(plain(row["config_json"]) if row else DEFAULT_CONFIG)), row

    # -- eligibility and graph -------------------------------------------------------------------------------------

    @staticmethod
    def graph(ctx, uow):
        graph = {task["id"]: set() for task in rows(uow, "tasks", ctx.project_id)}
        for blocker in related_rows(uow, ctx.project_id, role="blocked_by"):
            if blocker["from_type"] == blocker["to_type"] == "task" and blocker["from_id"] in graph:
                graph[blocker["from_id"]].add(blocker["to_id"])
        return graph

    @staticmethod
    def parents(ctx, uow):
        return {task["id"]: task["parent_id"] for task in rows(uow, "tasks", ctx.project_id)}

    def assignee(self, ctx, identity, uow, builder=None, *, worker=False):
        if worker and self.ports.assignees.worker_excluded(ctx, identity, uow):
            raise DomainError("invalid_worker", "This principal cannot be a Worker")
        if not worker:
            self.ports.assignees.protect(ctx, identity, uow)
        if not worker and self.ports.assignees.owner_directed(ctx, identity, uow):
            raise DomainError("invalid_assignee", "Only the owner can assign work to Learning Applier")
        if ctx.project_id is None:
            actor = uow.repository("principals").get(identity)
            profile = uow.repository("agent_profiles", project_id=None).get(identity)
            installation = uow.repository("installation").get("service")
            allowed = actor and actor["active"] and (
                (actor["kind"] == "human" and installation and installation["owner_principal_id"] == identity)
                or (actor["kind"] == "agent" and is_global_agent(uow.connection, identity)))
            if not allowed:
                raise DomainError("invalid_assignee", "Global tasks may be assigned only to the owner or active global agents")
            if builder:
                builder.expect(ref("principals", identity, None), actor)
                builder.expect(ref("agent_profiles", identity, None), profile)
                builder.expect(ref("installation", "service", None), installation)
            return
        actor = uow.repository("principals").get(identity)
        if actor and actor["kind"] == "agent":
            # Only an active global agent takes new work, in every active project; its principal
            # and profile are the facts this assignment depends on, so a retirement or deactivation before application
            # invalidates it.
            if not is_global_agent(uow.connection, identity) or ctx.project_id not in active_project_ids(uow.connection):
                raise DomainError("invalid_assignee", "Agent assignees must be active global agents")
            if builder:
                builder.expect(ref("principals", identity, None), actor)
                builder.expect(ref("agent_profiles", identity, None, "ecosystem"),
                               uow.repository("agent_profiles", project_id=None).get(identity))
            return
        if worker:
            installation = uow.repository("installation").get("service")
            if not actor or actor["kind"] != "human" or not installation or installation["owner_principal_id"] != identity:
                raise DomainError("invalid_worker", "Only the installation owner or eligible agents may be Workers")
            if builder:
                builder.expect(ref("installation", "service", None), installation)
        if not actor or not actor["active"] or actor["kind"] != "human" or not owner_may_act(uow.connection, identity, ctx.project_id):
            raise DomainError("invalid_assignee", "Assignee must be an active global agent or the installation owner")
        if builder:
            builder.expect(ref("principals", identity, ctx.project_id), actor)

    # -- note references -------------------------------------------------------------------------------------------

    def note_refs(self, ctx, refs, uow, builder=None, *, strict=False):
        """Resolve a note's typed references through the item resolver or the host's own reference types."""
        found, seen = [], set()
        for item in refs:
            key = (item["type"], item["id"])
            if key in seen:
                raise DomainError("validation_error", "Use distinct note references")
            seen.add(key)
            try:
                if item["type"] in self.ports.references.host_types:
                    view = self.ports.references.resolve(ctx, item, uow, builder)
                else:
                    view = self.items.resolve(ctx, item, uow, builder)
                found.append({**item, "label": view["label"], "state": view.get("state"),
                              **({"resource_type": view["resource_type"]} if item["type"] == "material" else {})})
            except DomainError as error:
                if builder or strict or error.code not in {"not_found", "forbidden", "policy_denied", "operation_unavailable"}:
                    raise
                found.append({"unavailable": True})
        return found

    def note_references(self) -> DiscussionReferences:
        """These reference ports as any item discussion (Tasks, and Actions through ``ActionOperations``) uses them."""
        return DiscussionReferences(tuple(self.note_ref_types), self.note_refs, self.message_refs)

    def message_refs(self, ctx, uow):
        """The display resolver of a stored message's references: read-only, in the scope the note was written in (see
        ``tasks.history``). Writes and strict validation use ``note_refs`` and never follow a relocated target."""
        def resolve(message):
            refs = list(message["refs"])
            shown = self.history.show(ctx, refs, uow, message.get("reference_namespace"))
            link = self.ports.references.derived(ctx, uow, message) if message.get("item_type") == "task" else None
            if link is None or link in refs:
                return shown
            if link.get("unavailable"):
                return [*shown, link]
            return [*shown, *self.history.show(ctx, [link], uow)]
        return resolve

    # -- reads -----------------------------------------------------------------------------------------------------

    def handover_notes(self, ctx, notes, uow):
        """Which notes of an agent's Task read a handover left, beside the notes themselves, which stay as they are stored.
        The dashboard's reads stay as they are."""
        if self.ports.handovers is None or ctx.principal_kind != "agent":
            return {}
        found = self.ports.handovers.among(uow, notes)
        return {"handover_notes": sorted(found)} if found else {}

    def detail(self, ctx, task, uow, fields, now, *, notes=True, notes_page=None):
        """One Task's full view; ``details`` builds the same view for a page of Tasks at once."""
        view = task_views(ctx, [task], uow, now)[0]
        project_id, task_id = task["project_id"], task["id"]
        item = ThreadItem(project_id, "task", task_id)
        view["notes"], view["notes_next_cursor"] = [], None
        notes_page = notes_page or {}
        limit = notes_page.get("notes_limit", 7)
        if notes and limit:
            # Newest comments first; notes_next_cursor continues into older ones.
            cursor = {"cursor": notes_page["notes_cursor"]} if notes_page.get("notes_cursor") else {}
            history = read_messages(uow, item, {"limit": limit, **cursor}, "tasks_get", ctx.principal_id,
                                    resolve_refs=self.message_refs(ctx, uow), kinds=("comment",),
                                    audience=notes_page.get("audience"))
            view["notes"], view["notes_next_cursor"] = history["messages"][::-1], history["next_cursor"]
            if "hidden" in history:
                view["notes_hidden"] = history["hidden"]
        return public_task(self.project_input(ctx, [view], uow)[0] if 'input_version' not in view else view)

    def details(self, ctx, tasks, uow, now):
        """The full view of each Task of a page, without comments, from one batch of reads for the page. Rows already
        carrying their Signoff projection (a status-filtered list projects before paging) keep it."""
        views = [{**view, "notes": [], "notes_next_cursor": None} for view in task_views(ctx, tasks, uow, now)]
        projected = iter(self.project_input(ctx, [view for view in views if "input_version" not in view], uow))
        return [public_task(view if "input_version" in view else next(projected)) for view in views]

    def project_input(self, ctx, tasks, uow):
        signoffs = getattr(self.application, 'signoffs', None)
        return signoffs.sources.project_tasks(ctx, tasks, uow) if signoffs else tasks

    def read(self, operation, ctx, arguments, uow):
        ctx = task_context(ctx, arguments, uow)
        if operation == "tasks_associated_records":
            return self.associated.read(ctx, arguments, uow)
        configuration, config_row = self.configuration(ctx, uow)
        if operation == "tasks_config_get":
            return {"config": configuration, "revision": config_row["revision"] if config_row else None,
                    "customer_states": customers.read(uow, ctx.project_id)[0],
                    "record_types": self.record_types.for_caller(ctx, uow).public()}
        if operation in {"assignees_list", "workers_list"}:
            return self.assignees_list(ctx, uow, workers=operation == "workers_list")
        now = timestamp(self.clock)
        if operation in {"tasks_thread_get", "tasks_notes_list"}:
            task = self.require(ctx, uow, arguments["task_id"])
            item = ThreadItem(ctx.project_id, "task", arguments["task_id"])
            thread = operation == "tasks_thread_get"
            history = read_messages(uow, item, arguments, operation, ctx.principal_id,
                                    resolve_refs=self.message_refs(ctx, uow), audience=arguments.get("audience"),
                                    kinds=("comment", "system") if thread else ("comment",))
            result = {"thread_id": history["thread_id"]}
            if thread:
                people = {task["created_by"], *(note["created_by"] for note in history["messages"]),
                          *events.assigned(uow, ctx.project_id, task["id"])}
                result["participants"] = participants(uow, people)
            result.update(notes=history["messages"], next_cursor=history["next_cursor"])
            if "hidden" in history:
                result["hidden"] = history["hidden"]
            return result
        if operation == "tasks_get":
            task = self.require(ctx, uow, arguments["task_id"])
            detail = self.detail(ctx, task, uow, configuration["fields"], now, notes_page=arguments)
            detail.update(links.read(self, ctx, task, uow, arguments.get("related_cursor")))
            if arguments.get("include"):
                detail["associated"] = self.included(ctx, task, arguments, uow)
            return {"task": detail, **self.handover_notes(ctx, detail["notes"], uow)}
        return self.list_tasks(ctx, arguments, uow, configuration, now)

    # What keeps ``tasks_get(include=...)`` from reading a type: every refusal ``authorize`` gives, and the read's own
    # ``operation_unavailable`` for a record domain this host does not install.
    INCLUDE_REFUSALS = frozenset({"forbidden", "policy_denied", "invalid_policy", "operation_unavailable"})

    def included(self, ctx, task, arguments, uow):
        """The first page of each requested associated record type, under the same grant ``tasks_associated_records`` needs.
        A type the caller may not read, or that this host does not install, is reported rather than failing the read.

        An owner session's catalog leaves ``tasks_associated_records`` out, so it is never reached this way either. The
        advertised follow-up is the exact call that continues the page, with the scope this read ran in."""
        descriptor = self.application.registry.get("tasks_associated_records")
        scope = {**({"project_id": ctx.project_id} if ctx.project_id else {}),
                 **({"scope": arguments["scope"]} if "scope" in arguments else {})}
        found = {}
        for name in arguments["include"]:
            record_type = name[:-1]
            try:
                if ctx.owner_session_project_id is not None:
                    raise DomainError("forbidden", "This operation is not in the owner-session catalog")
                self.application.authorize(ctx, descriptor, (), uow, namespace=task_namespace(ctx, {}))
                page_ = self.associated.read(ctx, {"task_id": task["id"], "record_type": record_type, "limit": 20}, uow)
            except DomainError as error:
                if error.code not in self.INCLUDE_REFUSALS:
                    raise
                found[name] = {"unavailable": error.code}
                continue
            found[name] = page_
            if page_["next_cursor"]:
                follow_up = {"task_id": task["id"], "record_type": record_type, **scope}
                found[name]["more"] = ("tasks_associated_records(" + ", ".join(f'{key}="{value}"' for key, value in follow_up.items())
                                       + ", limit=20, cursor=next_cursor)")
        return found

    def assignees_list(self, ctx, uow, *, workers=False):
        directed = self.ports.assignees.worker_excluded if workers else self.ports.assignees.owner_directed
        result_key = "workers" if workers else "assignees"
        # Active global agents are candidates in Global and in every active project, without membership rows.
        global_agents = set(global_agent_ids(uow.connection))
        if ctx.project_id is None:
            found = uow.connection.execute(
                "SELECT p.id,p.kind,p.display_name,a.name FROM principals p LEFT JOIN agent_profiles a ON a.agent_id=p.id WHERE p.active=1 "
                "AND ((p.kind='human' AND p.id=(SELECT owner_principal_id FROM installation WHERE id='service')) OR p.kind='agent') "
                "ORDER BY p.kind,p.display_name,p.id")
            return {result_key: [{**dict(row), "is_owner": row["kind"] == "human"} for row in found
                                  if (row["kind"] == "human" or row["id"] in global_agents) and not directed(ctx, row["id"], uow)]}
        if ctx.project_id not in active_project_ids(uow.connection):
            global_agents = set()
        installation = uow.repository("installation").get("service")
        owner = installation["owner_principal_id"] if installation else None
        found = uow.connection.execute(
            "SELECT p.id,p.kind,p.display_name,a.name FROM principals p LEFT JOIN agent_profiles a ON a.agent_id=p.id "
            "WHERE p.active=1 AND p.kind IN ('agent','human') ORDER BY p.kind,p.display_name,p.id")
        reaches = ctx.project_id in active_project_ids(uow.connection)
        return {result_key: [{"id": row["id"], "kind": row["kind"], "display_name": row["display_name"], "name": row["name"],
                               "is_owner": row["kind"] == "human" and row["id"] == owner} for row in found
                              if (row["id"] in global_agents or (row["kind"] == "human" and row["id"] == owner and reaches))
                              and not directed(ctx, row["id"], uow)]}

    def list_tasks(self, ctx, arguments, uow, configuration, now):
        search = arguments.get("search")
        # A Task's timeline entries, and passages of its texts, go to whoever may read the Task itself.
        reads = bool(search) and self.reach(ctx, uow, "tasks_get").can_read(ctx.project_id)
        filters = self.filters(arguments, now, reads)
        where, parameters = " AND ".join(sql for _, sql, _ in filters), [value for *_, values in filters for value in values]
        states = [name for name in STATES if not self.state_filters(arguments, name)]
        if states == list(STATES):
            # No status filter: the Signoff projection cannot change which Tasks match, so SQL reads only the page.
            selected, cursor = newest_page(uow, "tasks", ctx.project_id, arguments, "tasks_list", where=where, parameters=parameters)
        else:
            tasks = rows(uow, "tasks", ctx.project_id, where=where, parameters=parameters)
            # Status is a projection of explicit pending Signoffs; filter before paging, in one batch.
            tasks = [task for task in self.project_input(ctx, tasks, uow) if task['status'] in states]
            selected, cursor = page(tasks, arguments, ctx.project_id, "tasks_list")
        result = {"tasks": self.details(ctx, selected, uow, now), "next_cursor": cursor}
        if not search:
            return result
        if reads:
            search_reads.mark_tasks(uow, ctx.project_id, result["tasks"], search.casefold(),
                                    lambda ids: self.comments_with(search, ctx.project_id, uow, ids), self.ports.handovers)
        if not arguments.get("cursor"):
            names, readable = self.projects_searched(ctx, uow)
            result.update(search_reads.project_rows(uow.connection, names, readable, search.casefold()))
            if not self.holds(ctx, search, selected, uow, reads):
                result.update(self.unfound(ctx, arguments, filters, selected, list(filter(readable, names)), uow))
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
        """The call's filters as ``(name, sql, values)``, save those on the status (see ``state_filters``)."""
        filters = []
        snooze_filter = arguments.get("snooze_filter", "active")
        if snooze_filter != "all":
            active = "(snoozed_until IS NULL OR snoozed_until<=?)"
            filters.append(("snoozed", active, [now]) if snooze_filter == "active" else ("not snoozed", "NOT " + active, [now]))
        if "assignee_id" in arguments:
            assignee = arguments["assignee_id"]
            filters.append(("assignee_id", ("" if assignee else "NOT ") + "EXISTS (SELECT 1 FROM relationships r WHERE r.project_id IS tasks.project_id "
                            "AND r.from_type='task' AND r.from_id=tasks.id AND r.role='assigned_to'" + (" AND r.to_id=?" if assignee else "") + ")",
                            [assignee] if assignee else []))
        if "parent_id" in arguments:
            filters.append(("parent_id", "parent_id IS ?", [arguments["parent_id"]]))
        if not arguments.get("include_archived"):
            filters.append(("archived", "archived=0", []))
        if arguments.get("due_before"):
            filters.append(("due_before", "due IS NOT NULL AND due<=?", [arguments["due_before"]]))
        if "task_type" in arguments:
            filters.append(("task_type", ATTRIBUTE.format("task_type", "task") + "=?", [arguments["task_type"]]))
        if "record_type" in arguments:
            # Not checked against the active types, so records of a type whose extension is gone are still found.
            filters.append(("record_type", """json_extract(fields_json, '$."$task".record_type')=?""", [arguments["record_type"]]))
        if "email_conversation_id" in arguments:
            filters.append(("email_conversation_id", """json_extract(fields_json, '$."$task".email_conversation_id') IS ?""",
                            [arguments["email_conversation_id"]]))
        for label in distinct_labels(arguments.get("tags") or ()):
            filters.append(("tags", "EXISTS (SELECT 1 FROM item_tags i JOIN tags t ON t.id=i.tag_id WHERE i.project_id IS tasks.project_id "
                            "AND i.item_type='task' AND i.item_id=tasks.id AND t.label_key=?)", [label_key(label)]))
        if arguments.get("search"):
            # Title, id, overview, status line, next step, with ``timelines`` what holds on the Task's timeline, and
            # comments, case-insensitively.
            entries = f" OR {search_reads.TASK_ENTRY_HOLDS}" if timelines else ""
            filters.append(("search", f"(instr(qorqut_casefold(title || ' ' || id || {TASK_LINES}), ?) > 0{entries} OR EXISTS (SELECT 1 FROM thread_messages m "
                            "WHERE m.project_id IS tasks.project_id AND m.item_type='task' AND m.item_id=tasks.id AND m.kind='comment' "
                            "AND instr(qorqut_casefold(m.body), ?) > 0))", [arguments["search"].casefold()] * (3 if timelines else 2)))
        if "blocked" in arguments:
            # A blocker counts while it exists and is not closed (its stored status, as ``unresolved_blockers`` reads it).
            filters.append(("blocked", ("" if arguments["blocked"] else "NOT ") + "EXISTS (SELECT 1 FROM relationships r JOIN tasks b "
                            "ON b.project_id IS r.project_id AND b.id=r.to_id WHERE r.project_id IS tasks.project_id "
                            "AND r.from_type='task' AND r.from_id=tasks.id AND r.to_type='task' AND r.role='blocked_by' "
                            "AND b.status NOT IN ('done','cancelled'))", []))
        return filters

    @staticmethod
    def state_filters(arguments, status):
        """The names of the call's filters that leave a Task with this status out."""
        return [name for name, hides in (("statuses", arguments.get("statuses") and status not in arguments["statuses"]),
                                         ("closed", not arguments.get("include_closed", True) and status in CLOSED_STATES),
                                         ("paused", not arguments.get("include_paused", True) and status in PAUSED_STATES)) if hides]

    def holds(self, ctx, search, tasks, uow, timelines):
        """Whether a listed Task holds the searched text at the start of a word: "art" is only inside "part"."""
        if any(stands(search, " ".join([task["title"], task["id"], *(attributes(task)[name] or "" for name in LINES)]))
               for task in tasks):
            return True
        ids = [task["id"] for task in tasks]
        if not ids:
            return False
        said = (row["body"] for row in self.comments_with(search, ctx.project_id, uow, ids))
        filed = (row["text"] for row in search_reads.standing_entries(
            uow.connection, "task", f"e.project_id IS ? AND e.item_id IN ({','.join('?' * len(ids))})",
            [ctx.project_id, *ids], search.casefold())) if timelines else ()
        return any(stands(search, text) for text in chain(said, filed))

    def unfound(self, ctx, arguments, filters, listed, projects, uow):
        """What a search says when no listed Task holds its text at the start of a word: ``left_out``, the Tasks that do and
        that its scope or filters kept out, and when there are none ``near_spellings``, the words spelled alike.

        Both look in every scope where the caller may list Tasks, and nowhere else. When nothing is listed and no Task holds
        the text, those with it inside another word are left out, as the search itself would have listed them. A word the
        timeline of one of ``projects`` holds is not misspelled."""
        search, needle = arguments["search"], arguments["search"].casefold()
        reach, reads = self.reach(ctx, uow, "tasks_list"), self.reach(ctx, uow, "tasks_get")
        # The selected scope first. An owner session stays in its project.
        others = [] if ctx.owner_session_project_id is not None else [scope for scope in (None, *reach.names) if reach.can_read(scope)]
        scopes = {scope: reach.names.get(scope, "this project") if scope else "Global" for scope in dict.fromkeys([ctx.project_id, *others])}
        given = [entry for entry in filters if entry[0] != "search"]
        tasks = [dict(row) for scope in scopes for row in uow.connection.execute(
            f"SELECT id,title,project_id,status,{TASK_LINES} AS lines"
            + "".join(f",({sql}) AS passes_{n}" for n, (_, sql, _) in enumerate(given))
            + " FROM tasks WHERE project_id IS ? ORDER BY created_at DESC,id DESC", [*(value for *_, values in given for value in values), scope])]
        said, filed = {}, {}
        for scope in scopes:
            for row in self.comments_with(search, scope, uow):
                said[scope, row["item_id"]] = said.get((scope, row["item_id"])) or stands(search, row["body"])
        for row in search_reads.standing_entries(uow.connection, "task"):
            scope = row["project_id"]
            if scope in scopes and reads.can_read(scope):
                filed[scope, row["item_id"]] = filed.get((scope, row["item_id"]), "") + "\n" + row["text"]
        holding, inside = [], []
        for task in tasks:
            key = task["project_id"], task["id"]
            text, comment = f"{task['title']} {task['id']}{task['lines']}{filed.get(key, '')}", said.get(key)
            if comment or stands(search, text):
                holding.append(task)
            elif comment is not None or needle in text.casefold():
                inside.append(task)
        result = {}
        if holding or inside and not listed:
            result["left_out"] = self.left_out(ctx, arguments, given, holding or inside, scopes, uow)
        on_projects = "\n".join(row["text"] for row in search_reads.project_entries(uow.connection, projects))
        near = near_spellings(search, ((self.place(task, scopes), task["title"] + task["lines"] + filed.get((task["project_id"], task["id"]), ""))
                                       for task in tasks)) if not holding and not stands(search, on_projects) else None
        if near:
            # Comments are too many to compare, but one word of a longer search that a comment holds as written is not misspelled.
            written = {asked for asked in {word["asked"] for word in near["words"]} - {search} if stands(asked, on_projects) or any(
                stands(asked, row["body"]) for scope in scopes for row in self.comments_with(asked, scope, uow))}
            words = [word for word in near["words"] if word["asked"] not in written]
            result.update({"near_spellings": {**near, "words": words}} if words else {})
        return result

    @staticmethod
    def comments_with(text, scope, uow, task_ids=()):
        """The comments on one scope's Tasks, or on these Tasks of it, that hold the text anywhere."""
        return uow.connection.execute(
            "SELECT id,item_id,author_id,created_at,body FROM thread_messages WHERE project_id IS ? AND item_type='task' AND kind='comment' "
            + (f"AND item_id IN ({','.join('?' * len(task_ids))}) " if task_ids else "") + "AND instr(qorqut_casefold(body), ?) > 0",
            (scope, *task_ids, text.casefold()))

    @staticmethod
    def place(task, scopes):
        title = task["title"] if len(task["title"]) <= TITLE_LENGTH else task["title"][:TITLE_LENGTH - 1] + "…"
        return {"id": task["id"], "title": title, "project_id": task["project_id"], "project_name": scopes[task["project_id"]]}

    def left_out(self, ctx, arguments, filters, tasks, scopes, uow):
        """These Tasks by what kept them out of the list, with the arguments that show them.

        First the selected scope, one entry per combination of filters that hid a Task, then each other scope, most titles
        with the text first. ``with`` holds the arguments to give and ``without`` the ones to drop, together: a Task two
        filters hid is shown by the one call. ``in`` names the first few, those with the text in their title first."""
        groups = {}
        for task in self.project_input(ctx, tasks, uow):
            scope = task["project_id"]
            hidden = dict.fromkeys([name for n, (name, *_) in enumerate(filters) if not task[f"passes_{n}"]]
                                   + self.state_filters(arguments, task["status"]))
            group = groups.setdefault((scope, tuple(hidden) if scope == ctx.project_id else None), {"hidden": {}, "titled": [], "other": []})
            group["hidden"].update(hidden)
            group["titled" if stands(arguments["search"], task["title"]) else "other"].append(self.place(task, scopes))
        ordered = sorted(groups.items(), key=lambda entry: (entry[0][0] != ctx.project_id, -len(entry[1]["titled"]), -len(entry[1]["other"])))
        entries = []
        for (scope, _), group in ordered[:LEFT_OUT]:
            here, hidden, found = scope == ctx.project_id, group["hidden"], group["titled"] + group["other"]
            shown = {} if here else {"scope": "global"} if scope is None else {
                "project_id": scope, **({"scope": "project"} if arguments.get("scope") == "global" else {})}
            for name in hidden:
                shown.update(LIFTED.get(name, {}))
            dropped = [name for name in hidden if name not in LIFTED]
            why = f"in {'project ' if scope else ''}{scopes[scope]}" if not here else ", ".join(hidden) or "further down this list"
            entries.append({"why": why, "matches": len(found), **({"with": shown} if shown else {}),
                            **({"without": dropped} if dropped else {}), "in": [{"id": task["id"], "title": task["title"]} for task in found[:PLACES]]})
        if ordered[LEFT_OUT:]:
            rest = ordered[LEFT_OUT:]
            entries.append({"why": f"in {len(rest)} more places", "matches": sum(len(group["titled"] + group["other"]) for _, group in rest)})
        return entries

    # -- writes ----------------------------------------------------------------------------------------------------

    def prepare(self, operation, ctx, arguments, options, uow, *, team_note=True):
        """``team_note=False`` marks a caller whose ``note`` is the action's own generated record (such as a host handoff
        message) rather than an ordinary comment, so the owner's private-channel guard does not apply to it."""
        if operation == "tasks_update":
            if "evidence" in arguments:
                progress.require_proof_check(self)
            elif "changes" not in arguments:
                raise DomainError("validation_error", "Give changes, evidence, or both", field_errors={"changes": "required"})
        ctx = task_context(ctx, arguments, uow)
        builder = PlanBuilder(ctx, operation, arguments, operation.replace("_", " ").title(), clock=self.clock,
                              namespace=task_namespace(ctx, arguments))
        configuration, config_row = self.configuration(ctx, uow)
        fields = configuration["fields"]
        builder.expect(ref("project_configs", "tasks", ctx.project_id), config_row)
        if operation == "tasks_config_update":
            return self.prepare_config(ctx, arguments, options, uow, builder, config_row)
        creating = operation == "tasks_create"
        # A new Task's id is generated unless the caller names one; either way no other Task, in any scope, may have it
        # (see ``tasks.identity``). ``validate_prepared`` checks again in the applying transaction.
        identity = (arguments.get("id") or new_task_id(uow.connection)) if creating else arguments["task_id"]
        before = uow.repository("tasks", project_id=ctx.project_id).get(identity)
        if creating and before is not None:
            raise DomainError("revision_conflict", "Task identity already exists", current_revision=before["revision"])
        if creating and "id" in arguments and taken(uow.connection, identity):
            raise in_use()
        if not creating:
            if before is None:
                raise self.missing(ctx, uow, identity)
            # A Task write needs no prior read of the Task: without a revision it applies to the Task as it is now. A
            # caller that does name a revision is still held to it, and the plan pins the row it was prepared against
            # (``builder.record``/``builder.expect`` below), so a change staged for a Signoff still refuses a moved Task.
            if options.expected_revision is not None:
                require_revision(before, options.expected_revision)
        edits = {key: value for key, value in arguments.items() if key in TASK_FIELDS} if creating else plain(arguments.get("changes", {}))
        if edits.get('status') == 'needs_input':
            raise DomainError('validation_error', 'Needs input is derived from pending Signoffs. Use signoffs_input_create with source, or signoffs_source_link for an existing approval.')
        if operation == "tasks_assign":
            edits["assignee_ids"] = arguments["assignee_ids"]
        if operation == "tasks_complete":
            status = arguments.get("status", "done")
            if status not in CLOSED_STATES:
                raise DomainError("validation_error", "Completion requires a terminal state (done or cancelled)")
            edits["status"] = status
            if arguments.get("result") is not None:
                # The outcome is recorded once: it is the Task's status line.
                edits["status_line"] = arguments["result"]
        current = dict(before) if before else {
            "id": identity, "title": arguments["title"], "status": DEFAULT_STATE, "due": None, "fields_json": {}, "archived": False,
            "created_by": ctx.principal_id, "created_at": builder.at, "updated_at": builder.at, "kind": "ordinary", "parent_id": None,
            "snoozed_until": None, "snooze_generation": 0, "worker_ids_json": [], "latest_completed_at": None}
        link_edit = edits.pop("related_task", None)
        blockers = edits.pop("blocked_by", None)
        stated = "assignee_ids" in edits or "worker_ids" in edits
        assignees = edits.pop("assignee_ids", [ctx.agent_id] if creating and ctx.agent_id else [] if creating else None)
        workers = edits.pop("worker_ids", None)
        if workers is not None:
            if len(workers) != len(set(workers)) or len(workers) > 100:
                raise DomainError("validation_error", "Workers must be unique and at most 100")
            for identity_worker in workers:
                self.assignee(ctx, identity_worker, uow, builder, worker=True)
            current["worker_ids_json"] = sorted(workers)
        elif creating and not stated and ctx.agent_id and not self.ports.assignees.worker_excluded(ctx, ctx.agent_id, uow):
            # Work an agent creates for itself is its own: the Assignee recorded by default is also recorded as its
            # Worker, so the Task reaches that agent's Todo board, which follows recorded Workers, and the attention
            # clock can bring the agent back to it. A call that names its own assignees or workers, including an empty
            # list, states the responsibility itself; an owner's Task names no Worker.
            self.assignee(ctx, ctx.agent_id, uow, builder, worker=True)
            current["worker_ids_json"] = [ctx.agent_id]
        labels = edits.pop("tags", None)
        if "snoozed_until" in edits:
            requested = normalize_snooze(edits.pop("snoozed_until"), builder.at, current["snoozed_until"])
            if requested != current["snoozed_until"]:
                current["snoozed_until"] = requested
                if requested is not None:
                    current["snooze_generation"] += 1
        types = self.record_types.active(uow)
        record_type_edits(edits, before, types)
        states, states_row = customers.read(uow, ctx.project_id) if "customer_state" in edits else ([], None)
        apply_attributes(current, edits, states)
        if link_edit is not None:
            links.edit(self, ctx, current, identity, link_edit, uow, builder)
        for key, value in edits.items():
            current["fields_json" if key == "fields" else key] = value
        # A session never closes a Task (it reports to its manager, who does): not on creation, not by an update.
        if (current["status"] in CLOSED_STATES and (before is None or before["status"] not in CLOSED_STATES)
                and ctx.principal_kind == "agent" and uow.connection.execute(
                    "SELECT 1 FROM agent_profiles WHERE agent_id=? AND json_extract(profile_json,'$.role.id')='session'",
                    (ctx.principal_id,)).fetchone()):
            raise DomainError("forbidden", "Only the manager closes a Task; report to him with session_report")
        if current["status"] == "done" and (before is None or before["status"] != "done"):
            current["latest_completed_at"] = builder.at
        validate_task(current, fields, before, types=types)
        if attributes(current)["email_conversation_id"] != attributes(before or {})["email_conversation_id"]:
            self.email_reference(ctx, current, uow, builder)
        parents = self.parents(ctx, uow)
        if creating:
            parents[identity] = None
        validate_parent(identity, current["parent_id"], parents)
        if current["parent_id"] and (before or {}).get("parent_id") != current["parent_id"]:
            builder.expect(ref("tasks", current["parent_id"], ctx.project_id),
                           uow.repository("tasks", project_id=ctx.project_id).get(current["parent_id"], required=True))
        closing = lifecycle.check(ctx, uow, arguments, before, current, at=builder.at,
                                  blocked_by=blockers if blockers is not None else events.blockers(uow, ctx.project_id, identity))
        if creating and current["kind"] == "owner_request":
            installation = uow.repository("installation").get("service")
            if not installation or not assignees or installation["owner_principal_id"] not in assignees:
                raise DomainError("validation_error", "request_to_owner tasks must explicitly assign the installation owner")
        for assignee in assignees or ():
            self.assignee(ctx, assignee, uow, builder)
        label = customers.introduced(attributes(before or {})["customer_state"], attributes(current)["customer_state"])
        if label is not None:
            customers.append(builder, states_row, states, label)
        values = {key: value for key, value in current.items() if key not in {"project_id", "revision"}}
        resource = ref("tasks", identity, ctx.project_id)
        mark = len(builder.changes)
        if before:
            values = {key: value for key, value in values.items() if key not in {"created_at", "created_by"} and before.get(key) != value}
        else:
            builder.record("tasks", identity, None, values, label=current["title"])
        if assignees is not None and operation not in {"tasks_assign", "tasks_create"}:
            builder.policy_effect(resource, "tasks_assign", "Changes the responsible assignees")
        if assignees is not None:
            targets = [{"type": "agent" if uow.repository("principals").get(assignee)["kind"] == "agent" else "person", "id": assignee}
                       for assignee in assignees]
            self.replace_edges(builder, uow, identity, "assigned_to", targets)
        if before and before["status"] not in CLOSED_STATES and current["status"] in CLOSED_STATES and operation != "tasks_complete":
            builder.policy_effect(resource, "tasks_complete", "Completes the task through a terminal state")
        if labels is not None:
            plan_item_tags(builder, uow, "task", identity, ctx.project_id, distinct_labels(labels), created=creating)
        if blockers is not None:
            graph = self.graph(ctx, uow)
            if creating:
                graph[identity] = set()
            validate_dependencies(identity, blockers, graph)
            for blocker_id in blockers:
                builder.expect(ref("tasks", blocker_id, ctx.project_id),
                               uow.repository("tasks", project_id=ctx.project_id).get(blocker_id, required=True))
            self.replace_edges(builder, uow, identity, "blocked_by", [{"type": "task", "id": blocker} for blocker in blockers])
        self.plan_comment(ctx, uow, builder, operation, arguments, identity, team_note=team_note)
        if before:
            # An update that changes nothing is a no-op: the Task keeps its revision (so repeating a write is idempotent).
            if values or any(change.action != "policy_effect" for change in builder.changes[mark:]):
                builder.record("tasks", identity, before, {**values, "updated_at": builder.at}, label=current["title"])
            else:
                builder.expect(resource, before)
        # Open work under a Task closed with ``children: close`` closes with it, after the Task's own record so that record
        # stays the plan's first Task change.
        for child in closing:
            builder.record("tasks", child["id"], child, lifecycle.closed_values(current["status"], builder.at),
                           label=child["title"])
        builder.effects.append("Updates the task in its owning scope. No agent session is started, resumed, or notified through a terminal.")
        return builder.build()

    def email_reference(self, ctx, task, uow, builder=None):
        identity = attributes(task)["email_conversation_id"]
        if identity is None:
            return
        item = self.items.resolve(ctx, {"type": "material", "id": identity}, uow, builder)
        if item["resource_type"] != "email_conversations":
            raise DomainError("validation_error", "Select an email conversation in this Task's owning scope")

    def prepare_config(self, ctx, arguments, options, uow, builder, config_row):
        require_revision(config_row, options.expected_revision)
        fields = validate_config(arguments["config"])
        types = self.record_types.active(uow)
        for task in rows(uow, "tasks", ctx.project_id):
            validate_task(task, fields, kept_record(task, types), types=types)
            builder.expect(ref("tasks", task["id"], ctx.project_id), task)
        stored = {"v": 1, "fields": fields}
        builder.record("project_configs", "tasks", config_row, {"config_json": stored} if config_row else {"domain": "tasks", "config_json": stored})
        return builder.build()

    def plan_comment(self, ctx, uow, builder, operation, arguments, identity, *, team_note=True):
        """The one discussion write of an operation: its comment, summary and typed references, with attribution."""
        plan_comment(ctx, uow, builder, ThreadItem(ctx.project_id, "task", identity),
                     note=arguments.get("text" if operation == "tasks_comment" else "note")
                     or (arguments.get("result") if operation == "tasks_complete" else None),
                     summary=arguments.get("summary"), refs=arguments.get("note_refs", []), relay=arguments.get("relay"),
                     resolve=lambda refs: self.note_refs(ctx, refs, uow, builder),
                     guard=(lambda: reject_owner_team_write(ctx, uow, operation)) if team_note else None,
                     operation_name="tasks_comment" if operation != "tasks_comment" else None,
                     for_owner=arguments.get("for_owner"),
                     outcome=operation == "tasks_complete")

    def validate_prepared(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        self.note_refs(ctx, plan.arguments.get("note_refs", ()), uow, strict=True)
        configuration, _ = self.configuration(ctx, uow)
        fields = configuration["fields"]
        if plan.operation_name == "tasks_config_update":
            proposed = plain(next(change.values["config_json"] for change in plan.changes
                                  if change.resource.resource_type == "project_configs" and change.resource.resource_id == "tasks"))
            types = self.record_types.active(uow)
            for task in rows(uow, "tasks", ctx.project_id):
                validate_task(task, proposed["fields"], kept_record(task, types), types=types)
            return
        task_id = self.planned_task(plan)
        task_change = next((change for change in plan.changes if change.resource.resource_type == "tasks"), None)
        if task_change is not None and task_change.action == "insert" and taken(uow.connection, task_id):
            # Free when prepared, taken since in some other scope (the engine's target check covers this scope). At apply
            # this runs in the writing transaction, so no other Task write can come between the check and the insert.
            if plan.arguments.get("id"):
                raise in_use()
            raise DomainError("revision_conflict", "The new Task's id was taken meanwhile; prepare the change again", retryable=True)
        current = uow.repository("tasks", project_id=ctx.project_id).get(task_id) or {}
        proposed = {**current, **plain(task_change.values)} if task_change else current
        validate_task(proposed, fields, current, types=self.record_types.active(uow))
        worker_changes = plan.arguments.get("worker_ids") if plan.operation_name == "tasks_create" else plan.arguments.get("changes", {}).get("worker_ids")
        if worker_changes is not None:
            for worker_id in worker_changes:
                self.assignee(ctx, worker_id, uow, worker=True)
        customers.check(plan, uow, ctx.project_id, attributes(current)["customer_state"], attributes(proposed)["customer_state"])
        link_edit = plan.arguments.get("changes", {}).get("related_task")
        if link_edit is not None:
            links.resolve(self, ctx, link_edit, uow)
        if attributes(proposed)["email_conversation_id"] != attributes(current)["email_conversation_id"]:
            self.email_reference(ctx, proposed, uow)
        parents = self.parents(ctx, uow)
        parents[task_id] = proposed.get("parent_id")
        validate_parent(task_id, proposed.get("parent_id"), parents)
        graph = self.graph(ctx, uow)
        graph.setdefault(task_id, set())
        blockers = set(graph[task_id])
        for change in plan.changes:
            if change.resource.resource_type == "relationships":
                edge = (uow.repository("relationships", project_id=ctx.project_id).get(change.resource.resource_id)
                        if change.action == "delete" else change.values)
                if edge["role"] == "assigned_to" and change.action != "delete":
                    self.assignee(ctx, edge["to_id"], uow)
                if edge["role"] == "blocked_by":
                    (blockers.discard if change.action == "delete" else blockers.add)(edge["to_id"])
        validate_dependencies(task_id, list(blockers), graph)

    @staticmethod
    def planned_task(plan):
        """The Task a plan writes: its recorded row, or the named Task of an update that changed nothing."""
        change = next((change for change in plan.changes if change.resource.resource_type == "tasks"), None)
        return change.resource.resource_id if change else plan.arguments["task_id"]

    @staticmethod
    def replace_edges(builder, uow, task_id, role, targets):
        source = {"type": "task", "id": task_id}
        existing = related_rows(uow, builder.ctx.project_id, source=source, role=role)
        wanted = {(target["type"], target["id"]) for target in targets}
        old = {(edge["to_type"], edge["to_id"]) for edge in existing}
        for edge in existing:
            if (edge["to_type"], edge["to_id"]) not in wanted:
                builder.record("relationships", edge["id"], edge, {}, action="delete")
        for kind, identity in sorted(wanted - old):
            create_edge(builder, source, {"type": kind, "id": identity}, role)

    def apply(self, ctx, plan, uow, *, announce=True):
        ctx = task_context(ctx, plan.arguments, uow)
        messages = [change for change in plan.changes if change.resource.resource_type == "thread_messages"]
        if messages:
            reject_owner_team_write(ctx, uow, plan.operation_name)
        if plan.operation_name == "tasks_config_update":
            apply_records(ctx, plan, uow)
            configuration, row = self.configuration(ctx, uow)
            return {"config": configuration, "revision": row["revision"]}
        identity = self.planned_task(plan)
        before = events.state(uow, ctx.project_id, identity)
        # Tasks closed along with this one (``children: close``): each keeps its own thread entry and host hook; the one
        # event of the operation is the parent's.
        carried = {change.resource.resource_id: events.state(uow, ctx.project_id, change.resource.resource_id)
                   for change in plan.changes if change.resource.resource_type == "tasks" and change.action == "update"
                   and change.resource.resource_id != identity}
        apply_records(ctx, plan, uow)
        if plan.operation_name == "tasks_create":
            # A new Task's id is its public id: the registry row is written in the transaction that created the Task.
            register_public_id(uow.connection, identity)
        after = events.state(uow, ctx.project_id, identity)
        self.announce(ctx, uow, plan, before, after, [plain(change.values) for change in messages], emit=announce)
        for child_id, earlier in carried.items():
            later = events.state(uow, ctx.project_id, child_id)
            events.record_change(uow, ctx.project_id, earlier, later, ctx.principal_id)
            if self.on_change is not None:
                self.on_change(ctx, uow, earlier, later, carried=True)
        if plan.operation_name == "tasks_update" and "evidence" in plan.arguments:
            # After the changes and in their transaction: a refused change raised above, so nothing was saved.
            answer = progress.record(self, ctx, identity, plain(plan.arguments["evidence"]), uow)
        else:
            answer = self.read("tasks_get", ctx, {"task_id": identity, **({"scope": "global"} if ctx.project_id is None else {})},
                               uow)
        late = past_due(before and before["row"], after["row"])
        return {**answer, "snoozed_past_due": late} if late else answer

    def announce(self, ctx, uow, plan, before, after, comments, *, emit=True, outcome_notice=None):
        """Follows, the thread's system entry and the one event of an operation, derived from the committed difference."""
        item = ThreadItem(ctx.project_id, "task", after["row"]["id"])
        row = after["row"]
        named = sorted(set(events.workers(after)) - set(events.workers(before)))
        if named and self.ports.boards is not None:
            # Before the event is routed, so a board the host fills here is already a recipient of this change.
            self.ports.boards.workers_named(ctx, {"type": "task", "id": row["id"], "project_id": ctx.project_id},
                                            row, named, uow)
        auto_follow(uow, item, [row["created_by"]] if before is None else [], "creator")
        auto_follow(uow, item, [value for value in after["assignees"]], "assignee")
        for comment in comments:
            auto_follow(uow, item, [comment["recorder_id"]], "commenter")
            if comment["author_id"] != comment["recorder_id"]:
                auto_follow(uow, item, [comment["author_id"]], "represented")
        written = [comment["id"] for comment in comments]
        if before is not None:
            entry = events.record_change(uow, ctx.project_id, before, after, ctx.principal_id)
            written = ([entry] if entry else []) + written
        kinds = events.event_kinds(before, after, commented=bool(comments))
        if outcome_notice is not None:
            kinds.append('outcome_decided')
        event_id = None
        if kinds and emit:
            targets = events.assignment_targets(uow, before, after)
            event_id = events.announce(uow, self.ports.routing, ctx.project_id, row, ctx.principal_id, kinds,
                                       responsibility=bool({"created", "updated", "assignment_changed"} & set(kinds)),
                                       targets=targets | (outcome_notice['targets'] if outcome_notice else set()),
                                       messages=written, change=events.change(before, after),
                                       summary=outcome_notice['summary'] if outcome_notice else None,
                                       marker=outcome_notice['marker'] if outcome_notice else None)
        if self.on_change is not None:
            self.on_change(ctx, uow, before, after)
        return event_id

    def reconcile_snoozes(self, uow, *, now=None, limit=500):
        """The host lifecycle's one call: wake every passed snooze generation once, routed through this service's ``Routing`` port."""
        reconcile_outcomes(uow, self.ports.routing, now=now, limit=limit)
        return reconcile_snoozes(uow, self.ports.routing, now=now, limit=limit, handovers=self.ports.handovers)

    # -- measured values -------------------------------------------------------------------------------------------

    def set_record_fields(self, uow, project_id, task_id, values, *, extension) -> bool:
        """Set custom fields that ``extension``'s own record type declares, on one record of that type, in the caller's
        write unit; True when something changed.

        For a value the extension measures itself: the row is judged and written as by any Task write (the record types
        in force, ``validate_task``, ``revision``, ``updated_at``), but it is not work, so nothing announces it: no event,
        thread entry, wake-up or end of a snooze. ``not_found``: no such record in that scope. ``forbidden``: the record
        or a field is not of a record type this extension declares."""
        tasks = uow.repository("tasks", project_id=project_id)
        task = tasks.get(task_id)
        if task is None:
            raise DomainError("not_found", "Task does not exist in this scope")
        types = self.record_types.active(uow)
        found = types.get(attributes(task)["record_type"])
        if found is None or found.extension_id != extension or not set(values) <= set(found.fields):
            raise DomainError("forbidden", "An extension sets only the fields its own record type declares, on its own records")
        merged = {**task["fields_json"], **values}
        if merged == task["fields_json"]:
            return False
        config = uow.repository("project_configs", project_id=project_id).get("tasks")
        fields = stored_fields(plain(config["config_json"]) if config else DEFAULT_CONFIG)
        validate_task({**task, "fields_json": merged}, fields, task, types=types)
        tasks.update(task_id, {"fields_json": merged, "updated_at": timestamp(self.clock)},
                     expected_revision=task["revision"])
        return True

    # -- follows ---------------------------------------------------------------------------------------------------

    def prepare_follow(self, ctx, arguments, options, uow):
        ctx = task_context(ctx, arguments, uow)
        task = self.require(ctx, uow, arguments["task_id"])
        item = ThreadItem(ctx.project_id, "task", task["id"])
        if not can_follow(uow, item, ctx.principal_id):
            raise DomainError("forbidden", "Only an active participant of this namespace can follow its items")
        builder = PlanBuilder(ctx, "tasks_follow", arguments, "Follow task" if arguments["following"] else "Unfollow task", clock=self.clock,
                              namespace=task_namespace(ctx, arguments))
        builder.expect(ref("tasks", task["id"], ctx.project_id), task)
        plan_follow(builder, uow, item, arguments["following"])
        builder.effects.append("Changes only your own optional subscription to this task's discussion; responsibility updates are unaffected.")
        return builder.build()

    def apply_follow(self, ctx, plan, uow):
        ctx = task_context(ctx, plan.arguments, uow)
        apply_records(ctx, plan, uow)
        state = follow_state(uow, ThreadItem(ctx.project_id, "task", plan.arguments["task_id"]), ctx.principal_id)
        return {"task_id": plan.arguments["task_id"], **state}


__all__ = ["TASK_ENTRIES", "TaskOperations", "task_context", "task_namespace"]


def record_type_edits(edits, before, types):
    """Fill in what a record type edit implies, before the typed edits are applied.

    Naming an active record type sets ``task_type`` to its base; naming both, they must agree. A change of ``task_type``
    that names no record type clears a record type whose base no longer matches (one that is not active is cleared too,
    since its base is not known), as a change away from email clears the email binding."""
    found = types.get(edits.get("record_type"))
    if found is not None:
        if edits.setdefault("task_type", found.based_on) != found.based_on:
            raise DomainError("validation_error", f"A {found.label} is a {found.based_on} record; leave task_type out or give "
                                                  f"{found.based_on}")
        return
    held = attributes(before or {})["record_type"]
    if ("record_type" not in edits and held is not None and "task_type" in edits
            and edits["task_type"] != attributes(before)["task_type"]):
        kept = types.get(held)
        if kept is None or kept.based_on != edits["task_type"]:
            edits["record_type"] = None


def kept_record(task, types):
    """What a configuration change judges a stored Task against as already saved: the Task itself when it holds a record
    type that is not active, so the values it keeps are not judged again (see ``validate_task``); for every other Task
    nothing, as before record types existed. A Task whose fields are not an object is judged as before as well."""
    values = task.get("fields_json")
    record_type = attributes(task)["record_type"] if isinstance(values, dict) else None
    return task if record_type is not None and types.get(record_type) is None else None
