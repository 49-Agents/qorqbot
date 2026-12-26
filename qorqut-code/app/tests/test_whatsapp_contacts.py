"""WhatsApp as a source of contact times (``qorqut_whatsapp/contacts.py``): a phone number is matched against the
connector's chat list alone, and so is a chat id without a number."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.contracts import DomainError

from qorqut.extension_contacts import Address

from whatsapp_runtime import READ  # noqa: E402,F401  (puts the extension's package first on the import path)
from qorqut_whatsapp import contacts, privacy  # noqa: E402
from qorqut_whatsapp.reader import check_arguments  # noqa: E402

SINCE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def phone(digits):
    return Address("phone", "+" + digits)


def at(days):
    return SINCE + timedelta(days=days)


def chat(chat_id, days=None, aliases=(), **fields):
    """A row of the connector's chat list; no ``days`` is a chat without a message time."""
    return {"id": chat_id, "name": "A name", "last_message_at": 0 if days is None else int(at(days).timestamp()),
            "aliases": list(aliases), "is_group": chat_id.endswith("@g.us"), **fields}


class Client:
    """The connector's ``chats`` answers, two rows a page; every request passes the client's own checks."""

    def __init__(self, *chats):
        self.chats, self.requests = chats, []

    def read(self, args):
        self.requests.append(check_arguments(args))
        start = int(args.get("after_chat") or 0)
        more = start + 2 < len(self.chats)
        return {"chats": list(self.chats[start:start + 2]), "next_after": str(start + 2) if more else ""}


class WhatsAppContactTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.instance = Path(folder.name).resolve()

    def read(self, client, *addresses, binding=True):
        operations = NS(binding=lambda: {"socket": "read.sock"} if binding else None,
                        paths=NS(instance_root=self.instance), reader_factory=lambda socket: client)
        return {item.address: item.at for item in contacts.read(operations, addresses, SINCE)}

    def test_a_number_is_its_chat_by_id_or_alias_and_nothing_else(self):
        client = Client(
            chat("15551230009@g.us", 9), chat("status@broadcast", 9),
            chat("15551230001@s.whatsapp.net", 3, ["994@lid"]), chat("991@lid", 8, ["15551230001@s.whatsapp.net"]),
            chat("992@lid", 5, ["15551230002@s.whatsapp.net"]),
            chat("15551230003@s.whatsapp.net", send_only=True), chat("15551230004@s.whatsapp.net"),
            chat("993@lid", 6, ["15551230005@s.whatsapp.net"]), chat("15551230006@s.whatsapp.net", 6))
        # One hidden by its own id, one by another id of the listed chat: the host checks the rules again.
        privacy.write(self.instance, [
            {"chat_id": "15551230006@s.whatsapp.net", "aliases": [], "mode": "hidden", "name": "H"},
            {"chat_id": "15551230005@s.whatsapp.net", "aliases": [], "mode": "send_only", "name": "S"}])
        numbers = [phone(f"1555123000{digit}") for digit in range(1, 10)]
        ids = [Address("whatsapp", "991@lid"), Address("whatsapp", "994@lid")]     # by the chat's own id and by another
        self.assertEqual(self.read(client, *numbers, *ids, Address("email", "dana@example.com")),
                         {phone("15551230001"): at(8), phone("15551230002"): at(5), ids[0]: at(8), ids[1]: at(3)})
        self.assertEqual({request["action"] for request in client.requests}, {"chats"})
        self.assertEqual({request["since"] for request in client.requests}, {int(SINCE.timestamp())})
        self.assertEqual([request["after_chat"] for request in client.requests], ["", "2", "4", "6", "8"])

    def test_without_a_phone_number_nothing_is_read_and_without_a_binding_it_says_so(self):
        client = Client()
        self.assertEqual(self.read(client, Address("email", "dana@example.com")), {})
        self.assertEqual(client.requests, [])
        with self.assertRaises(DomainError) as caught:
            self.read(client, phone("15551230001"), binding=False)
        self.assertEqual(caught.exception.code, "operation_unavailable")


if __name__ == "__main__":
    unittest.main()
