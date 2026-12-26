from __future__ import annotations

from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.background.programs import Program, ProgramPending, ProgramResult

from ..queue.queue import require
from .outcomes import discard_reason, find_filing, find_receipt
from .schema import PROGRAMS

FILE, INSTRUCT = PROGRAMS
RECEIPT = "context_filing_receipt"


class FilingPrograms:
    def run(self, control, args):
        job = control.job
        with control.service.database.read() as uow:
            bound = find_filing(uow, "id", args["filing_id"])
            require(bound and (bound["job_id"], bound["program_id"], bound["project_id"])
                    == (job["id"], job["kind"], job["project_id"]),
                    "This job is not the registered job of that Context filing", "forbidden")
            stored = find_receipt(uow, "filing_id", bound["id"])
        control.check()
        if stored is None:
            return ProgramPending(retry_after=15)
        published = stored["outcome"] == "published"
        return ProgramResult(
            outputs=({"operation": RECEIPT, "arguments": {"receipt_id": stored["id"]}},),
            data={"filed": published, "filing_id": bound["id"], "source_revision": bound["source_revision"],
                  "context_event_id": stored["context_event_id"], "published_commit": stored["published_commit"],
                  "document_id": bound["source_id"] if bound["source_kind"] == "document" else None},
            completion_error=None if published else {
                "code": "context_discarded", "message":
                f"The Context input was discarded: {discard_reason(stored['reason_json'], 'context')}"[:500],
                "retryable": False})

    def register(self, programs):
        for name, version, resources in ((FILE, 2, ("documents", "managed_document_files")), (INSTRUCT, 1, ())):
            programs.register(Program(
                name, version, schema({"filing_id": UUID}, ["filing_id"]), self.run, {RECEIPT: "allow"}, (RECEIPT,),
                (*resources, "context_completions"), scope_kinds=("project", "global"),
                global_capabilities=("read_global_context",), background_queue="context"))
        return programs
