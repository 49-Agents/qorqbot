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
    json_dict,
    json_loads_safe,
    last_firing,
    make_history,
    make_item,
    next_cron_times,
    principal_ref,
    restamp,
    table_exists,
)

ACTION_DIGEST_CRON = "15 0 * * *"


def _system_ref(name: str) -> dict[str, Any]:
    return {"id": None, "name": name, "kind": "system"}


def _role_holder(connection, role_id: str, principals: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The active Global agent that has the role."""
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
            return principal_ref(principals, row["agent_id"])
    return None


def _run_fields(row) -> dict[str, Any]:
    """When a run ended (or began, or was queued), how, and its summary."""
    at = restamp(row["finished_at"] or row["started_at"] or row["queued_at"])
    return last_firing(at, row["state"], json_dict(row["result_json"]).get("summary"))


def _last_action_digest_firing(connection) -> dict[str, Any] | None:
    if not table_exists(connection, "context_action_digests"):
        return None
    row = connection.execute(
        "SELECT day, part, entry_count, created_at FROM context_action_digests "
        "ORDER BY day DESC, part DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return last_firing(
        restamp(row["created_at"]), "filed", f"{row['day']} part {row['part']} ({row['entry_count']} actions)")


def _timer(*, cron: str, timezone: str, now: datetime, who: dict[str, Any], paused_reason: str | None = None, **fields) -> dict[str, Any]:
    next_times = next_cron_times(cron, timezone, now)
    return make_item(
        kind="system",
        who=[who],
        scope="global",
        project=None,
        when_words=describe_cron(cron),
        when_raw={"kind": "cron", "cron": cron, "timezone": timezone},
        timezone=timezone,
        next_times=next_times,
        status="paused" if paused_reason else "active",
        status_reason=paused_reason,
        created_by="system",
        **fields,
    )


def _agent_timer(agent: str, holder: dict[str, Any] | None, last_run, **fields) -> dict[str, Any]:
    """The timer of a workflow that runs only while an active agent has its role."""
    return _timer(
        who=holder or _system_ref(agent),
        paused_reason=None if holder else f"no active {agent} agent",
        last_firing=_run_fields(last_run) if last_run else None,
        **fields,
    )


def _run_history(row, principals: dict[str, dict[str, Any]], agent: str, **fields) -> dict[str, Any]:
    run = _run_fields(row)
    return make_history(
        id=row["id"],
        kind="system",
        who=[principal_ref(principals, row["agent_id"]) or _system_ref(agent)],
        scope="global",
        project=None,
        fired_at=run["at"] or row["queued_at"],
        slot=restamp(row["slot"]),
        outcome=run["outcome"],
        summary=run["summary"],
        **fields,
    )


def read_system(
    connection,
    *,
    now: datetime,
    operational_tz: str,
    principals: dict[str, dict[str, Any]],
    environ: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (system_timer_items, history_items) for Learning Applier, Watcher and Action digest."""
    learning_runs, watcher_runs = [], []
    if table_exists(connection, "experience_runs"):
        # All of them: the last run of a kind may be older than the runs the history shows.
        learning_runs = connection.execute(
            "SELECT id, kind, state, slot, agent_id, queued_at, started_at, finished_at, result_json "
            "FROM experience_runs ORDER BY queued_at DESC, id DESC"
        ).fetchall()
    if table_exists(connection, "watcher_runs"):
        watcher_runs = connection.execute(
            "SELECT id, state, slot, agent_id, queued_at, started_at, finished_at, result_json "
            "FROM watcher_runs ORDER BY queued_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT,),
        ).fetchall()

    def learning_title(kind: str) -> str:
        return experience_runs_mod.TITLES.get(kind, kind)

    learning_schedules = experience_runs_mod.schedules(environ)
    learning_zone = experience_runs_mod.zone_name(environ)
    holder = _role_holder(connection, LEARNING_APPLIER_ROLE, principals)
    items = [
        _agent_timer(
            "Learning Applier",
            holder,
            next((row for row in learning_runs if row["kind"] == kind), None),
            id=f"experience:{kind}",
            system_kind="learning_applier",
            name=f"Learning Applier: {learning_title(kind)}",
            text=f"Scheduled Learning Applier workflow ({learning_title(kind)})",
            cron=cron,
            timezone=learning_zone,
            now=now,
        )
        for kind, cron in learning_schedules.items()
    ]
    watcher = {"system_kind": "watcher", "name": "Watcher: periodic watch"}
    watcher_cron = watcher_runs_mod.cron(environ)
    if watcher_cron:
        items.append(
            _agent_timer(
                "Watcher",
                _role_holder(connection, WATCHER_ROLE, principals),
                watcher_runs[0] if watcher_runs else None,
                id="watcher:watch",
                text="Periodic watch over the installation",
                cron=watcher_cron,
                timezone=watcher_runs_mod.zone_name(environ),
                now=now,
                **watcher,
            )
        )
    items.append(
        _timer(
            id="action_digest:daily",
            system_kind="action_digest",
            name="Daily Action digest",
            text="Files the previous local day's Actions into Context at 00:15",
            who=_system_ref("Context digest"),
            cron=ACTION_DIGEST_CRON,
            timezone=operational_tz,
            now=now,
            last_firing=_last_action_digest_firing(connection),
        )
    )

    history = [
        _run_history(
            row,
            principals,
            "Learning Applier",
            system_kind="learning_applier",
            schedule_id=f"experience:{row['kind']}",
            name=f"Learning Applier: {learning_title(row['kind'])}",
        )
        for row in learning_runs[:HISTORY_LIMIT]
    ]
    history += [_run_history(row, principals, "Watcher", schedule_id="watcher:watch", **watcher) for row in watcher_runs]
    return items, history
