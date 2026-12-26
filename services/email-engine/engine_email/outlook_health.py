import json
import math
import time
from datetime import datetime, timezone

MAX_AGE = 120  # Seconds.
STATUSES = {"healthy", "unavailable", "login_required", "unknown"}
REASONS = {"healthy", "connection_failed", "mailbox_not_ready", "login_required", "configuration_error",
    "restart_failed", "maintenance"}


def read_health(path, account_ref, *, now=None):
    unknown = {"status": "unknown", "checked_at": None, "reason": "health_unavailable"}
    try:
        with path.open("rb") as source:
            raw = source.read(4097)
        data = json.loads(raw) if len(raw) <= 4096 else {}
        status, reason, checked = data.get("status"), data.get("reason"), data["checked_at"]
        if (data.get("account_ref") != account_ref or status not in STATUSES or reason not in REASONS
                or type(checked) not in (int, float) or not math.isfinite(checked)):
            return unknown
        stamp = datetime.fromtimestamp(checked, timezone.utc).isoformat()
        if not 0 <= (time.time() if now is None else now) - checked <= MAX_AGE:
            return {**unknown, "checked_at": stamp, "reason": "health_stale"}
        return {"status": status, "checked_at": stamp, "reason": reason}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return unknown
