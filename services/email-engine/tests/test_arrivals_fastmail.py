"""Fastmail's ``account_arrivals`` over a scripted JMAP server (httpx.MockTransport; nothing leaves this process)."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from engine_email.fastmail import CORE, MAIL, SUBMISSION, Fastmail, ProviderError
from test_accounts_support import make_settings

ACCOUNT = "u1"
FOLDERS = [{"id": "inbox", "role": "inbox", "name": "Inbox"}, {"id": "sent", "role": "sent", "name": "Sent"},
    {"id": "drafts", "role": "drafts", "name": "Drafts"}, {"id": "archive", "role": "archive", "name": "Archive"}]


def email(identity, *, boxes=("inbox",), keywords=None, name="Sender", address="sender@example.test",
        subject="Hello", received="2026-11-29T10:00:00Z"):
    return {"id": identity, "threadId": "T" + identity, "mailboxIds": {box: True for box in boxes},
        "keywords": keywords or {}, "from": [{"name": name, "email": address}], "subject": subject,
        "receivedAt": received}


class Server:
    """A tiny JMAP server: ``changes`` maps a sinceState to the Email/changes answer, ``emails`` is the mail store."""

    def __init__(self):
        self.changes, self.emails, self.folders = {}, {}, list(FOLDERS)
        self.state = "s5"
        self.requests = []
        self.cannot_calculate = False

    def handler(self, request):
        if request.method == "GET":
            return httpx.Response(200, json={"capabilities": {CORE: {}, MAIL: {}, SUBMISSION: {}},
                "accounts": {ACCOUNT: {"accountCapabilities": {MAIL: {}, SUBMISSION: {}}, "isReadOnly": False}},
                "primaryAccounts": {MAIL: ACCOUNT}, "username": "owner@fastmail.test",
                "apiUrl": "https://api.fastmail.com/jmap/api/",
                "uploadUrl": "https://api.fastmail.com/jmap/upload/{accountId}/",
                "downloadUrl": "https://api.fastmail.com/jmap/download/{accountId}/{blobId}/{name}"})
        name, args, tag = json.loads(request.content)["methodCalls"][0]
        self.requests.append((name, args))
        if name == "Mailbox/get":
            data = {"accountId": ACCOUNT, "state": "m1", "list": self.folders, "notFound": []}
        elif name == "Identity/get":
            data = {"accountId": ACCOUNT, "list": [{"id": "i1", "name": "Owner", "email": "owner@fastmail.test"},
                {"id": "i2", "name": "Anyone", "email": "*@fastmail.test"},
                {"id": "i3", "name": "Alias", "email": "Alias@Fastmail.test"}]}
        elif name == "Email/get" and args.get("ids") == []:
            data = {"accountId": ACCOUNT, "state": self.state, "list": [], "notFound": []}
        elif name == "Email/get":
            found = [self.emails[item] for item in args["ids"] if item in self.emails]
            data = {"accountId": ACCOUNT, "state": self.state, "list": found,
                "notFound": [item for item in args["ids"] if item not in self.emails]}
        elif name == "Email/changes":
            if self.cannot_calculate:
                return httpx.Response(200, json={"methodResponses": [["error", {"type": "cannotCalculateChanges"}, tag]]})
            answer = self.changes[args["sinceState"]]
            data = {"accountId": ACCOUNT, "oldState": args["sinceState"], "updated": [], "destroyed": [],
                "hasMoreChanges": False, **answer}
        else:
            raise AssertionError("unexpected JMAP call " + name)
        return httpx.Response(200, json={"methodResponses": [[name, data, tag]]})


class FastmailArrivalsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = Server()
        self.provider = Fastmail(make_settings(directory.name, api_token="fastmail-test-token"),
            client=httpx.Client(transport=httpx.MockTransport(self.server.handler)))
        self.addCleanup(self.provider.close)

    def calls(self, name):
        return [args for method, args in self.server.requests if method == name]

    def test_no_cursor_means_start_from_now_and_note_nothing(self):
        self.assertEqual(self.provider.account_arrivals(None), {"cursor": "s5", "items": []})
        self.assertEqual(self.calls("Email/changes"), [])

    def test_only_new_inbox_mail_from_others_is_reported(self):
        self.server.changes["s5"] = {"newState": "s6", "created": ["e1", "e2", "e3", "e4", "e5", "e6", "gone"],
            "updated": ["e7"], "destroyed": ["e8"]}
        self.server.emails.update({
            "e1": email("e1", name="Ann", address="Ann@Example.test", subject="Report", received="2026-11-29T09:00:00Z"),
            "e2": email("e2", boxes=("sent",), address="owner@fastmail.test"),                      # the account's own sent mail
            "e3": email("e3", boxes=("inbox",), keywords={"$draft": True}),                         # a draft
            "e4": email("e4", address="OWNER@fastmail.test", subject="note to self"),               # written by the account
            "e5": email("e5", boxes=("inbox", "sent")),                                             # also filed as sent
            "e6": email("e6", boxes=("archive",)),                                                  # not in the inbox
            "e7": email("e7")})                                                                     # an update, not an arrival
        result = self.provider.account_arrivals("s5")
        self.assertEqual(result["cursor"], "s6")
        self.assertEqual(result["items"], [{"message_id": "e1", "thread_id": "Te1", "sender": "Ann <Ann@Example.test>",
            "subject": "Report", "received_at": "2026-11-29T09:00:00Z"}])

    def test_an_alias_identity_counts_as_the_account_but_a_wildcard_identity_does_not(self):
        self.server.changes["s5"] = {"newState": "s6", "created": ["a", "b"]}
        self.server.emails.update({"a": email("a", address="alias@fastmail.test"),
            "b": email("b", address="someone@fastmail.test")})
        self.assertEqual([item["message_id"] for item in self.provider.account_arrivals("s5")["items"]], ["b"])

    def test_no_body_or_preview_is_ever_requested(self):
        self.server.changes["s5"] = {"newState": "s6", "created": ["e1"]}
        self.server.emails["e1"] = email("e1")
        self.provider.account_arrivals("s5")
        requested = set(self.calls("Email/get")[0]["properties"])
        self.assertEqual(requested, {"id", "threadId", "mailboxIds", "keywords", "from", "subject", "receivedAt"})
        self.assertNotIn("fetchAllBodyValues", self.calls("Email/get")[0])

    def test_items_are_oldest_first_and_pages_are_followed(self):
        self.server.changes["s5"] = {"newState": "s6", "created": ["late"], "hasMoreChanges": True}
        self.server.changes["s6"] = {"newState": "s7", "created": ["early"]}
        self.server.emails.update({"late": email("late", received="2026-11-29T11:00:00Z"),
            "early": email("early", received="2026-11-29T08:00:00Z")})
        result = self.provider.account_arrivals("s5")
        self.assertEqual(([item["message_id"] for item in result["items"]], result["cursor"]), (["early", "late"], "s7"))
        self.assertEqual([args["sinceState"] for args in self.calls("Email/changes")], ["s5", "s6"])
        self.assertTrue(all(args["maxChanges"] == 100 for args in self.calls("Email/changes")))

    def test_nothing_new_costs_one_call_and_keeps_the_position(self):
        self.server.changes["s5"] = {"newState": "s5", "created": []}
        self.assertEqual(self.provider.account_arrivals("s5"), {"cursor": "s5", "items": []})
        self.assertEqual(self.calls("Email/get"), [])

    def test_a_cursor_the_server_can_no_longer_use_restarts_from_now(self):
        self.server.cannot_calculate = True
        self.server.state = "s9"
        self.assertEqual(self.provider.account_arrivals("ancient"), {"cursor": "s9", "items": []})

    def test_a_paging_loop_stops(self):
        self.server.changes["s5"] = {"newState": "s5", "created": [], "hasMoreChanges": True}
        self.assertEqual(self.provider.account_arrivals("s5"), {"cursor": "s5", "items": []})
        self.assertEqual(len(self.calls("Email/changes")), 1)

    def test_odd_answers_are_provider_errors_that_carry_no_mail_data(self):
        for answer in ({"oldState": "other", "newState": "s6", "created": []}, {"newState": "", "created": []},
                {"newState": "s6", "created": "e1"}, {"newState": "s6", "created": [1]},
                {"newState": "s6", "created": [], "hasMoreChanges": "yes"}):
            self.server.changes["s5"] = answer
            with self.assertRaises(ProviderError) as caught:
                self.provider.account_arrivals("s5")
            self.assertEqual(caught.exception.code, "invalid_account_arrivals_response")
        with self.assertRaises(ProviderError) as caught:
            self.provider.account_arrivals("")
        self.assertEqual(caught.exception.code, "invalid_account_arrivals_cursor")

    def test_a_missing_inbox_is_a_provider_error(self):
        self.server.folders = [item for item in FOLDERS if item["role"] != "inbox"]
        with self.assertRaises(ProviderError) as caught:
            self.provider.account_arrivals("s5")
        self.assertEqual(caught.exception.code, "account_inbox_folder_missing")

    def test_hostile_header_text_is_flattened_and_bounded(self):
        self.server.changes["s5"] = {"newState": "s6", "created": ["e1"]}
        self.server.emails["e1"] = email("e1", name="Mal\r\nBcc: x", subject="Line one\r\nLine\ttwo " + "x" * 2000)
        item = self.provider.account_arrivals("s5")["items"][0]
        for text in (item["sender"], item["subject"]):
            self.assertNotIn("\n", text)
            self.assertNotIn("\r", text)
            self.assertNotIn("\t", text)
        self.assertLessEqual(len(item["subject"]), 998)


if __name__ == "__main__":
    unittest.main()
