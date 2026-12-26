from __future__ import annotations

from ..queue.queue import blocked_inputs, require

_TABLES = ("context_inputs", "context_filings", "context_completions")
_STATES = ("queued", "processing", "blocked", "discard_requested")


def context_queue_summary(connection, project_id) -> dict:
    present = {row[0] for row in connection.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN {_TABLES}")}
    require(present == set(_TABLES), "The Context queue is not composed on this installation: missing "
            + ", ".join(name for name in _TABLES if name not in present), "operation_unavailable")
    counts = dict(connection.execute(
        f"SELECT state, COUNT(*) FROM context_inputs WHERE project_id IS ? AND state IN {_STATES} GROUP BY state",
        (project_id,)).fetchall())
    completions = dict(connection.execute(
        "SELECT COALESCE(c.state, 'pending'), COUNT(*) FROM context_filings f JOIN context_inputs i ON i.id = f.input_id "
        "LEFT JOIN context_completions c ON c.filing_id = f.id WHERE i.project_id IS ? AND i.state = 'published' GROUP BY 1",
        (project_id,)).fetchall())
    return {**{state: counts.get(state, 0) for state in _STATES},
            "publication_pending_completion": completions.get("pending", 0),
            "completion_conflict": completions.get("conflict", 0), **blocked_inputs(connection, project_id)}
