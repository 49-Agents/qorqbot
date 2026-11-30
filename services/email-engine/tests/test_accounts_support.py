"""Shared fakes for the account-registry and arrivals tests. No network, no real credential: every secret below is a
made-up marker string that tests then search for in responses, logs and the database file."""
from pathlib import Path

from engine_email.fastmail import ProviderError
from engine_email.models import Settings

ADMIN = "a" * 40
ADMIN_HEADERS = {"Authorization": "Bearer " + ADMIN}
READ_HEADERS = {"Authorization": "Bearer " + "r" * 40}
SECRET_MARKERS = ("CLIENT-ID-MARKER", "CLIENT-SECRET-MARKER", "REFRESH-TOKEN-MARKER")


def make_settings(directory, **overrides):
    values = dict(database=Path(directory) / "engine.sqlite3", read_token="r" * 40, send_token="s" * 40,
        api_token="", mailboxes=(), admin_token=ADMIN)
    values.update(overrides)
    return Settings(**values)


def gmail_body(address="owner@example.test", **overrides):
    body = {"kind": "gmail", "address": address, "client_id": SECRET_MARKERS[0],
        "client_secret": SECRET_MARKERS[1], "refresh_token": SECRET_MARKERS[2]}
    body.update(overrides)
    return body


class FakeProvider:
    """A Gmail-shaped provider: serves a small fixed mailbox and a scripted stream of new mail."""
    instances = []

    def __init__(self, account_id, address, client_id, client_secret, refresh_token, *, transport=None, timeout=30):
        self.account_id, self.address, self.timeout = account_id, address, timeout
        self.credentials = (client_id, client_secret, refresh_token)
        self.closed, self.calls = False, []
        self.mail = []          # arrivals the provider will report, in order
        self.fail = None        # an exception to raise from account_arrivals
        self.submission_calls = 0
        FakeProvider.instances.append(self)

    def close(self):
        self.closed = True

    def session(self):
        return {"accountId": self.account_id, "capabilities": {"fake": {}},
            "accounts": {self.account_id: {"accountCapabilities": {"fake": {}}}}}

    def account_folders(self):
        return [{"id": "INBOX", "name": "Inbox", "role": "inbox"}, {"id": self.address, "name": "Mine"}]

    def account_identities(self):
        return [{"id": "primary", "name": "", "email": self.address, "replyTo": None, "bcc": None}]

    def account_search(self, params, *, limit=50, position=0):
        self.calls.append(("search", dict(params)))
        return {"ids": ["m-" + self.address], "position": position, "total": 1, "query_state": "q"}

    def account_message(self, identity, *, body=True):
        return {"message": {"id": identity, "owner": self.address}, "expected_state": "s1"}

    def account_update_message(self, identity, action, *, expected_state=None):
        self.calls.append(("update", identity))
        return {"message_id": identity, "provider": {"by": self.address}}

    def account_submission(self, draft_id, *, action=None):
        self.submission_calls += 1
        return {"id": "sub", "undoStatus": "final"}

    def account_arrivals(self, cursor):
        if self.fail is not None:
            raise self.fail
        if cursor is None:
            return {"cursor": str(len(self.mail)), "items": []}
        return {"cursor": str(len(self.mail)), "items": list(self.mail[int(cursor):])}

    def deliver(self, message_id, *, sender="Sender <sender@example.test>", subject="Hello"):
        self.mail.append({"message_id": message_id, "thread_id": "t-" + message_id, "sender": sender,
            "subject": subject, "received_at": "2026-11-29T10:00:00Z"})


def fake_factory(account_id, address, client_id, client_secret, refresh_token, *, transport=None, timeout=30):
    return FakeProvider(account_id, address, client_id, client_secret, refresh_token, timeout=timeout)


class FakeFastmailProvider:
    """What ``EmailService`` and the legacy ``/fastmail`` route need from the Fastmail provider."""

    def __init__(self, account_id="jmap-acct", username="owner@fastmail.test"):
        self.account_id, self.username, self.closed = account_id, username, False
        self.settings = None
        self.mail, self.fail = [], None

    def close(self):
        self.closed = True

    def session(self):
        return {"accountId": self.account_id, "username": self.username, "capabilities": {"urn:mail": {}},
            "accounts": {self.account_id: {"accountCapabilities": {"urn:mail": {}}}}}

    def account_folders(self):
        return [{"id": "inbox-1", "name": "Inbox", "role": "inbox"}]

    def account_identities(self):
        return [{"id": "i1", "name": "", "email": self.username, "replyTo": None, "bcc": None}]

    def account_arrivals(self, cursor):
        if self.fail is not None:
            raise self.fail
        if cursor is None:
            return {"cursor": str(len(self.mail)), "items": []}
        return {"cursor": str(len(self.mail)), "items": list(self.mail[int(cursor):])}

    def deliver(self, message_id, *, sender="Other <other@example.test>", subject="Hi"):
        self.mail.append({"message_id": message_id, "thread_id": "t-" + message_id, "sender": sender,
            "subject": subject, "received_at": "2026-11-29T10:00:00Z"})


def failing(code="unavailable", status=None):
    return ProviderError(code, status=status)
