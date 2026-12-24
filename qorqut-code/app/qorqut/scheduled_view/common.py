"""Shared helpers for the read-only scheduled view adapters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any

from qorqut_operations import local_time
from qorqut_operations.background.schedule import RoutineError, next_slot, parse_cron, zone

UTC = timezone.utc
UPCOMING_WINDOW = timedelta(days=7)
ENDED_WINDOW = timedelta(days=30)
HISTORY_LIMIT = 200
NEXT_TIMES_LIMIT = 3


def parse_utc(value: str | datetime | None) -> datetime | None:
    """Parse an ISO timestamp string (or datetime) into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def stamp_utc(dt: datetime | None, *, microseconds: bool = False) -> str | None:
    """Format an aware datetime as a canonical UTC Z string."""
    if dt is None:
        return None
    spec = "microseconds" if microseconds else "seconds"
    return dt.astimezone(UTC).isoformat(timespec=spec).replace("+00:00", "Z")


def json_loads_safe(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if not isinstance(value, (str, bytes)):
        return value
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def table_exists(connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def load_principals(connection) -> dict[str, dict[str, Any]]:
    if not table_exists(connection, "principals"):
        return {}
    rows = connection.execute("SELECT id, kind, display_name, active FROM principals").fetchall()
    return {
        row["id"]: {
            "id": row["id"],
            "kind": row["kind"],
            "name": row["display_name"] or row["id"],
            "active": bool(row["active"]),
        }
        for row in rows
    }


def load_projects(connection) -> dict[str, dict[str, Any]]:
    if not table_exists(connection, "projects"):
        return {}
    rows = connection.execute("SELECT id, slug, name, archived_at FROM projects").fetchall()
    return {
        row["id"]: {
            "id": row["id"],
            "slug": row["slug"],
            "name": row["name"] or row["slug"] or row["id"],
            "archived": row["archived_at"] is not None,
        }
        for row in rows
    }


def principal_ref(principals: dict[str, dict[str, Any]], principal_id: str | None) -> dict[str, Any] | None:
    if not principal_id:
        return None
    found = principals.get(principal_id)
    if found:
        return {"id": found["id"], "name": found["name"], "kind": found["kind"]}
    return {"id": principal_id, "name": principal_id, "kind": "unknown"}


def principal_name(principals: dict[str, dict[str, Any]], principal_id: str | None, fallback: str = "unknown") -> str:
    if not principal_id:
        return fallback
    found = principals.get(principal_id)
    return found["name"] if found and found.get("name") else fallback


def project_ref(projects: dict[str, dict[str, Any]], project_id: str | None) -> dict[str, Any] | None:
    if not project_id:
        return None
    found = projects.get(project_id)
    if found:
        return dict(found)
    return {"id": project_id, "slug": project_id, "name": project_id, "archived": False}


def operational_timezone_name(explicit: str | None = None) -> str:
    if explicit:
        try:
            zone(explicit)
            return explicit
        except RoutineError:
            pass
    try:
        tz = local_time.current_timezone()
        if tz:
            zone(tz)
            return tz
    except Exception:
        pass
    return "UTC"


def next_cron_times(
    cron_expr: str,
    tz_name: str,
    after: datetime,
    *,
    count: int = NEXT_TIMES_LIMIT,
    skip_fold: bool = True,
    first_stored: datetime | None = None,
) -> list[str]:
    """Compute up to ``count`` future cron firing instants using background/schedule.py."""
    try:
        tz = zone(tz_name)
        parse_cron(cron_expr)
    except RoutineError:
        return []
    slots: list[str] = []
    cursor = after
    if first_stored is not None:
        slots.append(stamp_utc(first_stored))
        cursor = max(after, first_stored)
    while len(slots) < count:
        try:
            slot = next_slot(cron_expr, cursor, tz)
            while skip_fold and slot.astimezone(tz).fold:
                slot = next_slot(cron_expr, slot, tz)
        except RoutineError:
            break
        slots.append(stamp_utc(slot))
        cursor = slot
    return slots


def next_interval_times(
    every_seconds: int,
    anchor: datetime | None,
    after: datetime,
    *,
    first_stored: datetime | None = None,
    remaining: int | None = None,
    count: int = NEXT_TIMES_LIMIT,
) -> list[str]:
    if every_seconds <= 0:
        return []
    limit = count if remaining is None else min(count, max(0, remaining))
    if limit == 0:
        return []
    slots: list[str] = []
    current = first_stored
    if current is None:
        if anchor is None:
            return []
        elapsed = max(0.0, (after - anchor).total_seconds())
        current = anchor + timedelta(seconds=(int(elapsed // every_seconds) + 1) * every_seconds)
    while len(slots) < limit:
        slots.append(stamp_utc(current))
        current = current + timedelta(seconds=every_seconds)
    return slots


_DOW_NAMES = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}


def describe_cron(cron_expr: str) -> str:
    """Turn a 5-field cron expression into readable plain words."""
    parts = (cron_expr or "").split()
    if len(parts) != 5:
        return cron_expr or ""
    minute, hour, dom, month, dow = parts
    if re.fullmatch(r"\*/(\d+)", minute) and hour == "*" and dom == "*" and month == "*" and dow == "*":
        step = int(minute[2:])
        return f"Every {step} minute{'s' if step != 1 else ''}"
    if minute == "0" and re.fullmatch(r"\*/(\d+)", hour) and dom == "*" and month == "*" and dow == "*":
        step = int(hour[2:])
        return f"Every {step} hour{'s' if step != 1 else ''}"
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"\*/(\d+)", hour) and dom == "*" and month == "*" and dow == "*":
        step = int(hour[2:])
        return f"Every {step} hours at :{int(minute):02d}"
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"\d+-\d+", hour) and dom == "*" and month == "*" and dow == "*":
        a, b = hour.split("-")
        return f"Daily every hour {int(a):02d}:{int(minute):02d}–{int(b):02d}:{int(minute):02d}"
    if re.fullmatch(r"\d+", minute) and re.fullmatch(r"[\d,]+", hour) and dom == "*" and month == "*":
        times = ", ".join(f"{int(h):02d}:{int(minute):02d}" for h in hour.split(","))
        if dow == "*":
            return f"Daily at {times}"
        if re.fullmatch(r"[\d,]+", dow):
            days = ", ".join(_DOW_NAMES.get(int(d) % 7, d) for d in dow.split(","))
            return f"{days} at {times}"
    return f"Cron {cron_expr}"


def describe_interval(every_seconds: int) -> str:
    if every_seconds <= 0:
        return "Interval"
    if every_seconds % 86400 == 0:
        days = every_seconds // 86400
        return "Daily" if days == 1 else f"Every {days} days"
    if every_seconds % 3600 == 0:
        hours = every_seconds // 3600
        return "Hourly" if hours == 1 else f"Every {hours} hours"
    if every_seconds % 60 == 0:
        minutes = every_seconds // 60
        return "Every minute" if minutes == 1 else f"Every {minutes} minutes"
    return f"Every {every_seconds} seconds"


def make_item(
    *,
    id: str,
    kind: str,
    name: str,
    text: str | None = None,
    who: list[dict[str, Any]],
    scope: str,
    project: dict[str, Any] | None,
    when_words: str,
    when_raw: dict[str, Any],
    timezone: str | None,
    next_at: str | None,
    next_times: list[str],
    status: str,
    status_reason: str | None = None,
    created_by: str = "unknown",
    created_by_id: str | None = None,
    approved_by: str | None = None,
    approval: dict[str, Any] | None = None,
    last_firing: dict[str, Any] | None = None,
    system_kind: str | None = None,
    collapse_group: str | None = None,
    archived_project: bool = False,
    time_critical: bool = False,
    ended_at: str | None = None,
) -> dict[str, Any]:
    return {
        "id": id,
        "kind": kind,
        "system_kind": system_kind,
        "collapse_group": collapse_group,
        "name": name,
        "text": text if text is not None else name,
        "who": who,
        "scope": scope,
        "project": project,
        "when_words": when_words,
        "when_raw": when_raw,
        "timezone": timezone,
        "next_at": next_at,
        "next_times": next_times,
        "status": status,
        "status_reason": status_reason,
        "created_by": created_by or "unknown",
        "created_by_id": created_by_id,
        "approved_by": approved_by,
        "approval": approval,
        "last_firing": last_firing,
        "archived_project": archived_project,
        "time_critical": time_critical,
        "ended_at": ended_at,
    }


def make_history(
    *,
    id: str,
    kind: str,
    schedule_id: str | None,
    name: str,
    who: list[dict[str, Any]],
    scope: str,
    project: dict[str, Any] | None,
    fired_at: str,
    slot: str | None,
    outcome: str,
    summary: str | None = None,
    cost_usd: float | None = None,
    system_kind: str | None = None,
    collapse_group: str | None = None,
) -> dict[str, Any]:
    return {
        "id": id,
        "kind": kind,
        "system_kind": system_kind,
        "collapse_group": collapse_group,
        "schedule_id": schedule_id,
        "name": name,
        "who": who,
        "scope": scope,
        "project": project,
        "fired_at": fired_at,
        "slot": slot,
        "outcome": outcome,
        "summary": summary,
        "cost_usd": cost_usd,
    }
