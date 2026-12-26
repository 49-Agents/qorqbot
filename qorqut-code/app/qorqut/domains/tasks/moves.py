"""Move to project: the three operations that relocate Tasks, with their descendants, into another active Project.

``tasks_move_targets`` lists the destinations, ``tasks_move_to_project_preview`` reads exactly what a move would carry and
what prevents it, and ``tasks_move_to_project`` applies it. The relocation itself (guarded identity-preserving updates,
dependency classes, blockers, the append-only audit) is ``TaskOperations.relocation`` in Operations; this module owns the
host's authority gate and wires the host adapter in.

Authority is rechecked, never remembered. Every call, a preview, a mutation and a replayed receipt alike, requires the
installation owner or the exact configured active Ordubashy, current reach of the Projects it names, and the ordinary policy
decision (tool overrides included) of ``tasks_get`` and ``tasks_update`` in the source and ``tasks_create`` and
``tasks_update`` in the destination. Only an ``allow`` decision moves anything: a Signoff-gated or denied Task tool is never
bypassed by this operation. A replay re-checks the destination and the identity gate, and never executes the move again.
"""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, UUID, ref, schema, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.tasks.scope import task_context

from qorqut.domains.projects import access
from qorqut.domains.tables.moves import COMMON, TableMoves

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

SOURCE = {"source_project_id": {"anyOf": [UUID, {"type": "null"}],
                                 "description": instruction_text('moves-the-project-the-tasks-are-in-now-its')}}
SELECTION = {**SOURCE, "destination_project_id": {**UUID, "description": instruction_text('moves-the-active-destination-project-never-inferred')},
             "task_ids": {"type": "array", "items": IDENTITY, "minItems": 1, "maxItems": 100, "uniqueItems": True,
                          "description": instruction_text('moves-root-tasks-to-move-with-all-of-their')}}


class TaskMoves(TableMoves):
    """The Move to project service of this host. The gate and the preview are the Table move's; the source may also be Global."""

    PREVIEW, MOVE, KEY, NOUN, COUNTS, VISIBILITY, SELECTION = PREVIEW, MOVE, "task_ids", "Task", COUNTS, VISIBILITY, SELECTION
    TITLE, ATTRIBUTE = "Move to project", "task_moves"
    SOURCE_OPERATIONS, DESTINATION_OPERATIONS = ("tasks_get", "tasks_update"), ("tasks_create", "tasks_update")
    DESCRIPTIONS = ("moves-owner-and-configured-ordubashy-read-exactly-what-moving",
                    "moves-owner-and-configured-ordubashy-move-the-previewed-tasks")

    def __init__(self, application, tasks, *, clock=utc_clock):
        super().__init__(application, clock=clock, relocation=tasks.relocation)
        tasks.relocation.adapters = (*tasks.relocation.adapters, HostRelocation(application))

    def register(self, registry=None):
        (registry or self.application.registry).register(OperationDescriptor(TARGETS, schema(SOURCE, ("source_project_id",)), **COMMON,
            effect_kind="read", read=lambda ctx, args, options, uow: self.targets(ctx, args, uow),
            description=instruction_text('moves-owner-and-configured-ordubashy-the-active-projects-tasks')))
        return super().register(registry)

    def source(self, ctx, args, uow):
        if args["source_project_id"] is not None:
            return super().source(ctx, args, uow)
        current = self.application.current_context(ctx, uow)
        access.role(current, uow)
        current = task_context(current, {"scope": "global"}, uow)
        return self.decide(current, uow, None, self.SOURCE_OPERATIONS), current

    def targets(self, ctx, args, uow):
        selected, current = self.source(ctx, args, uow)
        source = args["source_project_id"]
        rows = uow.connection.execute("SELECT id, name, slug FROM projects WHERE archived_at IS NULL ORDER BY name, id").fetchall()
        found = []
        for row in rows:
            if row["id"] == source or not access.project_participant(current, row["id"], uow):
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
        for root in inspection.relocation.roots:
            row = uow.repository("tasks", project_id=source).get(root)
            builder.expect(ref("tasks", root, source, "global" if source is None else None), row)


__all__ = ["COUNTS", "MOVE", "OPERATIONS", "PREVIEW", "TARGETS", "TaskMoves", "VISIBILITY"]
