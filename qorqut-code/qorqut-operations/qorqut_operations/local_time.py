from __future__ import annotations

from datetime import date, datetime, timezone
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError, utc_text

ENVIRONMENT_TIMEZONE = os.environ.get("QORQUT_TIMEZONE", "UTC")
try:
    ZoneInfo(ENVIRONMENT_TIMEZONE)
except (ValueError, ZoneInfoNotFoundError) as error:
    raise ValueError("QORQUT_TIMEZONE must name an installed IANA timezone, for example UTC") from error
_owner = {"name": None}  # can change while the program runs, so ask the ``current_*`` functions each time

REAL_TIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}))?$")
REAL_TIME_SCHEMA = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}(T\d{2})?$",
                    "description": instruction_text("local-time-optional-occurrence-in-the-installation-timezone-returned")}


def _invalid(message, field, problem):
    return DomainError("validation_error", message, field_errors={field: problem})


def valid_zone(name):
    if isinstance(name, str) and len(name) <= 64 and re.fullmatch(r"[\w+\-]+(/[\w+\-]+){0,2}", name, re.ASCII):
        try:
            ZoneInfo(name)
            return name
        except (ValueError, ZoneInfoNotFoundError, OSError):
            pass
    raise _invalid("timezone must name an installed IANA timezone, for example America/Puerto_Rico", "timezone", "unknown timezone")


def set_owner_timezone(name):
    _owner["name"] = None if name is None else valid_zone(name)


def owner_timezone():
    return _owner["name"]


def timezone_source():
    if owner_timezone():
        return "owner"
    return "environment" if "QORQUT_TIMEZONE" in os.environ else "default"


def current_timezone():
    return owner_timezone() or ENVIRONMENT_TIMEZONE


def current_zone():
    return ZoneInfo(current_timezone())


def current_label():
    return current_timezone() + " time"


def __getattr__(name):
    if name == "TIMEZONE":
        return current_timezone()
    if name == "ZONE":
        return current_zone()
    if name == "LABEL":
        return current_label()
    raise AttributeError(name)


def instant(value):
    """An aware datetime, or None when ``value`` is invalid or names no offset."""
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if value.tzinfo else None


def _clock_instant(clock):
    now = clock()
    return instant(now) if isinstance(now, str) else now


def local(value, zone=None):
    moment = instant(value)
    return moment and moment.astimezone(zone or current_zone())


def shown(value, zone=None):
    here = local(value, zone)
    return here.strftime("%Y-%m-%d %H:%M %Z") if here else value


def local_date(value, zone=None):
    here = local(value, zone)
    return here and here.date().isoformat()


def local_hour(value, zone=None):
    here = local(value, zone)
    return here and here.hour


def today(clock):
    return _clock_instant(clock).astimezone(current_zone()).date()


def now_view(clock):
    now = _clock_instant(clock)
    here = now.astimezone(current_zone())
    return {"timezone": current_timezone(), "label": current_label(), "server_instant": utc_text(now),
            "local_date": here.date().isoformat(), "local_hour": here.hour, "utc_offset": here.strftime("%z")}


def _real(year, month, day, hour=0, minute=0):
    """That wall time in the current zone (the first of two), or None when a DST gap skips it."""
    wall = datetime(year, month, day, hour, minute, tzinfo=current_zone())
    returned = wall.astimezone(timezone.utc).astimezone(wall.tzinfo)
    return wall if returned.replace(tzinfo=None) == wall.replace(tzinfo=None) else None


def _day_start(day):
    # Some zones skip midnight itself.
    for minute in range(24 * 60):
        if start := _real(day.year, day.month, day.day, *divmod(minute, 60)):
            return start
    raise _invalid("This calendar date does not exist in " + current_timezone(), "real_time", "nonexistent date")


def parse_real_time(value, clock):
    """``occurred_at`` is the start of the day or hour, for ordering only."""
    parts = REAL_TIME.fullmatch(value) if isinstance(value, str) else None
    if not parts:
        raise _invalid("real_time must be YYYY-MM-DD or YYYY-MM-DDTHH in " + current_timezone(), "real_time", "invalid format")
    *ymd, hour = (None if part is None else int(part) for part in parts.groups())
    try:
        day = date(*ymd)
    except ValueError as exc:
        raise _invalid("real_time is not a valid calendar date", "real_time", "invalid date") from exc
    if hour is not None and hour > 23:
        raise _invalid("real_time hour must be 00-23", "real_time", "invalid hour")
    now = _clock_instant(clock)
    start = _day_start(day) if hour is None else _real(*ymd, hour)
    if start is None:
        raise _invalid("This local hour does not exist in " + current_timezone(), "real_time", "nonexistent hour")
    # Aware datetimes of one zone compare by wall time, so the instants are compared in UTC.
    if day > now.astimezone(start.tzinfo).date() or hour is not None and start.astimezone(timezone.utc) > now.astimezone(timezone.utc):
        raise _invalid("real_time cannot be in the future (" + current_timezone() + ")", "real_time", "future")
    return {"real_date": day.isoformat(), "real_hour": hour, "time_precision": "day" if hour is None else "hour",
            "time_zone": current_timezone(), "occurred_at": utc_text(start)}


def recorded_time(recorded_at):
    here = local(recorded_at)
    if here is None:
        raise DomainError("validation_error", "Occurrence requires a timestamp with an explicit offset")
    return {"real_date": here.date().isoformat(), "real_hour": here.hour, "time_precision": "instant",
            "time_zone": current_timezone(), "occurred_at": recorded_at}
