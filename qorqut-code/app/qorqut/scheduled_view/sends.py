"""Adapter for approved messages and emails that wait for their send time: the queued job behind an applied Signoff that is not
due yet and has never run. The Signoff is where the owner sends it now or cancels it."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .common import make_item, parse_utc, principal_name, principal_ref, stamp_utc, table_exists


def read_sends(connection, *, now: datetime, principals: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    if not (table_exists(connection, "signoffs") and table_exists(connection, "jobs")):
        return []
    items = []
    for row in connection.execute(
            "SELECT s.id, s.proposer_principal_id, json_extract(s.preview_json,'$.title') AS title, "
            "json_extract(s.decision_json,'$.by') AS approved_by, j.next_retry_at FROM jobs j "
            "JOIN signoffs s ON s.state='applied' AND json_extract(s.apply_result_json,'$.data.job_id')=j.id "
            "WHERE j.state='queued' AND j.attempts=0 AND j.next_retry_at IS NOT NULL").fetchall():
        at = parse_utc(row["next_retry_at"])
        if at is None or at <= now:
            continue
        items.append(make_item(
            id=row["id"], kind="send", name=row["title"], who=[principal_ref(principals, row["proposer_principal_id"])],
            scope="global", project=None, when_words="Once", when_raw={"kind": "once", "at": stamp_utc(at)}, timezone=None,
            next_at=stamp_utc(at), next_times=[stamp_utc(at)], status="active",
            created_by=principal_name(principals, row["proposer_principal_id"]), created_by_id=row["proposer_principal_id"],
            approved_by=principal_name(principals, row["approved_by"])))
    return items
