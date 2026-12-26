"""Adapter for message schedules (``schedules`` with ``action_kind='message'``) and their deliveries.

Timing, status, counts, approval and name live in the engine's ``schedules`` row; the message and recipients live in the
slim ``broadcasts`` payload table, joined through ``action_ref_json.broadcast_id``. Deliveries come from
``broadcast_deliveries`` (before and after the migration); a firing the engine did not claim comes from ``schedule_firings``.
A message schedule that ran out is ``paused`` with ``paused_reason='finished'`` and is shown as ended.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from qorqut.schedules.timing import interval_period
from qorqut_operations.background.schedule import RoutineError

from .common import (
    HISTORY_LIMIT,
    add_unclaimed,
    json_dict,
    json_loads_safe,
    last_firing,
    make_history,
    make_item,
    parse_utc,
    principal_name,
    principal_ref,
    project_ref,
    restamp,
    scope_of,
    stamp_utc,
    table_exists,
    unclaimed_firings,
)
from .workflows import _describe_when, _resolve_approval, _workflow_next_times

_FINISHED = "finished"


def _display_status(row) -> tuple[str, str | None]:
    """The tab's (status, status_reason) for a message schedule row."""
    status, reason = row["status"], row["paused_reason"]
    if status == "paused" and reason == _FINISHED:
        return "ended", "completed"
    if status == "paused":
        return "paused", reason
    return status, None


def _delivery_groups(connection) -> dict[str, dict[str, Any]]:
    """Latest occurrence per broadcast, as a last-firing summary."""
    if not table_exists(connection, "broadcast_deliveries"):
        return {}
    rows = connection.execute(
        "SELECT broadcast_id, occurrence, state, detail, created_at, finished_at "
        "FROM broadcast_deliveries ORDER BY created_at DESC, broadcast_id, occurrence DESC"
    ).fetchall()
    grouped: dict[str, tuple[int, list[dict[str, Any]]]] = {}
    for row in rows:
        bid = row["broadcast_id"]
        existing = grouped.get(bid)
        if existing is None:
            grouped[bid] = (row["occurrence"], [dict(row)])
        elif existing[0] == row["occurrence"]:
            existing[1].append(dict(row))
    latest: dict[str, dict[str, Any]] = {}
    for bid, (occ, deliveries) in grouped.items():
        states = {d["state"] for d in deliveries}
        outcome = deliveries[0]["state"] if len(states) == 1 else "mixed"
        timestamps = [parse_utc(d["finished_at"] or d["created_at"]) for d in deliveries]
        timestamps = [t for t in timestamps if t is not None]
        latest[bid] = last_firing(stamp_utc(max(timestamps)) if timestamps else None, outcome,
                                  f"Occurrence {occ} ({len(deliveries)} recipient{'s' if len(deliveries) != 1 else ''})")
    return latest


def _last_firings(connection, bid_by_schedule: dict[str, str], unclaimed) -> dict[str, dict[str, Any]]:
    """Latest delivery or unclaimed firing per schedule id, whichever is newer."""
    by_broadcast = _delivery_groups(connection)
    latest: dict[str, dict[str, Any]] = {}
    for schedule_id, bid in bid_by_schedule.items():
        if bid in by_broadcast:
            latest[schedule_id] = by_broadcast[bid]
    return add_unclaimed(latest, unclaimed)


def read_broadcasts(
    connection,
    *,
    now: datetime,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (schedule_items, history_items) for message schedules, their deliveries and failed firings."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    names_by_broadcast: dict[str, str] = {}
    schedule_by_broadcast: dict[str, str] = {}
    unclaimed = unclaimed_firings(connection, "s.action_kind = 'message' AND json_extract(s.action_ref_json, '$.reminder_id') IS NULL")

    if table_exists(connection, "schedules"):
        has_payload = table_exists(connection, "broadcasts")
        payload_columns = "b.message AS message, b.recipients_json AS recipients_json, b.delivery AS delivery" if has_payload else (
            "NULL AS message, NULL AS recipients_json, NULL AS delivery")
        join = "LEFT JOIN broadcasts b ON b.id = json_extract(s.action_ref_json, '$.broadcast_id') " if has_payload else ""
        rows = connection.execute(
            "SELECT s.id, s.scope, s.project_id, s.name, s.created_by, s.updated_at, s.when_json, s.occurrence_count, "
            "s.next_at, s.last_slot, s.action_ref_json, s.status, s.paused_reason, s.paused_by, s.approval_json, "
            f"{payload_columns} FROM schedules s {join}WHERE s.action_kind='message' "
            "AND json_extract(s.action_ref_json, '$.reminder_id') IS NULL ORDER BY s.created_at, s.id"
        ).fetchall()
        bid_by_schedule: dict[str, str] = {}
        for row in rows:
            bid_by_schedule[row["id"]] = str(json_dict(row["action_ref_json"]).get("broadcast_id") or row["id"])
        firings = _last_firings(connection, bid_by_schedule, unclaimed)
        for row in rows:
            bid = bid_by_schedule[row["id"]]
            display_name = row["name"] or bid
            names_by_broadcast[bid] = display_name
            schedule_by_broadcast[bid] = row["id"]
            when = json_dict(row["when_json"])
            recipients_raw = json_loads_safe(row["recipients_json"], [])
            who = []
            for rec in recipients_raw if isinstance(recipients_raw, list) else []:
                if isinstance(rec, dict) and rec.get("agent_id"):
                    ref = principal_ref(principals, rec["agent_id"])
                    if ref:
                        who.append(ref)
            status, status_reason = _display_status(row)
            tz_name = when.get("timezone")
            raw = {**when, "delivery": row["delivery"], "occurrence_count": row["occurrence_count"], "next_at": row["next_at"]}
            if when.get("kind") == "interval":
                try:
                    raw["every_seconds"] = int(interval_period(when).total_seconds())
                except RoutineError:
                    pass
            items.append(
                make_item(
                    id=row["id"],
                    kind="broadcast",
                    name=display_name,
                    text=row["message"] if row["message"] is not None else display_name,
                    who=who,
                    scope=scope_of(row),
                    project=project_ref(projects, row["project_id"]),
                    when_words=_describe_when(when),
                    when_raw=raw,
                    timezone=tz_name,
                    next_times=_workflow_next_times(row, when, now, tz_name or "UTC") if status != "ended" else [],
                    status=status,
                    status_reason=status_reason,
                    created_by=principal_name(principals, row["created_by"]),
                    created_by_id=row["created_by"],
                    approval=_resolve_approval(connection, row["approval_json"], principals)[1],
                    last_firing=firings.get(row["id"]),
                    ended_at=restamp(row["updated_at"]) if status == "ended" else None,
                )
            )

    if table_exists(connection, "broadcast_deliveries"):
        rows = connection.execute(
            "SELECT broadcast_id, occurrence, recipient_id, project_id, state, payload_json, "
            "detail, created_at, finished_at FROM broadcast_deliveries "
            "ORDER BY created_at DESC, broadcast_id, occurrence DESC LIMIT ?",
            (HISTORY_LIMIT * 4,),
        ).fetchall()
        grouped: list[tuple[tuple[str, int], list[dict[str, Any]]]] = []
        index: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for row in rows:
            key = (row["broadcast_id"], row["occurrence"])
            if key not in index:
                if len(grouped) >= HISTORY_LIMIT:
                    continue
                bucket: list[dict[str, Any]] = []
                index[key] = bucket
                grouped.append((key, bucket))
            index[key].append(dict(row))
        for (bid, occ), deliveries in grouped:
            payload = json_loads_safe(deliveries[0]["payload_json"], {})
            who = []
            seen_ids = set()
            for d in deliveries:
                rid = d["recipient_id"]
                if rid and rid not in seen_ids:
                    seen_ids.add(rid)
                    ref = principal_ref(principals, rid)
                    if ref:
                        who.append(ref)
            states = {d["state"] for d in deliveries}
            outcome = deliveries[0]["state"] if len(states) == 1 else "mixed"
            timestamps = [parse_utc(d["finished_at"] or d["created_at"]) for d in deliveries]
            timestamps = [t for t in timestamps if t is not None]
            fired_dt = max(timestamps) if timestamps else parse_utc(deliveries[0]["created_at"])
            scope_proj_id = payload.get("scope_project_id") if isinstance(payload, dict) else deliveries[0]["project_id"]
            proj = project_ref(projects, scope_proj_id)
            slot = payload.get("scheduled_at") if isinstance(payload, dict) else None
            summary_parts = [f"Occurrence {occ} ({len(deliveries)} recipient{'s' if len(deliveries) != 1 else ''})"]
            details = [d["detail"] for d in deliveries if d.get("detail")]
            if details:
                summary_parts.append(details[0])
            history.append(
                make_history(
                    id=f"{bid}:{occ}",
                    kind="broadcast",
                    schedule_id=schedule_by_broadcast.get(bid, bid),
                    name=names_by_broadcast.get(bid) or bid,
                    who=who,
                    scope="project" if scope_proj_id else "global",
                    project=proj,
                    fired_at=stamp_utc(fired_dt) or deliveries[0]["created_at"],
                    slot=restamp(slot),
                    outcome=outcome,
                    summary=" · ".join(summary_parts),
                )
            )

    for row in unclaimed[:HISTORY_LIMIT]:
        history.append(
            make_history(
                id=row["id"],
                kind="broadcast",
                schedule_id=row["schedule_id"],
                name=row["schedule_name"] or row["schedule_id"],
                who=[],
                scope=scope_of(row),
                project=project_ref(projects, row["project_id"]),
                fired_at=restamp(row["fired_at"]) or row["fired_at"],
                slot=restamp(row["slot"]),
                outcome=row["claim_outcome"],
                summary=row["detail"],
            )
        )

    return items, history
