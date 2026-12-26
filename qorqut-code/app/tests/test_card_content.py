"""What the owner decides from: the reason a tool call gives, whom a message goes to and what came before in the chat or mail.

The WhatsApp cards run on a real store with the real Signoff path and a stand-in connector; the mail facts read a stand-in
mailbox. Nothing contacts a provider, and every person here is invented."""
import json
import unittest

from qorqut.signoffs.recipients import NOT_READ, mail_facts
from qorqut_operations.contracts import DomainError, InvocationOptions, new_id, plain

from whatsapp_runtime import CHAT, OPERATION, TEXT, Env
from qorqut_whatsapp import privacy

ALIAS = "990001112223334@lid"
MINUTE = 60


class Index:
    """The connector's read answers over a few chats and messages."""

    def __init__(self, *messages, aliases=(), failure=None):
        self.messages, self.aliases, self.failure = messages, list(aliases), failure

    def read(self, args):
        if self.failure:
            raise self.failure
        if args["action"] == "chats":
            return {"chats": [{"id": CHAT, "name": "Dana Fields", "is_group": False, "aliases": self.aliases}]}
        found = [message for message in self.messages if message["chat_id"] == args["chat_id"]
                 and (args["action"] == "messages" or message["from_me"])]
        return {"messages": sorted(found, key=lambda message: -message["sent_at"])[:args["limit"]]}


def said(text, sent_at, *, from_me=False, chat_id=CHAT):
    return {"chat_id": chat_id, "from_me": from_me, "sent_at": sent_at, "text": text, "kind": "text", "state": "active",
            "sender_name": "Dana"}


class CardTest(unittest.TestCase):
    def setUp(self):
        self.env = Env(self)

    def call(self, reason, *, key=None, **args):
        return self.env.rt.application.invoke(self.env.coordinator, OPERATION, {"chat_id": CHAT, "text": TEXT, **args},
                                              InvocationOptions(idempotency_key=key or new_id(), reason=reason))

    def card(self, index):
        self.env.operations.reader_factory = lambda socket: index
        row = self.env.propose()
        return [(fact["label"], fact["text"], fact.get("at")) for fact in row["preview_json"]["facts"]]

    def test_a_tool_call_says_why_and_the_reason_is_not_part_of_what_is_sent(self):
        refused = self.call("")
        self.assertEqual(plain(refused.error)["code"], "validation_error")
        self.assertIn("Give reason:", plain(refused.error)["message"])
        key, reason = new_id(), "They asked for a time this morning."
        staged = self.call(reason, key=key)
        again = self.call("The same call in other words.", key=key)
        self.assertEqual(staged.signoff["id"], again.signoff["id"])
        row = self.env.signoff(staged.signoff["id"])
        self.assertEqual(row["preview_json"]["rationale"], reason)
        self.assertNotIn(reason, json.dumps(self.env.approve(row), default=str))

    def test_the_owner_s_edit_keeps_the_reason_and_the_facts(self):
        self.env.operations.reader_factory = lambda socket: Index(said("At eight?", 1_790_000_000))
        row = self.env.signoff(self.call("They asked for a time.").signoff["id"])
        result = self.env.rt.signoffs.amend(self.env.owner, row["id"], changes={"text": "At nine."}, **self.env.binding_of(row))
        self.assertEqual(result.status, "ok", plain(result.error) if result.error else None)
        edited = self.env.signoff(result.data["signoff"]["id"])
        self.assertNotEqual(edited["id"], row["id"])
        for name in ("rationale", "facts"):
            self.assertEqual(edited["preview_json"][name], row["preview_json"][name])

    def test_a_known_chat_shows_the_number_and_the_last_two_messages_of_both_its_ids(self):
        index = Index(said("Old", 1_790_000_000), said("Are you\ncoming?", 1_790_000_000 + MINUTE, chat_id=ALIAS),
                      said("Yes", 1_790_000_000 + 2 * MINUTE, from_me=True), aliases=(ALIAS,))
        self.assertEqual(self.card(index), [
            ("Number", "+15551230001", None),
            ("They wrote", "Are you coming?", "2026-09-21T14:14:20Z"),
            ("You wrote", "Yes", "2026-09-21T14:15:20Z")])

    def test_a_stranger_and_a_one_sided_chat_are_recognisable(self):
        self.assertEqual(self.card(Index())[1:],
                         [("Earlier messages", "None known: this chat was never used from here", None)])
        self.assertIn(("You wrote here", "Never, as far as known", None), self.card(Index(said("Hello", 1_790_000_000))))

    def test_a_private_chat_stays_private_and_a_failed_read_is_said(self):
        self.assertEqual(self.card(Index(failure=DomainError("operation_unavailable", "down"))),
                         [("Earlier messages", NOT_READ, None)])
        privacy.write(self.env.root, [{"chat_id": CHAT, "aliases": [], "mode": "send_only", "name": "Dana"}])
        facts = self.card(Index(said("A private line", 1_790_000_000)))
        self.assertEqual(facts[-1], ("Earlier messages", "Not shown: this chat is set to send only", None))
        self.assertNotIn("private line", str(facts))


def mail(identity, sender, to, *, cc=(), subject="Offer", text="", at="2026-12-01T10:00:00Z"):
    def person(address, name=""):
        return {"emailAddress": {"address": address, "name": name}}
    return {"id": identity, "from": person(*sender), "toRecipients": [person(address) for address in to],
            "ccRecipients": [person(address) for address in cc], "subject": subject, "body": {"content": text}, "receivedDateTime": at}


class Mailbox:
    def __init__(self, *messages):
        self.messages = {message["id"]: message for message in messages}

    def message(self, identity):
        return {"message": self.messages[identity]}

    def search(self, query):
        """As a provider searches: any address that contains the words."""
        def matches(message):
            if "from" in query:
                return query["from"] in message["from"]["emailAddress"]["address"]
            return query["in_mailbox"] == "SENT" and any(query["to"] in item["emailAddress"]["address"]
                                                          for item in message["toRecipients"] + message["ccRecipients"])
        return {"ids": [identity for identity, message in self.messages.items() if matches(message)][:query["limit"]]}


class MailFactsTest(unittest.TestCase):
    OWN = "owner@example.com"
    ACCOUNT = {"identities": [{"email": OWN}], "folders": [{"id": "INBOX", "role": "inbox"}, {"id": "SENT", "role": "sent"}]}

    def facts(self, box, account=ACCOUNT, **args):
        return mail_facts(box, args, account, lambda value: value)

    def test_a_reply_shows_what_it_answers_and_does_not_look_its_people_up(self):
        box = Mailbox(mail("m1", ("dana@example.net", "Dana Fields"), [self.OWN], text="Does Friday work?\n> An older line"))
        self.assertEqual(self.facts(box, reply_message_id="m1", to=["Dana@example.net", self.OWN]),
                         [("Answers", "Dana Fields · dana@example.net: “Offer” Does Friday work?", "2026-12-01T10:00:00Z")])

    def test_a_new_mail_shows_each_person_s_earlier_mail_and_a_stranger_as_one(self):
        box = Mailbox(mail("m1", ("dana@example.net", "Dana Fields"), [self.OWN], text="Thanks", at="2026-12-02T10:00:00Z"),
                      mail("m2", (self.OWN, "Owner"), ["lee@example.net"], cc=["dana@example.net"], text="Here it is"),
                      mail("m3", ("xdana@example.net", "Dana Other"), [self.OWN], text="Not this one"))
        self.assertEqual(self.facts(box, to=["dana@example.net"], cc=["ana@example.net"]), [
            ("Recipient", "Dana Fields · dana@example.net"),
            ("You wrote", "“Offer” Here it is", "2026-12-01T10:00:00Z"),
            ("They wrote", "“Offer” Thanks", "2026-12-02T10:00:00Z"),
            ("Recipient", "ana@example.net"), ("Earlier mail", "None with this address")])

    def test_what_was_not_read_is_said(self):
        self.assertEqual(self.facts(Mailbox(), {"identities": [], "folders": []}, to=["ana@example.net"]),
                         [("Recipient", "ana@example.net"), ("Earlier mail", NOT_READ)])
        many = [f"p{number}@example.net" for number in range(5)]
        self.assertEqual(self.facts(Mailbox(), to=many)[-1],
                         ("Further recipients", "2 more, whose earlier mail was not looked up"))


if __name__ == "__main__":
    unittest.main()
