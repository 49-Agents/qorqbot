"""The Fastmail calendar list: the principal and calendar-home URLs are found once and remembered per connection.

A fake CalDAV server answers through ``httpx.MockTransport``; nothing here contacts Fastmail or any network, and the login and
app password are made-up values. Remembering the two discovered URLs saves their two PROPFINDs on every later list; calendar
names are still read from the home every time, and an answer that says a remembered URL is gone makes the connection discover
it once more before the error is reported.
"""
import base64
from datetime import datetime
import unittest
from urllib.parse import urlsplit

import httpx
from icalendar import Calendar, Event, vCalAddress

import sys
from pathlib import Path
# The extension is not installed (nor in CI): its package comes from its own code folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "fastmail" / "code"))

from qorqut_operations.contracts import DomainError

from qorqut_fastmail.calendar import FastmailCalendar, forget_discovery

ADDRESS, OTHER = "owner@example.com", "second@example.com"
GUEST = "guest@example.com"
PASSWORD, CONNECTION = "made-up-calendar-password", "fastmail"
START, END = "2026-12-01T10:00:00+00:00", "2026-12-01T11:00:00+00:00"
SYNCED = ("Guests on the calendar \"{name}\" are invited by the service it is synced from (for a Google calendar, Google), "
          "not by this Fastmail connection, which cannot report whether they were told. Make this change through that "
          "account's own calendar connection (see calendar_calendars_list). If that account is not connected, tell the "
          "owner it must be connected before guests can be invited on this calendar; you may still add the event without "
          "guests.")
PRINCIPAL, HOME = "/dav/principals/owner@example.com/", "/dav/calendars/owner@example.com/"
OTHER_PRINCIPAL, OTHER_HOME = "/dav/principals/second@example.com/", "/dav/calendars/second@example.com/"
MULTISTATUS = ('<?xml version="1.0" encoding="utf-8"?><d:multistatus xmlns:d="DAV:" '
               'xmlns:c="urn:ietf:params:xml:ns:caldav">{}</d:multistatus>')


class FakeFastmail:
    """A CalDAV server that answers the two discovery PROPFINDs for each login and lists the calendars in the home."""

    def __init__(self):
        self.principal = {ADDRESS: PRINCIPAL, OTHER: OTHER_PRINCIPAL}
        self.home = {ADDRESS: HOME, OTHER: OTHER_HOME}
        self.names = {ADDRESS: {"Default": "Calendar", "Work": "Work"}, OTHER: {"Default": "Calendar"}}
        self.calls, self.home_failures, self.rejected = [], [], False

    def transport(self):
        return httpx.MockTransport(self.handle)

    def paths(self):
        return [path for method, path in self.calls if method == "PROPFIND"]

    @staticmethod
    def login(request):
        header = request.headers.get("authorization", "")
        return base64.b64decode(header.removeprefix("Basic ")).decode().split(":", 1)[0] if header else ""

    def handle(self, request):
        path, login = request.url.path, self.login(request)
        self.calls.append((request.method, path))
        if request.method != "PROPFIND":
            return httpx.Response(405)
        if self.rejected or login not in self.home:
            return httpx.Response(401)
        if path == "/dav/":
            return self.answer(f"<d:current-user-principal><d:href>{self.principal[login]}</d:href></d:current-user-principal>")
        if path == self.principal[login]:
            return self.answer(f"<c:calendar-home-set><d:href>{self.home[login]}</d:href></c:calendar-home-set>")
        if path == self.home[login]:
            if self.home_failures:
                return httpx.Response(self.home_failures.pop(0))
            return self.listing(login)
        return httpx.Response(404)

    @staticmethod
    def answer(prop):
        return httpx.Response(207, text=MULTISTATUS.format(
            '<d:response><d:href>/dav/</d:href><d:propstat><d:prop>' + prop + '</d:prop>'
            '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'))

    def scheduling(self, login, directory):
        """The cyrus ``scheduling-enabled`` flag this calendar carries, or None for Fastmail's own."""
        return None

    def listing(self, login):
        responses = []
        for directory, title in self.names[login].items():
            scheduling = self.scheduling(login, directory)
            flag = (f'<n:scheduling-enabled xmlns:n="http://cyrusimap.org/ns/">{scheduling}</n:scheduling-enabled>'
                    if scheduling else "")
            responses.append(
                f'<d:response><d:href>{self.home[login]}{directory}/</d:href><d:propstat><d:prop>'
                f'<d:displayname>{title}</d:displayname>'
                '<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>'
                '<d:current-user-privilege-set><d:privilege><d:write/></d:privilege></d:current-user-privilege-set>'
                + flag +
                '</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>')
        return httpx.Response(207, text=MULTISTATUS.format("".join(responses)))


class Base(unittest.TestCase):
    def setUp(self):
        forget_discovery()
        self.addCleanup(forget_discovery)
        self.fake = FakeFastmail()

    def calendars(self, username=ADDRESS):
        config = {"username": username, "app_password": PASSWORD, "identities": [username]}
        with FastmailCalendar(CONNECTION, config, transport=self.fake.transport()) as provider:
            return provider.calendars()


class DiscoveryTests(Base):
    def test_the_first_list_finds_the_urls_and_later_lists_ask_only_for_the_home(self):
        first = self.calendars()
        self.assertEqual(self.fake.paths(), ["/dav/", PRINCIPAL, HOME])
        self.assertEqual([(row["connection_id"], row["name"], row["writable"]) for row in first],
                         [(CONNECTION, "Calendar", True), (CONNECTION, "Work", True)])
        self.fake.calls.clear()
        self.assertEqual(self.calendars(), first)
        self.assertEqual(self.fake.paths(), [HOME])

    def test_every_list_reads_the_calendar_names_from_the_home_again(self):
        first = self.calendars()
        self.fake.names[ADDRESS]["Default"] = "Private"
        second = self.calendars()
        self.assertEqual([row["id"] for row in second], [row["id"] for row in first])
        self.assertEqual([row["name"] for row in second], ["Private", "Work"])
        self.assertEqual(self.fake.paths(), ["/dav/", PRINCIPAL, HOME, HOME])

    def test_a_remembered_home_that_is_gone_is_discovered_again_once(self):
        first = self.calendars()
        self.fake.calls.clear()
        self.fake.home_failures.append(404)
        self.assertEqual(self.calendars(), first)
        self.assertEqual(self.fake.paths(), [HOME, "/dav/", PRINCIPAL, HOME])

    def test_a_remembered_home_that_is_forbidden_is_discovered_again_once(self):
        first = self.calendars()
        self.fake.calls.clear()
        self.fake.home_failures.append(403)
        self.assertEqual(self.calendars(), first)
        self.assertEqual(self.fake.paths(), [HOME, "/dav/", PRINCIPAL, HOME])

    def test_a_second_answer_that_is_gone_is_reported(self):
        self.calendars()
        self.fake.calls.clear()
        self.fake.home_failures.extend([404, 404])
        with self.assertRaises(DomainError) as caught:
            self.calendars()
        self.assertEqual(caught.exception.code, "not_found")
        self.assertEqual(self.fake.paths(), [HOME, "/dav/", PRINCIPAL, HOME])

    def test_two_connections_remember_their_own_urls(self):
        first = self.calendars()
        second = self.calendars(OTHER)
        self.assertEqual(self.fake.paths(), ["/dav/", PRINCIPAL, HOME, "/dav/", OTHER_PRINCIPAL, OTHER_HOME])
        self.fake.calls.clear()
        self.assertEqual(self.calendars(), first)
        self.assertEqual(self.calendars(OTHER), second)
        self.assertEqual(self.fake.paths(), [HOME, OTHER_HOME])

    def test_a_rejected_password_is_reported_after_one_more_discovery(self):
        self.calendars()
        self.fake.calls.clear()
        self.fake.rejected = True
        with self.assertRaises(DomainError) as caught:
            self.calendars()
        self.assertEqual(caught.exception.code, "calendar_auth_required")
        self.assertEqual(self.fake.paths(), [HOME, "/dav/"])
        self.fake.rejected = False
        self.fake.calls.clear()
        self.calendars()
        self.assertEqual(self.fake.paths(), ["/dav/", PRINCIPAL, HOME])

    def test_forgetting_the_memory_makes_the_next_list_discover_again(self):
        self.calendars()
        forget_discovery()
        self.calendars()
        self.assertEqual(self.fake.paths(), ["/dav/", PRINCIPAL, HOME, "/dav/", PRINCIPAL, HOME])


class FakeEvents(FakeFastmail):
    """The same server with one calendar Fastmail syncs from Google and one of its own, and events stored under them."""

    def __init__(self):
        super().__init__()
        self.names[ADDRESS] = {"Default": "Robin Hale", "Work": "Google"}
        self.flags = {"Default": None, "Work": "F"}
        self.resources = {}
        self.codes = {}

    def scheduling(self, login, directory):
        return self.flags.get(directory) if login == ADDRESS else None

    def handle(self, request):
        if request.method == "PROPFIND":
            return super().handle(request)
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "GET":
            resource = self.resources.get(path)
            if resource is None:
                return httpx.Response(404)
            return httpx.Response(200, content=resource[1], headers={"etag": resource[0]})
        if request.method == "PUT":
            existing = self.resources.get(path)
            if request.headers.get("If-None-Match") == "*" and existing is not None:
                return httpx.Response(412)
            if existing is not None and request.headers.get("If-Match", existing[0]) != existing[0]:
                return httpx.Response(412)
            self.resources[path] = ('"%d"' % (len(self.resources) + 1), self.stamped(request.content))
            return httpx.Response(201 if existing is None else 200)
        if request.method == "DELETE":
            if path not in self.resources:
                return httpx.Response(404)
            del self.resources[path]
            return httpx.Response(204)
        if request.method == "REPORT":
            base = path if path.endswith("/") else path + "/"
            items = "".join(
                f'<d:response><d:href>{stored}</d:href><d:propstat><d:prop><d:getetag>{etag}</d:getetag>'
                f'<c:calendar-data>{text.decode()}</c:calendar-data></d:prop>'
                '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
                for stored, (etag, text) in self.resources.items() if stored.startswith(base))
            return httpx.Response(207, text=MULTISTATUS.format(items))
        return httpx.Response(405)

    def stamped(self, content):
        """The stored event as Fastmail returns it, each guest's SCHEDULE-STATUS recorded as Fastmail records it."""
        from icalendar import Calendar
        calendar = Calendar.from_ical(content)
        for event in calendar.walk("VEVENT"):
            attendees = event.get("ATTENDEE", [])
            attendees = attendees if isinstance(attendees, list) else [attendees]
            for attendee in attendees:
                code = self.codes.get(str(attendee).removeprefix("mailto:").lower())
                if code is not None:
                    attendee.params["SCHEDULE-STATUS"] = code
        return calendar.to_ical()


class SchedulingTests(unittest.TestCase):
    """Fastmail's own calendars record and report each guest's delivery; a calendar it only syncs has none."""

    def setUp(self):
        forget_discovery()
        self.addCleanup(forget_discovery)
        self.fake = FakeEvents()

    def provider(self):
        config = {"username": ADDRESS, "app_password": PASSWORD, "identities": [ADDRESS]}
        return FastmailCalendar(CONNECTION, config, transport=self.fake.transport())

    def calendars(self):
        with self.provider() as provider:
            return {row["name"]: row for row in provider.calendars()}

    @staticmethod
    def create(calendar_id, attendees, key="key-1"):
        return {"calendar_id": calendar_id, "title": "Meeting", "start": START, "end": END,
                "attendees": attendees, "request_key": key}

    def seed(self, calendar_id, codes=None, event_id="event-1.ics"):
        """Store one event under the calendar, each attendee's SCHEDULE-STATUS written as Fastmail records it."""
        calendar, event = Calendar(), Event()
        calendar.add("PRODID", "-//Qorqut//Calendar//EN")
        calendar.add("VERSION", "2.0")
        calendar.add_component(event)
        event.add("UID", "event-1@qorqut")
        event.add("DTSTART", datetime.fromisoformat(START))
        event.add("DTEND", datetime.fromisoformat(END))
        event.add("SUMMARY", "Meeting")
        for email, code in (codes or {ADDRESS: None, GUEST: "1.2"}).items():
            address = vCalAddress("mailto:" + email)
            if code is not None:
                address.params["SCHEDULE-STATUS"] = code
            event.add("ATTENDEE", address)
        path = urlsplit(FastmailCalendar.url(calendar_id)).path + event_id
        self.fake.resources[path] = ('"1"', calendar.to_ical())
        return path

    def test_each_calendar_says_whether_this_connection_invites_its_guests(self):
        rows = self.calendars()
        self.assertEqual({name: row["guest_invitations"] for name, row in rows.items()},
                         {"Robin Hale": "this_connection", "Google": "synced_service"})

    def test_a_synced_calendar_names_the_service_that_invites_its_guests(self):
        rows = self.calendars()
        with self.provider() as provider:
            self.assertEqual(provider.guest_changes(rows["Google"]["id"]), SYNCED.format(name="Google"))
            self.assertIsNone(provider.guest_changes(rows["Robin Hale"]["id"]))

    def test_guest_changes_normalizes_the_calendar_key(self):
        self.calendars()
        with self.provider() as provider:
            self.assertEqual(provider.guest_changes(self.fake.home[ADDRESS] + "Work/"), SYNCED.format(name="Google"))

    def test_an_id_the_listing_does_not_have_is_not_found(self):
        self.calendars()
        with self.provider() as provider:
            for calendar_id in (self.fake.home[ADDRESS] + "Other/", self.fake.home[ADDRESS] + "Work"):
                with self.subTest(calendar_id=calendar_id):
                    with self.assertRaises(DomainError) as caught:
                        provider.guest_changes(calendar_id)
                    self.assertEqual(caught.exception.code, "not_found")
                    self.assertEqual(caught.exception.message, "No such calendar on this Fastmail connection")

    def test_schedule_status_becomes_sent_pending_failed_or_unknown(self):
        for code, expected in (("1.0", "pending"), ("1.1", "sent"), ("1.2", "sent"), ("3.7", "failed"),
                               ("5.1", "failed"), ("3.7;Invalid calendar user", "failed"), (None, "unknown"),
                               ("9.9", "unknown")):
            with self.subTest(code=code):
                self.assertEqual(FastmailCalendar.delivery(code), expected)

    def test_a_create_on_fastmails_own_calendar_reports_each_guests_delivery(self):
        rows = self.calendars()
        self.fake.codes = {GUEST: "1.2"}
        with self.provider() as provider:
            result = provider.mutate("calendar_event_create",
                                     self.create(rows["Robin Hale"]["id"], [ADDRESS, GUEST], "key-2"))
        attendees = {row["email"]: row for row in result["event"]["attendees"]}
        self.assertEqual(attendees[GUEST]["delivery"], "sent")
        self.assertEqual(attendees[GUEST]["delivery_code"], "1.2")
        self.assertEqual(attendees[ADDRESS]["delivery"], "unknown")
        self.assertNotIn("delivery_code", attendees[ADDRESS])

    def test_a_read_of_fastmails_own_calendar_shows_each_guests_delivery(self):
        rows = self.calendars()
        path = self.seed(rows["Robin Hale"]["id"])
        with self.provider() as provider:
            event = provider.get(rows["Robin Hale"]["id"], path)
        attendees = {row["email"]: row for row in event["attendees"]}
        self.assertEqual(attendees[GUEST]["delivery"], "sent")
        self.assertEqual(attendees[GUEST]["delivery_code"], "1.2")
        self.assertEqual(attendees[ADDRESS]["delivery"], "unknown")

    def test_listing_events_on_fastmails_own_calendar_shows_each_guests_delivery(self):
        rows = self.calendars()
        self.seed(rows["Robin Hale"]["id"])
        with self.provider() as provider:
            result = provider.events({"calendar_id": rows["Robin Hale"]["id"], "start": START, "end": END})
        [event] = result["events"]
        attendees = {row["email"]: row for row in event["attendees"]}
        self.assertEqual(attendees[GUEST]["delivery"], "sent")
        self.assertEqual(attendees[ADDRESS]["delivery"], "unknown")

    def test_an_invitation_written_with_mailto_in_capitals_keeps_plain_addresses(self):
        rows = self.calendars()
        path = self.seed(rows["Robin Hale"]["id"])
        etag, content = self.fake.resources[path]
        content = content.replace(b"mailto:", b"MAILTO:").replace(
            b"SUMMARY:", b"ORGANIZER:MAILTO:" + GUEST.encode() + b"\r\nSUMMARY:")
        self.fake.resources[path] = (etag, content)
        with self.provider() as provider:
            event = provider.get(rows["Robin Hale"]["id"], path)
            self.assertFalse(provider.other_people([row for row in event["attendees"] if row["email"] != GUEST]))
        self.assertEqual(event["organizer"], GUEST)
        self.assertEqual({row["email"]: row["delivery"] for row in event["attendees"]}, {ADDRESS: "unknown", GUEST: "sent"})

    def test_a_read_of_a_synced_calendar_shows_no_delivery(self):
        rows = self.calendars()
        path = self.seed(rows["Google"]["id"])
        with self.provider() as provider:
            event = provider.get(rows["Google"]["id"], path)
        self.assertNotIn("delivery", event["attendees"][1])


if __name__ == "__main__":
    unittest.main()