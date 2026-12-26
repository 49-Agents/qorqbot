"""Qorqbot's calendars as a source of contact times (``qorqut/calendar/contacts.py``): which events were contact, and
when."""
from datetime import datetime, timedelta, timezone
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations import local_time
from qorqut_operations.contracts import DomainError

from qorqut.calendar.contacts import read
from qorqut.calendar.operations import CalendarOperations
from qorqut.calendar.providers import Provider, window
from qorqut.extension_contacts import Address, ContactTime

ME = "me@example.com"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
SINCE = NOW - timedelta(days=400)


def person(name):
    return Address("email", f"{name}@example.com")


def event(*attendees, ended=timedelta(days=1), end=None, status="confirmed", answers=None, organizer=ME):
    """An event as the adapters shape it; ``ended`` is how long ago it ended."""
    answers = answers or {}
    return {"end": end or (NOW - ended).isoformat(), "status": status, "organizer": organizer,
            "attendees": [{"email": f"{name}@example.com", "status": answers.get(name, "accepted")} for name in attendees]}


class Calendars:
    """Connections of a stand-in adapter: ``events[connection]`` is one calendar's events, or the error it raises."""

    def __init__(self, **events):
        self.events, self.ranges = events, []
        calendars = self

        class Adapter(Provider):
            def calendars(self):
                if isinstance(calendars.events[self.identity], Exception):
                    raise calendars.events[self.identity]
                return [{"id": "main", "organizers": ["Alias@example.com"]}]

            def events(self, args):
                calendars.ranges.append((window(args), args.get("cursor")))     # the adapters' own range check
                start = int(args.get("cursor") or 0)
                rows = calendars.events[self.identity]
                return {"events": rows[start:start + 2], "next_cursor": str(start + 2) if start + 2 < len(rows) else None}

        config = {name: {"provider": "fake", "email": ME} for name in events}
        self.operations = CalendarOperations(None, config=config, providers={"fake": Adapter})

    def read(self, *people, since=SINCE):
        return {item.address: item.at for item in read(self.operations, people, since)}


class CalendarContactTests(unittest.TestCase):
    def test_an_ended_event_that_neither_side_declined_is_contact_at_its_end(self):
        calendars = Calendars(work=[
            event("dana", ended=timedelta(days=9)), event("dana", ended=timedelta(days=3)),
            event("still_going", ended=-timedelta(hours=1)),
            event("called_off", status="cancelled"),
            event("said_no", "other", answers={"said_no": "declined"}),
            event("owner_said_no", "me", answers={"me": "declined"}),
            event("crowd", *(f"guest{number}" for number in range(20))),
            event("dinner", "me", *(f"guest{number}" for number in range(18)), answers={"dinner": "needsAction"},
                  organizer="host@example.com"),
            event("colleague", organizer="boss@example.com"),           # a shared calendar's meeting, without the owner
            event("by_alias", organizer="MAILTO:alias@example.com"),
            event("me", organizer="outlook@example.com"),               # an organizer who is not listed as an attendee
            {**event(), "attendees": [{"email": "MAILTO:Written@Example.com", "status": "accepted"}]}])
        names = ("dana", "still_going", "called_off", "said_no", "owner_said_no", "crowd", "dinner", "colleague",
                 "by_alias", "written", "outlook", "absent")
        self.assertEqual(calendars.read(*map(person, names)),
                         {person("dana"): NOW - timedelta(days=3), person("dinner"): NOW - timedelta(days=1),
                          person("by_alias"): NOW - timedelta(days=1), person("written"): NOW - timedelta(days=1),
                          person("outlook"): NOW - timedelta(days=1)})

    def test_an_all_day_event_counts_on_its_last_day_in_the_installations_time_zone(self):
        today = NOW.astimezone(local_time.current_zone()).date()
        calendars = Calendars(work=[event("dana", end=today.isoformat()),                        # it was yesterday
                                    event("lee", end=(today + timedelta(days=1)).isoformat())])  # it is today
        found = calendars.read(person("dana"), person("lee"))
        self.assertEqual(list(found), [person("dana")])
        self.assertEqual(found[person("dana")].astimezone(local_time.current_zone()).date(), today - timedelta(days=1))

    def test_a_long_span_is_read_in_ranges_the_adapters_take_and_every_page_is_followed(self):
        calendars = Calendars(work=[event("a"), event("b"), event("c")])
        self.assertEqual(set(calendars.read(person("c"))), {person("c")})
        first = [bounds for bounds, cursor in calendars.ranges if not cursor]
        self.assertEqual((first[0][0], first[-1][1] >= NOW), (SINCE, True))
        self.assertEqual([end for _, end in first[:-1]], [start for start, _ in first[1:]])
        self.assertEqual(sum(1 for _, cursor in calendars.ranges if cursor), len(first))

    def test_a_connection_that_fails_leaves_the_others_and_all_failing_raises(self):
        down = DomainError("calendar_auth_required", "Connect again")
        with self.assertLogs("qorqut.calendar.contacts", "WARNING"):
            self.assertEqual(Calendars(broken=down, work=[event("dana")]).read(person("dana")),
                             {person("dana"): NOW - timedelta(days=1)})
        with self.assertLogs("qorqut.calendar.contacts", "WARNING"), self.assertRaises(DomainError) as caught:
            Calendars(broken=down).read(person("dana"))
        self.assertIs(caught.exception, down)
        self.assertEqual(Calendars().read(person("dana")), {})

    def test_phone_numbers_alone_read_no_calendar(self):
        calendars = Calendars(work=DomainError("calendar_auth_required", "Connect again"))
        self.assertEqual(read(calendars.operations, (Address("phone", "+15551230001"),), SINCE), [])


if __name__ == "__main__":
    unittest.main()
