def is_compaction(record):
    """Claude summaries and boundaries and Codex compaction records; never inferred from prose."""
    if not isinstance(record, dict):
        return False
    kind, payload = record.get("type"), record.get("payload")
    if record.get("isCompactSummary") or kind in {"summary", "compacted"} or (
            kind == "system" and record.get("subtype") == "compact_boundary"):
        return True
    if kind != "event_msg" or not isinstance(payload, dict):
        return False
    if payload.get("isCompactSummary") or payload.get("type") == "context_compacted":
        return True
    item = payload.get("item")
    if payload.get("type") not in {"item_started", "item_completed"} or not isinstance(item, dict):
        return False
    return item.get("type") == "ContextCompaction" or bool(item.get("isCompactSummary"))
