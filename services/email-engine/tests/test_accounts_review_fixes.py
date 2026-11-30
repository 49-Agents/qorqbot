"""Regression tests for the engine-core review: a malformed address, a refusing provider, a removal racing a pass, and
one account's store failure not stopping the pass for the others."""

import threading
import unittest
from tempfile import TemporaryDirectory

from engine_email.accounts import AccountError, Accounts, GmailRecord
from engine_email.arrivals import Arrivals
from engine_email.fastmail import ProviderError
from engine_email.store import Store

from test_accounts_support import FakeProvider, fake_factory, gmail_body, make_settings

ID_A, ID_B = "g" + "a" * 16, "g" + "b" * 16


class Base(unittest.TestCase):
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
        return entry


class Fixes(Base):
    def test_a_malformed_address_is_a_validation_error_not_a_crash(self):
        with self.assertRaises(ValueError):
            GmailRecord.model_validate(gmail_body("a@b@example.test"))

    def test_a_provider_that_refuses_its_key_is_a_fixed_400(self):
        def refusing(*args, **kwargs):
            raise ProviderError("reconnect_required")
        accounts = Accounts(self.settings, self.store, gmail_factory=refusing)
        with self.assertRaises(AccountError) as caught:
            accounts.put_gmail(ID_A, GmailRecord.model_validate(gmail_body("a@example.test")))
        self.assertEqual((caught.exception.code, caught.exception.status), ("invalid_account", 400))

    def test_a_pass_in_flight_writes_nothing_after_the_account_is_removed(self):
        entry = self.add(ID_A, "a@example.test")
        self.arrivals.run_account(entry)  # first pass: cursor only
        provider = entry.provider
        provider.deliver("m-1")
        started, release = threading.Event(), threading.Event()
        original = provider.account_arrivals

        def slow(cursor):
            started.set()
            release.wait(5)
            return original(cursor)
        provider.account_arrivals = slow
        worker = threading.Thread(target=self.arrivals.run_account, args=(entry,))
        worker.start()
        started.wait(5)
        remover = threading.Thread(target=self.accounts.remove, args=(ID_A,))
        remover.start()
        release.set()
        worker.join(5)
        remover.join(5)
        self.assertIsNone(self.store.arrival_cursor(ID_A))
        self.assertEqual(self.arrivals.run_account(entry), 0)
        self.assertIsNone(self.store.arrival_cursor(ID_A))

    def test_one_accounts_store_failure_does_not_skip_the_others(self):
        a, b = self.add(ID_A, "a@example.test"), self.add(ID_B, "b@example.test")
        self.arrivals.run_once()
        b.provider.deliver("m-b")
        real = self.store.arrival_cursor

        def flaky(account_id):
            if account_id == ID_A:
                raise OSError("database is locked")
            return real(account_id)
        self.store.arrival_cursor = flaky
        self.arrivals.run_once()
        self.assertEqual([i["message_id"] for i in self.store.arrivals_after(0, 50)["items"]], ["m-b"])


if __name__ == "__main__":
    unittest.main()
