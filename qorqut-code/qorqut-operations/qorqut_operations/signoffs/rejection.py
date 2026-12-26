"""What the coordinator decides about a proposal in the owner's place: it may reject one, and approve a platform action that the host
allows. It never answers for the owner."""

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.application.registry import OperationDescriptor
from qorqut_operations.contracts import plain
from qorqut_operations.conversations import SUMMARY
from qorqut_operations.errors import require
from qorqut_operations.storage.receipts import ApplyReceipts
from .lookup import LOCATED
from .ports import PLATFORM_UNAVAILABLE
from .prefix import SIGNOFF_ID, complete_signoff_id
from .sources import COMMON, SCOPE, in_scope

REVISION = {"type": "integer", "minimum": 1}
# A decision names exactly what was read.
BINDING = {"signoff_id": SIGNOFF_ID, "proposal_revision": REVISION, "payload_hash": {"type": "string", "minLength": 1, "maxLength": 200},
           "expected_status_revision": REVISION}


class Rejection:
    _operation, _title, _action = "signoffs_reject", "Reject signoff", "reject"

    def __init__(self, service):
        self.service = service

    def descriptors(self):
        return (OperationDescriptor(
            self._operation, schema({**SCOPE, **BINDING, "feedback": {"type": "string", "maxLength": 8000}, "summary": SUMMARY}, BINDING), **COMMON,
            description=f"{instruction_text('rejection-ordubashy-only-reject-a-pending-action-signoff-with')} An approved message with "
            f"held_until has not gone out yet: this cancels it. {LOCATED}", locate_scope=self.service.lookup,
            complete_references=complete_signoff_id(self._operation), prepare=self.prepare, apply=self.apply),)

    def context(self, ctx, args, uow):
        ctx = self.service._context(in_scope(ctx, args), uow)
        require(self.service.inputs.is_ordubashy(ctx, uow), "Delegated review requires active Ordubashy authority", "forbidden")
        return ctx

    def target(self, ctx, args, uow):
        """The row, which still waits as it was read. An approved message that is not sent yet also waits."""
        service, row = self.service, self.service._row(ctx, args["signoff_id"], uow)
        require(row["legacy_evidence_json"] is None, "Historical signoffs cannot receive new decisions", "historical_record")
        require(row["category"] != "input_request", "Input requests require an owner answer", "invalid_transition")
        undecided = row["state"] == "pending" and not row["decision_json"] or service.held_job(row, uow) is not None
        require(undecided and not row["superseded_by_id"] and row["status_revision"] == args["expected_status_revision"]
                and service._binding_matches(row, args["proposal_revision"], args["payload_hash"]),
                "Signoff changed; read it again before deciding", "revision_conflict")
        return row

    def _ready(self, row, uow):
        """A further check of a decision that is only prepared."""

    def prepare(self, ctx, args, options, uow):
        ctx = self.context(ctx, args, uow)
        row = self.target(ctx, args, uow)
        self._ready(row, uow)
        builder = PlanBuilder(ctx, self._operation, args, self._title)
        builder.record("signoffs", row["id"], row, {}, action=self._action)
        return builder.build()

    def apply(self, ctx, plan, uow):
        args = plain(plan.arguments)
        ctx = self.context(ctx, args, uow)
        return {"signoff": self.service._dto(self._decide(ctx, self.target(ctx, args, uow), args, uow), uow, ctx=ctx)}

    def _decide(self, ctx, row, args, uow):
        service, feedback = self.service, args.get("feedback", "").strip() or None
        if (held := service.held_job(row, uow)) is not None:
            service.cancel_held(row, held, feedback, uow)
            return service._row(ctx, row["id"], uow)
        message_id = service.notes.decision_message(ctx, row, feedback, uow, rejecting=True, summary=args.get("summary"))
        return service._update(row, {"state": "rejected", "decision_json": {
            "kind": "reject", "by": ctx.principal_id, "at": service.clock(), "message_id": message_id}}, uow)


class PlatformApproval(Rejection):
    """The host registers a subclass for each approval that it delegates, with the operation, its texts and the ``allowed`` pairs of
    plugin id and tool."""

    operation: str
    title: str
    description: str
    allowed: frozenset
    _operation, _title = property(lambda self: self.operation), property(lambda self: self.title)
    _action = "approve"

    def descriptors(self):
        return (OperationDescriptor(self.operation, schema(BINDING, BINDING), supports_signoff=False, description=self.description,
                                    complete_references=complete_signoff_id(self.operation), prepare=self.prepare, apply=self.apply),)

    def target(self, ctx, args, uow):
        row = super().target(ctx, args, uow)
        require(row["review_project_id"] is not None and row["category"] == "platform_action",
                "Delegated approval requires an eligible project platform action", "forbidden")
        submission = self.service.ports.require("platform", PLATFORM_UNAVAILABLE).view(row, uow)["submission"]
        require((submission["plugin_id"], submission["tool"]) in self.allowed and row["proposer_agent_id"]
                and row["proposer_agent_id"] != ctx.principal_id,
                "Ordubashy may approve only another agent’s eligible platform action", "forbidden")
        return row

    def _ready(self, row, uow):
        self.service._validate(row, uow)

    def _decide(self, ctx, row, args, uow):
        service = self.service
        _, proposal = service._validate(row, uow)
        ApplyReceipts(uow).create(proposal, receipt_id=row["id"], signoff_id=row["id"])
        row = service._update(row, {"state": "approved", "error_json": None, "decision_json": {
            "kind": "approve", "by": ctx.principal_id, "at": service.clock(), "feedback": None}}, uow)
        service._wake.set()
        return row
