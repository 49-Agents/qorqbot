"""The per-scenario metrics: what the run cost in tool calls, failures and context, per accounted-for request.

A request counts as accounted when its ``Required`` entry is satisfied at the end, measured from the trace's records
with the same ``Required.satisfied`` the SILENT_LOSS check uses; there is no hand-set number. ``measure`` returns a
plain dict. ``as_json`` writes the whole run's metrics as JSON, ``as_markdown`` the same numbers as a markdown table,
so a report can paste one and a dashboard the other.
"""
import json

# The columns of the markdown table, in order: the scenario's key and status, then the metric and its ratios.
COLUMNS = ("scenario", "status", "tool calls", "failed calls", "context bytes", "accounted requests",
           "calls/request", "failures/request", "bytes/request")


def accounted(scenario, trace):
    """The measured accounted requests: the scenario's required entries satisfied at the end of the run."""
    records = trace.records or {}
    return sum(1 for item in scenario.required if item.satisfied(records))


def measure(scenario, trace, outcome):
    """One scenario's metrics: the counts, the context bytes, the accounted-for requests and the per-request ratios."""
    calls = [step for step in trace.steps if step.get("status") not in ("unresolved", "offline")]
    failed = [step for step in calls if step.get("status") == "error"]
    outputs = sum(int(step.get("bytes") or 0) for step in trace.steps)
    context = int(trace.tool_schemas_bytes) + int(trace.instructions_bytes) + outputs
    requests = accounted(scenario, trace)
    return {"scenario": scenario.key, "title": scenario.title, "status": outcome.short(),
            "reasons": [str(failure) for failure in outcome.failures],
            "role": scenario.role, "tool_calls": len(calls), "failed_calls": len(failed),
            "tool_schemas_bytes": int(trace.tool_schemas_bytes), "instructions_bytes": int(trace.instructions_bytes),
            "output_bytes": outputs, "context_bytes": context, "accounted_requests": requests,
            "calls_per_request": round(len(calls) / max(1, requests), 2),
            "failures_per_request": round(len(failed) / max(1, requests), 2),
            "bytes_per_request": round(context / max(1, requests), 1),
            "visible_tools": len(trace.tool_schemas)}


def totals(rows):
    """The run's totals and its overall ratios, the per-request columns computed from the summed counts."""
    requests = sum(row["accounted_requests"] for row in rows)
    calls = sum(row["tool_calls"] for row in rows)
    failed = sum(row["failed_calls"] for row in rows)
    context = sum(row["context_bytes"] for row in rows)
    return {"scenarios": len(rows), "tool_calls": calls, "failed_calls": failed, "context_bytes": context,
            "accounted_requests": requests, "calls_per_request": round(calls / max(1, requests), 2),
            "failures_per_request": round(failed / max(1, requests), 2),
            "bytes_per_request": round(context / max(1, requests), 1)}


def as_json(rows):
    """The run's metrics as a JSON document, one object per scenario and a totals object."""
    return json.dumps({"scenarios": rows, "totals": totals(rows)}, indent=2) + "\n"


def _cell(value):
    return "—" if value is None else str(value)


def as_markdown(rows):
    """The run's metrics as a markdown table: one row per scenario and a totals row."""
    lines = ["| " + " | ".join(COLUMNS) + " |", "|" + "|".join("---" for _ in COLUMNS) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(_cell(value) for value in (
            row["scenario"], row["status"], row["tool_calls"], row["failed_calls"], row["context_bytes"],
            row["accounted_requests"], row["calls_per_request"], row["failures_per_request"],
            row["bytes_per_request"])) + " |")
    whole = totals(rows)
    lines.append("| " + " | ".join(_cell(value) for value in (
        "**total**", "", whole["tool_calls"], whole["failed_calls"], whole["context_bytes"],
        whole["accounted_requests"], whole["calls_per_request"], whole["failures_per_request"],
        whole["bytes_per_request"])) + " |")
    return "\n".join(lines) + "\n"
