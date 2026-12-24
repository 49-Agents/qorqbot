"""Adapter for unified session schedules (``schedules`` + ``schedule_firings``) and the sessions they started."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from qorqut.schedules.timing import (
    interval_period,
    next_non_fold_slot,
    parse_instant,
    stamp as timing_stamp,
)
from qorqut_operations.background.schedule import RoutineError

from .common import (
    HISTORY_LIMIT,
    NEXT_TIMES_LIMIT,
    describe_cron,
    describe_interval,
    json_loads_safe,
    make_history,
    make_item,
    parse_utc,
    principal_name,
    principal_ref,
    project_ref,
    stamp_utc,
    table_exists,
)


def _type_ref(agent_type) -> dict[str, Any]:
    """The "who" of a session schedule: the agent type its sessions run as."""
    name = str(agent_type or "general")
    return {"id": name, "name": name, "kind": "agent_type"}


def _brief_line(brief) -> str:
    text = " ".join(str(brief or "").split())
    return text[:120] + ("…" if len(text) > 120 else "")


def _describe_when(when: dict[str, Any]) -> str:
    kind = when.get("kind")
    if kind == "cron":
        return describe_cron(str(when.get("cron") or ""))
    if kind == "interval":
        try:
            seconds = int(interval_period(when).total_seconds())
            return describe_interval(seconds)
        except RoutineError:
            return "Interval"
    if kind == "once":
        return "Once"
    return "Scheduled"


def _workflow_next_times(row, when: dict[str, Any], now: datetime, fallback_tz: str) -> list[str]:
    kind = when.get("kind")
    status = row["status"]
    if status == "ended":
        return []
    if kind == "once":
        raw_at = row["next_at"] or when.get("at")
        if not raw_at:
            return []
        try:
            return [timing_stamp(parse_instant(raw_at))]
        except RoutineError:
            return []
    if status != "active":
        return []

    max_occ = when.get("max_occurrences")
    occ = row["occurrence_count"] or 0
    remaining = max(0, max_occ - occ) if isinstance(max_occ, int) else None
    limit = NEXT_TIMES_LIMIT if remaining is None else min(NEXT_TIMES_LIMIT, remaining)
    if limit <= 0:
        return []

    if kind == "cron":
        cron_expr = str(when.get("cron") or "")
        tz_name = str(when.get("timezone") or fallback_tz or "UTC")
        slots: list[str] = []
        cursor = now
        if row["next_at"]:
            try:
                first_dt = parse_instant(row["next_at"])
                slots.append(timing_stamp(first_dt))
                cursor = max(now, first_dt)
            except RoutineError:
                pass
        while len(slots) < limit:
            try:
                slot = next_non_fold_slot(cron_expr, cursor, tz_name)
            except RoutineError:
                break
            slots.append(timing_stamp(slot))
            cursor = slot
        return slots

    if kind == "interval":
        try:
            period = interval_period(when)
        except RoutineError:
            return []
        current: datetime | None = None
        if row["next_at"]:
            try:
                current = parse_instant(row["next_at"])
            except RoutineError:
                current = None
        if current is None:
            if when.get("at"):
                try:
                    anchor = parse_instant(when["at"])
                except RoutineError:
                    return []
                if anchor > now:
                    current = anchor
                else:
                    steps = int((now - anchor) // period) + 1
                    current = anchor + timedelta(seconds=steps * period.total_seconds())
            else:
                current = now + period
        slots = []
        while len(slots) < limit:
            slots.append(timing_stamp(current))
            current = current + period
        return slots

    return []


def _resolve_approval(
    connection, approval_raw: Any, principals: dict[str, dict[str, Any]]
) -> tuple[str | None, dict[str, Any] | None]:
    if approval_raw is None:
        return None, None
    approval = json_loads_safe(approval_raw, None)
    if not isinstance(approval, dict) or not approval:
        return None, None

    by_id = approval.get("approved_by") or approval.get("by")
    approved_at = approval.get("approved_at")
    signoff_id = approval.get("signoff_id")

    if not by_id and signoff_id and table_exists(connection, "signoffs"):
        sig = connection.execute(
            "SELECT decision_json, applied_at FROM signoffs WHERE id=?", (signoff_id,)
        ).fetchone()
        if sig is not None:
            decision = json_loads_safe(sig["decision_json"], {})
            if isinstance(decision, dict):
                by_id = decision.get("by")
                approved_at = approved_at or decision.get("at")
            approved_at = approved_at or sig["applied_at"]

    approved_by = None
    if isinstance(by_id, str) and by_id:
        approved_by = principal_name(principals, by_id, fallback=by_id)

    info = {
        "signoff_id": signoff_id,
        "approved_at": stamp_utc(parse_utc(approved_at)) if approved_at else None,
        "by": approved_by,
    }
    return approved_by, info


def _last_firings(connection) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}

    if table_exists(connection, "schedule_firings"):
        has_sessions = table_exists(connection, "sessions") and table_exists(connection, "session_updates")
        if has_sessions:
            rows = connection.execute(
                "SELECT f.schedule_id, f.fired_at, f.claim_outcome, f.detail, f.produced_ref_json, "
                "se.state AS run_state, se.ended_at AS run_finished_at, se.started_at AS run_started_at, "
                "se.created_at AS run_queued_at, "
                "(SELECT u.text FROM session_updates u WHERE u.session_id = se.id ORDER BY u.created_at DESC, u.id DESC LIMIT 1) "
                "AS run_summary "
                "FROM schedule_firings f "
                "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' "
                "LEFT JOIN sessions se ON se.id = json_extract(f.produced_ref_json, '$.session_id') "
                "ORDER BY f.fired_at DESC, f.id DESC"
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT f.schedule_id, f.fired_at, f.claim_outcome, f.detail, f.produced_ref_json, "
                "NULL AS run_state, NULL AS run_finished_at, NULL AS run_started_at, "
                "NULL AS run_queued_at, NULL AS run_summary "
                "FROM schedule_firings f "
                "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' "
                "ORDER BY f.fired_at DESC, f.id DESC"
            ).fetchall()
        for row in rows:
            sid = row["schedule_id"]
            if sid in latest:
                continue
            outcome = row["claim_outcome"]
            summary = row["detail"]
            at = parse_utc(row["fired_at"])
            if row["claim_outcome"] == "claimed" and row["run_state"] is not None:
                outcome = f"claimed ({row['run_state']})"
                summary = row["run_summary"] or summary
                at = parse_utc(row["run_finished_at"] or row["run_started_at"] or row["run_queued_at"] or row["fired_at"])
            latest[sid] = {
                "at": stamp_utc(at),
                "outcome": outcome,
                "summary": summary,
                "cost_usd": None,
            }

    if table_exists(connection, "workflow_runs"):
        rows = connection.execute(
            "SELECT id, schedule_id, state, queued_at, started_at, finished_at, result_json "
            "FROM workflow_runs WHERE schedule_id IS NOT NULL ORDER BY queued_at DESC, id DESC"
        ).fetchall()
        for row in rows:
            sid = row["schedule_id"]
            if sid in latest:
                continue
            result = json_loads_safe(row["result_json"], {})
            summary = None
            if isinstance(result, dict):
                summary = result.get("summary") or result.get("reason")
            latest[sid] = {
                "at": stamp_utc(parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])),
                "outcome": row["state"],
                "summary": summary,
                "cost_usd": None,
            }

    return latest


def read_workflows(
    connection,
    *,
    now: datetime,
    operational_tz: str,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (schedule_items, history_items) for unified workflow schedules, firings and pre-migration runs."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    projects = projects or {}
    names_by_id: dict[str, str] = {}

    if table_exists(connection, "schedules"):
        firings = _last_firings(connection)
        rows = connection.execute(
            "SELECT id, revision, scope, project_id, name, created_by, created_at, updated_by, updated_at, "
            "when_json, occurrence_count, next_at, last_slot, action_kind, action_ref_json, "
            "status, paused_reason, paused_by, approval_json "
            "FROM schedules WHERE action_kind='session' ORDER BY created_at, id"
        ).fetchall()
        for row in rows:
            when = json_loads_safe(row["when_json"], {})
            action = json_loads_safe(row["action_ref_json"], {})
            if not isinstance(when, dict):
                when = {}
            if not isinstance(action, dict):
                action = {}
            wf_ref = str(action.get("workflow") or _brief_line(action.get("brief")) or row["name"] or row["id"])
            display_name = row["name"] or wf_ref
            names_by_id[row["id"]] = display_name
            tz_name = when.get("timezone") or operational_tz or "UTC"
            next_times = _workflow_next_times(row, when, now, tz_name)
            who_item = _type_ref(action.get("type"))
            proj = project_ref(projects, row["project_id"])
            approved_by, approval_info = _resolve_approval(connection, row["approval_json"], principals)
            paused_by = principal_name(principals, row["paused_by"]) if row["paused_by"] else None
            updated_by = principal_name(principals, row["updated_by"]) if row["updated_by"] else None
            ended_at = stamp_utc(parse_utc(row["updated_at"])) if row["status"] == "ended" else None

            items.append(
                make_item(
                    id=row["id"],
                    kind="session",
                    name=display_name,
                    text=wf_ref,
                    who=[who_item] if who_item else [],
                    scope=row["scope"] or ("project" if row["project_id"] else "global"),
                    project=proj,
                    when_words=_describe_when(when),
                    when_raw={
                        **when,
                        "workflow_ref": action.get("workflow"),
                        "brief": action.get("brief"),
                        "type": action.get("type") or "general",
                        "model": action.get("model"),
                        "toolkits": action.get("toolkits") or [],
                        "arguments": action.get("arguments") or {},
                        "last_slot": row["last_slot"],
                        "occurrence_count": row["occurrence_count"],
                        "updated_by": updated_by,
                        "paused_by": paused_by,
                    },
                    timezone=tz_name,
                    next_at=next_times[0] if next_times else None,
                    next_times=next_times,
                    status=row["status"],
                    status_reason=row["paused_reason"],
                    created_by=principal_name(principals, row["created_by"]),
                    created_by_id=row["created_by"],
                    approved_by=approved_by,
                    approval=approval_info,
                    last_firing=firings.get(row["id"]),
                    archived_project=bool(proj and proj.get("archived")),
                    ended_at=ended_at,
                )
            )

    if table_exists(connection, "schedule_firings") and table_exists(connection, "schedules"):
        has_sessions = table_exists(connection, "sessions") and table_exists(connection, "session_updates")
        if has_sessions:
            rows = connection.execute(
                "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.skipped_count, "
                "f.produced_ref_json, f.detail, s.name AS schedule_name, s.scope, s.project_id, s.action_ref_json, "
                "se.id AS run_id, se.workflow_ref AS run_workflow_ref, se.title AS run_description, "
                "se.type AS run_type, se.state AS run_state, "
                "(SELECT u.text FROM session_updates u WHERE u.session_id = se.id ORDER BY u.created_at DESC, u.id DESC LIMIT 1) "
                "AS run_summary "
                "FROM schedule_firings f "
                "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' "
                "LEFT JOIN sessions se ON se.id = json_extract(f.produced_ref_json, '$.session_id') "
                "ORDER BY f.fired_at DESC, f.id DESC LIMIT ?",
                (HISTORY_LIMIT,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.skipped_count, "
                "f.produced_ref_json, f.detail, s.name AS schedule_name, s.scope, s.project_id, s.action_ref_json, "
                "NULL AS run_id, NULL AS run_workflow_ref, NULL AS run_description, "
                "NULL AS run_type, NULL AS run_state, NULL AS run_summary "
                "FROM schedule_firings f "
                "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'session' "
                "ORDER BY f.fired_at DESC, f.id DESC LIMIT ?",
                (HISTORY_LIMIT,),
            ).fetchall()

        for row in rows:
            action = json_loads_safe(row["action_ref_json"], {})
            if not isinstance(action, dict):
                action = {}
            who_item = _type_ref(row["run_type"] or action.get("type"))
            proj = project_ref(projects, row["project_id"])
            name = row["schedule_name"] or row["run_workflow_ref"] or action.get("workflow") or row["schedule_id"]
            if row["claim_outcome"] == "claimed" and row["run_state"] is not None:
                outcome = f"claimed ({row['run_state']})"
            else:
                outcome = row["claim_outcome"]
            summary = row["run_summary"] or row["detail"] or (row["run_description"] or None)
            fired_dt = parse_utc(row["fired_at"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="session",
                    schedule_id=row["schedule_id"],
                    name=name,
                    who=[who_item] if who_item else [],
                    scope=row["scope"] or ("project" if row["project_id"] else "global"),
                    project=proj,
                    fired_at=stamp_utc(fired_dt) or row["fired_at"],
                    slot=stamp_utc(parse_utc(row["slot"])),
                    outcome=outcome,
                    summary=summary,
                )
            )

    if table_exists(connection, "workflow_runs"):
        if table_exists(connection, "schedule_firings"):
            rows = connection.execute(
                "SELECT id, workflow_ref, description, agent_id, state, requested_kind, schedule_id, "
                "queued_at, started_at, finished_at, result_json "
                "FROM workflow_runs "
                "WHERE (requested_kind='schedule' OR schedule_id IS NOT NULL) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM schedule_firings f "
                "  WHERE json_extract(f.produced_ref_json, '$.workflow_run_id') = workflow_runs.id"
                ") "
                "ORDER BY queued_at DESC, id DESC LIMIT ?",
                (HISTORY_LIMIT,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, workflow_ref, description, agent_id, state, requested_kind, schedule_id, "
                "queued_at, started_at, finished_at, result_json "
                "FROM workflow_runs WHERE requested_kind='schedule' OR schedule_id IS NOT NULL "
                "ORDER BY queued_at DESC, id DESC LIMIT ?",
                (HISTORY_LIMIT,),
            ).fetchall()
        for row in rows:
            result = json_loads_safe(row["result_json"], {})
            summary = None
            if isinstance(result, dict):
                summary = result.get("summary") or result.get("reason")
            fired_dt = parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])
            who_item = principal_ref(principals, row["agent_id"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="session",
                    schedule_id=row["schedule_id"],
                    name=names_by_id.get(row["schedule_id"], row["workflow_ref"]),
                    who=[who_item] if who_item else [],
                    scope="global",
                    project=None,
                    fired_at=stamp_utc(fired_dt) or row["queued_at"],
                    slot=stamp_utc(parse_utc(row["queued_at"])),
                    outcome=row["state"],
                    summary=summary or (row["description"] or None),
                )
            )

    return items, history
