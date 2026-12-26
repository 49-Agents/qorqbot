from datetime import datetime, timezone

from qorqut_operations.application.catalog import CatalogContribution

UNSCHEDULABLE = {"unavailable": "Imported scheduler progress has not been supplied",
                 "recovery_required": "An unfinished legacy routine needs an owner disposition"}


class RoutineOperations:
    """The definition record of a routine. Its tools are the ``schedules_*`` operations, so nothing is contributed here."""

    def __init__(self, programs, authority, *, clock=None):
        self.programs, self.authority, self.clock = programs, authority, clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def scope(ctx, args):
        """The project id and the namespace of a routine."""
        return (None, "global") if args.get("scope") == "global" else (ctx.project_id, ctx.project_id)

    def row(self, ctx, args, uow):
        project_id, namespace = self.scope(ctx, args)
        return uow.repository("routines", project_id=project_id).get({"namespace": namespace, "id": args["routine_id"]}, required=True)

    def dto(self, row):
        program = self.programs.get(row["job_kind"])
        missing = program["unavailable_reason"] if program else "Program is not registered"
        blocked = UNSCHEDULABLE.get(row["metadata_json"].get("legacy_progress"))
        available = bool(program and not missing)
        return {**row, "available": available, "unavailable_reason": missing,
                "scheduling_available": available and not blocked, "scheduling_unavailable_reason": blocked,
                "program": row["job_kind"], "arguments": row["arguments_json"]}

    def contribution(self) -> CatalogContribution:
        return CatalogContribution("routines")
