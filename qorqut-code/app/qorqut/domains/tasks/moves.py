from __future__ import annotations

from dataclasses import replace

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, UUID, PlanBuilder, ref, schema, timestamp, utc_clock
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.tasks.relocation import namespace
from qorqut_operations.tasks.scope import task_context

from qorqut.domains.projects import access

from .relocation import HostRelocation

TARGETS = "tasks_move_targets"
PREVIEW = "tasks_move_to_project_preview"
MOVE = "tasks_move_to_project"
OPERATIONS = (TARGETS, PREVIEW, MOVE)
MAXIMUM_TARGETS = 1000
COUNTS = ("tasks", "comments", "private_messages", "project_links", "focus_cards", "crm_entries", "linking_tasks", "historical_relationships",
          "extension_receipts", "promised_results", "card_follow_ups", "input_links", "report_links", "timeline_rows")
VISIBILITY = ("Ordinary access to these Tasks follows the destination project's rules once they are moved. The private "
              "owner-Ordubashy conversations of the moved Tasks stay private and keep their messages; moving grants no one "
              "membership and no new access.")


def selection(source, key, items, maximum, description):
    return {"source_project_id": source,
            "destination_project_id": {**UUID, "description": instruction_text('moves-the-active-destination-project-never-inferred')},
            key: {"type": "array", "items": items, "minItems": 1, "maxItems": maximum, "uniqueItems": True,
                  "description": description}}


def move_namespace(ctx, args):
    source = args.get("source_project_id")
    if ctx.project_id not in (None, source):
        raise DomainError("validation_error", "source_project_id must match the selected project")
    return namespace(source)


COMMON = dict(supports_signoff=False, scope_kinds=frozenset({"project", "global"}), global_capability="read_global_context",
              resolve_namespace=move_namespace)


class RecordMoves:
    """What the Task, Table and note moves share. A subclass names its operations, texts and counts and has the engine's
    ``relocation``. Authority is proven again on every call, a replayed receipt included."""

    FROM_GLOBAL = False

    def register(self, registry=None):
        registry = registry or self.application.registry
        required = ("source_project_id", "destination_project_id", self.KEY)
        registry.register(OperationDescriptor(
            self.PREVIEW, schema(self.SELECTION, required), **COMMON, effect_kind="read",
            read=lambda ctx, args, options, uow: self.preview(ctx, args, uow), description=instruction_text(self.DESCRIPTIONS[0])))
        token = {"preview_token": {"type": "string", "minLength": 1, "maxLength": 200}}
        registry.register(OperationDescriptor(
            self.MOVE, schema({**self.SELECTION, **token}, (*required, *token)), **COMMON, prepare=self.prepare,
            apply=self.apply, replay_validator=self.replay, description=instruction_text(self.DESCRIPTIONS[1])))
        setattr(self.application, self.ATTRIBUTE, self)
        return self

    def scoped(self, ctx, project_id):
        return replace(ctx, project_id=project_id, review_project_id=project_id)

    def decide(self, ctx, uow, project_id, operations):
        """The context of ``project_id``, where every named operation must be allowed without a Signoff."""
        scoped, app = self.scoped(ctx, project_id), self.application
        for name in operations:
            if app.authorize(scoped, app.registry.get(name), (), uow, namespace=namespace(project_id)).mode != "allow":
                raise DomainError("policy_denied", f"This move needs a {self.PERMISSION} permission that is not granted without approval")
        return scoped

    def _current(self, ctx, uow):
        current = self.application.current_context(ctx, uow)
        access.role(current, uow)
        return current

    def source(self, ctx, args, uow):
        """``(context of the source, refreshed caller)``."""
        current, source = self._current(ctx, uow), args["source_project_id"]
        if source is None and self.FROM_GLOBAL:
            current = task_context(current, {"scope": "global"}, uow)
        elif not access.project_participant(current, source, uow):
            raise DomainError("not_found", "Source project does not exist or is outside your current access")
        elif uow.repository("projects").get(source)["archived_at"] is not None:
            raise DomainError("project_archived", "The source project is archived")
        return self.decide(current, uow, source, self.SOURCE_OPERATIONS), current

    def destination(self, current, destination, uow):
        row = access.project_row(current, destination, uow)
        self.decide(current, uow, destination, self.DESTINATION_OPERATIONS)
        return row

    @staticmethod
    def project(row):
        return {name: row[name] for name in ("id", "name", "slug")}

    def inspect(self, ctx, args, uow):
        selected, current = self.source(ctx, args, uow)
        target = self.destination(current, args["destination_project_id"], uow)
        return selected, target, self.relocation.inspect(
            selected, uow, args["source_project_id"], args["destination_project_id"], args[self.KEY])

    def _counts(self, counts):
        return {name: counts.get(name, 0) for name in self.COUNTS}

    def preview(self, ctx, args, uow):
        selected, target, inspection = self.inspect(ctx, args, uow)
        source = args["source_project_id"]
        return {"preview": {
            "token": inspection.fingerprint(selected.principal_id),
            "source": {"project_id": source, "name": uow.repository("projects").get(source)["name"] if source else "Global"},
            "destination": self.project(target), **self.listed(inspection), "counts": self._counts(inspection.counts),
            "visibility": {"summary": self.VISIBILITY}, "blockers": inspection.blockers, "can_move": inspection.can_move}}

    def prepare(self, ctx, args, options, uow):
        selected, target, inspection = self.inspect(ctx, args, uow)
        if args["preview_token"] != inspection.fingerprint(selected.principal_id):
            raise DomainError("revision_conflict", "The selection changed after the preview; preview it again")
        if not inspection.can_move:
            raise DomainError("move_blocked", "The move is blocked", details={"blockers": inspection.blockers})
        source = args["source_project_id"]
        builder = PlanBuilder(selected, self.MOVE, args, self.TITLE, namespace=namespace(source), clock=self.clock)
        builder.expect(ref("projects", target["id"], None), target)
        if source is not None:
            builder.expect(ref("projects", source, None), uow.repository("projects").get(source))
        self.expect(builder, inspection, source, uow)
        return builder.build()

    def apply(self, ctx, plan, uow):
        args, move_id = plan.arguments, new_id()
        selected, current = self.source(ctx, args, uow)
        target = self.destination(current, args["destination_project_id"], uow)
        done = self.relocate(selected, uow, args, move_id, timestamp(self.clock))
        return {"move_id": move_id, "destination": self.project(target), "moved": done["moved"], "counts": self._counts(done["counts"])}

    def _relocate(self, relocate, selected, uow, args, move_id, at):
        return relocate(selected, uow, args["source_project_id"], args["destination_project_id"], args[self.KEY],
                        args["preview_token"], move_id=move_id, at=at)

    def relocate(self, selected, uow, args, move_id, at):
        return self._relocate(self.relocation.apply, selected, uow, args, move_id, at)

    def replay(self, ctx, args, saved, uow):
        self.destination(self._current(ctx, uow), args["destination_project_id"], uow)


class TaskMoves(RecordMoves):
    PREVIEW, MOVE, KEY, COUNTS, VISIBILITY = PREVIEW, MOVE, "task_ids", COUNTS, VISIBILITY
    PERMISSION, TITLE, ATTRIBUTE, FROM_GLOBAL = "Task", "Move to project", "task_moves", True
    SOURCE_OPERATIONS, DESTINATION_OPERATIONS = ("tasks_get", "tasks_update"), ("tasks_create", "tasks_update")
    SELECTION = selection({"anyOf": [UUID, {"type": "null"}],
                           "description": instruction_text('moves-the-project-the-tasks-are-in-now-its')},
                          KEY, IDENTITY, 100, instruction_text('moves-root-tasks-to-move-with-all-of-their'))
    DESCRIPTIONS = ('moves-owner-and-configured-ordubashy-read-exactly-what-moving',
                    'moves-owner-and-configured-ordubashy-move-the-previewed-tasks')
    relocation = property(lambda self: self.tasks.relocation)

    def __init__(self, application, tasks, *, clock=utc_clock):
        self.application, self.tasks, self.clock = application, tasks, clock
        tasks.relocation.adapters = (*tasks.relocation.adapters, HostRelocation(application))

    def register(self, registry=None):
        registry = registry or self.application.registry
        source = {"source_project_id": self.SELECTION["source_project_id"]}
        registry.register(OperationDescriptor(
            TARGETS, schema(source, tuple(source)), **COMMON, effect_kind="read",
            read=lambda ctx, args, options, uow: self.targets(ctx, args, uow),
            description=instruction_text('moves-owner-and-configured-ordubashy-the-active-projects-tasks')))
        return super().register(registry)

    def targets(self, ctx, args, uow):
        _, current = self.source(ctx, args, uow)
        found = []
        for row in uow.connection.execute("SELECT id, name, slug FROM projects WHERE archived_at IS NULL ORDER BY name, id").fetchall():
            if row["id"] == args["source_project_id"] or not access.project_participant(current, row["id"], uow):
                continue
            try:
                self.decide(current, uow, row["id"], self.DESTINATION_OPERATIONS)
            except DomainError:
                continue
            found.append(self.project(row))
            if len(found) > MAXIMUM_TARGETS:
                raise DomainError("result_too_large", "Too many destination projects to list; none were returned")
        return {"projects": found, "next_cursor": None}

    @staticmethod
    def listed(inspection):
        return {"roots": inspection.roots, "tasks": inspection.tasks}

    @staticmethod
    def expect(builder, inspection, source, uow):
        tasks = uow.repository("tasks", project_id=source)
        for root in inspection.relocation.roots:
            builder.expect(ref("tasks", root, source, "global" if source is None else None), tasks.get(root))
