from datetime import date, datetime, time, timedelta, timezone
import logging

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError

from qorqut.extension_contacts import ContactTime

from . import invite
from .alerts import event_pages, event_start

LOG = logging.getLogger(__name__)

MOST_ATTENDEES = 20
SPAN = timedelta(days=90)  # range of one provider read; adapters take up to 366 days
PAGES = 50


def read(calendar, addresses, since):
    """The newest contact at or after ``since`` with each email address; raises only when no connection can be read."""
    wanted = {item.value: item for item in addresses if item.kind == "email"}
    if not wanted:
        return []
    now = datetime.now(timezone.utc)
    config = calendar.config()
    own = set().union(*(invite.addresses(settings) for settings in config.values() if isinstance(settings, dict)))
    held, failures = [], []
    for connection_id in config:
        try:
            with calendar.provider(connection_id, config) as provider:
                for listed in provider.calendars():
                    own.update(filter(None, map(_email, listed.get("organizers") or ())))
                    held += _ended_events(provider, listed["id"], since, now)
        except Exception as error:  # the error's text could hold an address
            LOG.warning("Contact times: a calendar connection could not be read (%s)",
                        getattr(error, "code", type(error).__name__))
            failures.append(error)
    if failures and len(failures) == len(config):
        raise failures[-1]
    newest = {}
    for ended, event in held:  # judged only now, when all the owner's addresses are known
        for email in _present(event, own) & wanted.keys():
            newest[email] = max(ended, newest.get(email, ended))
    return [ContactTime(wanted[email], at) for email, at in newest.items()]


def _ended_events(provider, calendar_id, since, now):
    """``(end, event)`` of the events that ended between ``since`` and ``now``."""
    start = since
    while start < now:
        end = min(start + SPAN, now)
        window = {"calendar_id": calendar_id, "start": start.isoformat(), "end": end.isoformat(), "limit": 200}
        for page in event_pages(provider, window, PAGES):
            if page is None:
                raise DomainError("result_too_large", "A calendar has too many events to read")
            for event in page["events"]:
                ended = _ended(event, now)
                if ended is not None and ended >= since:
                    yield ended, event
        start = end


def _email(value):
    return str(value or "").strip().lower().removeprefix("mailto:")


def _present(event, own):
    """The addresses the event was a contact with; empty when it does not count."""
    attendees = event.get("attendees") or []
    if event.get("status") == "cancelled" or len(attendees) > MOST_ATTENDEES:
        return set()
    # A calendar file may name the organizer apart; an attendee row of theirs overrides the unanswered entry.
    answers = {_email(event.get("organizer")): None,
               **{_email(row.get("email")): row.get("status") for row in attendees}}
    present = {address for address, answer in answers.items() if answer != "declined"}
    return present if present & own else set()


def _ended(event, now):
    """The UTC end of an event that is over, else None; an all-day ``end`` is the day after its last one."""
    value = event.get("end")
    if isinstance(value, str) and len(value) == 10:
        midnight = datetime.combine(date.fromisoformat(value), time.min, local_time.current_zone())
        return (midnight - timedelta(seconds=1)).astimezone(timezone.utc) if midnight <= now else None
    ended = event_start(value)
    return ended if ended is not None and ended <= now else None
