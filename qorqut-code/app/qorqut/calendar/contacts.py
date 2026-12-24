"""Qorqbot's own calendars as the ``calendar`` source of the contact-times door (``qorqut.extension_contacts``).

A contact is an event that has ended and was not cancelled, in which the owner took part, and on which an asked email
address is its organizer or an attendee, and did not decline. A calendar file names the organizer apart from the
attendees and may not list them as one. The owner took part when one of their addresses is among those people and did not
decline: a colleague's meeting in a calendar the owner can merely see does not count. Its time is the event's end; for an
all-day event, the last moment of its last day in the installation's time zone. An event with more than
``MOST_ATTENDEES`` attendees is not a contact.

Every calendar of every configured connection is read through the adapters the ``calendar_*`` tools use, by the host
itself and so without an agent's grant. Only asked addresses and end times leave this module."""
from datetime import date, datetime, time, timedelta, timezone
import logging

from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError

from qorqut.extension_contacts import ContactTime

from . import invite
from .alerts import event_start

LOG = logging.getLogger(__name__)

MOST_ATTENDEES = 20
SPAN = timedelta(days=90)   # one read's range: the adapters take up to 366 days, and a busy year is too big an answer
PAGES = 50


def read(calendar, addresses, since):
    """The newest contact with each email address of ``addresses`` at or after ``since``; ``calendar`` is the runtime's
    ``CalendarOperations``. A connection that cannot be read leaves the others; when none can be, this raises."""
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
                    for event in _events(provider, listed["id"], since, now):
                        ended = _ended(event, now)
                        if ended is not None and ended >= since:
                            held.append((ended, event))
        except Exception as error:  # noqa: BLE001 - one connection's fault; its text could hold an address
            LOG.warning("Contact times: a calendar connection could not be read (%s)",
                        getattr(error, "code", type(error).__name__))
            failures.append(error)
    if failures and len(failures) == len(config):
        raise failures[-1]
    newest = {}
    for ended, event in held:           # judged only now, when every address of the owner is known
        for email in _present(event, own) & wanted.keys():
            newest[email] = max(ended, newest.get(email, ended))
    return [ContactTime(wanted[email], at) for email, at in newest.items()]


def _events(provider, calendar_id, since, now):
    """Every event of one calendar between ``since`` and ``now``."""
    start = since
    while start < now:
        end = min(start + SPAN, now)
        window = {"calendar_id": calendar_id, "start": start.isoformat(), "end": end.isoformat(), "limit": 200}
        cursor = None
        for _ in range(PAGES):
            page = provider.events({**window, "cursor": cursor} if cursor else window)
            yield from page["events"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
        else:
            raise DomainError("result_too_large", "A calendar has too many events to read")
        start = end


def _email(value):
    """An organizer's or attendee's address, lower-cased; a calendar file may write ``mailto:`` in any case."""
    text = str(value or "").strip().lower()
    return text.removeprefix("mailto:")


def _present(event, own):
    """The addresses this event was a contact with: its organizer and its attendees, without those who declined. None
    when the event was cancelled or has too many attendees, or the owner took no part in it (``own`` are the owner's
    addresses)."""
    attendees = event.get("attendees") or []
    if event.get("status") == "cancelled" or len(attendees) > MOST_ATTENDEES:
        return set()
    answers = {_email(event.get("organizer")): None,            # an attendee entry of the organizer keeps its answer
               **{_email(row.get("email")): row.get("status") for row in attendees}}
    present = {address for address, answer in answers.items() if answer != "declined"}
    return present if present & own else set()


def _ended(event, now):
    """When the event ended, as UTC, or None while it has not. An all-day event's ``end`` is the day after its last one."""
    value = event.get("end")
    if not isinstance(value, str) or len(value) != 10:
        ended = event_start(value)          # the reading of a timed value; a floating time is in the installation's zone
        return ended if ended is not None and ended <= now else None
    midnight = datetime.combine(date.fromisoformat(value), time.min, local_time.current_zone())
    return (midnight - timedelta(seconds=1)).astimezone(timezone.utc) if midnight <= now else None
