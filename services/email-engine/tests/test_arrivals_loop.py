"""The new-mail loop: first pass records nothing, later passes record once, a failing account never stops another,
pruning, the /arrivals route, and the loop actually running inside the app. Injected fakes only; no network."""
import logging
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starlette.testclient import TestClient

from engine_email.accounts import Accounts, GmailRecord
from engine_email.arrivals import RETENTION_DAYS, Arrivals
from engine_email.http import create_app
from engine_email.models import Settings
from engine_email.store import Store
from test_accounts_support import (ADMIN_HEADERS, READ_HEADERS, SECRET_MARKERS, FakeFastmailProvider, FakeProvider,
    failing, fake_factory, gmail_body, make_settings)

ID_A, ID_B = "g" + "a" * 16, "g" + "b" * 16


class LoopBase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        FakeProvider.instances = []
        self.settings = make_settings(directory.name)
        self.store = Store(self.settings.database)
        self.accounts = Accounts(self.settings, self.store, gmail_factory=fake_factory)
        self.arrivals = Arrivals(self.store, self.accounts)

    def add(self, account_id, address):
        entry, _ = self.accounts.put_gmail(account_id, GmailRecord.model_validate(gmail_body(address)))
        return entry, entry.provider

    def rows(self):
        return self.store.arrivals_after(0, 200)


class PassTests(LoopBase):
    def test_first_pass_stores_the_cursor_and_records_nothing_even_if_the_provider_offers_mail(self):
        entry, provider = self.add(ID_A, "a@example.test")
        provider.deliver("old-1")
        provider.account_arrivals = lambda cursor: {"cursor": "5", "items": list(provider.mail)}  # ignores the cursor
        self.assertEqual(self.arrivals.run_account(entry), 0)
        self.assertEqual(self.store.arrival_cursor(ID_A), "5")
        self.assertEqual(self.rows(), {"items": [], "latest": 0})

    def test_later_passes_record_each_message_once_in_order(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        provider.deliver("m1", subject="First")
        provider.deliver("m2", sender="Two <two@example.test>", subject="Second")
        self.assertEqual(self.arrivals.run_once(), 2)
        self.assertEqual(self.arrivals.run_once(), 0)  # nothing new: nothing repeated
        provider.deliver("m3")
        self.arrivals.run_once()
        listed = self.rows()
        self.assertEqual([item["message_id"] for item in listed["items"]], ["m1", "m2", "m3"])
        self.assertEqual([item["seq"] for item in listed["items"]], [1, 2, 3])
        self.assertEqual(listed["latest"], 3)
        first = listed["items"][0]
        self.assertEqual((first["account_id"], first["kind"], first["address"], first["sender"], first["subject"],
            first["thread_id"], first["received_at"]),
            (ID_A, "gmail", "a@example.test", "Sender <sender@example.test>", "First", "t-m1", "2026-11-29T10:00:00Z"))
        self.assertEqual(set(first), {"seq", "account_id", "kind", "address", "message_id", "thread_id", "sender",
            "subject", "received_at"})

    def test_the_same_message_is_never_stored_twice(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        provider.deliver("dup")
        provider.account_arrivals = lambda cursor: {"cursor": "9", "items": [provider.mail[0], provider.mail[0]]}
        self.arrivals.run_once()
        provider.account_arrivals = lambda cursor: {"cursor": "10", "items": [provider.mail[0]]}
        self.arrivals.run_once()
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.store.arrival_cursor(ID_A), "10")

    def test_a_failing_account_is_skipped_with_its_state_and_never_stops_the_others(self):
        broken, broken_provider = self.add(ID_A, "a@example.test")
        healthy, healthy_provider = self.add(ID_B, "b@example.test")
        self.arrivals.baseline(broken)
        self.arrivals.baseline(healthy)
        broken_provider.deliver("lost-not")
        healthy_provider.deliver("ok-1")
        for error, state in ((failing("reconnect_required", 401), "reconnect_required"),
                (failing("unavailable"), "unreachable"), (failing("rate_limited", 429), "unreachable"),
                (failing("anything_else", 401), "reconnect_required"), (RuntimeError("CLIENT-SECRET-MARKER boom"), "unreachable")):
            broken_provider.fail = error
            with self.assertLogs("engine_email.arrivals", level="WARNING") as logs:
                self.arrivals.run_once()
            self.assertEqual(broken.state, state, error)
            self.assertEqual(healthy.state, "ready")
            for marker in SECRET_MARKERS:
                self.assertNotIn(marker, "\n".join(logs.output))
        self.assertEqual([item["message_id"] for item in self.rows()["items"]], ["ok-1"])
        self.assertEqual(self.store.arrival_cursor(ID_A), "0")  # the failing account's cursor did not move
        # It recovers on its own, and the mail that waited is noted then.
        broken_provider.fail = None
        self.arrivals.run_once()
        self.assertEqual(broken.state, "ready")
        self.assertEqual([item["message_id"] for item in self.rows()["items"]], ["ok-1", "lost-not"])

    def test_a_malformed_provider_answer_is_a_provider_failure_not_a_crash(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        for bad in (None, {}, {"cursor": "1"}, {"cursor": "", "items": []}, {"cursor": "1", "items": ["x"]},
                {"cursor": "1", "items": [{"message_id": "m", "sender": 1, "subject": "s"}]},
                {"cursor": "1", "items": [{"message_id": "", "sender": "s", "subject": "s"}]}):
            provider.account_arrivals = lambda cursor, bad=bad: bad
            with self.assertLogs("engine_email.arrivals", level="WARNING"):
                self.arrivals.run_once()
            self.assertEqual(entry.state, "unreachable", bad)
            self.assertEqual(self.store.arrival_cursor(ID_A), "0")
        self.assertEqual(self.rows()["items"], [])

    def test_items_and_cursor_are_saved_together(self):
        self.store.record_arrivals(ID_A, "gmail", "a@example.test", "1", [])
        broken = [{"message_id": "m1", "sender": "s", "subject": "t"}, {"message_id": "m2", "subject": "no sender"}]
        with self.assertRaises(KeyError):
            self.store.record_arrivals(ID_A, "gmail", "a@example.test", "2", broken)
        self.assertEqual(self.store.arrival_cursor(ID_A), "1")
        self.assertEqual(self.rows()["items"], [])

    def test_long_senders_and_subjects_are_cut_to_header_limits(self):
        self.store.record_arrivals(ID_A, "gmail", "a@example.test", "1", [
            {"message_id": "m", "sender": "s" * 900, "subject": "t" * 2000}])
        item = self.rows()["items"][0]
        self.assertEqual((len(item["sender"]), len(item["subject"])), (320, 998))

    def test_rows_older_than_fourteen_days_are_pruned_and_latest_never_moves_back(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        provider.deliver("m1")
        self.arrivals.run_once()
        self.assertEqual(self.rows()["latest"], 1)
        week = Arrivals(self.store, self.accounts, clock=lambda: datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS - 1))
        week.run_once()
        self.assertEqual(len(self.rows()["items"]), 1)
        late = Arrivals(self.store, self.accounts, clock=lambda: datetime.now(timezone.utc) + timedelta(days=RETENTION_DAYS + 1))
        late.run_once()
        self.assertEqual(self.rows(), {"items": [], "latest": 1})
        provider.deliver("m2")
        self.arrivals.run_once()
        self.assertEqual([item["seq"] for item in self.rows()["items"]], [2])

    def test_deleting_an_account_makes_a_re_added_one_start_from_now(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        provider.deliver("before-disconnect")
        self.accounts.remove(ID_A)
        entry, provider = self.add(ID_A, "a@example.test")
        provider.deliver("while-away")
        self.arrivals.baseline(entry)  # a fresh cursor: the position is taken now, nothing old is noted
        self.assertEqual(self.arrivals.run_once(), 0)
        provider.deliver("after-reconnect")
        self.arrivals.run_once()
        self.assertEqual([item["message_id"] for item in self.rows()["items"]], ["after-reconnect"])

    def test_the_fastmail_account_is_polled_too_under_its_login_address(self):
        from engine_email.account import AccountMailService
        from engine_email.service import EmailService
        provider = FakeFastmailProvider(username="Owner@Fastmail.test")
        settings = make_settings(self.settings.database.parent / "fm", api_token="fastmail-test-token")
        store = Store(settings.database)
        EmailService(settings, store, provider)  # pins the Fastmail account id, as the engine does at start
        registry = Accounts(settings, store, fastmail=(provider,
            AccountMailService(settings, store, provider, account_key=store.bound_account_id)))
        loop = Arrivals(store, registry)
        loop.run_once()  # the first pass only takes the position
        provider.deliver("fm-1", subject="From Fastmail")
        self.assertEqual(loop.run_once(), 1)
        item = store.arrivals_after(0, 10)["items"][0]
        self.assertEqual((item["kind"], item["address"], item["subject"], item["account_id"]),
            ("fastmail", "owner@fastmail.test", "From Fastmail", "fastmail"))


class RouteTests(LoopBase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=self.accounts, arrivals=self.arrivals))

    def test_put_takes_the_starting_position_so_early_mail_is_not_lost(self):
        response = self.client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body("a@example.test"))
        self.assertEqual(response.status_code, 200)
        provider = FakeProvider.instances[0]
        self.assertEqual(self.store.arrival_cursor(ID_A), "0")
        provider.deliver("arrived-before-first-scheduled-pass")
        self.arrivals.run_once()
        self.assertEqual([item["message_id"] for item in self.client.get("/arrivals", headers=ADMIN_HEADERS)
            .json()["items"]], ["arrived-before-first-scheduled-pass"])

    def test_a_handover_that_cannot_reach_the_provider_still_succeeds_with_its_state(self):
        class Unreachable(FakeProvider):
            def account_arrivals(self, cursor):
                raise failing("reconnect_required", 401)
        accounts = Accounts(self.settings, self.store, gmail_factory=lambda *a, **k: Unreachable(*a, **k))
        client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=accounts))
        with self.assertLogs("engine_email.arrivals", level="WARNING"):
            response = client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body("a@example.test"))
        self.assertEqual((response.status_code, response.json()["state"]), (200, "reconnect_required"))
        self.assertIsNone(self.store.arrival_cursor(ID_A))

    def test_arrivals_route_pages_oldest_first_and_validates(self):
        entry, provider = self.add(ID_A, "a@example.test")
        self.arrivals.baseline(entry)
        for index in range(5):
            provider.deliver("m%d" % index)
        self.arrivals.run_once()
        first = self.client.get("/arrivals", headers=ADMIN_HEADERS, params={"after": 0, "limit": 2}).json()
        self.assertEqual(([item["seq"] for item in first["items"]], first["latest"]), ([1, 2], 5))
        rest = self.client.get("/arrivals", headers=ADMIN_HEADERS, params={"after": 2}).json()
        self.assertEqual([item["seq"] for item in rest["items"]], [3, 4, 5])
        self.assertEqual(self.client.get("/arrivals", headers=ADMIN_HEADERS, params={"after": 5}).json(),
            {"items": [], "latest": 5})
        for params in ({"after": -1}, {"after": "x"}, {"limit": 0}, {"limit": 201}, {"limit": "x"},
                {"after": 10 ** 30}):
            response = self.client.get("/arrivals", headers=ADMIN_HEADERS, params=params)
            self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_request"}), params)
        self.assertEqual(self.client.get("/arrivals", headers=ADMIN_HEADERS, params={"limit": 200}).status_code, 200)
        self.assertEqual(self.client.get("/arrivals", headers=READ_HEADERS).status_code, 401)
        self.assertEqual(self.client.get("/arrivals").status_code, 401)


class SettingsTests(unittest.TestCase):
    def environment(self, directory, **extra):
        values = {"EMAIL_DATABASE": os.path.join(directory, "e.sqlite3"), "EMAIL_READ_TOKEN": "r" * 40,
            "EMAIL_SEND_TOKEN": "s" * 40}
        values.update(extra)
        return values

    def test_the_interval_defaults_to_ten_minutes_and_never_goes_below_a_minute(self):
        with TemporaryDirectory() as directory:
            for given, expected in ((None, 600), ("600", 600), ("120", 120), ("60", 60), ("10", 60), ("0", 60)):
                extra = {} if given is None else {"EMAIL_ARRIVAL_SECONDS": given}
                with patch.dict(os.environ, self.environment(directory, **extra), clear=True):
                    self.assertEqual(Settings.from_env().arrival_seconds, expected, given)

    def test_fastmail_is_optional_and_unchanged_when_present(self):
        with TemporaryDirectory() as directory:
            with patch.dict(os.environ, self.environment(directory), clear=True):
                settings = Settings.from_env()
                self.assertEqual((settings.api_token, settings.fastmail_configured), ("", False))
            with patch.dict(os.environ, self.environment(directory, FASTMAIL_API_TOKEN="fm-token"), clear=True):
                settings = Settings.from_env()
                self.assertEqual((settings.api_token, settings.fastmail_configured), ("fm-token", True))
            with patch.dict(os.environ, {"EMAIL_DATABASE": "x"}, clear=True):
                with self.assertRaises(ValueError):  # the read and send tokens are still required
                    Settings.from_env()


class RunningLoopTests(unittest.TestCase):
    def test_the_app_runs_the_loop_on_its_own_and_stops_it_cleanly(self):
        with TemporaryDirectory() as directory:
            FakeProvider.instances = []
            settings = make_settings(directory, arrival_seconds=1)
            store = Store(settings.database)
            app = create_app(None, settings=settings, store=store, gmail_factory=fake_factory)
            with TestClient(app) as client:
                client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body("a@example.test"))
                provider = FakeProvider.instances[0]
                provider.deliver("by-the-loop")
                deadline = time.monotonic() + 15
                items = []
                while time.monotonic() < deadline and not items:
                    time.sleep(0.2)
                    items = client.get("/arrivals", headers=ADMIN_HEADERS).json()["items"]
                self.assertEqual([item["message_id"] for item in items], ["by-the-loop"])
            self.assertTrue(provider.closed)  # shutting the app down closes the account providers


if __name__ == "__main__":
    unittest.main()
