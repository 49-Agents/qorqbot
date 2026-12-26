"""The calendar seam the ``google`` extension uses: a connection an extension holds itself shows up in the host's ``calendar_*``
operations with no ``calendar.json`` entry, and goes away with the key.

Through the real operation engine and the real ``CalendarOperations``; the Google side is a fake behind ``httpx.MockTransport``,
and every key, secret and token is a made-up value. Nothing contacts Google or any network.
"""
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest

import httpx

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from qorqut.calendar.operations import CAPABILITY, CalendarOperations
from qorqut.extension_private import PrivateFolder
from qorqut.extensions import CalendarProvider, Extension, ExtensionSet

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from private_thread_runtime import build_runtime, report_task  # noqa: E402
from qorqut_google import store  # noqa: E402
from qorqut_google.calendar import CALENDAR_SCOPE, Calendar  # noqa: E402
from test_google_calendar import ADDRESS, CLIENT_ID, GMAIL_SCOPE, OWN_CLIENT, OWN_REFRESH, OWN_SECRET, REFRESH, FakeGoogle, record  # noqa: E402

OWN = {"provider": "google", "email": ADDRESS, "client_id": OWN_CLIENT, "client_secret": OWN_SECRET, "refresh_token": OWN_REFRESH}
START, END = "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"


class Holder(Extension):
    """An extension that supplies the Google provider the way the ``google`` extension does."""
    id = "holder"

    def __init__(self, provider):
        self.provider = provider

    def calendar_providers(self):
        return (self.provider,)


class SeamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = runtime = build_runtime(self.root)
        self.addCleanup(runtime.database.close)
        report_task(runtime)
        runtime.registry = runtime.application.registry
        runtime.workspace = self.root / "workspace"
        self.folder = PrivateFolder(self.root / "instance", "google")
        self.google = FakeGoogle()
        self.calendar = Calendar(self.folder)
        self.operations = CalendarOperations(
            runtime, transport=self.google.transport(), providers={"google": self.calendar},
            connections={"google": self.calendar.connections}).register()
        self.owner = replace(runtime.owner, global_capabilities=frozenset({"read_global_context", CAPABILITY}))

    def call(self, operation, arguments=None):
        return self.runtime.application.invoke(self.owner, operation, arguments or {}, InvocationOptions(idempotency_key=new_id()))

    def listed(self):
        result = self.call("calendar_calendars_list")
        self.assertEqual(result.status, "ok", plain(result.error))
        return plain(result.data)

    def write_file(self, connections, mode=0o600):
        path = self.runtime.workspace / "config" / "calendar.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"connections": connections}))
        path.chmod(mode)

    def test_the_connection_exists_only_while_google_is_connected_and_needs_no_file(self):
        self.assertFalse((self.runtime.workspace / "config").exists())
        self.assertEqual(self.listed(), {"calendars": [], "errors": [], "configured": False})
        store.save(self.folder, record())
        listed = self.listed()
        self.assertEqual((listed["configured"], listed["errors"]), (True, []))
        self.assertEqual([(row["connection_id"], row["id"], row["provider"]) for row in listed["calendars"]],
                         [("google", "primary", "google")])
        events = self.call("calendar_events_list", {"connection_id": "google", "calendar_id": "primary", "start": START, "end": END})
        self.assertEqual(events.status, "ok", plain(events.error))
        self.assertEqual(self.google.forms[-1]["client_id"], CLIENT_ID)
        store.forget(self.folder)                                  # disconnect: no restart, no file to edit
        self.assertEqual(self.listed(), {"calendars": [], "errors": [], "configured": False})
        gone = self.call("calendar_events_list", {"connection_id": "google", "calendar_id": "primary", "start": START, "end": END})
        self.assertEqual((gone.status, plain(gone.error)["code"]), ("error", "not_found"))

    def test_a_key_without_the_calendar_scope_is_no_calendar_connection(self):
        store.save(self.folder, record(scopes=[GMAIL_SCOPE]))
        self.assertEqual(self.listed(), {"calendars": [], "errors": [], "configured": False})

    def test_each_connected_account_has_its_own_calendar_with_its_own_key(self):
        store.save(self.folder, record())
        self.google.keys["second-refresh-key"] = "second-client-id"
        store.save(self.folder, record(email="second@example.com", client_id="second-client-id", refresh_token="second-refresh-key"))
        second = "google-" + store.account_id("second@example.com")
        self.assertEqual([row["connection_id"] for row in self.listed()["calendars"]], ["google", second])
        self.assertEqual([form["refresh_token"] for form in self.google.forms], [REFRESH, "second-refresh-key"])
        self.assertEqual(self.call("calendar_events_list", {"connection_id": second, "calendar_id": "primary",
                                                            "start": START, "end": END}).status, "ok")
        # The first account's name never comes to mean the other one.
        store.forget(self.folder, ADDRESS)
        self.assertEqual([row["connection_id"] for row in self.listed()["calendars"]], [second])

    def test_an_entry_in_the_file_wins_over_the_connection_of_the_same_name(self):
        store.save(self.folder, record())
        self.write_file({"google": OWN})
        listed = self.listed()
        self.assertEqual([row["connection_id"] for row in listed["calendars"]], ["google"])
        self.assertEqual({form["client_id"] for form in self.google.forms}, {OWN_CLIENT})      # the entry's own client, not the key's

    def test_other_entries_keep_working_beside_the_connection_and_come_first(self):
        store.save(self.folder, record())
        self.write_file({"main": OWN})
        listed = self.listed()
        self.assertEqual([row["connection_id"] for row in listed["calendars"]], ["main", "google"])
        self.assertEqual({form["refresh_token"] for form in self.google.forms}, {OWN_REFRESH, REFRESH})
        self.assertEqual(self.call("calendar_events_list", {"connection_id": "main", "calendar_id": "primary",
                                                            "start": START, "end": END}).status, "ok")

    def test_a_file_entry_alone_is_exactly_as_before_with_google_not_connected(self):
        self.write_file({"main": OWN})
        listed = self.listed()
        self.assertEqual(([row["connection_id"] for row in listed["calendars"]], listed["configured"]), (["main"], True))
        self.assertEqual({form["refresh_token"] for form in self.google.forms}, {OWN_REFRESH})

    def test_the_file_is_still_checked_when_there_is_one(self):
        store.save(self.folder, record())
        self.write_file({"main": OWN}, mode=0o644)
        result = self.call("calendar_calendars_list")
        self.assertEqual((result.status, plain(result.error)["code"]), ("error", "invalid_configuration"))

    def test_a_write_through_the_connection_goes_out_with_the_shared_key(self):
        store.save(self.folder, record())
        result = self.call("calendar_event_create", {"connection_id": "google", "calendar_id": "primary", "title": "Lunch",
                                                     "start": START, "end": END, "task": "report-work"})
        self.assertEqual(result.status, "ok", plain(result.error))
        self.assertEqual(plain(result.data)["event"]["title"], "Lunch")
        self.assertEqual(self.google.forms[-1]["refresh_token"], REFRESH)


class ExtensionSetTests(unittest.TestCase):
    def setUp(self):
        self.calendar = Calendar()

    def test_the_providers_connections_reach_the_selection_beside_its_adapter(self):
        provider = CalendarProvider("google", self.calendar, connections=self.calendar.connections)
        selection = ExtensionSet((Holder(provider),))
        self.assertIs(selection.calendar_providers["google"], self.calendar)
        self.assertEqual(dict(selection.calendar_connections), {"google": self.calendar.connections})

    def test_a_provider_with_no_connections_adds_none(self):
        selection = ExtensionSet((Holder(CalendarProvider("google", self.calendar)),))
        self.assertEqual(dict(selection.calendar_connections), {})
        self.assertEqual(dict(ExtensionSet().calendar_connections), {})

    def test_connections_must_be_a_function(self):
        with self.assertRaises(DomainError) as caught:
            CalendarProvider("google", self.calendar, connections={"google": {}})
        self.assertEqual(caught.exception.code, "invalid_installation")


if __name__ == "__main__":
    unittest.main()
