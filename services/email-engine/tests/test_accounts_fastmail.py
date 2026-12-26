"""Fastmail accounts handed over at run time through ``PUT /accounts/{id}``, beside Gmail accounts and the Fastmail account of the
environment. The provider is the real ``Fastmail`` class talking to a scripted JMAP server over ``httpx.MockTransport``; nothing
leaves this process and every token below is a made-up marker string that tests search for in responses, logs and the database."""
import json
import logging
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from starlette.testclient import TestClient

from engine_email.account import AccountMailService
from engine_email.accounts import Accounts, FastmailRecord
from engine_email.arrivals import Arrivals
from engine_email.fastmail import CORE, MAIL, SUBMISSION, Fastmail
from engine_email.http import create_app
from engine_email.models import FastmailAccountSettings
from engine_email.service import EmailService
from engine_email.store import Store
from test_accounts_support import (ADMIN_HEADERS, SECRET_MARKERS, FakeFastmailProvider, FakeProvider, fake_factory,
    gmail_body, make_settings)

TOKEN_A, TOKEN_B = "FASTMAIL-TOKEN-MARKER-A", "FASTMAIL-TOKEN-MARKER-B"
TOKENS = (TOKEN_A, TOKEN_B)
GMAIL_ID = "g" + "a" * 16


def fastmail_body(account_id="fm-a", token=TOKEN_A, **extra):
    return {"kind": "fastmail", "account_id": account_id, "api_token": token, **extra}


def email(identity, *, box="inbox", address="sender@example.test", subject="Hello", received="2026-12-05T10:00:00Z"):
    return {"id": identity, "threadId": "T" + identity, "mailboxIds": {box: True}, "keywords": {},
        "from": [{"name": "Sender", "email": address}], "subject": subject, "receivedAt": received}


class Login:
    """What one Fastmail token opens: a JMAP login with a primary account and any number of other JMAP accounts."""

    def __init__(self, token, jmap_id, username, *, others=()):
        self.token, self.jmap_id, self.username = token, jmap_id, username
        self.accounts = [jmap_id, *others]
        self.folders = {name: [{"id": "inbox-" + name, "role": "inbox", "name": "Inbox of " + name},
            {"id": "sent-" + name, "role": "sent", "name": "Sent"}] for name in self.accounts}
        self.emails, self.changes, self.state = {}, {}, "s1"
        self.addressed = []  # the JMAP account of every method call, in order
        self.writes = []     # the arguments of every Mailbox/set
        self.reads = []      # (method, arguments) of every Email/query and Email/get

    def mail(self, identity, **more):
        """A message that arrived in this login's inbox."""
        self.emails[identity] = email(identity, box="inbox-" + self.jmap_id, **more)


class Jmap:
    """A tiny JMAP server for any number of logins, told apart by the bearer token."""

    def __init__(self):
        self.logins, self.requests, self.built = {}, [], []

    def add(self, token, jmap_id, username, **more):
        self.logins[token] = Login(token, jmap_id, username, **more)
        return self.logins[token]

    def factory(self, settings):
        """What ``Accounts`` calls to make a Fastmail provider: the real class, over this server."""
        provider = Fastmail(settings, client=httpx.Client(transport=httpx.MockTransport(self.handler)))
        self.built.append((settings, provider))
        return provider

    def handler(self, request):
        supplied = request.headers.get("Authorization", "")
        self.requests.append((request.method, supplied))
        login = self.logins.get(supplied[len("Bearer "):])
        if login is None:
            return httpx.Response(401, json={"type": "unauthorized"})
        if request.method == "GET":
            return httpx.Response(200, json={"capabilities": {CORE: {}, MAIL: {}, SUBMISSION: {}},
                "accounts": {name: {"accountCapabilities": {MAIL: {}, SUBMISSION: {}}, "isReadOnly": False}
                    for name in login.accounts},
                "primaryAccounts": {MAIL: login.jmap_id}, "username": login.username,
                "apiUrl": "https://api.fastmail.com/jmap/api/",
                "uploadUrl": "https://api.fastmail.com/jmap/upload/{accountId}/",
                "downloadUrl": "https://api.fastmail.com/jmap/download/{accountId}/{blobId}/{name}"})
        name, args, tag = json.loads(request.content)["methodCalls"][0]
        account = args["accountId"]
        login.addressed.append(account)
        if name in {"Email/query", "Email/get"}:
            login.reads.append((name, args))
        if name == "Mailbox/get":
            data = {"state": "m1", "list": login.folders[account], "notFound": []}
        elif name == "Mailbox/set":
            login.writes.append(args)
            data = {"oldState": "m1", "newState": "m2", "created": {"prepared": {"id": "new-" + account}}}
        elif name == "Identity/get":
            data = {"list": [{"id": "i1", "name": "Owner", "email": login.username}]}
        elif name == "Email/get" and args.get("ids") == []:
            data = {"state": login.state, "list": [], "notFound": []}
        elif name == "Email/get":
            data = {"state": login.state, "list": [login.emails[item] for item in args["ids"] if item in login.emails],
                "notFound": [item for item in args["ids"] if item not in login.emails]}
        elif name == "Email/query":
            ids = sorted(login.emails)
            data = {"ids": ids, "position": 0, "total": len(ids), "queryState": "q1"}
        elif name == "Email/changes":
            data = {"oldState": args["sinceState"], "updated": [], "destroyed": [], "hasMoreChanges": False,
                **login.changes[args["sinceState"]]}
        else:
            raise AssertionError("unexpected JMAP call " + name)
        return httpx.Response(200, json={"methodResponses": [[name, {"accountId": account, **data}, tag]]})


class FastmailBase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        FakeProvider.instances = []
        self.jmap = Jmap()
        self.login_a = self.jmap.add(TOKEN_A, "ua", "owner-a@fastmail.test")
        self.login_b = self.jmap.add(TOKEN_B, "ub", "owner-b@fastmail.test")
        self.settings = make_settings(self.directory)
        self.store = Store(self.settings.database)
        self.accounts = Accounts(self.settings, self.store, gmail_factory=fake_factory, fastmail_factory=self.jmap.factory)
        self.arrivals = Arrivals(self.store, self.accounts)
        self.client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=self.accounts, arrivals=self.arrivals))

    def put(self, account_id="fm-a", **fields):
        return self.client.put("/accounts/" + account_id, headers=ADMIN_HEADERS,
            json=fastmail_body(account_id, **fields))

    def get(self, path):
        return self.client.get(path, headers=ADMIN_HEADERS)

    def listed(self):
        return self.get("/accounts").json()["accounts"]


class RegistrationTests(FastmailBase):
    def test_put_registers_a_fastmail_account_and_answers_its_public_record(self):
        response = self.put()
        expected = {"account_id": "fm-a", "kind": "fastmail", "address": "owner-a@fastmail.test", "state": "ready"}
        self.assertEqual((response.status_code, response.json()), (200, expected))
        self.assertEqual(self.listed(), [expected])
        self.assertNotIn(TOKEN_A, json.dumps([response.json(), self.listed()]))

    def test_the_provider_is_built_from_per_account_values_and_not_from_the_engine_settings(self):
        self.put(jmap_account_id="ua")
        [(built, provider)] = self.jmap.built
        self.assertIsInstance(built, FastmailAccountSettings)
        self.assertEqual((built.api_token, built.account_id, built.timeout), (TOKEN_A, "ua", self.settings.timeout))
        self.assertIs(provider.settings, built)
        self.assertEqual(self.settings.api_token, "")  # the engine's own settings are untouched
        self.put("fm-b", token=TOKEN_B)
        self.assertEqual([item.api_token for item, _ in self.jmap.built], [TOKEN_A, TOKEN_B])
        self.assertEqual(self.jmap.built[1][0].account_id, "")

    def test_the_same_values_change_nothing_and_new_values_replace_the_account(self):
        self.put()
        self.put()
        self.assertEqual(len(self.jmap.built), 1)  # nothing rebuilt, nothing closed
        self.assertFalse(self.jmap.built[0][1].client.is_closed)
        self.put(token=TOKEN_B)
        self.assertEqual(len(self.jmap.built), 2)
        self.assertTrue(self.jmap.built[0][1].client.is_closed)
        self.assertEqual(self.listed()[0]["address"], "owner-b@fastmail.test")
        self.put(token=TOKEN_B, jmap_account_id="ub")  # a different JMAP account is different values
        self.assertEqual(len(self.jmap.built), 3)
        self.assertTrue(self.jmap.built[1][1].client.is_closed)
        self.assertEqual(len(self.listed()), 1)

    def test_delete_forgets_the_account_its_cursor_and_closes_its_provider(self):
        self.put()
        self.assertIsNotNone(self.store.arrival_cursor("fm-a"))  # the starting position taken at hand-over
        self.assertEqual(self.client.delete("/accounts/fm-a", headers=ADMIN_HEADERS).json(), {"removed": True})
        self.assertIsNone(self.store.arrival_cursor("fm-a"))
        self.assertTrue(self.jmap.built[0][1].client.is_closed)
        self.assertEqual(self.client.delete("/accounts/fm-a", headers=ADMIN_HEADERS).json(), {"removed": False})
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.get("/accounts/fm-a/folders").status_code, 404)

    def test_a_gmail_and_a_fastmail_account_live_side_by_side(self):
        self.client.put("/accounts/" + GMAIL_ID, headers=ADMIN_HEADERS, json=gmail_body())
        self.put()
        self.put("fm-b", token=TOKEN_B)
        self.assertEqual([(item["account_id"], item["kind"]) for item in self.listed()],
            [("fm-a", "fastmail"), ("fm-b", "fastmail"), (GMAIL_ID, "gmail")])
        self.assertEqual(self.get("/accounts/" + GMAIL_ID + "/identities").json()["identities"][0]["email"],
            "owner@example.test")
        self.assertEqual(self.get("/accounts/fm-b/identities").json()["identities"][0]["email"], "owner-b@fastmail.test")
        self.assertEqual(self.client.delete("/accounts/fm-a", headers=ADMIN_HEADERS).json(), {"removed": True})
        self.assertEqual([item["account_id"] for item in self.listed()], ["fm-b", GMAIL_ID])
        self.assertFalse(FakeProvider.instances[0].closed)

    def test_reserved_and_malformed_ids_are_refused(self):
        for account_id, status, code in (("fastmail", 409, "account_id_reserved"), ("bad.id", 400, "invalid_account_id"),
                ("x" * 300, 400, "invalid_account_id")):
            response = self.put(account_id)
            self.assertEqual((response.status_code, response.json()), (status, {"error": code}), account_id)
        self.assertEqual(self.listed(), [])

    def test_the_id_in_the_body_must_be_the_id_of_the_route(self):
        response = self.client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=fastmail_body("fm-b"))
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}))
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.jmap.built, [])

    def test_invalid_bodies_get_one_fixed_answer_that_never_quotes_the_input(self):
        bad = [fastmail_body(token=""), fastmail_body(token="line\nbreak"), fastmail_body(token="x" * 5000),
            fastmail_body(token=7), fastmail_body(jmap_account_id=""), fastmail_body(jmap_account_id="a b"),
            fastmail_body(jmap_account_id=5), fastmail_body(extra="FASTMAIL-TOKEN-MARKER-A"),
            {"kind": "fastmail", "api_token": TOKEN_A}, {"kind": "fastmail", "account_id": "fm-a"},
            {**gmail_body(), "kind": "fastmail"}, {**fastmail_body(), "address": "owner@example.test"},
            {**fastmail_body(), "client_secret": SECRET_MARKERS[1]}, {"kind": "other", "api_token": TOKEN_A}]
        for body in bad:
            response = self.client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=body)
            self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}), body)
        raw = self.client.put("/accounts/fm-a", headers=ADMIN_HEADERS, content=b'{"kind": "fastmail", ' + TOKEN_A.encode())
        self.assertEqual((raw.status_code, raw.json()), (400, {"error": "invalid_account"}))
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.jmap.built, [])

    def test_a_factory_refusing_the_values_is_a_fixed_400(self):
        def refuse(settings):
            raise ValueError(settings.api_token + " is unusable")
        client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=Accounts(self.settings, self.store, fastmail_factory=refuse)))
        response = client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=fastmail_body())
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}))

    def test_every_route_still_needs_the_admin_token(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer " + "r" * 40}):
            response = self.client.put("/accounts/fm-a", headers=headers, json=fastmail_body())
            self.assertEqual(response.status_code, 401, headers)
        self.assertEqual(self.jmap.built, [])


class ServingTests(FastmailBase):
    def test_a_registered_account_is_served_under_accounts_like_a_gmail_account(self):
        self.login_a.mail("m1")
        self.put()
        self.assertEqual([item["id"] for item in self.get("/accounts/fm-a/folders").json()["folders"]],
            ["inbox-ua", "sent-ua"])
        self.assertEqual(self.get("/accounts/fm-a/identities").json()["identities"][0]["email"], "owner-a@fastmail.test")
        self.assertEqual(self.client.get("/accounts/fm-a/messages", headers=ADMIN_HEADERS, params={"q": "x"}).json()["ids"],
            ["m1"])
        metadata = self.get("/accounts/fm-a/metadata").json()
        self.assertEqual([item["id"] for item in metadata["folders"]], ["inbox-ua", "sent-ua"])
        self.assertIn("send", metadata["actions"])
        self.assertEqual(self.get("/accounts/fm-a").json()["folders"], metadata["folders"])
        self.assertEqual(self.get("/accounts/fm-zzz/folders").status_code, 404)

    def test_each_account_asks_the_provider_with_its_own_token_only(self):
        self.login_b.mail("b1")
        self.put()
        self.put("fm-b", token=TOKEN_B)
        self.assertEqual(self.get("/accounts/fm-b/messages").json()["ids"], ["b1"])
        self.assertEqual(self.get("/accounts/fm-a/messages").json()["ids"], [])
        self.assertEqual(set(self.login_a.addressed), {"ua"})
        self.assertEqual(set(self.login_b.addressed), {"ub"})
        for token, expected in ((TOKEN_A, 1), (TOKEN_B, 1)):
            self.assertGreaterEqual(sum(1 for _, supplied in self.jmap.requests if supplied == "Bearer " + token), expected)
        self.assertTrue(all(supplied in {"Bearer " + TOKEN_A, "Bearer " + TOKEN_B} for _, supplied in self.jmap.requests))

    def test_a_chosen_jmap_account_is_the_one_the_provider_asks(self):
        other = self.jmap.add("FASTMAIL-TOKEN-MARKER-C", "uc", "owner-c@fastmail.test", others=("shared-1",))
        self.put("fm-c", token="FASTMAIL-TOKEN-MARKER-C", jmap_account_id="shared-1")
        self.assertEqual([item["id"] for item in self.get("/accounts/fm-c/folders").json()["folders"]],
            ["inbox-shared-1", "sent-shared-1"])
        self.assertEqual(set(other.addressed), {"shared-1"})

    def test_without_a_chosen_jmap_account_the_primary_one_is_used(self):
        self.put()
        self.get("/accounts/fm-a/folders")
        self.assertEqual(set(self.login_a.addressed), {"ua"})

    def test_a_refused_token_is_a_reconnect_state_and_never_shows_the_token(self):
        revoked = "FASTMAIL-TOKEN-MARKER-REVOKED"
        with self.assertLogs("engine_email.arrivals", level=logging.WARNING) as logged:  # the starting position fails
            response = self.put(token=revoked)
        self.assertNotIn(revoked, "\n".join(logged.output))
        self.assertEqual((response.status_code, response.json()),
            (200, {"account_id": "fm-a", "kind": "fastmail", "address": "", "state": "reconnect_required"}))
        folders = self.get("/accounts/fm-a/folders")
        self.assertEqual((folders.status_code, folders.json()), (401, {"error": "fastmail_request_failed"}))
        self.assertNotIn(revoked, response.text + folders.text + json.dumps(self.listed()))
        fixed = self.put(token=TOKEN_A)  # a new token replaces the account and it is healthy again
        self.assertEqual((fixed.json()["state"], fixed.json()["address"]), ("ready", "owner-a@fastmail.test"))


    def test_mail_with_one_correspondent_is_searched_and_read_without_its_body(self):
        self.put()
        self.login_a.folders["ua"] += [{"id": name, "role": name, "name": name} for name in ("drafts", "trash", "junk")]
        self.login_a.mail("m1")
        self.assertEqual(self.get("/accounts/fm-a/messages?correspondent=an%40example.test&limit=2").json()["ids"], ["m1"])
        copied = {"operator": "OR", "conditions": [{field: "an@example.test"} for field in ("to", "cc", "bcc")]}
        address = {"operator": "OR", "conditions": [{"from": "an@example.test"},
            {"operator": "AND", "conditions": [{"inMailbox": "sent-ua"}, copied]}]}
        self.assertEqual(self.login_a.reads[-1][1]["filter"], {"operator": "AND", "conditions": [
            address, {"inMailboxOtherThan": ["drafts", "trash", "junk"]}, {"notKeyword": "$draft"}]})
        self.assertEqual(self.get("/accounts/fm-a/messages/m1?body=false").status_code, 200)
        asked = self.login_a.reads[-1][1]
        self.assertNotIn("fetchAllBodyValues", asked)
        self.assertFalse({"bodyValues", "textBody", "htmlBody", "attachments"} & set(asked["properties"]))
        self.assertIn("bcc", asked["properties"])


class ArrivalsTests(FastmailBase):
    def test_arrivals_carry_the_registry_id_the_kind_and_the_address(self):
        self.put()
        self.login_a.changes["s1"] = {"newState": "s2", "created": ["e1"]}
        self.login_a.changes["s2"] = {"newState": "s2", "created": []}
        self.login_a.mail("e1", subject="Report")
        self.assertEqual(self.arrivals.run_once(), 1)
        self.assertEqual(self.arrivals.run_once(), 0)  # the position moved on: nothing repeated
        [item] = self.get("/arrivals").json()["items"]
        self.assertEqual((item["account_id"], item["kind"], item["address"], item["message_id"], item["subject"]),
            ("fm-a", "fastmail", "owner-a@fastmail.test", "e1", "Report"))

    def test_mail_before_the_hand_over_is_not_noted_but_mail_after_it_is(self):
        self.login_a.mail("old")
        self.login_a.state = "s5"
        self.put()  # the starting position is s5, taken at once
        self.assertEqual(self.store.arrival_cursor("fm-a"), "s5")
        self.login_a.changes["s5"] = {"newState": "s5", "created": []}
        self.assertEqual(self.arrivals.run_once(), 0)
        self.login_a.mail("new")
        self.login_a.changes["s5"] = {"newState": "s6", "created": ["new"]}
        self.assertEqual(self.arrivals.run_once(), 1)
        self.assertEqual([item["message_id"] for item in self.get("/arrivals").json()["items"]], ["new"])

    def test_fastmail_and_gmail_accounts_share_the_one_arrivals_list(self):
        self.client.put("/accounts/" + GMAIL_ID, headers=ADMIN_HEADERS, json=gmail_body("g@example.test"))
        self.put()
        self.put("fm-b", token=TOKEN_B)
        FakeProvider.instances[0].deliver("g1")
        for login, name in ((self.login_a, "a1"), (self.login_b, "b1")):
            login.changes["s1"] = {"newState": "s2", "created": [name]}
            login.mail(name)
        self.assertEqual(self.arrivals.run_once(), 3)
        items = self.get("/arrivals").json()["items"]
        self.assertEqual(sorted((item["account_id"], item["kind"], item["message_id"]) for item in items),
            [("fm-a", "fastmail", "a1"), ("fm-b", "fastmail", "b1"), (GMAIL_ID, "gmail", "g1")])
        self.assertEqual([item["seq"] for item in items], sorted(item["seq"] for item in items))

    def test_a_failing_fastmail_account_never_stops_the_others(self):
        self.client.put("/accounts/" + GMAIL_ID, headers=ADMIN_HEADERS, json=gmail_body("g@example.test"))
        self.put()
        FakeProvider.instances[0].deliver("g1")
        del self.jmap.logins[TOKEN_A]  # the token is revoked at the provider
        with self.assertLogs("engine_email.arrivals", level=logging.WARNING) as logged:
            self.assertEqual(self.arrivals.run_once(), 1)
        self.assertNotIn(TOKEN_A, "\n".join(logged.output))
        self.assertEqual({item["account_id"]: item["state"] for item in self.listed()},
            {"fm-a": "reconnect_required", GMAIL_ID: "ready"})


class SecrecyTests(FastmailBase):
    def test_the_token_is_never_in_a_repr_a_log_line_a_response_or_the_database(self):
        with self.assertNoLogs("engine_email", level=logging.DEBUG):
            responses = [self.put(), self.get("/accounts"), self.get("/accounts/fm-a/metadata"),
                self.get("/accounts/fm-a/messages"), self.get("/accounts/fm-a/folders")]
        self.login_a.changes["s1"] = {"newState": "s1", "created": []}
        self.arrivals.run_once()
        for response in responses:
            self.assertNotIn(TOKEN_A, response.text)
        for path in Path(self.directory).glob("engine.sqlite3*"):
            self.assertNotIn(TOKEN_A.encode(), path.read_bytes(), path.name)
        [(built, provider)] = self.jmap.built
        entry = self.accounts.get("fm-a")
        record = FastmailRecord.model_validate(fastmail_body())
        for value in (built, record, provider, entry, entry.service, entry.provider, entry.public()):
            self.assertNotIn(TOKEN_A, repr(value) + str(value))
        self.assertNotIn(TOKEN_A, repr(vars(entry)) + repr(vars(entry.service)))

    def test_a_validation_failure_never_quotes_the_token(self):
        for body in (fastmail_body(extra=1), {**fastmail_body(), "jmap_account_id": TOKEN_A + " with space"}):
            response = self.client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=body)
            self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}))
            self.assertNotIn(TOKEN_A, response.text)


def folder_action(account_id, request_id="req-1", **extra):
    return {"request_id": request_id, "account_id": account_id, "action": "folder_create", "name": "Projects", **extra}


class OwnershipTests(FastmailBase):
    """A registered Fastmail account speaks its registry id: the JMAP account id stays inside the provider."""

    def test_the_account_surface_names_the_account_by_its_registry_id(self):
        self.put()
        for path in ("/accounts/fm-a", "/accounts/fm-a/metadata"):
            self.assertEqual(self.get(path).json()["account_id"], "fm-a", path)
        self.assertEqual(set(self.login_a.addressed), {"ua"})  # the provider still asks the JMAP account

    def test_an_action_with_the_registry_id_is_applied_once_and_its_receipt_is_the_accounts_own(self):
        self.put()
        done = self.client.post("/accounts/fm-a/actions", headers=ADMIN_HEADERS, json=folder_action("fm-a"))
        self.assertEqual((done.status_code, done.json()["state"], done.json()["account_id"]), (200, "completed", "fm-a"))
        self.assertEqual(self.login_a.writes, [{"create": {"prepared": {"name": "Projects"}}, "accountId": "ua"}])
        own = self.get("/accounts/fm-a/actions/req-1")
        self.assertEqual((own.status_code, own.json()["account_id"], own.json()["state"]), (200, "fm-a", "completed"))
        replay = self.client.post("/accounts/fm-a/actions", headers=ADMIN_HEADERS, json=folder_action("fm-a"))
        self.assertEqual((replay.status_code, replay.json()["state"]), (200, "completed"))
        self.assertEqual(len(self.login_a.writes), 1)  # a replay never writes again

    def test_an_action_frozen_with_the_jmap_account_id_is_refused(self):
        self.put()
        refused = self.client.post("/accounts/fm-a/actions", headers=ADMIN_HEADERS, json=folder_action("ua"))
        self.assertEqual((refused.status_code, refused.json()), (409, {"error": "account_identity_mismatch"}))
        self.assertEqual(self.login_a.writes, [])
        self.assertEqual(self.get("/accounts/fm-a/actions/req-1").status_code, 404)

    def test_another_account_never_sees_or_replays_a_receipt(self):
        self.put()
        self.put("fm-b", token=TOKEN_B)
        self.client.post("/accounts/fm-a/actions", headers=ADMIN_HEADERS, json=folder_action("fm-a"))
        other = self.get("/accounts/fm-b/actions/req-1")
        self.assertEqual((other.status_code, other.json()), (404, {"error": "operation_not_found"}))
        replay = self.client.post("/accounts/fm-b/actions", headers=ADMIN_HEADERS, json=folder_action("fm-b"))
        self.assertEqual((replay.status_code, replay.json()), (409, {"error": "account_request_conflict"}))
        self.assertEqual(self.login_b.writes, [])

    def test_only_the_owning_account_reconciles_a_pending_send(self):
        self.put()
        self.put("fm-b", token=TOKEN_B)
        send = dict(request_id="send-1", account_id="fm-a", action="send", from_address="owner-a@fastmail.test",
            identity_id="i1", to=["x@example.test"], subject="S", body="B")
        self.store.begin_account_operation("send-1", "0" * 64, "send", json.dumps(send, sort_keys=True))
        self.store.save_account_operation("send-1", "uncertain", result={"draft_id": "d1"})
        asked = []
        for name in ("fm-a", "fm-b"):
            provider = self.accounts.get(name).provider
            provider.account_submission = lambda draft_id, *, action=None, name=name: asked.append(name) or {
                "id": "sub", "undoStatus": "final"}
        self.assertEqual(self.get("/accounts/fm-b/actions/send-1").status_code, 404)
        self.assertEqual(asked, [])
        self.assertEqual(self.store.account_operation("send-1")["state"], "uncertain")
        via_a = self.get("/accounts/fm-a/actions/send-1")
        self.assertEqual((via_a.status_code, via_a.json()["state"]), (200, "completed"))
        self.assertEqual(asked, ["fm-a"])


class EnvironmentRouteTests(unittest.TestCase):
    """The Fastmail account of the environment keeps working, and a registered one sits beside it."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        FakeProvider.instances = []
        self.jmap = Jmap()
        self.login = self.jmap.add(TOKEN_A, "ua", "owner-a@fastmail.test")
        self.settings = make_settings(directory.name, api_token="fastmail-test-token")
        self.store = Store(self.settings.database)
        self.provider = FakeFastmailProvider()
        self.service = EmailService(self.settings, self.store, self.provider)
        self.client = TestClient(create_app(self.service, background=False, gmail_factory=fake_factory,
            fastmail_factory=self.jmap.factory))

    def test_the_environment_account_is_served_as_before_and_listed_first(self):
        put = self.client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=fastmail_body())
        self.assertEqual(put.status_code, 200)
        listed = self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"]
        self.assertEqual([(item["account_id"], item["kind"]) for item in listed],
            [("fastmail", "fastmail"), ("fm-a", "fastmail")])
        self.assertEqual(self.client.get("/fastmail", headers=ADMIN_HEADERS).json()["account_id"], "jmap-acct")
        self.assertEqual(self.client.get("/accounts/fastmail/metadata", headers=ADMIN_HEADERS).json()["account_id"],
            "jmap-acct")
        self.assertEqual([item["id"] for item in self.client.get("/accounts/fm-a/folders", headers=ADMIN_HEADERS)
            .json()["folders"]], ["inbox-ua", "sent-ua"])
        self.assertEqual(self.client.get("/fastmail/folders", headers=ADMIN_HEADERS).json()["folders"][0]["id"], "inbox-1")

    def test_a_registered_account_cannot_take_the_name_or_the_jmap_id_of_the_environment_account(self):
        for account_id in ("fastmail", "jmap-acct"):
            response = self.client.put("/accounts/" + account_id, headers=ADMIN_HEADERS, json=fastmail_body(account_id))
            self.assertEqual((response.status_code, response.json()), (409, {"error": "account_id_reserved"}), account_id)
        self.assertEqual(self.client.delete("/accounts/fastmail", headers=ADMIN_HEADERS).status_code, 409)
        self.assertEqual(self.jmap.built, [])

    def test_the_environment_account_and_a_registered_one_both_report_arrivals(self):
        account = AccountMailService(self.settings, self.store, self.provider, account_key=self.store.bound_account_id)
        accounts = Accounts(self.settings, self.store, fastmail=(self.provider, account), fastmail_factory=self.jmap.factory)
        arrivals = Arrivals(self.store, accounts)
        client = TestClient(create_app(self.service, background=False, accounts=accounts, arrivals=arrivals))
        client.put("/accounts/fm-a", headers=ADMIN_HEADERS, json=fastmail_body())
        self.login.changes["s1"] = {"newState": "s2", "created": ["a1"]}
        self.login.changes["s2"] = {"newState": "s2", "created": []}
        self.login.mail("a1")
        self.assertEqual(arrivals.run_once(), 1)  # the environment account takes its starting position; fm-a has a1
        self.provider.deliver("env-1")
        self.assertEqual(arrivals.run_once(), 1)
        items = client.get("/arrivals", headers=ADMIN_HEADERS).json()["items"]
        self.assertEqual(sorted((item["account_id"], item["message_id"]) for item in items),
            [("fastmail", "env-1"), ("fm-a", "a1")])


if __name__ == "__main__":
    unittest.main()
