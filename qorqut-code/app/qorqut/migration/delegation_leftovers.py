from __future__ import annotations

from qorqut_operations.contracts import utc_now
from qorqut.migration._upgrade_archive import tables


def acknowledge_assignment_deliveries(connection, *, now=None) -> int:
    """Nothing shows an assignment any more, so an open delivery about one would stay open for good. Returns how many were."""
    if not {'inbox_events', 'inbox_deliveries'} <= tables(connection):
        return 0
    return connection.execute(
        'UPDATE inbox_deliveries SET acknowledged_at=?, outcome=COALESCE(outcome, ?) WHERE acknowledged_at IS NULL AND event_id IN '
        '(SELECT id FROM inbox_events WHERE source_type=?)',
        (now or utc_now(), 'delegation removed', 'operational_assignments')).rowcount
