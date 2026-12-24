"""Adapter for script schedules (routines): ``schedules`` + ``routines`` + ``routine_runs`` + ``schedule_firings``.

Timing, status, the paused reason, approval and the firing log live in the engine's ``schedules`` and ``schedule_firings``; the
program, target and timeout in ``routines``; each run and its cost in ``routine_runs``. History is the firing rows (a claimed one
shows its runs' outcome and USD cost, the "cost for scripts") plus the ``routine_runs`` that no firing row names (before the
migration, and manual runs). A script that ran out of its project or its program is paused and the tab shows why."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .common import (
    HISTORY_LIMIT,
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
from .workflows import _describe_when, _resolve_approval, _workflow_next_times


def _extract_routine_id(result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    data = result.get("data")
    if not isinstance(data, dict):
        return None
    routine = data.get("routine")
    if isinstance(routine, dict) and routine.get("id"):
        return str(routine["id"])
    records = data.get("records")
    if isinstance(records, list):
        for rec in records:
            if isinstance(rec, dict) and "job_kind" in rec and rec.get("id"):
                return str(rec["id"])
    return None


def _routine_provenance(connection, principals: dict[str, dict[str, Any]]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Infer creator principal IDs from receipts and approvals from signoffs."""
    creators: dict[str, str] = {}
    approvals: dict[str, dict[str, Any]] = {}

    if table_exists(connection, "idempotency_receipts"):
        rows = connection.execute(
            "SELECT principal_id, result_json FROM idempotency_receipts "
            "WHERE operation_name='routines_create' ORDER BY created_at ASC"
        ).fetchall()
        for row in rows:
            rid = _extract_routine_id(json_loads_safe(row["result_json"], None))
            if rid and rid not in creators:
                creators[rid] = row["principal_id"]

    if table_exists(connection, "apply_receipts"):
        rows = connection.execute(
            "SELECT principal_id, result_json FROM apply_receipts "
            "WHERE operation_name='routines_create' AND state='applied' ORDER BY created_at ASC"
        ).fetchall()
        for row in rows:
            rid = _extract_routine_id(json_loads_safe(row["result_json"], None))
            if rid and rid not in creators:
                creators[rid] = row["principal_id"]

    if table_exists(connection, "signoffs"):
        rows = connection.execute(
            "SELECT id, proposer_principal_id, decision_json, apply_result_json, applied_at "
            "FROM signoffs WHERE operation_name='routines_create' AND state='applied' ORDER BY applied_at DESC"
        ).fetchall()
        for row in rows:
            rid = _extract_routine_id(json_loads_safe(row["apply_result_json"], None))
            if not rid or rid in approvals:
                continue
            decision = json_loads_safe(row["decision_json"], {})
            by_id = decision.get("by") if isinstance(decision, dict) else None
            approvals[rid] = {
                "signoff_id": row["id"],
                "approved_at": stamp_utc(parse_utc((decision or {}).get("at") or row["applied_at"])),
                "by": principal_name(principals, by_id) if by_id else None,
            }
            if rid not in creators and row["proposer_principal_id"]:
                creators[rid] = row["proposer_principal_id"]

    return creators, approvals


def _legacy_creator(metadata: dict[str, Any], principals: dict[str, dict[str, Any]]) -> tuple[str | None, str]:
    legacy = metadata.get("legacy")
    if not isinstance(legacy, dict):
        return None, "unknown"
    definition = legacy.get("definition")
    if not isinstance(definition, dict):
        return None, "unknown"
    by = definition.get("by")
    if not isinstance(by, str) or not by.strip():
        return None, "unknown"
    if by.startswith("human:"):
        handle = by.split(":", 1)[1].strip().lower()
        for pid, info in principals.items():
            if info.get("kind") == "human" and info.get("name", "").lower() == handle:
                return pid, info["name"]
        return None, handle or "unknown"
    return None, by


def _run_cost(cost_raw) -> float | None:
    cost = json_loads_safe(cost_raw, {})
    usd = cost.get("usd") if isinstance(cost, dict) else None
    return float(usd) if isinstance(usd, (int, float)) else None


def _firing_runs(connection, produced) -> list:
    """The ``routine_runs`` a claimed firing produced (its ``routine_run_ids``), oldest first."""
    ids = produced.get("routine_run_ids") if isinstance(produced, dict) else None
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    return connection.execute(
        f"SELECT id, state, started_at, finished_at, result_json, cost_json FROM routine_runs WHERE id IN ({marks}) "
        "ORDER BY started_at, id", list(ids)).fetchall()


def _aggregate(runs) -> tuple[str | None, str | None, float | None]:
    """``(outcome, summary, cost_usd)`` of the runs of one firing: pending, then failed, then cancelled, else succeeded."""
    if not runs:
        return None, None, None
    states = {row["state"] for row in runs}
    pending = {"queued", "running", "applying", "waiting_signoff", "cancel_requested"}
    outcome = ("running" if states & pending else "failed" if "failed" in states
               else "cancelled" if "cancelled" in states else "succeeded")
    summary = None
    for row in runs:
        result = json_loads_safe(row["result_json"], {})
        if isinstance(result, dict):
            found = result.get("summary") or result.get("error")
            if found and (row["state"] == "failed" or summary is None):
                summary = found if isinstance(found, str) else json_dumps_short(found)
    costs = [_run_cost(row["cost_json"]) for row in runs]
    known = [value for value in costs if value is not None]
    return outcome, summary, (round(sum(known), 8) if known else None)


def json_dumps_short(value) -> str:
    import json
    return json.dumps(value, ensure_ascii=False)[:300]


def _last_firings(connection) -> dict[str, dict[str, Any]]:
    """The latest run per routine, or a newer firing the engine did not claim (skipped or failed to claim)."""
    latest: dict[str, dict[str, Any]] = {}
    if table_exists(connection, "routine_runs"):
        rows = connection.execute(
            "SELECT id, routine_id, state, started_at, finished_at, result_json, cost_json "
            "FROM routine_runs ORDER BY started_at DESC, id DESC LIMIT 500"
        ).fetchall()
        seen = {row["routine_id"] for row in rows}
        if table_exists(connection, "routines"):
            for rid in [r["id"] for r in connection.execute("SELECT id FROM routines").fetchall() if r["id"] not in seen]:
                extra = connection.execute(
                    "SELECT id, routine_id, state, started_at, finished_at, result_json, cost_json "
                    "FROM routine_runs WHERE routine_id=? ORDER BY started_at DESC, id DESC LIMIT 1", (rid,)).fetchone()
                if extra is not None:
                    rows.append(extra)
        for row in rows:
            rid = row["routine_id"]
            if rid in latest:
                continue
            result = json_loads_safe(row["result_json"], {})
            summary = (result.get("summary") or result.get("error")) if isinstance(result, dict) else None
            latest[rid] = {
                "at": stamp_utc(parse_utc(row["finished_at"] or row["started_at"])),
                "outcome": row["state"],
                "summary": summary,
                "cost_usd": _run_cost(row["cost_json"]),
            }
    if table_exists(connection, "schedule_firings"):
        seen_schedules: set[str] = set()
        for row in connection.execute(
            "SELECT f.schedule_id, f.fired_at, f.claim_outcome, f.detail FROM schedule_firings f "
            "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'script' "
            "WHERE f.claim_outcome != 'claimed' ORDER BY f.fired_at DESC, f.id DESC"
        ).fetchall():
            sid = row["schedule_id"]
            if sid in seen_schedules:
                continue
            seen_schedules.add(sid)
            at = stamp_utc(parse_utc(row["fired_at"]))
            current = latest.get(sid)
            if current is None or (at and (current["at"] or "") < at):
                latest[sid] = {"at": at, "outcome": row["claim_outcome"], "summary": row["detail"], "cost_usd": None}
    return latest


def _display_status(row, retired: bool, archived_proj: bool) -> tuple[str, str | None]:
    """The tab's ``(status, status_reason)``: ended shows as ended; a paused script shows why it is paused."""
    status, reason = row["status"], row["paused_reason"]
    if status == "ended" or retired:
        return "ended", "retired" if retired else None
    if status == "paused":
        return "paused", reason
    if archived_proj:
        return "active", "project archived (skipped)"  # only an install that has not been through the engine's validate yet
    return status, None


def read_routines(
    connection,
    *,
    now: datetime,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (routine_items, history_items) for script schedules, their firings and their runs."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    names_by_id: dict[str, str] = {}
    scope_by_id: dict[str, str] = {}

    if table_exists(connection, "schedules") and table_exists(connection, "routines"):
        creators, approvals = _routine_provenance(connection, principals)
        firings = _last_firings(connection)
        rows = connection.execute(
            "SELECT s.id, s.scope, s.project_id, s.name AS schedule_name, s.created_by, s.created_at, s.updated_at, s.when_json, "
            "s.occurrence_count, s.next_at, s.status, s.paused_reason, s.approval_json, "
            "r.name AS routine_name, r.target, r.job_kind, r.timeout_seconds, r.metadata_json "
            "FROM schedules s JOIN routines r ON r.id = s.id WHERE s.action_kind = 'script' ORDER BY s.created_at, s.id"
        ).fetchall()
        for row in rows:
            name = row["schedule_name"] or row["routine_name"] or row["id"]
            names_by_id[row["id"]] = name
            scope_by_id[row["id"]] = row["scope"]
            metadata = json_loads_safe(row["metadata_json"], {})
            metadata = metadata if isinstance(metadata, dict) else {}
            when = json_loads_safe(row["when_json"], {})
            when = when if isinstance(when, dict) else {}
            retired = bool(metadata.get("retired"))
            proj = project_ref(projects, row["project_id"])
            archived_proj = bool(proj and proj.get("archived"))
            status, reason = _display_status(row, retired, archived_proj)
            if reason is None and isinstance(metadata.get("v13_migration"), dict):
                reason = metadata["v13_migration"].get("reason")
            tz_name = when.get("timezone") or "UTC"
            next_times = _workflow_next_times(row, when, now, tz_name) if status == "active" and not archived_proj else []
            approved_by, approval = _resolve_approval(connection, row["approval_json"], principals)
            creator_id = creators.get(row["id"])
            if creator_id:
                created_by = principal_name(principals, creator_id)
            else:
                creator_id, created_by = _legacy_creator(metadata, principals)
                if creator_id is None and created_by == "unknown" and row["created_by"]:
                    creator_id, created_by = row["created_by"], principal_name(principals, row["created_by"])
            if approval is None and row["id"] in approvals:
                approval = approvals[row["id"]]
                approved_by = approval["by"]
            target_label = {
                "root": "System (global)",
                "each-project": "System (each project)",
                "project": "System (project)",
            }.get(row["target"], "System")
            items.append(
                make_item(
                    id=row["id"],
                    kind="routine",
                    name=name,
                    text=metadata.get("why") or row["job_kind"],
                    who=[{"id": None, "name": target_label, "kind": "system"}],
                    scope=row["scope"],
                    project=proj,
                    when_words=_describe_when(when),
                    when_raw={
                        "kind": "cron",
                        "schedule": when.get("cron"),
                        "timezone": tz_name,
                        "program": row["job_kind"],
                        "target": row["target"],
                        "timeout_seconds": row["timeout_seconds"],
                    },
                    timezone=tz_name,
                    next_at=next_times[0] if next_times else None,
                    next_times=next_times,
                    status=status,
                    status_reason=reason,
                    created_by=created_by,
                    created_by_id=creator_id,
                    approved_by=approved_by,
                    approval=approval,
                    last_firing=firings.get(row["id"]),
                    archived_project=archived_proj,
                    ended_at=stamp_utc(parse_utc(row["updated_at"])) if status == "ended" else None,
                )
            )

    claimed_runs: set[str] = set()
    if table_exists(connection, "schedule_firings") and table_exists(connection, "schedules"):
        for row in connection.execute(
            "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, f.produced_ref_json, "
            "s.name AS schedule_name, s.scope, s.project_id FROM schedule_firings f "
            "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'script' "
            "ORDER BY f.fired_at DESC, f.id DESC LIMIT ?", (HISTORY_LIMIT,)
        ).fetchall():
            produced = json_loads_safe(row["produced_ref_json"], {})
            runs = _firing_runs(connection, produced) if table_exists(connection, "routine_runs") else []
            claimed_runs.update(run["id"] for run in runs)
            outcome, summary, cost = _aggregate(runs)
            history.append(
                make_history(
                    id=row["id"],
                    kind="routine",
                    schedule_id=row["schedule_id"],
                    name=names_by_id.get(row["schedule_id"]) or row["schedule_name"] or row["schedule_id"],
                    who=[{"id": None, "name": "Routine worker", "kind": "system"}],
                    scope=row["scope"],
                    project=project_ref(projects, row["project_id"]),
                    fired_at=stamp_utc(parse_utc(row["fired_at"])) or row["fired_at"],
                    slot=stamp_utc(parse_utc(row["slot"])) if row["slot"] else None,
                    outcome=outcome if row["claim_outcome"] == "claimed" and outcome else row["claim_outcome"],
                    summary=summary or row["detail"],
                    cost_usd=cost,
                )
            )

    if table_exists(connection, "routine_runs"):
        rows = connection.execute(
            "SELECT id, routine_id, project_id, trigger, slot, state, started_at, finished_at, result_json, cost_json "
            "FROM routine_runs ORDER BY started_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT + len(claimed_runs),),
        ).fetchall()
        for row in rows:
            if row["id"] in claimed_runs:
                continue  # shown once, as part of its firing
            result = json_loads_safe(row["result_json"], {})
            summary = (result.get("summary") or result.get("error")) if isinstance(result, dict) else None
            fired_dt = parse_utc(row["finished_at"] or row["started_at"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="routine",
                    schedule_id=row["routine_id"],
                    name=names_by_id.get(row["routine_id"]) or row["routine_id"],
                    who=[{"id": None, "name": "Routine worker", "kind": "system"}],
                    scope="project" if row["project_id"] else "global",
                    project=project_ref(projects, row["project_id"]),
                    fired_at=stamp_utc(fired_dt) or row["started_at"],
                    slot=stamp_utc(parse_utc(row["slot"])) if row["slot"] else None,
                    outcome=row["state"],
                    summary=summary,
                    cost_usd=_run_cost(row["cost_json"]),
                )
            )

    return items, history
