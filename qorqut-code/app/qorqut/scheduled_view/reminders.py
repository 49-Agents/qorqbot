"""Adapter for reminders: message schedules (``schedules`` with ``action_kind='message'`` and ``action_ref_json.reminder_id``)
joined to the ``reminders`` payload, plus browser cleanups and calendar alerts.

Timing and status live in the engine's ``schedules`` row; text, recipient, creator, link, urgency and the open occurrence live in
``reminders``. The tab keeps its old statuses: ``scheduled``, ``due`` (an open occurrence on a schedule that has not ended; a
one-off that fired is ``paused``/``finished`` until it is dismissed or snoozed), ``dismissed`` and ``cancelled`` (an ended
schedule is dismissed when its last occurrence closed that way, else cancelled) and, new with the engine, ``paused``.
History is ``reminder_occurrences`` (every delivery, before and after the migration, listed once) plus firings the engine did
not claim; a claimed firing is not listed again, its occurrence is the record.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

from .common import (
    HISTORY_LIMIT,
    describe_cron,
    json_loads_safe,
    make_history,
    make_item,
    next_cron_times,
    parse_utc,
    principal_name,
    principal_ref,
    project_ref,
    stamp_utc,
    table_exists,
)

_CALENDAR_ALERT_RE = re.compile(r"^In \d+ min: .+ at \d{1,2}:\d{2} [AP]M$")


def _tracked_calendar_alert_ids(runtime_directory: Path | str | None) -> set[str]:
    if not runtime_directory:
        return set()
    path = Path(runtime_directory) / "calendar-alerts.json"
    try:
        if not path.exists():
            return set()
        data = json.loads(path.read_text())
        return set(data.keys()) if isinstance(data, dict) else set()
    except (OSError, ValueError, UnicodeError):
        return set()


def _is_calendar_alert(row, tracked_ids: set[str], when: dict[str, Any]) -> bool:
    if row["id"] in tracked_ids:
        return True
    return (
        row["project_id"] is None
        and bool(row["time_critical"])
        and when.get("kind") == "once"
        and bool(_CALENDAR_ALERT_RE.match(row["text"] or ""))
    )


def _display_state(row) -> str:
    """The tab's status of a reminder row (schedule status + whether an occurrence is open)."""
    if row["status"] == "ended":
        return "dismissed" if row["last_close"] == "dismissed" else "cancelled"
    if row["current_occurrence_id"] is not None:
        return "due"
    return "paused" if row["status"] == "paused" else "scheduled"


def _unclaimed_firings(connection, *, limit: int | None = None) -> list:
    """Firings of reminder schedules the engine did not claim (``skipped_*``, ``claim_failed``), newest first."""
    if not (table_exists(connection, "schedule_firings") and table_exists(connection, "schedules")):
        return []
    sql = (
        "SELECT f.id, f.schedule_id, f.slot, f.fired_at, f.claim_outcome, f.detail, "
        "s.name AS schedule_name, s.scope, s.project_id "
        "FROM schedule_firings f JOIN schedules s ON s.id = f.schedule_id AND s.action_kind = 'message' "
        "AND json_extract(s.action_ref_json, '$.reminder_id') IS NOT NULL "
        "WHERE f.claim_outcome != 'claimed' ORDER BY f.fired_at DESC, f.id DESC"
    )
    if limit is not None:
        return connection.execute(sql + " LIMIT ?", (limit,)).fetchall()
    return connection.execute(sql).fetchall()


def _last_firings(connection) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    if table_exists(connection, "reminder_occurrences"):
        rows = connection.execute(
            "SELECT id, reminder_id, due_at, created_at, receipt_json, published_at, close_reason, closed_at "
            "FROM reminder_occurrences ORDER BY created_at DESC, id DESC"
        ).fetchall()
        for row in rows:
            rid = row["reminder_id"]
            if rid in latest:
                continue
            receipt = json_loads_safe(row["receipt_json"], None)
            via = receipt.get("kind") if isinstance(receipt, dict) else None
            outcome = row["close_reason"] or ("published" if row["published_at"] else "pending")
            latest[rid] = {
                "at": stamp_utc(parse_utc(row["published_at"] or row["created_at"])),
                "outcome": outcome,
                "summary": f"via {via}" if via else None,
                "cost_usd": None,
            }
    seen: set[str] = set()
    for row in _unclaimed_firings(connection):
        sid = row["schedule_id"]
        if sid in seen:
            continue
        seen.add(sid)
        at = stamp_utc(parse_utc(row["fired_at"]))
        current = latest.get(sid)
        if current is None or (at and (current["at"] or "") < at):
            latest[sid] = {"at": at, "outcome": row["claim_outcome"], "summary": row["detail"], "cost_usd": None}
    return latest


def read_reminders(
    connection,
    *,
    now: datetime,
    principals: dict[str, dict[str, Any]],
    projects: dict[str, dict[str, Any]],
    runtime_directory: Path | str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (reminder_items, history_items) with browser cleanups and calendar alerts marked."""
    items: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    cleanup_ids: set[str] = set()
    if table_exists(connection, "browser_cleanup_enrollments"):
        cleanup_ids = {
            row["reminder_id"]
            for row in connection.execute("SELECT reminder_id FROM browser_cleanup_enrollments").fetchall()
        }
    tracked_alerts = _tracked_calendar_alert_ids(runtime_directory)
    row_meta: dict[str, dict[str, Any]] = {}

    if table_exists(connection, "reminders") and table_exists(connection, "schedules"):
        firings = _last_firings(connection)
        has_occurrences = table_exists(connection, "reminder_occurrences")
        last_close = (
            "(SELECT o.close_reason FROM reminder_occurrences o WHERE o.reminder_id = r.id "
            "ORDER BY o.created_at DESC, o.id DESC LIMIT 1)" if has_occurrences else "NULL"
        )
        rows = connection.execute(
            "SELECT r.id, r.project_id, r.creator_id, r.recipient_id, r.text, r.time_critical, r.due_at, "
            "r.current_occurrence_id, r.created_at, s.status, s.paused_reason, s.next_at, s.updated_at, s.when_json, s.legacy_ref, "
            f"{last_close} AS last_close "
            "FROM reminders r JOIN schedules s ON s.id = r.id AND s.action_kind = 'message' "
            "AND json_extract(s.action_ref_json, '$.reminder_id') IS NOT NULL ORDER BY r.created_at, r.id"
        ).fetchall()
        for row in rows:
            when = json_loads_safe(row["when_json"], {})
            if not isinstance(when, dict):
                when = {}
            is_cleanup = row["id"] in cleanup_ids
            is_alert = (not is_cleanup) and _is_calendar_alert(row, tracked_alerts, when)
            system_kind = "browser_cleanup" if is_cleanup else ("calendar_alert" if is_alert else None)
            legacy = json_loads_safe(row["legacy_ref"], None)
            ended_by = legacy.get("ended_by") if isinstance(legacy, dict) else None
            # An item the upgrade ended shows as its own row, with the reason, instead of inside a collapsed line.
            collapse_group = None if ended_by else system_kind
            row_meta[row["id"]] = {
                "text": row["text"],
                "project_id": row["project_id"],
                "system_kind": system_kind,
                "collapse_group": collapse_group,
            }
            state = _display_state(row)
            is_active = state in ("scheduled", "due")
            is_recurring = when.get("kind") == "cron"
            tz_name = when.get("timezone")
            next_dt = parse_utc(row["next_at"])
            next_times: list[str] = []
            if is_active:
                if is_recurring and tz_name:
                    next_times = next_cron_times(
                        when.get("cron"),
                        tz_name,
                        now,
                        skip_fold=True,
                        first_stored=next_dt,
                    )
                elif next_dt is not None:
                    next_times = [stamp_utc(next_dt)]
                elif when.get("kind") == "once" and state == "scheduled" and when.get("at"):
                    # An unclaimed one-off: the engine has not yet stored its first slot.
                    at_dt = parse_utc(when["at"])
                    next_times = [stamp_utc(at_dt)] if at_dt else []

            if is_recurring:
                when_words = describe_cron(when.get("cron"))
                when_raw: dict[str, Any] = {
                    "kind": "cron",
                    "schedule": when.get("cron"),
                    "timezone": tz_name,
                    "next_at": row["next_at"],
                    "due_at": row["due_at"],
                }
            else:
                when_words = "Once"
                when_raw = {"kind": "once", "at": row["next_at"] or when.get("at") or row["due_at"]}

            who_item = principal_ref(principals, row["recipient_id"])
            proj = project_ref(projects, row["project_id"])
            ended_at = stamp_utc(parse_utc(row["updated_at"])) if state in ("dismissed", "cancelled") else None
            items.append(
                make_item(
                    id=row["id"],
                    kind="reminder",
                    name=row["text"],
                    text=row["text"],
                    who=[who_item] if who_item else [],
                    scope="project" if row["project_id"] else "global",
                    project=proj,
                    when_words=when_words,
                    when_raw=when_raw,
                    timezone=tz_name,
                    next_at=next_times[0] if next_times else None,
                    next_times=next_times,
                    status=state,
                    status_reason=ended_by or (row["paused_reason"] if state == "paused" else None),
                    created_by=principal_name(principals, row["creator_id"]),
                    created_by_id=row["creator_id"],
                    approved_by=None,
                    approval=None,
                    last_firing=firings.get(row["id"]),
                    system_kind=system_kind,
                    collapse_group=collapse_group,
                    archived_project=bool(proj and proj.get("archived")),
                    time_critical=bool(row["time_critical"]),
                    ended_at=ended_at,
                )
            )

    if table_exists(connection, "reminder_occurrences"):
        rows = connection.execute(
            "SELECT id, reminder_id, project_id, recipient_id, due_at, created_at, "
            "receipt_json, published_at, close_reason, closed_at "
            "FROM reminder_occurrences ORDER BY created_at DESC, id DESC LIMIT ?",
            (HISTORY_LIMIT,),
        ).fetchall()
        for row in rows:
            meta = row_meta.get(row["reminder_id"], {})
            receipt = json_loads_safe(row["receipt_json"], None)
            via = receipt.get("kind") if isinstance(receipt, dict) else None
            outcome = row["close_reason"] or ("published" if row["published_at"] else "pending")
            fired_dt = parse_utc(row["published_at"] or row["created_at"])
            who_item = principal_ref(principals, row["recipient_id"])
            proj = project_ref(projects, row["project_id"])
            history.append(
                make_history(
                    id=row["id"],
                    kind="reminder",
                    schedule_id=row["reminder_id"],
                    name=meta.get("text") or row["reminder_id"],
                    who=[who_item] if who_item else [],
                    scope="project" if row["project_id"] else "global",
                    project=proj,
                    fired_at=stamp_utc(fired_dt) or row["created_at"],
                    slot=stamp_utc(parse_utc(row["due_at"])),
                    outcome=outcome,
                    summary=f"via {via}" if via else None,
                    system_kind=meta.get("system_kind"),
                    collapse_group=meta.get("collapse_group"),
                )
            )

    for row in _unclaimed_firings(connection, limit=HISTORY_LIMIT):
        meta = row_meta.get(row["schedule_id"], {})
        proj = project_ref(projects, row["project_id"])
        history.append(
            make_history(
                id=row["id"],
                kind="reminder",
                schedule_id=row["schedule_id"],
                name=meta.get("text") or row["schedule_name"] or row["schedule_id"],
                who=[],
                scope=row["scope"] or ("project" if row["project_id"] else "global"),
                project=proj,
                fired_at=stamp_utc(parse_utc(row["fired_at"])) or row["fired_at"],
                slot=stamp_utc(parse_utc(row["slot"])),
                outcome=row["claim_outcome"],
                summary=row["detail"],
                system_kind=meta.get("system_kind"),
                collapse_group=meta.get("collapse_group"),
            )
        )

    return items, history
