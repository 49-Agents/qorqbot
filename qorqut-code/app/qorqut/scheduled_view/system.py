"""Adapter for system timers (Learning Applier, Watcher, Action digest) and their history."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from qorqut.agents.roles import LEARNING_APPLIER_ROLE, WATCHER_ROLE
from qorqut.experience import runs as experience_runs_mod
from qorqut.watcher import runs as watcher_runs_mod

from .common import (
    HISTORY_LIMIT,
    describe_cron,
    json_loads_safe,
    make_history,
    make_item,
    next_cron_times,
    parse_utc,
    principal_ref,
    stamp_utc,
    table_exists,
)

ACTION_DIGEST_CRON = "15 0 * * *"


def _active_role_holder_id(connection, role_id: str) -> str | None:
    if not (table_exists(connection, "agent_profiles") and table_exists(connection, "principals")):
        return None
    rows = connection.execute(
        "SELECT a.agent_id, a.profile_json FROM agent_profiles a "
        "JOIN principals p ON p.id=a.agent_id "
        "WHERE a.status='active' AND p.kind='agent' AND p.active=1 ORDER BY a.agent_id"
    ).fetchall()
    for row in rows:
        profile = json_loads_safe(row["profile_json"], {})
        if not isinstance(profile, dict):
            continue
        if (profile.get("role") or {}).get("id") == role_id and profile.get("scope", "global") == "global":
            return row["agent_id"]
    return None


def _last_experience_firings(connection) -> dict[str, dict[str, Any]]:
    if not table_exists(connection, "experience_runs"):
        return {}
    rows = connection.execute(
        "SELECT kind, state, queued_at, started_at, finished_at, result_json "
        "FROM experience_runs ORDER BY queued_at DESC, id DESC"
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        kind = row["kind"]
        if kind in latest:
            continue
        result = json_loads_safe(row["result_json"], {})
        summary = result.get("summary") if isinstance(result, dict) else None
        latest[kind] = {
            "at": stamp_utc(parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])),
            "outcome": row["state"],
            "summary": summary,
            "cost_usd": None,
        }
    return latest


def _last_watcher_firing(connection) -> dict[str, Any] | None:
    if not table_exists(connection, "watcher_runs"):
        return None
    row = connection.execute(
        "SELECT state, queued_at, started_at, finished_at, result_json "
        "FROM watcher_runs ORDER BY queued_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    result = json_loads_safe(row["result_json"], {})
    summary = result.get("summary") if isinstance(result, dict) else None
    return {
        "at": stamp_utc(parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])),
        "outcome": row["state"],
        "summary": summary,
        "cost_usd": None,
    }


def _last_action_digest_firing(connection) -> dict[str, Any] | None:
    if not table_exists(connection, "context_action_digests"):
        return None
    row = connection.execute(
        "SELECT day, part, entry_count, created_at FROM context_action_digests "
        "ORDER BY day DESC, part DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "at": stamp_utc(parse_utc(row["created_at"])),
        "outcome": "filed",
        "summary": f"{row['day']} part {row['part']} ({row['entry_count']} actions)",
        "cost_usd": None,
    }


def read_system(
    connection,
    *,
    now: datetime,
    operational_tz: str,
    principals: dict[str, dict[str, Any]],
    environ: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (system_timer_items, history_items) for Learning Applier, Watcher and Action digest."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    exp_schedules = experience_runs_mod.schedules(environ)
    exp_zone = experience_runs_mod.zone_name(environ)
    exp_holder = _active_role_holder_id(connection, LEARNING_APPLIER_ROLE)
    exp_who = [principal_ref(principals, exp_holder)] if exp_holder else [
        {"id": None, "name": "Learning Applier", "kind": "system"}
    ]
    exp_last = _last_experience_firings(connection)
    for kind, expr in exp_schedules.items():
        title = experience_runs_mod.TITLES.get(kind, kind)
        next_times = next_cron_times(expr, exp_zone, now, skip_fold=True)
        items.append(
            make_item(
                id=f"experience:{kind}",
                kind="system",
                system_kind="learning_applier",
                name=f"Learning Applier: {title}",
                text=f"Scheduled Learning Applier workflow ({title})",
                who=[w for w in exp_who if w],
                scope="global",
                project=None,
                when_words=describe_cron(expr),
                when_raw={"kind": "cron", "cron": expr, "timezone": exp_zone},
                timezone=exp_zone,
                next_at=next_times[0] if next_times else None,
                next_times=next_times,
                status="active" if exp_holder else "paused",
                status_reason=None if exp_holder else "no active Learning Applier agent",
                created_by="system",
                last_firing=exp_last.get(kind),
            )
        )

    watcher_expr = watcher_runs_mod.cron(environ)
    if watcher_expr:
        watcher_zone = watcher_runs_mod.zone_name(environ)
        watcher_holder = _active_role_holder_id(connection, WATCHER_ROLE)
        watcher_who = [principal_ref(principals, watcher_holder)] if watcher_holder else [
            {"id": None, "name": "Watcher", "kind": "system"}
        ]
        next_times = next_cron_times(watcher_expr, watcher_zone, now, skip_fold=True)
        items.append(
            make_item(
                id="watcher:watch",
                kind="system",
                system_kind="watcher",
                name="Watcher: periodic watch",
                text="Periodic watch over the installation",
                who=[w for w in watcher_who if w],
                scope="global",
                project=None,
                when_words=describe_cron(watcher_expr),
                when_raw={"kind": "cron", "cron": watcher_expr, "timezone": watcher_zone},
                timezone=watcher_zone,
                next_at=next_times[0] if next_times else None,
                next_times=next_times,
                status="active" if watcher_holder else "paused",
                status_reason=None if watcher_holder else "no active Watcher agent",
                created_by="system",
                last_firing=_last_watcher_firing(connection),
            )
        )

    digest_times = next_cron_times(ACTION_DIGEST_CRON, operational_tz, now, skip_fold=True)
    items.append(
        make_item(
            id="action_digest:daily",
            kind="system",
            system_kind="action_digest",
            name="Daily Action digest",
            text="Files the previous local day's Actions into Context at 00:15",
            who=[{"id": None, "name": "Context digest", "kind": "system"}],
            scope="global",
            project=None,
            when_words="Daily at 00:15",
            when_raw={"kind": "cron", "cron": ACTION_DIGEST_CRON, "timezone": operational_tz},
            timezone=operational_tz,
            next_at=digest_times[0] if digest_times else None,
            next_times=digest_times,
            status="active",
            created_by="system",
            last_firing=_last_action_digest_firing(connection),
        )
    )

    if table_exists(connection, "experience_runs"):
        rows = connection.execute(
            "SELECT id, kind, state, slot, agent_id, queued_at, started_at, finished_at, result_json "
            "FROM experience_runs ORDER BY queued_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT,),
        ).fetchall()
        for row in rows:
            result = json_loads_safe(row["result_json"], {})
            summary = result.get("summary") if isinstance(result, dict) else None
            title = experience_runs_mod.TITLES.get(row["kind"], row["kind"])
            who_item = principal_ref(principals, row["agent_id"]) or {
                "id": None,
                "name": "Learning Applier",
                "kind": "system",
            }
            fired_dt = parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="system",
                    system_kind="learning_applier",
                    schedule_id=f"experience:{row['kind']}",
                    name=f"Learning Applier: {title}",
                    who=[who_item],
                    scope="global",
                    project=None,
                    fired_at=stamp_utc(fired_dt) or row["queued_at"],
                    slot=stamp_utc(parse_utc(row["slot"])),
                    outcome=row["state"],
                    summary=summary,
                )
            )

    if table_exists(connection, "watcher_runs"):
        rows = connection.execute(
            "SELECT id, state, slot, agent_id, queued_at, started_at, finished_at, result_json "
            "FROM watcher_runs ORDER BY queued_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT,),
        ).fetchall()
        for row in rows:
            result = json_loads_safe(row["result_json"], {})
            summary = result.get("summary") if isinstance(result, dict) else None
            who_item = principal_ref(principals, row["agent_id"]) or {
                "id": None,
                "name": "Watcher",
                "kind": "system",
            }
            fired_dt = parse_utc(row["finished_at"] or row["started_at"] or row["queued_at"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="system",
                    system_kind="watcher",
                    schedule_id="watcher:watch",
                    name="Watcher: periodic watch",
                    who=[who_item],
                    scope="global",
                    project=None,
                    fired_at=stamp_utc(fired_dt) or row["queued_at"],
                    slot=stamp_utc(parse_utc(row["slot"])),
                    outcome=row["state"],
                    summary=summary,
                )
            )

    return items, history
