from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_context.integration.usage.costs import context_charges
from qorqut_context.integration.usage.coverage import incomplete
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import schema, utc_clock

from .project_progress import require_owner

ZERO = Decimal(0)
# Jobs that never call a model themselves: the usage ledger holds their charges. Only the exact frozen definition is left out.
_COMPLETION = " OR ".join(
    f"(j.kind='{kind}' AND json_extract(j.definition_ref_json,'$.id')=j.kind AND json_type(j.definition_ref_json,'$.version')='integer' "
    f"AND json_extract(j.definition_ref_json,'$.version')={version} "
    "AND json_extract(j.definition_ref_json,'$.outputs')='[\"context_filing_receipt\"]')"
    for kind, version in (("context.file", 2), ("context.instruct", 1)))
JOB_CALLS = ("SELECT j.kind, j.created_at, j.updated_at, json_extract(c.value,'$.usd') AS usd, json_extract(c.value,'$.at') AS at "
             "FROM jobs j, json_each(j.result_json,'$.calls') c WHERE instr(j.result_json,'\"calls\"')>0 "
             "AND json_type(j.result_json,'$.calls')='array' AND c.type='object' "
             f"AND NOT COALESCE({_COMPLETION}, 0)")


def moment(value):
    """An aware UTC datetime; a text without an offset is UTC, and anything unreadable is None."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed and (parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))


def amount(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:  # None and booleans end here too.
        return ZERO
    return number if number.is_finite() and number >= 0 else ZERO


def usd(value):
    return str(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def costs_overview(connection, today):
    month_start = today.replace(day=1)

    def spent(entries):
        """``month_usd`` and ``total_usd`` of ``(day, amount)`` pairs."""
        return {"month_usd": usd(sum((value for day, value in entries if day >= month_start), ZERO)),
                "total_usd": usd(sum((value for _, value in entries), ZERO))}

    charges = error = None
    try:
        charges = context_charges(connection, today)
    except Exception as failure:  # An unreadable usage ledger must not hide the other source, nor count as zero.
        error = {"code": "context_usage_unavailable",
                 "message": f"The Context usage ledger could not be read ({type(failure).__name__})"}
    observed = list(charges.daily.items()) if charges is not None else []

    calls = {}  # program -> [(moment, its stored text, amount)]
    for row in connection.execute(JOB_CALLS):
        at, text = next(((at, text) for text in (row["at"], row["updated_at"], row["created_at"]) if (at := moment(text))), (None, None))
        if at and at.date() <= today:
            calls.setdefault(row["kind"], []).append((at, text, amount(row["usd"])))
    days = {kind: [(at.date(), value) for at, _, value in made] for kind, made in calls.items()}
    estimated = [entry for entries in days.values() for entry in entries]

    # An amount needs an observed charge: a period without one is null, never zero.
    filing = {"key": "filing", "label": "Context filing", **spent(observed),
              "basis": "unavailable" if charges is None else "observed" if observed else "none", "known_subtotal": True,
              **{name: getattr(charges, name, None) for name in ("unknown_calls", "unfinished_calls", "coverage")}}
    if not observed:
        filing["total_usd"] = None
    if not any(day >= month_start for day, _ in observed):
        filing["month_usd"] = None
    sources = [filing, {"key": "background_ai", "label": "Background AI", **spent(estimated), "basis": "estimate"}]
    partial = (charges is None or filing["month_usd"] is None or filing["total_usd"] is None or charges.unknown_calls
               or charges.unfinished_calls or incomplete(charges.coverage))

    spend, series, total = {}, [], ZERO
    for day, value in observed + estimated:
        spend[day] = spend.get(day, ZERO) + value
    day = min(spend, default=today + timedelta(days=1))
    while day <= today:
        total += spend.get(day, ZERO)
        series.append({"date": day.isoformat(), "spend_usd": usd(total)})
        day += timedelta(days=1)
    return {
        "currency": "USD", "as_of": today.isoformat(), "month_start": month_start.isoformat(), "sources": sources,
        # Sums of the rounded amounts shown, so that the table adds up.
        "total": {**{name: usd(sum(Decimal(source[name] or 0) for source in sources)) for name in ("month_usd", "total_usd")},
                  "known_subtotal": True, "incomplete_sources": ["filing"] if partial else []},
        "background_ai": [
            {"program": kind, "calls": len(made), **spent(days[kind]), "last_at": max(made, key=lambda call: call[0])[1]}
            for kind, made in sorted(calls.items(), key=lambda pair: (-sum(call[2] for call in pair[1]), pair[0]))],
        "series": series, "context_usage_error": error}


class CostOperations:
    def __init__(self, *, clock=utc_clock):
        self.clock = clock

    def register(self, registry):
        registry.register(OperationDescriptor(
            "costs_overview", schema(), effect_kind="read", supports_signoff=False, scope_kinds=frozenset({"global"}),
            global_capability="read_global_context", owner_only=True, exposure={"dashboard"}, read=self.read,
            description=instruction_text("costs-owner-view-global-usd-spend-by-source-observed")))
        return self

    def read(self, ctx, args, opts, uow):
        require_owner(ctx, uow, "Only the installation owner may read Global costs")
        now = self.clock()
        now = datetime.fromisoformat(now.replace("Z", "+00:00")) if isinstance(now, str) else now
        return costs_overview(uow.connection, now.astimezone(timezone.utc).date())
