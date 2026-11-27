"""The installation's operational timezone, selected before the process starts.

Storage and wire timestamps stay UTC instants. Every operational human date,
hour and day bucket converts through this module. Technical zones (cron
schedules, provider wire formats, receipts, per-metric configuration) keep
their own explicitly labelled zones and are not reinterpreted here.
"""

from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from datetime import date, datetime, timedelta, timezone
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from qorqut_operations.contracts import DomainError

ENVIRONMENT_TIMEZONE = os.environ.get("QORQUT_TIMEZONE", "UTC")
try:
    ZoneInfo(ENVIRONMENT_TIMEZONE)
except (ValueError, ZoneInfoNotFoundError) as exc:
    raise ValueError("QORQUT_TIMEZONE must name an installed IANA timezone, for example UTC") from exc
# The owner's choice (Settings) comes first, then QORQUT_TIMEZONE, then UTC. It changes at runtime, so every reader asks
# ``current_zone()``/``current_timezone()``/``current_label()`` instead of keeping a copy.
_owner = {"name": None}
# The last browser zone the dashboard reported. Agent-facing text ("the owner's zone") prefers it, because that is the
# clock the owner reads; Settings > Timezone applies while no browser has been seen since the app started.
_browser = {"name": None}


def valid_zone(name):
    """The installed IANA zone named ``name``, or a DomainError. Names that only resolve to a file path are refused."""
    if (isinstance(name, str) and name == name.strip() and 0 < len(name) <= 64 and re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}", name)):
        try:
            ZoneInfo(name)
            return name
        except (ValueError, ZoneInfoNotFoundError, OSError):
            pass
    raise DomainError("validation_error", "timezone must name an installed IANA timezone, for example America/Puerto_Rico",
                      field_errors={"timezone": "unknown timezone"})


def set_owner_timezone(name):
    """Apply (or with None, clear) the owner's chosen zone to this process at once."""
    _owner["name"] = None if name is None else valid_zone(name)


def owner_timezone():
    return _owner["name"]


def timezone_source():
    """Where the effective zone comes from: ``owner``, ``environment`` (QORQUT_TIMEZONE set) or ``default``."""
    if _owner["name"]:
        return "owner"
    return "environment" if "QORQUT_TIMEZONE" in os.environ else "default"


def current_timezone():
    return _owner["name"] or ENVIRONMENT_TIMEZONE


def current_zone():
    return ZoneInfo(current_timezone())


def current_label():
    return current_timezone() + " time"


def set_agent_timezone(name):
    """Apply (or with None, clear) the last browser zone the dashboard reported to agent-facing text."""
    _browser["name"] = None if name is None else valid_zone(name)


def browser_timezone():
    """The last browser zone reported, or None when none has been seen since the app started."""
    return _browser["name"]


def agent_timezone():
    """The zone agents state a time in: the last browser zone seen, else the installation's zone."""
    return _browser["name"] or current_timezone()


def agent_zone():
    return ZoneInfo(agent_timezone())


def agent_label():
    return agent_timezone() + " time"


def __getattr__(name):
    # Compatibility for ``local_time.TIMEZONE``/``ZONE``/``LABEL`` attribute reads: always the live value. A
    # ``from local_time import ZONE`` still copies the value of that moment, so callers use the getters.
    getters = {"TIMEZONE": current_timezone, "ZONE": current_zone, "LABEL": current_label}
    if name in getters:
        return getters[name]()
    raise AttributeError(name)


REAL_TIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}))?$")
REAL_TIME_SCHEMA = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}(T\d{2})?$",
                    "description": instruction_text('local-time-optional-occurrence-in-the-installation-timezone-returned')}


def instant(value):
    """Parse a stored UTC/offset timestamp; naive or invalid values return None."""
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo else None


def local(value, zone=None):
    parsed = instant(value)
    return parsed.astimezone(zone or current_zone()) if parsed else None


def local_date(value, zone=None):
    """Operational calendar date of an instant, or None when unknown."""
    parsed = local(value, zone)
    return parsed.date().isoformat() if parsed else None


def local_hour(value, zone=None):
    parsed = local(value, zone)
    return parsed.hour if parsed else None


def today(clock):
    now = clock()
    if isinstance(now, str):
        now = instant(now)
    return now.astimezone(current_zone()).date()


def utc_text(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def now_view(clock):
    """Server instant plus the configured local date/hour it represents."""
    now = clock()
    if isinstance(now, str):
        now = instant(now)
    here = now.astimezone(current_zone())
    return {"timezone": current_timezone(), "label": current_label(), "server_instant": utc_text(now),
            "local_date": here.date().isoformat(), "local_hour": here.hour, "utc_offset": here.strftime("%z")}


def _exists(wall):
    # Attaching ZoneInfo alone accepts imaginary times. A UTC round trip verifies the wall fields.
    return wall.astimezone(timezone.utc).astimezone(current_zone()).replace(tzinfo=None) == wall.replace(tzinfo=None)


def _day_start(local_day):
    """First real minute of a local date, including zones whose DST gap starts at midnight."""
    midnight = datetime(local_day.year, local_day.month, local_day.day, tzinfo=current_zone())
    for minutes in range(24 * 60):
        candidate = midnight + timedelta(minutes=minutes)
        if _exists(candidate):
            return candidate
    raise DomainError("validation_error", "This calendar date does not exist in " + current_timezone(),
                      field_errors={"real_time": "nonexistent date"})


def parse_real_time(value, clock):
    """Validate an operational day/hour. DST folds select the first occurrence; gaps are refused."""
    match = REAL_TIME.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise DomainError("validation_error", "real_time must be YYYY-MM-DD or YYYY-MM-DDTHH in " + current_timezone(),
                          field_errors={"real_time": "invalid format"})
    year, month, day_, hour = match.groups()
    try:
        local_day = date(int(year), int(month), int(day_))
    except ValueError as exc:
        raise DomainError("validation_error", "real_time is not a valid calendar date",
                          field_errors={"real_time": "invalid date"}) from exc
    if hour is not None and not 0 <= int(hour) <= 23:
        raise DomainError("validation_error", "real_time hour must be 00-23", field_errors={"real_time": "invalid hour"})
    now = clock()
    if isinstance(now, str):
        now = instant(now)
    here = now.astimezone(current_zone())
    start = (_day_start(local_day) if hour is None else
             datetime(local_day.year, local_day.month, local_day.day, int(hour), tzinfo=current_zone(), fold=0))
    if not _exists(start):
        raise DomainError("validation_error", "This local hour does not exist in " + current_timezone(),
                          field_errors={"real_time": "nonexistent hour"})
    if local_day > here.date() or (hour is not None and start.astimezone(timezone.utc) > now.astimezone(timezone.utc)):
        raise DomainError("validation_error", "real_time cannot be in the future (" + current_timezone() + ")",
                          field_errors={"real_time": "future"})
    return {"real_date": local_day.isoformat(), "real_hour": None if hour is None else int(hour),
            "time_precision": "hour" if hour is not None else "day", "time_zone": current_timezone(),
            # Index anchor only: the start of that local day/hour, never shown as an exact time.
            "occurred_at": utc_text(start)}


def recorded_time(recorded_at):
    """Occurrence fields for an action that happened at its recording instant."""
    here = local(recorded_at)
    if here is None:
        raise DomainError("validation_error", "Occurrence requires a timestamp with an explicit offset")
    return {"real_date": here.date().isoformat(), "real_hour": here.hour, "time_precision": "instant",
            "time_zone": current_timezone(), "occurred_at": recorded_at}


def day_bounds(local_day):
    """UTC bounds of one local day, which may be 23 or 25 hours across DST."""
    return utc_text(_day_start(local_day)), utc_text(_day_start(local_day + timedelta(days=1)))
