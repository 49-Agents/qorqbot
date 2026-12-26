"""Gmail's contact times: the newest mail from or to an address, its time and nothing else."""
from datetime import datetime, timezone
import sys
from types import ModuleType
from typing import NamedTuple
import unittest

from test_google_gmail_support import ACCOUNT, ADDRESS, FakeEngine, FakeHost, path

from qorqut_google.gmail.client import GmailClient
from qorqut_google.gmail.contacts import newest_mail
from qorqut_operations.contracts import DomainError

try:
    from qorqut.extension_contacts import Address, ContactTime
except ImportError:         # the host's door is not in this tree: its two tuples, as the interface fixes them
    class Address(NamedTuple):
        kind: str
        value: str

    class ContactTime(NamedTuple):
        address: Address
        at: datetime

    sys.modules["qorqut.extension_contacts"] = stand_in = ModuleType("qorqut.extension_contacts")
    stand_in.Address, stand_in.ContactTime = Address, ContactTime

AN, BO = Address("email", "an@example.com"), Address("email", "bo@example.com")
SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def day(number):
    return datetime(2026, 3, number, 12, tzinfo=timezone.utc)


def people(*addresses):
    return [{"emailAddress": {"address": address, "name": ""}} for address in addresses]


class Mailbox:
    """The engine's ``correspondent`` search and its read of a message without its body. The search matches as loosely as a
    provider may (inside an address too) and, like the engine, leaves out drafts, trash and spam."""

    def __init__(self):
        self.messages = {}

    def mail(self, number, sender, to=(ADDRESS,), cc=(), place="INBOX"):
        self.messages[f"m{number}"] = {"at": day(number), "sender": sender, "to": to, "cc": cc, "place": place}

    def search(self, params, _json):
        wanted, after = params["correspondent"], datetime.fromisoformat(params["after"].replace("Z", "+00:00"))
        found = [key for key, item in self.messages.items() if item["place"] == "INBOX" and item["at"] >= after
                 and any(wanted in address.lower() for address in
                         (item["sender"], *((*item["to"], *item["cc"]) if item["sender"] == ADDRESS else ())))]
        return {"ids": sorted(found, key=lambda key: self.messages[key]["at"], reverse=True)[:params["limit"]]}

    def envelope(self, key):
        item = self.messages[key]
        return {"message": {"id": key, "from": people(item["sender"])[0], "toRecipients": people(*item["to"]),
                            "ccRecipients": people(*item["cc"]), "bccRecipients": [],
                            "receivedDateTime": item["at"].strftime("%Y-%m-%dT%H:%M:%SZ")}, "expected_state": "1"}

    def engine(self):
        return FakeEngine({("GET", path("messages")): self.search,
                           **{("GET", path("messages/" + key)): self.envelope(key) for key in self.messages}})


class ContactTimesTest(unittest.TestCase):
    def read(self, mailbox, *addresses, engine=None, **host):
        self.engine = engine if engine is not None else mailbox.engine()
        return newest_mail(GmailClient(FakeHost(self.engine, **host)), addresses, SINCE)

    def test_the_newest_mail_from_or_to_each_address_is_its_contact_time(self):
        mailbox = Mailbox()
        mailbox.mail(1, "An@Example.com")
        mailbox.mail(3, ADDRESS, to=("someone@example.org",), cc=("an@example.com",))
        mailbox.mail(5, "bo@example.com")

        found = self.read(mailbox, AN, BO, Address("phone", "+15550100"), Address("email", "nobody@example.com"))

        self.assertEqual(found, [ContactTime(AN, day(3)), ContactTime(BO, day(5))])
        reads = [params for _, route, params, _ in self.engine.calls if route != path("messages")]
        self.assertEqual(reads, [{"body": "false"}] * 2)                   # never a body, and no more than needed
        self.assertEqual(self.engine.calls[0][2], {"correspondent": AN.value, "after": "2026-01-01T00:00:00Z", "limit": 2})

    def test_the_newest_mail_of_every_connected_account_counts(self):
        first, second = Mailbox(), Mailbox()
        first.mail(1, "an@example.com")
        second.mail(4, "an@example.com")
        engine = first.engine()
        engine.routes.update({(method, route.replace(ACCOUNT, "gsecond")): answer
                              for (method, route), answer in second.engine().routes.items()})
        host = FakeHost(engine)
        host.further = [{"email": "second@example.com", "account_id": "gsecond"}]
        self.assertEqual(newest_mail(GmailClient(host), [AN], SINCE), [ContactTime(AN, day(4))])

    def test_a_lookalike_address_and_a_mailing_do_not_count(self):
        mailbox = Mailbox()
        mailbox.mail(1, "an@example.com")
        mailbox.mail(2, "joan@example.com")
        self.assertEqual(self.read(mailbox, AN), [ContactTime(AN, day(1))])
        mailbox.mail(2, ADDRESS, to=("an@example.com", *(f"p{n}@example.com" for n in range(20))))
        self.assertEqual(self.read(mailbox, AN), [ContactTime(AN, day(1))])
        mailbox.mail(2, ADDRESS, to=("an@example.com", *(f"p{n}@example.com" for n in range(19))))
        self.assertEqual(self.read(mailbox, AN), [ContactTime(AN, day(2))])

    def test_a_newer_draft_or_trashed_message_is_passed_over(self):
        mailbox = Mailbox()
        mailbox.mail(1, "an@example.com")
        mailbox.mail(2, ADDRESS, to=("an@example.com",), place="DRAFT")
        mailbox.mail(3, "an@example.com", place="TRASH")
        self.assertEqual(self.read(mailbox, AN), [ContactTime(AN, day(1))])

    def test_a_message_gone_since_the_search_is_passed_over(self):
        mailbox = Mailbox()
        mailbox.mail(1, "an@example.com")
        mailbox.mail(2, "an@example.com")
        engine = mailbox.engine()
        engine.routes[("GET", path("messages/m2"))] = DomainError("not_found", "gone")
        self.assertEqual(self.read(mailbox, AN, engine=engine), [ContactTime(AN, day(1))])

    def test_not_connected_or_a_rate_limit_ends_the_read_with_the_clients_refusal(self):
        with self.assertRaises(DomainError) as refused:
            self.read(Mailbox(), AN, connection=None)
        self.assertEqual((refused.exception.code, self.engine.calls), ("operation_unavailable", []))
        engine = FakeEngine({("GET", path("messages")): DomainError("rate_limited", "slow down", retryable=True)})
        with self.assertRaises(DomainError) as limited:
            self.read(Mailbox(), AN, BO, engine=engine)
        self.assertEqual((limited.exception.code, limited.exception.retryable, len(engine.calls)), ("operation_unavailable", True, 1))


if __name__ == "__main__":
    unittest.main()
