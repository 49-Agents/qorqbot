"""What is left of the durable browser turns: expiring the rows that older versions left behind.

A browser turn was an exclusive, leased hold on a configured browser, taken by a delegated worker's assignment. Delegation is
gone and every configured browser is lease-free now (``BrowserAccess`` takes no turn, lease or fence), so nothing queues for
a browser or holds one. The rows of earlier use stay in ``browser_turns`` as history; on every start ``recover`` releases
any that is still queued or owning, so none keeps a browser looking busy."""

from __future__ import annotations

from qorqut_operations.contracts import utc_now


class BrowserTurnQueue:
    def recover(self, uow):
        """Release every turn still queued or owning; returns how many."""
        uow.require_write()
        stamp = utc_now()
        return uow.connection.execute(
            "UPDATE browser_turns SET state='released',lease_id=NULL,lease_until=NULL,command_id=NULL,command_until=NULL,"
            "reason='browser turns are not used any more',released_at=?,updated_at=?,revision=revision+1 "
            "WHERE state IN ('queued','owning')", (stamp, stamp)).rowcount
