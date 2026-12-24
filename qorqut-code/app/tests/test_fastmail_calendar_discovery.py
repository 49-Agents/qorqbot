"""The Fastmail calendar list: the principal and calendar-home URLs are found once and remembered per connection.

A fake CalDAV server answers through ``httpx.MockTransport``; nothing here contacts Fastmail or any network, and the login and
app password are made-up values. Remembering the two discovered URLs saves their two PROPFINDs on every later list; calendar
names are still read from the home every time, and an answer that says a remembered URL is gone makes the connection discover
it once more before the error is reported.
"""
import base64
import sys
import unittest
from pathlib import Path

import httpx

# The extension is not installed (nor in CI): its package comes from its own folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "extensions" / "qorqut-fastmail"))

from qorqut_operations.contracts import DomainError

from qorqut_fastmail.calendar import FastmailCalendar, forget_discovery

ADDRESS, OTHER = "owner@example.com", "second@example.com"
PASSWORD, CONNECTION = "made-up-calendar-password", "fastmail"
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

    def listing(self, login):
        responses = []
        for directory, title in self.names[login].items():
            responses.append(
                f'<d:response><d:href>{self.home[login]}{directory}/</d:href><d:propstat><d:prop>'
                f'<d:displayname>{title}</d:displayname>'
                '<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>'
                '<d:current-user-privilege-set><d:privilege><d:write/></d:privilege></d:current-user-privilege-set>'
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


if __name__ == "__main__":
    unittest.main()