"""The Google Calendar adapter inside the ``google`` extension: one key for Gmail and Calendar, and the old entry kind unchanged.

A fake Google answers through ``httpx.MockTransport``; nothing here contacts Google or any network, and every key, secret and
token is a made-up value. The adapter is the old ``qorqut_google_calendar`` one (moved), so a few of its established behaviours
are proved again beside the new token source: the shared key's access token (cached until a minute before it expires,
refreshed once under two threads, seen at once when Google is disconnected or another account is connected), the fixed
"connect again" answer when Google no longer accepts the key, and a ``calendar.json`` entry with its own client and refresh key
that never touches the shared key.
"""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs

import httpx

from qorqut.extension_private import PrivateFolder
from qorqut_operations.contracts import DomainError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_google import store  # noqa: E402
from qorqut_google.calendar import CALENDAR_SCOPE, CONNECTION_ID, RECONNECT, Calendar, GoogleCalendar, Tokens  # noqa: E402

ADDRESS = "owner@example.com"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
CLIENT_ID, SECRET, REFRESH = "shared-client-id", "shared-client-secret", "shared-refresh-key"
OWN_CLIENT, OWN_SECRET, OWN_REFRESH = "own-client-id", "own-client-secret", "own-refresh-key"
HIDDEN = (SECRET, REFRESH, OWN_SECRET, OWN_REFRESH)
START, END = "2026-12-01T10:00:00+00:00", "2026-12-01T11:00:00+00:00"
EVENTS = "/calendar/v3/calendars/primary/events"


def record(**changes):
    return {"email": ADDRESS, "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
            "scopes": [GMAIL_SCOPE, CALENDAR_SCOPE], "agent_id": "agent-1", "connected_at": "2026-11-29T00:00:00Z", **changes}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeGoogle:
    """The token endpoint and the primary calendar. ``keys`` maps a refresh key to the client id it was made for."""

    def __init__(self):
        self.keys = {REFRESH: CLIENT_ID, OWN_REFRESH: OWN_CLIENT}
        self.calls, self.forms, self.tokens, self.events = [], [], [], {}
        self.lifetime, self.token_status, self.api_status = 3600, None, None
        self.lock = threading.Lock()

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        path = request.url.path
        with self.lock:
            self.calls.append((request.method, path, dict(request.url.params), request.headers.get("authorization"),
                               request.headers.get("if-match")))
        if path == "/token":
            form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
            with self.lock:
                self.forms.append(form)
            if self.token_status:
                return httpx.Response(self.token_status, json={"error": "server_error"})
            if self.keys.get(form.get("refresh_token")) != form.get("client_id"):
                return httpx.Response(400, json={"error": "invalid_grant"})
            with self.lock:
                token = f"access-{len(self.tokens) + 1}"
                self.tokens.append(token)
            return httpx.Response(200, json={"access_token": token, "expires_in": self.lifetime})
        if self.api_status:
            return httpx.Response(self.api_status, json={"error": {"code": self.api_status}})
        if path == "/calendar/v3/calendars/primary":
            return httpx.Response(200, json={"id": ADDRESS, "summary": "Owner", "timeZone": "UTC"})
        body = json.loads(request.content) if request.content else {}
        if path == EVENTS and request.method == "GET":
            return httpx.Response(200, json={"items": list(self.events.values()), "nextPageToken": "more"})
        if path == EVENTS and request.method == "POST":
            if body["id"] in self.events:
                return httpx.Response(409, json={"error": {"code": 409}})
            self.events[body["id"]] = {**body, "etag": '"1"'}
            return httpx.Response(200, json=self.events[body["id"]])
        event = self.events.get(path.rsplit("/", 1)[-1])
        if event is None:
            return httpx.Response(404, json={"error": {"code": 404}})
        if request.method == "GET":
            return httpx.Response(200, json=event)
        if request.method == "DELETE":
            del self.events[event["id"]]
            return httpx.Response(204)
        event.update(body, etag='"2"')
        return httpx.Response(200, json=event)

    def token_calls(self):
        return [call for call in self.calls if call[1] == "/token"]


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = PrivateFolder(Path(directory.name), "google")
        self.google, self.clock = FakeGoogle(), Clock()
        self.calendar = Calendar(self.folder, clock=self.clock)

    def connect(self, **changes):
        store.save(self.folder, record(**changes))

    def open(self, config=None, calendar=None):
        config = config or {"provider": "google", "email": ADDRESS}
        return (calendar or self.calendar)(CONNECTION_ID, config, transport=self.google.transport())

    def assertNoSecret(self, value):
        for secret in HIDDEN:
            self.assertNotIn(secret, str(value))


class SharedKeyTests(Base):
    def test_the_connection_opens_with_an_access_token_made_from_the_shared_key(self):
        self.connect()
        with self.open() as provider:
            rows = provider.calendars()
        self.assertEqual((rows[0]["connection_id"], rows[0]["id"], rows[0]["organizers"]), (CONNECTION_ID, "primary", [ADDRESS]))
        self.assertEqual(self.google.forms, [{"client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
                                              "grant_type": "refresh_token"}])
        self.assertEqual(self.google.calls[-1][3], "Bearer access-1")

    def test_the_access_token_is_kept_until_a_minute_before_it_expires(self):
        self.connect()
        for _ in range(3):
            with self.open() as provider:
                provider.calendars()
        self.assertEqual(len(self.google.token_calls()), 1)
        self.clock.now += 3600 - 60 - 1                        # one second inside the margin: still used
        with self.open() as provider:
            provider.calendars()
        self.assertEqual(len(self.google.token_calls()), 1)
        self.clock.now += 2                                    # inside the last minute: a new one
        with self.open() as provider:
            provider.calendars()
        self.assertEqual(len(self.google.token_calls()), 2)
        self.assertEqual(self.google.calls[-1][3], "Bearer access-2")

    def test_an_answer_without_a_lifetime_is_not_kept(self):
        self.connect()
        self.google.lifetime = None
        for _ in range(2):
            with self.open() as provider:
                provider.calendars()
        self.assertEqual(len(self.google.token_calls()), 2)

    def test_two_threads_asking_together_make_one_refresh(self):
        self.connect()
        results, gate = [], threading.Barrier(2)

        def ask():
            gate.wait()
            with self.open() as provider:
                results.append(provider.calendars()[0]["id"])
        threads = [threading.Thread(target=ask) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(results, ["primary", "primary"])
        self.assertEqual(len(self.google.token_calls()), 1)

    def test_disconnecting_is_seen_at_once_and_a_cached_token_is_not_used_after_it(self):
        self.connect()
        with self.open() as provider:
            provider.calendars()
        store.forget(self.folder)
        self.assertEqual(self.calendar.connections(), {})
        with self.assertRaises(DomainError) as caught:
            self.open().__enter__()
        self.assertEqual(caught.exception.code, "invalid_configuration")

    def test_another_account_connected_afterwards_never_gets_the_first_ones_token(self):
        self.connect()
        with self.open() as provider:
            provider.calendars()
        self.google.keys["second-refresh-key"] = "second-client-id"
        store.forget(self.folder)
        self.connect(email="second@example.com", client_id="second-client-id", refresh_token="second-refresh-key")
        with self.open() as provider:
            provider.calendars()
        self.assertEqual([form["refresh_token"] for form in self.google.forms], [REFRESH, "second-refresh-key"])
        self.assertEqual(self.google.calls[-1][3], "Bearer access-2")

    def test_a_key_google_no_longer_accepts_gives_one_fixed_answer_that_names_no_secret(self):
        self.connect()
        self.google.keys.clear()
        for status in (None, 401):
            self.google.token_status = status
            with self.assertRaises(DomainError) as caught:
                self.open().__enter__()
            self.assertEqual((caught.exception.code, caught.exception.message), ("calendar_auth_required", RECONNECT))
            self.assertNoSecret(caught.exception)
            self.assertNotIn(CLIENT_ID, caught.exception.message)

    def test_a_token_endpoint_that_fails_for_another_reason_is_the_providers_error(self):
        self.connect()
        self.google.token_status = 500
        with self.assertRaises(DomainError) as caught:
            self.open().__enter__()
        self.assertEqual(caught.exception.code, "calendar_provider_error")

    def test_google_refusing_the_token_it_gave_makes_the_next_call_ask_again(self):
        self.connect()
        with self.open() as provider:
            provider.calendars()
            self.google.api_status = 401
            with self.assertRaises(DomainError) as caught:
                provider.calendars()
        self.assertEqual(caught.exception.code, "calendar_auth_required")
        self.google.api_status = None
        with self.open() as provider:
            provider.calendars()
        self.assertEqual(len(self.google.token_calls()), 2)

    def test_the_organizer_and_the_reply_address_are_the_connected_address(self):
        self.connect()
        with self.open() as provider:
            with self.assertRaises(DomainError) as caught:
                provider.mutate("calendar_event_create", {"calendar_id": "primary", "request_key": "k1", "title": "x", "start": START,
                                                          "end": END, "organizer": "someone@example.com"})
        self.assertEqual(caught.exception.code, "validation_error")


class OwnEntryTests(Base):
    """A ``calendar.json`` entry with its own client and refresh key works as it always did, shared key or not."""

    ENTRY = {"provider": "google", "email": ADDRESS, "client_id": OWN_CLIENT, "client_secret": OWN_SECRET,
             "refresh_token": OWN_REFRESH}

    def test_the_entry_uses_its_own_client_and_key_and_never_reads_the_shared_one(self):
        # Google is not connected at all here: nothing is saved in the extension's folder.
        self.assertEqual(self.calendar.connections(), {})
        with self.open(dict(self.ENTRY), self.calendar) as provider:
            self.assertEqual(provider.calendars()[0]["id"], "primary")
        self.assertEqual(self.google.forms, [{"client_id": OWN_CLIENT, "client_secret": OWN_SECRET,
                                              "refresh_token": OWN_REFRESH, "grant_type": "refresh_token"}])
        self.assertFalse(self.folder.exists("connection.json"))

    def test_the_entry_wins_over_a_connected_shared_key_and_asks_for_a_token_on_every_open(self):
        self.connect()
        for _ in range(2):
            with self.open(dict(self.ENTRY)) as provider:
                provider.calendars()
        self.assertEqual({form["refresh_token"] for form in self.google.forms}, {OWN_REFRESH})
        self.assertEqual(len(self.google.token_calls()), 2)

    def test_an_entry_missing_its_client_or_key_is_the_unchanged_configuration_error(self):
        for broken in ({"provider": "google", "email": ADDRESS, "refresh_token": OWN_REFRESH},
                       {"provider": "google", "email": ADDRESS, "client_id": OWN_CLIENT, "client_secret": OWN_SECRET}):
            with self.assertRaises(DomainError) as caught:
                self.open(broken, self.calendar).__enter__()
            self.assertEqual(caught.exception.code, "invalid_configuration")
        # ... and a provider built with no shared key at all behaves the same.
        with self.assertRaises(DomainError) as caught:
            GoogleCalendar("main", {"provider": "google"}, transport=self.google.transport()).__enter__()
        self.assertEqual(caught.exception.code, "invalid_configuration")


class ConnectionsTests(Base):
    def test_a_connected_key_with_the_calendar_scope_is_one_connection_without_secrets(self):
        self.connect()
        found = self.calendar.connections()
        self.assertEqual(found, {"google": {"provider": "google", "email": ADDRESS}})
        self.assertNoSecret(found)

    def test_nothing_is_connected_without_a_saved_key(self):
        self.assertEqual(self.calendar.connections(), {})
        self.assertEqual(Calendar().connections(), {})          # not bound to a folder yet

    def test_a_key_without_the_calendar_scope_or_a_file_that_cannot_be_used_is_not_a_connection(self):
        self.connect(scopes=[GMAIL_SCOPE])
        self.assertEqual(self.calendar.connections(), {})
        self.folder.write("connection.json", b'{"email": "x"}')
        self.assertEqual(self.calendar.connections(), {})

    def test_binding_later_gives_the_same_answers(self):
        late = Calendar()
        self.connect()
        self.assertEqual(late.connections(), {})
        late.bind(self.folder)
        self.assertEqual(late.connections(), {"google": {"provider": "google", "email": ADDRESS}})
        with late(CONNECTION_ID, {"provider": "google", "email": ADDRESS}, transport=self.google.transport()) as provider:
            self.assertEqual(provider.calendars()[0]["id"], "primary")

    def test_the_tokens_object_reads_the_key_that_is_saved_now(self):
        tokens = Tokens(self.folder)
        self.assertIsNone(tokens.key())
        self.connect()
        self.assertEqual(tokens.key()["email"], ADDRESS)


class AdapterTests(Base):
    """The adapter that moved: the behaviour the old package had, through the shared key."""

    def setUp(self):
        super().setUp()
        self.connect()

    def create(self, provider, key="request-1", **fields):
        return provider.mutate("calendar_event_create", {"calendar_id": "primary", "request_key": key, "title": "Lunch",
                                                         "start": START, "end": END, **fields})

    def test_the_primary_calendar_is_the_only_one(self):
        with self.open() as provider:
            for call in (lambda: provider.events({"calendar_id": "other", "start": START, "end": END}),
                         lambda: provider.get("other", "e1")):
                with self.assertRaises(DomainError) as caught:
                    call()
                self.assertEqual(caught.exception.code, "validation_error")

    def test_events_are_listed_expanded_with_a_page_cursor(self):
        with self.open() as provider:
            self.create(provider)
            result = provider.events({"calendar_id": "primary", "start": START, "end": END, "limit": 5, "cursor": "c1"})
        self.assertEqual([event["title"] for event in result["events"]], ["Lunch"])
        self.assertEqual(result["next_cursor"], "more")
        params = [call[2] for call in self.google.calls if call[0] == "GET" and call[1] == EVENTS][0]
        self.assertEqual((params["singleEvents"], params["orderBy"], params["maxResults"], params["pageToken"]),
                         ("true", "startTime", "5", "c1"))

    def test_create_uses_the_request_key_as_the_event_id_and_tells_guests(self):
        with self.open() as provider:
            created = self.create(provider, attendees=["guest@example.com"])["event"]
        self.assertEqual((created["id"], created["attendees"], created["revision"]),
                         ("request-1", [{"email": "guest@example.com", "status": "needsAction"}], '"1"'))
        post = [call for call in self.google.calls if call[0] == "POST" and call[1] == EVENTS][0]
        self.assertEqual((post[2]["sendUpdates"], post[2]["conferenceDataVersion"]), ("all", "1"))

    def test_the_same_request_key_replays_and_a_different_request_is_a_conflict(self):
        with self.open() as provider:
            first = self.create(provider)
            self.assertEqual(self.create(provider)["event"]["id"], first["event"]["id"])
            with self.assertRaises(DomainError) as caught:
                self.create(provider, title="Dinner")
        self.assertEqual(caught.exception.code, "idempotency_conflict")

    def test_an_edit_needs_the_current_revision_and_sends_it_back_as_if_match(self):
        with self.open() as provider:
            event = self.create(provider)["event"]
            with self.assertRaises(DomainError) as caught:
                provider.mutate("calendar_event_update", {"calendar_id": "primary", "request_key": "k2", "event_id": event["id"],
                                                          "revision": '"stale"', "changes": {"title": "Late lunch"}})
            self.assertEqual(caught.exception.code, "revision_conflict")
            changed = provider.mutate("calendar_event_update", {"calendar_id": "primary", "request_key": "k3", "event_id": event["id"],
                                                                "revision": event["revision"], "changes": {"title": "Late lunch"}})
        self.assertEqual(changed["event"]["title"], "Late lunch")
        patch = [call for call in self.google.calls if call[0] == "PATCH"][0]
        self.assertEqual((patch[2]["sendUpdates"], patch[4]), ("all", '"1"'))

    def test_delete_and_respond(self):
        with self.open() as provider:
            event = self.create(provider, attendees=[ADDRESS, "guest@example.com"])["event"]
            answered = provider.mutate("calendar_event_respond", {
                "calendar_id": "primary", "request_key": "k4", "event_id": event["id"], "revision": event["revision"],
                "response": "accepted", "attendee": ADDRESS.upper()})["event"]
            self.assertEqual({a["email"]: a["status"] for a in answered["attendees"]},
                             {ADDRESS: "accepted", "guest@example.com": "needsAction"})
            with self.assertRaises(DomainError) as caught:
                provider.mutate("calendar_event_respond", {"calendar_id": "primary", "request_key": "k5", "event_id": event["id"],
                                                           "revision": answered["revision"], "response": "declined",
                                                           "attendee": "guest@example.com"})
            self.assertEqual(caught.exception.code, "validation_error")           # only the connected address answers
            deleted = provider.mutate("calendar_event_delete", {"calendar_id": "primary", "request_key": "k6", "event_id": event["id"],
                                                                "revision": answered["revision"]})
        self.assertEqual(deleted, {"deleted": True, "event_id": event["id"]})
        self.assertEqual(self.google.events, {})


class ConnectHelperTests(unittest.TestCase):
    """``./qorqbot calendar-connect`` runs ``qorqut_google.calendar_connect`` with the folder's code on the import path; with the
instance it also leaves the marker that makes Google ready for Calendar alone."""

    def test_the_helper_keeps_its_two_calendar_scopes_and_asks_for_no_gmail_access(self):
        from qorqut_google import calendar_connect
        self.assertEqual(calendar_connect.SCOPES.split(), ["https://www.googleapis.com/auth/calendar.events",
                                                           "https://www.googleapis.com/auth/calendar.calendars.readonly"])
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stdout(io.StringIO()) as shown:
            calendar_connect.main(["--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--google-client", shown.getvalue())

    def test_a_missing_client_is_refused_before_anything_is_contacted_or_written(self):
        from qorqut_google import calendar_connect
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "calendar.json"
            with self.assertRaises(SystemExit) as caught, contextlib.redirect_stderr(io.StringIO()):
                calendar_connect.main(["--config", str(path), "--name", "main"])
            self.assertEqual(caught.exception.code, 2)
            self.assertFalse(path.exists())

    def connect(self, directory, *extra, connected=False):
        """Run the helper with a stand-in for Google's own steps; returns the instance folder."""
        import json
        import os
        from unittest import mock
        from qorqut.extension_private import PrivateFolder
        from qorqut_google import calendar_connect, store
        instance = Path(directory).resolve() / "instance"
        (instance / "config").mkdir(parents=True, mode=0o700)
        os.chmod(instance, 0o700)
        if connected:
            store.save(PrivateFolder(instance, "google"), {
                "email": "owner@example.test", "client_id": "fake-client", "client_secret": "fake-secret", "refresh_token": "fake-refresh",
                "scopes": ["https://www.googleapis.com/auth/calendar"], "agent_id": "agent-1", "connected_at": "2026-11-29T10:00:00Z"})
        connection = {"provider": "google", "email": "owner@example.test", "client_id": "fake-client", "client_secret": "fake-secret",
                      "refresh_token": "fake-refresh"}
        arguments = ["--config", str(instance / "config" / "calendar.json"), "--name", "main", "--google-client", "client.json"]
        with mock.patch.object(calendar_connect, "google", return_value=connection), contextlib.redirect_stdout(io.StringIO()):
            calendar_connect.main([*arguments, *(item.format(instance=instance) for item in extra)])
        saved = json.loads((instance / "config" / "calendar.json").read_text())["connections"]["main"]
        self.assertEqual(saved["provider"], "google")
        return PrivateFolder(instance, "google")

    def test_with_an_instance_the_helper_leaves_the_marker_that_makes_google_ready_for_calendar_alone(self):
        from qorqut_google import store
        with tempfile.TemporaryDirectory() as directory:
            folder = self.connect(directory, "--instance-root", "{instance}")
            self.assertTrue(store.load_calendar_only(folder))
            self.assertEqual(sorted(path.name for path in folder.path.iterdir()), [store.CALENDAR_ONLY])

    def test_a_saved_key_needs_no_marker_and_a_run_without_an_instance_leaves_none(self):
        from qorqut_google import store
        with tempfile.TemporaryDirectory() as directory:
            folder = self.connect(directory, "--instance-root", "{instance}", connected=True)
            self.assertFalse(store.load_calendar_only(folder))
        with tempfile.TemporaryDirectory() as directory:
            folder = self.connect(directory)
            self.assertFalse(folder.path.exists())


if __name__ == "__main__":
    unittest.main()
