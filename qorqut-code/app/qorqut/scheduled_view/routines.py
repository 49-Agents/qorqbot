"""Adapter for script schedules (routines): ``schedules`` + ``routines`` + ``routine_runs`` + ``schedule_firings``.

Timing, status, the paused reason, approval and the firing log live in the engine's ``schedules`` and ``schedule_firings``; the
program, target and timeout in ``routines``; each run and its cost in ``routine_runs``. History is the firing rows (a claimed one
shows its runs' outcome and USD cost, the "cost for scripts") plus the ``routine_runs`` that no firing row names (before the
migration, and manual runs). A script that ran out of its project or its program is paused and the tab shows why."""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from .common import (
    HISTORY_LIMIT,
    add_unclaimed,
    json_dict,
    json_loads_safe,
    last_firing,
    make_history,
    make_item,
    principal_name,
    project_ref,
    restamp,
    table_exists,
    unclaimed_firings,
)
from .workflows import _describe_when, _resolve_approval, _workflow_next_times

RUN_COLUMNS = "id, routine_id, project_id, slot, state, started_at, finished_at, result_json, cost_json"
PENDING = {"queued", "running", "applying", "waiting_signoff", "cancel_requested"}
TARGETS = {"root": "System (global)", "each-project": "System (each project)", "project": "System (project)"}


def _routine_id(result_json) -> str | None:
    """The routine a ``routines_create`` result names."""
    data = json_dict(result_json).get("data")
    if not isinstance(data, dict):
        return None
    routine, records = data.get("routine"), data.get("records")
    if isinstance(routine, dict) and routine.get("id"):
        return str(routine["id"])
    for record in records if isinstance(records, list) else []:
        if isinstance(record, dict) and "job_kind" in record and record.get("id"):
            return str(record["id"])
    return None


def _routine_provenance(connection, principals: dict[str, dict[str, Any]]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Infer creator principal IDs from receipts and approvals from signoffs."""
    creators: dict[str, str] = {}
    approvals: dict[str, dict[str, Any]] = {}

    for table, applied in (("idempotency_receipts", ""), ("apply_receipts", "AND state='applied' ")):
        if table_exists(connection, table):
            for row in connection.execute(
                f"SELECT principal_id, result_json FROM {table} "
                f"WHERE operation_name='routines_create' {applied}ORDER BY created_at ASC"
            ).fetchall():
                rid = _routine_id(row["result_json"])
                if rid:
                    creators.setdefault(rid, row["principal_id"])

    if table_exists(connection, "signoffs"):
        for row in connection.execute(
            "SELECT id, proposer_principal_id, decision_json, apply_result_json, applied_at "
            "FROM signoffs WHERE operation_name='routines_create' AND state='applied' ORDER BY applied_at DESC"
        ).fetchall():
            rid = _routine_id(row["apply_result_json"])
            if not rid or rid in approvals:
                continue
            decision = json_loads_safe(row["decision_json"], {}) or {}
            by_id = decision.get("by")
            approvals[rid] = {
                "signoff_id": row["id"],
                "approved_at": restamp(decision.get("at") or row["applied_at"]),
                "by": principal_name(principals, by_id) if by_id else None,
            }
            if row["proposer_principal_id"]:
                creators.setdefault(rid, row["proposer_principal_id"])

    return creators, approvals


def _legacy_creator(metadata: dict[str, Any], principals: dict[str, dict[str, Any]]) -> tuple[str | None, str]:
    found = metadata
    for key in ("legacy", "definition", "by"):
        found = found.get(key) if isinstance(found, dict) else None
    if not isinstance(found, str) or not found.strip():
        return None, "unknown"
    if not found.startswith("human:"):
        return None, found
    handle = found.split(":", 1)[1].strip().lower()
    for pid, info in principals.items():
        if info["kind"] == "human" and info["name"].lower() == handle:
            return pid, info["name"]
    return None, handle or "unknown"


def _creator(row, creators, metadata, principals) -> tuple[str | None, str]:
    creator_id = creators.get(row["id"])
    if not creator_id:
        legacy_id, name = _legacy_creator(metadata, principals)
        if legacy_id is not None or name != "unknown" or not row["created_by"]:
            return legacy_id, name
        creator_id = row["created_by"]
    return creator_id, principal_name(principals, creator_id)


def _run_summary(run):
    result = json_dict(run["result_json"])
    return result.get("summary") or result.get("error")


def _run_cost(run) -> float | None:
    usd = json_dict(run["cost_json"]).get("usd")
    return float(usd) if isinstance(usd, (int, float)) else None


def _run_fields(run) -> dict[str, Any]:
    return last_firing(restamp(run["finished_at"] or run["started_at"]), run["state"], _run_summary(run), _run_cost(run))


def _firing_runs(connection, produced_json) -> list:
    """The ``routine_runs`` a claimed firing produced (its ``routine_run_ids``), oldest first."""
    ids = json_dict(produced_json).get("routine_run_ids")
    if not ids or not table_exists(connection, "routine_runs"):
        return []
    marks = ",".join("?" for _ in ids)
    return connection.execute(
        f"SELECT {RUN_COLUMNS} FROM routine_runs WHERE id IN ({marks}) ORDER BY started_at, id", list(ids)).fetchall()


def _aggregate(runs) -> tuple[str | None, str | None, float | None]:
    """``(outcome, summary, cost_usd)`` of the runs of one firing: pending, then failed, then cancelled, else succeeded."""
    if not runs:
        return None, None, None
    states = {run["state"] for run in runs}
    outcome = ("running" if states & PENDING else "failed" if "failed" in states
               else "cancelled" if "cancelled" in states else "succeeded")
    summary = None
    for run in runs:
        found = _run_summary(run)
        if found and (run["state"] == "failed" or summary is None):
            summary = found if isinstance(found, str) else json.dumps(found, ensure_ascii=False)[:300]
    costs = [cost for cost in map(_run_cost, runs) if cost is not None]
    return outcome, summary, round(sum(costs), 8) if costs else None


def _last_firings(connection) -> dict[str, dict[str, Any]]:
    """The latest run per routine, or a newer firing the engine did not claim (skipped or failed to claim)."""
    latest: dict[str, dict[str, Any]] = {}
    if table_exists(connection, "routine_runs"):
        rows = connection.execute(
            f"SELECT {RUN_COLUMNS} FROM routine_runs ORDER BY started_at DESC, id DESC LIMIT 500").fetchall()
        seen = {row["routine_id"] for row in rows}
        for (rid,) in connection.execute("SELECT id FROM routines").fetchall():
            if rid not in seen:
                rows += connection.execute(
                    f"SELECT {RUN_COLUMNS} FROM routine_runs WHERE routine_id=? ORDER BY started_at DESC, id DESC LIMIT 1", (rid,)).fetchall()
        for row in rows:
            if row["routine_id"] not in latest:
                latest[row["routine_id"]] = _run_fields(row)
    return add_unclaimed(latest, unclaimed_firings(connection, "s.action_kind = 'script'"))


def _display_status(row, metadata: dict[str, Any], archived: bool) -> tuple[str, str | None]:
    """The tab's ``(status, status_reason)``: ended shows as ended; a paused script shows why it is paused."""
    status, reason = row["status"], None
    if metadata.get("retired"):
        status, reason = "ended", "retired"
    elif status == "paused":
        reason = row["paused_reason"]
    elif archived and status != "ended":
        reason = "project archived (skipped)"  # only an install that has not been through the engine's validate yet
    migration = metadata.get("v13_migration")
    if reason is None and isinstance(migration, dict):
        reason = migration.get("reason")
    return status, reason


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
    has_schedules = table_exists(connection, "schedules")

    if has_schedules and table_exists(connection, "routines"):
        creators, approvals = _routine_provenance(connection, principals)
        firings = _last_firings(connection)
        for row in connection.execute(
            "SELECT s.id, s.scope, s.project_id, s.name AS schedule_name, s.created_by, s.updated_at, s.when_json, "
            "s.occurrence_count, s.next_at, s.status, s.paused_reason, s.approval_json, "
            "r.name AS routine_name, r.target, r.job_kind, r.timeout_seconds, r.metadata_json "
            "FROM schedules s JOIN routines r ON r.id = s.id WHERE s.action_kind = 'script' ORDER BY s.created_at, s.id"
        ).fetchall():
            metadata, when = json_dict(row["metadata_json"]), json_dict(row["when_json"])
            project = project_ref(projects, row["project_id"])
            archived = bool(project and project["archived"])
            status, reason = _display_status(row, metadata, archived)
            tz_name = when.get("timezone") or "UTC"
            creator_id, created_by = _creator(row, creators, metadata, principals)
            items.append(
                make_item(
                    id=row["id"],
                    kind="routine",
                    name=row["schedule_name"] or row["routine_name"] or row["id"],
                    text=metadata.get("why") or row["job_kind"],
                    who=[{"id": None, "name": TARGETS.get(row["target"], "System"), "kind": "system"}],
                    scope=row["scope"],
                    project=project,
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
                    next_times=_workflow_next_times(row, when, now, tz_name) if status == "active" and not archived else [],
                    status=status,
                    status_reason=reason,
                    created_by=created_by,
                    created_by_id=creator_id,
                    approval=_resolve_approval(connection, row["approval_json"], principals)[1] or approvals.get(row["id"]),
                    last_firing=firings.get(row["id"]),
                    ended_at=restamp(row["updated_at"]) if status == "ended" else None,
                )
            )

    names = {item["id"]: item["name"] for item in items}

    def add_history(row, schedule_id, name, scope, fired_at, outcome, summary, cost) -> None:
        history.append(
            make_history(
                id=row["id"],
                kind="routine",
                schedule_id=schedule_id,
                name=names.get(schedule_id) or name or schedule_id,
                who=[{"id": None, "name": "Routine worker", "kind": "system"}],
                scope=scope,
                project=project_ref(projects, row["project_id"]),
                fired_at=fired_at,
                slot=restamp(row["slot"]),
                outcome=outcome,
                summary=summary,
                cost_usd=cost,
            )
        )

    claimed_runs: set[str] = set()
    if has_schedules and table_exists(connection, "schedule_firings"):
        for row in connection.execute(
            "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, f.produced_ref_json, "
            "s.name AS schedule_name, s.scope, s.project_id FROM schedule_firings f "
            "JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'script' "
            "ORDER BY f.fired_at DESC, f.id DESC LIMIT ?", (HISTORY_LIMIT,)
        ).fetchall():
            runs = _firing_runs(connection, row["produced_ref_json"])
            claimed_runs.update(run["id"] for run in runs)
            outcome, summary, cost = _aggregate(runs)
            if row["claim_outcome"] != "claimed" or not outcome:
                outcome = row["claim_outcome"]
            add_history(row, row["schedule_id"], row["schedule_name"], row["scope"], restamp(row["fired_at"]) or row["fired_at"],
                        outcome, summary or row["detail"], cost)

    if table_exists(connection, "routine_runs"):
        for row in connection.execute(
            f"SELECT {RUN_COLUMNS} FROM routine_runs ORDER BY started_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT + len(claimed_runs),),
        ).fetchall():
            if row["id"] not in claimed_runs:  # a claimed run is shown once, as part of its firing
                run = _run_fields(row)
                add_history(row, row["routine_id"], None, "project" if row["project_id"] else "global",
                            run["at"] or row["started_at"], run["outcome"], run["summary"], run["cost_usd"])

    return items, history
