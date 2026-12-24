"""The public short ID of an inbox event, and the argument form every operation that takes an event ID shares."""
from __future__ import annotations

from qorqut_operations.application.plans import PUBLIC_ID
from qorqut_operations.records import public_ids
from qorqut_operations.records.public_inputs import INBOX_EVENT_KIND

# An integer, or a string ``records.public_inputs`` turns into one before this schema validates. A string it cannot
# resolve stays one, so the operation finds no such event.
EVENT_ID = {'x-record': INBOX_EVENT_KIND, 'anyOf': [{'type': 'integer', 'minimum': 1}, PUBLIC_ID,
                                                    {'type': 'string', 'pattern': '^[1-9][0-9]{0,17}$'}]}


def names(uow, events):
    """``{event id: public id}``, drawing and registering the ones shown for the first time."""
    found = {}
    for event in events:
        row = uow.connection.execute('SELECT id FROM public_ids WHERE kind=? AND target=?',
                                     (INBOX_EVENT_KIND, str(event))).fetchone()
        if row is not None:
            found[event] = row[0]
    missing = [event for event in events if event not in found]
    if not missing:
        return found

    def draw(unit):
        return {event: public_ids.public_id(unit.connection, INBOX_EVENT_KIND, str(event)) for event in missing}

    drawn = draw(uow) if uow.writable else uow.database.write_if_needed(draw, operation='inbox.event_ids')
    return {**found, **drawn}
