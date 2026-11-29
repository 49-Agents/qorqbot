"""The engine core and the real Gmail provider (lane B) together over a scripted Google (httpx.MockTransport): a PUT builds
``engine_email.gmail.Gmail`` with the contract's constructor, the starting position is taken at hand-over, a later pass notes
new inbox mail, and a refused key sets the account's state. Skipped when the Gmail provider file is absent."""
import logging
import unittest
from tempfile import TemporaryDirectory

import httpx
from starlette.testclient import TestClient

from engine_email.accounts import Accounts
from engine_email.arrivals import Arrivals
from engine_email.http import create_app
from engine_email.store import Store
from test_accounts_support import ADMIN_HEADERS, SECRET_MARKERS, gmail_body, make_settings

try:
    from engine_email.gmail import Gmail
except ImportError:  # lane B's file is not there: the engine core still stands on its own
    Gmail = None

ACCOUNT = "g" + "c" * 16
API = "https://gmail.googleapis.com/gmail/v1/users/me"


class Google:
    def __init__(self):
        self.history_id, self.added, self.refuse_key, self.requests = "100", [], False, []

    def handler(self, request):
        url = str(request.url).split("?")[0]
        self.requests.append((request.method, url))
        if url == "https://oauth2.googleapis.com/token":
            if self.refuse_key:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ACCESS-MARKER", "expires_in": 3600,
                "scope": "https://www.googleapis.com/auth/gmail.modify"})
        if self.refuse_key and url.startswith(API):  # the cached access token stopped working too
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        if url == API + "/profile":
            return httpx.Response(200, json={"emailAddress": "owner@example.test", "historyId": self.history_id})
        if url == API + "/history":
            records = [{"id": str(int(self.history_id) + index + 1), "messagesAdded": [{"message": {
                "id": identity, "threadId": "th-" + identity, "labelIds": labels}}]}
                for index, (identity, labels) in enumerate(self.added)]
            return httpx.Response(200, json={"history": records,
                "historyId": str(int(self.history_id) + len(records))})
        if url.startswith(API + "/messages/"):
            identity = url.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": identity, "threadId": "th-" + identity, "internalDate": "1764410000000",
                "payload": {"headers": [{"name": "From", "value": "Ann <ann@example.test>"},
                    {"name": "Subject", "value": "Hello from Google"}]}})
        raise AssertionError("unexpected Google call " + url)


@unittest.skipIf(Gmail is None, "engine_email.gmail is not present")
class GmailContractTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.google = Google()
        self.settings = make_settings(directory.name)
        self.store = Store(self.settings.database)
        transport = httpx.MockTransport(self.google.handler)
        self.accounts = Accounts(self.settings, self.store,
            gmail_factory=lambda *args, **kwargs: Gmail(*args, transport=transport, **kwargs))
        self.arrivals = Arrivals(self.store, self.accounts)
        self.client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=self.accounts, arrivals=self.arrivals))
        self.addCleanup(self.accounts.close)

    def put(self, **fields):
        return self.client.put("/accounts/" + ACCOUNT, headers=ADMIN_HEADERS, json=gmail_body(**fields))

    def test_hand_over_takes_the_starting_position_and_a_later_pass_notes_new_mail(self):
        response = self.put()
        self.assertEqual((response.status_code, response.json()), (200, {"account_id": ACCOUNT, "kind": "gmail",
            "address": "owner@example.test", "state": "ready"}))
        self.assertEqual(self.store.arrival_cursor(ACCOUNT), "100")
        self.google.added = [("m-in", ["INBOX", "UNREAD"]), ("m-sent", ["SENT"]), ("m-draft", ["INBOX", "DRAFT"])]
        self.assertEqual(self.arrivals.run_once(), 1)
        items = self.client.get("/arrivals", headers=ADMIN_HEADERS).json()["items"]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual((item["account_id"], item["kind"], item["address"], item["message_id"], item["thread_id"],
            item["sender"], item["subject"]), (ACCOUNT, "gmail", "owner@example.test", "m-in", "th-m-in",
            "Ann <ann@example.test>", "Hello from Google"))
        self.assertEqual(self.store.arrival_cursor(ACCOUNT), "103")

    def test_a_key_google_refuses_sets_reconnect_required_without_leaking_it(self):
        self.put()
        self.google.refuse_key = True
        with self.assertLogs("engine_email.arrivals", level="WARNING") as logs:
            self.arrivals.run_once()
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"][0]["state"],
            "reconnect_required")
        for marker in SECRET_MARKERS + ("ACCESS-MARKER",):
            self.assertNotIn(marker, "\n".join(logs.output))
        self.google.refuse_key = False
        self.arrivals.run_once()
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"][0]["state"], "ready")

    def test_a_hand_over_with_a_key_google_refuses_still_answers_with_its_state(self):
        self.google.refuse_key = True
        with self.assertLogs("engine_email.arrivals", level="WARNING"):
            response = self.put()
        self.assertEqual((response.status_code, response.json()["state"]), (200, "reconnect_required"))
        self.assertIsNone(self.store.arrival_cursor(ACCOUNT))
        # Connecting again with a working key starts from now.
        self.google.refuse_key = False
        self.assertEqual(self.put(refresh_token="REFRESH-TOKEN-MARKER-NEW").json()["state"], "ready")
        self.assertEqual(self.store.arrival_cursor(ACCOUNT), "100")


if __name__ == "__main__":
    unittest.main()
