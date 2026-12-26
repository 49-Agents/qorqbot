from __future__ import annotations


def collection_coverage(connection, input_id: str | None = None) -> dict:
    """Counts every event a queue attempt reserved, for one input or the installation, by its last recorded scan."""
    scope = "" if input_id is None else " AND input_id = :input"
    unattempted = "" if input_id is None else "i.id = :input AND "
    row = connection.execute(f"""
SELECT COUNT(*) AS reserved_events,
       COALESCE(SUM(s.status = 'ready'), 0) AS ready_events,
       COALESCE(SUM(s.status = 'partial'), 0) AS partial_events,
       COALESCE(SUM(s.status = 'unavailable'), 0) AS unavailable_events,
       COALESCE(SUM(s.status IS NULL), 0) AS unscanned_events,
       COALESCE(SUM(s.status = 'ready' AND NOT EXISTS (
           SELECT 1 FROM context_usage_calls c WHERE c.input_id = p.input_id AND c.context_event_id = p.context_event_id)), 0)
           AS ready_events_without_calls,
       (SELECT COUNT(*) FROM context_inputs i WHERE {unattempted}NOT EXISTS (
           SELECT 1 FROM context_input_attempts a WHERE a.input_id = i.id AND a.context_event_id IS NOT NULL))
           AS unattempted_inputs,
       MAX(s.checked_at) AS last_checked_at
FROM (SELECT DISTINCT input_id, context_event_id FROM context_input_attempts WHERE context_event_id IS NOT NULL{scope}) p
LEFT JOIN context_usage_sync s USING (input_id, context_event_id)""", {"input": input_id}).fetchone()
    return {"basis": "all_reserved_events_for_selected_input_or_installation", "input_id": input_id, **dict(row)}


def incomplete(facts: dict) -> bool:
    return any(facts[name] for name in ("partial_events", "unavailable_events", "unscanned_events", "ready_events_without_calls"))
