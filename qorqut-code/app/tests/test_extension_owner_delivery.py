"""The owner-side parts of a contract extension as the host uses them, counted only while it is ``ready``
(docs/EXTENSION-CONTRACT.md, section 10, rule 17): its owner reminder transport and its reply cards give nothing while it
is not set up, so an installation with such an extension switched off behaves as one without it. What the transport
declares stays accepted: a receipt a transport stored before still reads, and an owner input already stored stays readable.

Nothing is contacted: the transport records its calls, the reply card is made up, and the reminders are the fixture's own.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import no_real_clients  # noqa: F401 - before every product import
from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id

from qorqut.attention_queue import queue
from qorqut.extensions import Extension, ExtensionSet
from qorqut.reply_notifications import replies

from private_thread_runtime import build_runtime, fire_due, with_schedules

CARD = {"id": "probe:1", "kind": "thread", "text": "A probe reply", "created_at": "2026-12-07T09:00:00.000000Z",
        "unread": True}


class Transport:
    """The owner reminder transport of the fixture extension: it records each handoff and answers a receipt of its kind."""

    def __init__(self):
        self.published = []

    def publish(self, uow, payload, service):
        self.published.append(payload["occurrence_id"])
        return {"kind": "probe", "outbox_id": "outbox-1"}


class Probe(Extension):
    """A contract extension that gives one owner-input type, one transport, reply cards and a history classification."""

    id = "probe"
    reply_notification_tables = frozenset({"probe_messages", "agent_profiles"})

    def __init__(self):
        self.transport = Transport()

    def owner_input_sources(self):
        return {"probe": self}

    def owner_notifications(self):
        return self.transport

    def reply_notifications(self, uow):
        return (dict(CARD),)

    def history(self):
        from qorqut_operations.history_exports import HistoryContribution, PRIVATE_EXCLUDED, TableClassification
        return (HistoryContribution("probe", classifications=(
            TableClassification("probe_messages", PRIVATE_EXCLUDED, "Owner messages, kept private."),)),)

    # The methods of the owner-input source the host asks for.
    def association(self, *args, **kwargs):
        return None

    def references(self, *args, **kwargs):
        return ()

    def authorize(self, *args, **kwargs):
        return False

    def reconcile(self, *args, **kwargs):
        return None

    def record(self, *args, **kwargs):
        return None

    def evidence(self, *args, **kwargs):
        return None

    def owner_predicate(self, *args, **kwargs):
        return None


class OwnerDeliveryCase(unittest.TestCase):
    """The store runtime of the private-thread fixture, its selection replaced by the one fixture extension."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = runtime = with_schedules(build_runtime(Path(directory.name)))
        self.addCleanup(runtime.database.close)
        self.probe = Probe()
        self.state = {"probe": False}
        runtime.selection = ExtensionSet((self.probe,))
        runtime.selection.bind_readiness(lambda ext_id: self.state.get(ext_id, True))

    def do(self, operation, arguments):
        """One operation of the fixture's installation owner, as the private-thread runtime invokes them."""
        from qorqut_operations.contracts import plain
        result = self.runtime.application.invoke(self.runtime.owner, operation, arguments,
                                                 InvocationOptions(idempotency_key=new_id()))
        self.assertEqual(result.status, "ok", plain(result.error))
        return plain(result.data)

    def reminder(self):
        """A reminder for the installation owner, due once the fixture's clock has moved on."""
        self.soon = datetime.now(timezone.utc) + timedelta(minutes=5)
        return self.do("schedules_message_set", {
            "shape": "reminder", "target": "owner", "text": "A probe reminder",
            "when": {"kind": "once", "at": self.soon.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}})["schedule"]["id"]

    def due(self):
        """The engine claims what is due after the reminder's own time, then the reminder pass publishes; answers that pass."""
        fire_due(self.runtime, self.soon + timedelta(minutes=5))
        with self.runtime.database.transaction() as uow:
            return self.runtime.reminders.reconcile(uow)

    def occurrences(self):
        with self.runtime.database.read() as uow:
            return [dict(row) for row in uow.connection.execute(
                "SELECT id,receipt_json,retry_at FROM reminder_occurrences ORDER BY created_at")]

    def view(self, reminder_id):
        schedule = self.do("schedules_get", {"schedule_id": reminder_id})["schedule"]
        return {**schedule["reminder"], "state": "due" if schedule["reminder"]["due"] else "scheduled"}

    def card_ids(self):
        return {item["id"] for item in replies(self.runtime, self.runtime.owner)["items"]}


class GateTest(OwnerDeliveryCase):
    """While the extension is not ready its transport and its reply cards count nowhere; once it is ready both work."""

    def test_the_selection_gives_its_transport_only_while_it_is_ready(self):
        self.assertIsNone(self.runtime.selection.owner_transport())
        self.state["probe"] = True
        extension, transport = self.runtime.selection.owner_transport()
        self.assertIs(extension, self.probe)
        self.assertIs(transport, self.probe.transport)

    def test_an_owner_reminder_stays_pending_and_visible_while_the_transport_is_not_ready(self):
        reminder_id = self.reminder()
        self.assertEqual(self.due()["published"], 0)
        self.assertEqual(self.probe.transport.published, [])
        self.assertEqual([row["receipt_json"] for row in self.occurrences()], [None])
        self.assertEqual(self.view(reminder_id)["notification_delivery"],
                         {"state": "unavailable", "reason": "owner_transport_not_installed"})
        # The reminder is still the owner's to see in the attention queue.
        self.assertIn(reminder_id, {item.get("reminder_id") for item in queue(self.runtime, self.runtime.owner)["items"]})
        # Once it is set up, the same due occurrence is handed to the transport and its receipt is kept.
        self.state["probe"] = True
        self.retry()
        self.assertEqual(self.due()["published"], 1)
        self.assertEqual(self.probe.transport.published, [self.occurrences()[0]["id"]])
        self.assertEqual([row["receipt_json"] for row in self.occurrences()],
                         ['{"kind": "probe", "outbox_id": "outbox-1"}'])
        self.assertNotIn("notification_delivery", self.view(reminder_id))

    def retry(self):
        """Let the failed handoff of the not-ready pass be tried again now."""
        with self.runtime.database.transaction() as uow:
            uow.connection.execute("UPDATE reminder_occurrences SET retry_at=NULL WHERE receipt_json IS NULL")

    def test_its_reply_cards_show_only_while_it_is_ready(self):
        self.assertEqual(self.card_ids(), set())
        self.assertNotIn("probe:1", {item["id"] for item in queue(self.runtime, self.runtime.owner)["items"]})
        self.state["probe"] = True
        self.assertEqual(self.card_ids(), {"probe:1"})
        self.assertIn("probe:1", {item["id"] for item in queue(self.runtime, self.runtime.owner)["items"]})
        self.state["probe"] = False
        self.assertEqual(self.card_ids(), set())

    def test_a_receipt_of_its_kind_is_accepted_while_it_is_not_ready(self):
        self.reminder()
        self.reminder()
        self.due()
        first, second = [row["id"] for row in self.occurrences()]
        stamp = timestamp(self.runtime.reminders.clock)
        # The transport declared a kind, ready or not: what it stored before is accepted after.
        with self.runtime.database.transaction() as uow:
            self.runtime.reminders.record_receipt(uow, first, {"kind": "probe", "outbox_id": "stored"}, stamp)
        self.assertEqual([row["receipt_json"] for row in self.occurrences()],
                         ['{"kind": "probe", "outbox_id": "stored"}', None])
        # A kind no extension declares is still refused.
        with self.runtime.database.transaction() as uow:
            with self.assertRaises(DomainError) as raised:
                self.runtime.reminders.record_receipt(uow, second, {"kind": "uninstalled"}, stamp)
        self.assertEqual(raised.exception.code, "invalid_receipt")

    def test_its_owner_input_type_is_read_whatever_its_status(self):
        self.assertEqual(set(self.runtime.selection.owner_input_sources), {"probe"})
        self.assertEqual([item.owner for item in self.runtime.selection.history()], ["probe"])


if __name__ == "__main__":
    unittest.main()