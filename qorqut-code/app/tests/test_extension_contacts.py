"""The contact-times door (``qorqut.extension_contacts``): a ready contract extension asks every source at once when
there was last contact with the addresses it gives, and learns nothing else."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

from qorqut.extension_contacts import Address, ContactTime, ContactTimes, address

NOW = datetime.now(timezone.utc)
SINCE = NOW - timedelta(days=30)
DANA = Address("email", "dana@example.com")
LEE = Address("phone", "+15551230001")


class Registry:
    """The parts of ``ExtensionRegistry`` the door reads: status, whether it has a manifest and what is loaded."""

    def __init__(self, **statuses):
        self.entries = {ext_id: NS(status=status, manifest=NS()) for ext_id, status in statuses.items()}
        self.loaded = frozenset(self.entries)

    def get(self, ext_id):
        if ext_id not in self.entries:
            raise DomainError("not_found", "No such extension")
        return self.entries[ext_id]


def ago(**delta):
    return NOW - timedelta(**delta)


class DoorTest(unittest.TestCase):
    def setUp(self):
        self.asked = []
        self.registry = Registry(network="ready", google="ready", whatsapp="ready")
        self.door = ContactTimes(self.registry)

    def source(self, name, *answers):
        def read(addresses, since):
            self.asked.append((name, addresses, since))
            return [ContactTime(who, at) for who, at in answers]
        self.door.provide(name, read)

    def broken(self, name, error):
        def read(addresses, since):
            raise error
        self.door.provide(name, read)

    def latest(self, *addresses, extension="network", since=SINCE):
        return self.door.latest(extension=extension, addresses=addresses, since=since)

    def test_the_newest_contact_over_all_sources_wins_for_each_address(self):
        self.source("calendar", (DANA, ago(days=9)), (LEE, ago(days=2)))
        self.source("google", (DANA, ago(days=1).astimezone(timezone(timedelta(hours=5)))))
        self.source("whatsapp", (LEE, ago(days=5)))
        answer = self.latest(Address("email", " Dana@Example.com "), DANA, Address("phone", "+1 (555) 123-0001"))
        self.assertEqual(answer, {"found": {DANA: {"at": ago(days=1), "source": "google"},
                                            LEE: {"at": ago(days=2), "source": "calendar"}},
                                  "unavailable": []})
        self.assertIs(answer["found"][DANA]["at"].tzinfo, timezone.utc)
        # Each source is asked once for the normalized, deduplicated addresses.
        self.assertEqual([item[1:] for item in self.asked], [((DANA, LEE), SINCE)] * 3)

    def test_a_source_that_cannot_read_is_listed_and_the_others_still_answer(self):
        self.broken("google", DomainError("provider_unavailable", "Mail did not respond"))
        self.broken("whatsapp", KeyError("dana@example.com"))
        self.source("calendar", (DANA, ago(days=3)))
        with self.assertLogs("qorqut.extension_contacts", "WARNING") as logged:
            answer = self.latest(DANA)
        self.assertEqual(answer["found"], {DANA: {"at": ago(days=3), "source": "calendar"}})
        self.assertEqual(answer["unavailable"], [{"source": "google", "code": "provider_unavailable"},
                                                 {"source": "whatsapp", "code": "operation_failed"}])
        self.assertNotIn("dana", "".join(logged.output))

    def test_only_asked_addresses_and_times_from_since_to_now_come_back(self):
        other = Address("email", "someone@example.com")
        self.source("google", (other, ago(days=1)), (DANA, ago(days=31)), (LEE, NOW + timedelta(hours=1)))
        self.assertEqual(self.latest(DANA, LEE), {"found": {}, "unavailable": []})

    def test_a_source_is_asked_only_while_its_extension_is_ready(self):
        self.registry.entries["google"].status = "needs_attention"
        self.source("google", (DANA, ago(days=1)))
        self.assertEqual(self.latest(DANA), {"found": {}, "unavailable": []})
        self.assertEqual(self.asked, [])

    def test_a_caller_that_is_not_a_loaded_ready_extension_is_refused_and_no_source_is_asked(self):
        self.source("calendar", (DANA, ago(days=1)))
        self.registry.entries["waiting"] = NS(status="not_set_up", manifest=NS())
        self.registry.entries["unloaded"] = NS(status="ready", manifest=NS())
        self.registry.loaded |= {"waiting"}
        for caller in ("waiting", "unloaded", "nobody"):
            with self.subTest(caller), self.assertRaises(DomainError) as refused:
                self.latest(DANA, extension=caller)
            self.assertEqual(refused.exception.code, "forbidden")
        self.assertEqual(self.asked, [])

    def test_no_source_or_no_usable_address_answers_empty_and_a_second_provider_is_refused(self):
        self.assertEqual(self.latest(DANA), {"found": {}, "unavailable": []})
        self.source("google", (DANA, ago(days=1)))
        self.assertEqual(self.latest(Address("email", "not an address")), {"found": {}, "unavailable": []})
        self.assertEqual(self.asked, [])
        with self.assertRaises(DomainError):
            self.source("google")

    def test_addresses_are_normalized_or_refused(self):
        self.assertEqual(address("email", "  Dana@Example.COM "), DANA)
        self.assertEqual(address("phone", " +1 (555) 123-00.01 "), LEE)
        for kind, value in (("email", "Dana <dana@example.com>"), ("email", "dana"), ("email", ""),
                            ("phone", "555 123 0001"), ("phone", "+1 555 CALL"), ("phone", None),
                            ("fax", "+15551230001")):
            with self.subTest(value=value):
                self.assertIsNone(address(kind, value))
        self.assertEqual([address("whatsapp", chat) for chat in ("991:12@lid", "15551230001@s.whatsapp.net", "1203@g.us")],
                         [Address("whatsapp", "991@lid"), LEE, None])


if __name__ == "__main__":
    unittest.main()
