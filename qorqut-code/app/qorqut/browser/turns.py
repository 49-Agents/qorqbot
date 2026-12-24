"""What is left of the durable browser turns: expiring the rows that older versions left behind.

A browser turn was an exclusive, leased hold on a configured browser, taken by a delegated worker's assignment. Delegation is
gone and every configured browser is lease-free now (``BrowserAccess`` takes no turn, lease or fence), so nothing queues for
a browser or holds one. The rows of earlier use stay in ``browser_turns`` as history; on every start ``recover`` releases
any that is still queued or owning, so none keeps a browser looking busy."""

from __future__ import annotations

from datetime import datetime, timezone

from qorqut_operations.contracts import DomainError, utc_now

_LIVE = ("queued", "owning")


def _now(value=None):
    value = value or utc_now()
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise DomainError("validation_error", "Browser turn time must include a timezone")
    return parsed.astimezone(timezone.utc)


class BrowserTurnQueue:
    def __init__(self, *, clock=utc_now):
        self.clock = clock

    def recover(self, uow, *, now=None):
        """Release every turn still queued or owning; returns how many."""
        uow.require_write()
        stamp = _now(now or self.clock()).isoformat(timespec="microseconds").replace("+00:00", "Z")
        return uow.connection.execute(
            "UPDATE browser_turns SET state='released',lease_id=NULL,lease_until=NULL,command_id=NULL,command_until=NULL,"
            "reason='browser turns are not used any more',released_at=?,updated_at=?,revision=revision+1 "
            "WHERE state IN ('queued','owning')", (stamp, stamp)).rowcount
