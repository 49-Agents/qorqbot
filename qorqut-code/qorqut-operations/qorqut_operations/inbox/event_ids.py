from qorqut_operations.application.plans import PUBLIC_ID
from qorqut_operations.records.public_ids import name_of, public_id
from qorqut_operations.records.public_inputs import INBOX_EVENT_KIND

# ``records.public_inputs`` turns a string into the number before validation, or leaves one that names no event.
EVENT_ID = {"x-record": INBOX_EVENT_KIND, "anyOf": [{"type": "integer", "minimum": 1}, PUBLIC_ID,
                                                    {"type": "string", "pattern": "^[1-9][0-9]{0,17}$"}]}


def names(uow, events):
    """The public id of each event; draws those that have none, if need be in a transaction of its own."""
    found = {event: name_of(uow.connection, INBOX_EVENT_KIND, str(event)) for event in events}
    missing = [event for event, name in found.items() if name is None]

    def draw(unit):
        return {event: public_id(unit.connection, INBOX_EVENT_KIND, str(event)) for event in missing}

    if missing:
        found |= draw(uow) if uow.writable else uow.database.write_if_needed(draw, operation="inbox.event_ids")
    return found
