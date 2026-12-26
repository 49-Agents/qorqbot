from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from qorqut_operations.contracts import DomainError

HTTP_CODES = {401: "calendar_auth_required", 403: "forbidden", 404: "not_found", 412: "revision_conflict"}


def digest(value, separators=None):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=separators).encode()).hexdigest()


def invalid(message):
    raise DomainError("validation_error", message)


def instant(value):
    """A ``date`` for a 10-character value, else an aware ``datetime``."""
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.utcoffset() is not None:
            return moment
    except (ValueError, TypeError):
        pass
    invalid("Use an ISO date or a date-time with a UTC offset")


def validate_event(fields):
    zone = fields.get("timezone")
    if zone:
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            invalid("Use an IANA timezone such as America/New_York")
    if "start" in fields and "end" in fields:
        start, end = instant(fields["start"]), instant(fields["end"])
        if type(start) is not type(end) or end <= start:
            invalid("Event end must follow start, with matching date/date-time types")
        if isinstance(start, datetime) and fields.get("recurrence") and not zone:
            invalid("Timed recurring events require a timezone")
    for line in fields.get("recurrence", []):
        if "\n" in line or "\r" in line or re.split("[:;]", line)[0] not in {"RRULE", "EXDATE", "RDATE"}:
            invalid("Recurrence accepts RRULE, EXDATE and RDATE lines")


def window(args):
    """``(start, end)`` of a listing as aware datetimes; a date means midnight UTC."""
    start, end = (moment if isinstance(moment, datetime) else datetime.combine(moment, time.min, timezone.utc)
                  for moment in (instant(args["start"]), instant(args["end"])))
    if not start < end <= start + timedelta(days=366):
        invalid("List events in a range of up to 366 days")
    return start, end


class Provider:
    def __init__(self, identity, config, *, transport=None):
        self.identity, self.config = identity, config
        self.client = httpx.Client(timeout=30, transport=transport, follow_redirects=False)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def guest_changes(self, calendar_id):
        """None when this connection invites the guests of ``calendar_id`` itself, else the refusal text."""
        return None

    def find_created(self, calendar_id, request_key):
        """The event, shaped as ``get`` returns it, that a create with ``request_key`` made; ``not_found`` when none."""
        raise NotImplementedError

    def request(self, method, url, *, allowed=(), **kwargs):
        try:
            response = self.client.request(method, url, **kwargs)
        except httpx.HTTPError:
            raise DomainError("provider_unavailable", "Calendar provider did not respond. Read current state before "
                              "retrying a change with the same request key.") from None
        status = response.status_code
        if status not in allowed and not 200 <= status < 300:
            error = DomainError(HTTP_CODES.get(status, "calendar_provider_error"),
                                f"Calendar provider returned HTTP {status}")
            error.status = status  # read by the host only
            raise error
        if len(response.content) > 8 * 1024 * 1024:
            raise DomainError("result_too_large", "Calendar response is too large; use a shorter date range")
        return response

    def shape(self, event, calendar_id):
        return {**event, "connection_id": self.identity, "calendar_id": calendar_id}

    def fingerprint(self, args):
        return digest(args)
