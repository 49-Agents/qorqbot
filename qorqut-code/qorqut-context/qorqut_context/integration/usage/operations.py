import sqlite3

from qorqut_agentic.behavior.tool_help import text
from qorqut_context.integration import usage as context_usage
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import IDENTITY, schema
from qorqut_operations.contracts import DomainError

FORMAT = "qorqut-context-usage-v1"
OPERATION = "context_filing_costs"
_DAY = {"type": "string", "format": "date"}
_OPTIONS = {"input_id": IDENTITY, "start_date": _DAY, "end_date": _DAY,
            "limit": {"type": "integer", "minimum": 1, "maximum": context_usage.MAX_PAGE},
            "cursor": {"type": "string", "maxLength": 1024}}


class ContextUsageOperations:
    def register(self, registry):
        registry.register(OperationDescriptor(
            OPERATION, schema(_OPTIONS), effect_kind="read", supports_signoff=False, exposure={"dashboard", "worker"},
            owner_only=True, description=text("operations-owner-view-recorded-context-model-call-usage-across"),
            scope_kinds=frozenset({"global"}), global_capability="read_global_context",
            resolve_namespace=lambda _context, _arguments: "global", read=self.read))
        return self

    def read(self, ctx, args, options, uow):
        if ctx.principal_kind != "human":
            raise DomainError("forbidden", "Context usage is an owner view")
        owner = uow.connection.execute("SELECT owner_principal_id FROM installation WHERE id='service'").fetchone()
        if not owner or owner[0] != ctx.principal_id:
            raise DomainError("forbidden", "Only the installation owner may read Context usage")
        input_id = args.get("input_id")
        try:
            if input_id is not None and not uow.connection.execute(
                    "SELECT 1 FROM context_inputs WHERE id=?", (input_id,)).fetchone():
                raise DomainError("not_found", "Context input does not exist")
            page = context_usage.list_calls(uow, **{name: args[name] for name in _OPTIONS if name in args})
            coverage = context_usage.collection_coverage(uow.connection, input_id)
        except sqlite3.OperationalError as error:
            raise DomainError("operation_unavailable", "The Context usage ledger is not installed on this installation") from error
        return {"format": FORMAT, "currency": "USD", **page.as_dict(), "coverage": coverage, "usage_totals_final": False,
                "cost_is_known_subtotal": True}
