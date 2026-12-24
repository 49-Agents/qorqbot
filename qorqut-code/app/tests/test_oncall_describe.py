"""The words that say what an action Signoff is about, from previews shaped as the operations build them."""

import isolated_cli_environment  # before any Qorqbot import: tests never touch the real user's CLI files
import no_real_clients  # noqa: F401

import json
import threading
from types import SimpleNamespace
import unittest

from qorqut_operations.contracts import ChangePreview, FieldChange, PreviewResource, StructuredPreview, plain

from qorqut.oncall import signoffs
from qorqut.oncall.describe import about, names_it


def preview(*fields, title="Send", label="Personal WhatsApp", kind="whatsapp_account", identity="personal", extra=()):
    resource = PreviewResource(kind, identity, label)
    return plain(ChangePreview(title, "", {"kind": "global"}, (resource, *(row.resource for row in extra)),
                               (StructuredPreview(resource, tuple(FieldChange(*field) for field in fields)), *extra), ()))


def message(to, text):
    return preview(("chat_id", None, "1555@c.us"), ("chat_name", None, to), ("text", None, text),
                   title="Send personal WhatsApp message")


START = "letters_batch_send_start"
CONFIRMED = "Start the launch letters to 40 people."
CALL = json.dumps({"campaign_id": "c-1", "confirmation_text": CONFIRMED, "expected_content_revision": 3,
                   "owner_confirmed_at": "2026-12-20T10:00:00Z"}, sort_keys=True)


def paper(call):
    """The card of a Paper send: the operation and its arguments as one string of JSON."""
    return preview(("operation", None, START), ("arguments", None, call), title="Send with Paper",
                   label="Paper operation", kind="paper_operation", identity=START)


def cut(at):
    return paper(CALL[:CALL.index(at) + len(at)] + " … (cut to fit)")


def next_step(card, operation=START):
    tool = object.__new__(signoffs.Signoffs)
    signoff = {"id": "s", "title": "Send with Paper", "category": "internal_change", "operation_name": operation,
               "actionable": True, "state": "pending", "preview": card, "proposal_revision": 1, "payload_hash": "h",
               "status_revision": 1}
    tool.gate = SimpleNamespace(last_owner_message=lambda _: None, read_back=lambda *_: None)
    tool.lock, tool.prepared = threading.Lock(), {}
    tool.find = lambda _: (None, signoff)
    return tool.prepare(SimpleNamespace(id="session"), {"signoff_id": "s", "decision": "approve"})["next"]


class AboutTests(unittest.TestCase):
    def test_a_call_carried_as_json_is_read_by_its_own_fields(self):
        self.assertEqual(f"“Paper operation”, “{CONFIRMED}”", about(paper(CALL), START))
        self.assertEqual(signoffs.NEXT_STEP, next_step(paper(CALL)))

    def test_a_cut_call_says_what_can_still_be_read(self):
        self.assertEqual("“Paper operation”, “Start the launch…”", about(cut("Start the launch"), START))
        self.assertEqual(f"“Paper operation”, “{CONFIRMED}”", about(cut('"expected_content_'), START))
        self.assertEqual("letters batch send start, “Paper operation”", about(cut('"c-'), START))

    def test_labels_only_add_the_operation_and_ask_for_the_card_to_be_read(self):
        bare = paper(json.dumps({"campaign_id": "c-1"}))
        self.assertEqual("letters batch send start, “Paper operation”", about(bare, START))
        self.assertFalse(names_it(bare))
        self.assertEqual(signoffs.READ_FIRST + signoffs.NEXT_STEP, next_step(bare))
        task = preview(label="Book the venue", kind="tasks", identity="0a1b")
        self.assertEqual("tasks create, “Book the venue”", about(task, "tasks_create"))
        self.assertEqual(signoffs.NEXT_STEP, next_step(task, "tasks_create"))
        self.assertFalse(names_it(preview(label="Rule", kind="experience_rule", identity="0a1b")))


    def test_a_message_says_who_and_the_words(self):
        self.assertEqual("to Simon, “Hi Simon, see you Monday.”", about(message("Simon", "Hi Simon,\nsee you Monday.")))
        long = "Hi Simon, the deck is ready. " * 40
        self.assertEqual(f"to Simon, “{long[:120].rstrip()}…” ({len(long.strip()):,} characters)", about(message("Simon", long)))
        self.assertIn("to 1555@c.us", about(message("(not available)", "Hello")))  # no name: the chat's id
        self.assertEqual("to #launch, “Shipped.”", about(preview(
            ("workspace", None, "Acme"), ("conversation_id", None, "C042"), ("conversation_name", None, "#launch"),
            ("text", None, "Shipped."))))
        self.assertIn("to C042", about(preview(("conversation_id", None, "C042"),
                                               ("conversation_name", None, "(not available)"), ("text", None, "Hi"))))

    def test_a_mail_says_every_recipient_the_subject_and_the_attachments(self):
        said = about(preview(("account_id", None, "work"), ("from_address", None, "me@x.org"), ("to", None, ["a@x.org"]),
                             ("cc", None, ["b@x.org", "c@x.org"]), ("subject", None, "Q3 numbers"),
                             ("body", None, "Attached."), ("attachments", None, [
                                 {"filename": "q3.pdf", "content_type": "application/pdf", "sha256": "f" * 64}] * 2),
                             title="Send email", label="work"))
        self.assertEqual("to a@x.org, cc b@x.org, c@x.org, subject “Q3 numbers”, “Attached.”, 2 attachments", said)

    def test_a_changed_value_says_old_and_new_and_which_item(self):
        said = about(preview(("status", "open", "done"), ("snoozed_until", "2026-12-28", None),
                             ("snooze_generation", 1, 2), ("updated_at", "a", "b"), ("api_key", "old", "new"),
                             ("worker_ids_json", "[]", '["x"]'), title="Tasks Update", label="Book the venue",
                             kind="tasks", identity="0a1b"))
        self.assertEqual("“Book the venue”, snoozed until from “2026-12-28” to nothing, status from “open” to “done”", said)

    def test_with_no_field_to_say_the_readable_labels_are_said(self):
        row = PreviewResource("relationships", "t558uy", "t558uy")
        said = about(preview(("id", None, "0a1b"), ("kind", None, "task"), title="Tasks Create", label="Book the venue",
                             kind="tasks", identity="0a1b", extra=(StructuredPreview(row, (
                                 FieldChange("kind", None, "belongs_to"),)),)))
        self.assertEqual("“Book the venue”", said)
        self.assertEqual("", about(preview(label="0a1b", kind="tasks", identity="0a1b")))  # an id is no label

    def test_it_is_at_most_400_characters(self):
        said = about(preview(*((name, None, name * 30) for name in ("to", "cc", "bcc", "subject", "title", "text"))))
        self.assertEqual((400, "…"), (len(said), said[-1]))

    def test_two_signoffs_with_the_same_title_are_read_back_differently(self):
        def read_back(to, text):
            return signoffs.planned({"title": "Send personal WhatsApp message", "category": "platform_action",
                                     "proposer_display_name": "Ordubashy", "actionable": True, "state": "pending",
                                     "preview": message(to, text)}, "approve", {})[1]

        self.assertEqual("Approve “Send personal WhatsApp message” from Ordubashy: to Simon, “The deck is ready.”?",
                         read_back("Simon", "The deck is ready."))
        self.assertNotEqual(read_back("Simon", "The deck is ready."), read_back("Nora", "The deck is ready."))
        self.assertNotEqual(read_back("Simon", "The deck is ready."), read_back("Simon", "Lunch on Friday?"))


if __name__ == "__main__":
    unittest.main()
