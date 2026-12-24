"""What delegation leaves in the rows that stay, settled on any install and for any count.

Delegation announced each assignment to its parent through the inbox: an event whose ``source_type`` is
``operational_assignments``, delivered to the agent. Events are immutable and stay; a delivery still unacknowledged would
now stay pending for good, because nothing shows or settles an assignment any more. ``acknowledge_assignment_deliveries``
acknowledges every such delivery, with the outcome ``delegation removed``. Running it again, or on a store with no such
delivery, changes nothing.

It is one of the upgrade's own steps, run once before the schema transforms of the removal (see ``upgrade.apply``), in the
same transaction. It is data only and has no reverse: an acknowledgement stays settled."""
from __future__ import annotations

from qorqut_operations.contracts import utc_now

SOURCE = 'operational_assignments'
OUTCOME = 'delegation removed'


def acknowledge_assignment_deliveries(connection, *, now=None) -> int:
    """Acknowledge the unacknowledged deliveries of events about assignments; the number acknowledged."""
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'inbox_events', 'inbox_deliveries'} <= tables:
        return 0
    return connection.execute(
        "UPDATE inbox_deliveries SET acknowledged_at=?, outcome=COALESCE(outcome, ?) WHERE acknowledged_at IS NULL AND event_id IN "
        "(SELECT id FROM inbox_events WHERE source_type=?)", (now or utc_now(), OUTCOME, SOURCE)).rowcount
