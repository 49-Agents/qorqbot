"""The program side of a routine: its definition record view. Checks, targets and run creation moved to ``schedules.scripts``
(the script service) and ``routines.runs``; no executable argv input."""

from datetime import datetime, timezone

from qorqut_operations.application.catalog import CatalogContribution

def namespace(ctx, args):
    return "global" if args.get("scope") == "global" else "project:" + (ctx.project_id or "")


class RoutineOperations:
    """Construction is inert and needs no application. The ``routines_*`` tools are gone (``schedules_*`` carry them); what stays is the
    program side of a routine: its definition record view."""

    def __init__(self, programs, authority, *, clock=None):
        self.programs, self.authority = programs, authority
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def scope(ctx, args):
        return (None, "global") if args.get("scope") == "global" else (ctx.project_id, ctx.project_id)

    def row(self, ctx, args, uow):
        project, ns = self.scope(ctx, args)
        return uow.repository("routines", project_id=project).get({"namespace": ns, "id": args["routine_id"]}, required=True)

    def dto(self, row):
        program = self.programs.get(row["job_kind"])
        progress = row["metadata_json"].get("legacy_progress")
        reason = {"unavailable": "Imported scheduler progress has not been supplied",
                  "recovery_required": "An unfinished legacy routine needs an owner disposition"}.get(progress)
        return {**row, "available": bool(program and not program["unavailable_reason"]),
                "unavailable_reason": program["unavailable_reason"] if program else "Program is not registered",
                "scheduling_available": bool(program and not program["unavailable_reason"] and not reason),
                "scheduling_unavailable_reason": reason,
                "program": row["job_kind"], "arguments": row["arguments_json"]}

    def contribution(self) -> CatalogContribution:
        """The ``routines_*`` tools are gone (``schedules_*`` carry them, kind ``script``): nothing is contributed to the catalog."""
        return CatalogContribution("routines", (), ())
