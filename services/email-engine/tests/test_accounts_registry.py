"""Account registry and its HTTP routes: PUT/GET/DELETE /accounts, the per-account mail surface, receipt isolation,
the credential-never-stored rule, and the engine without Fastmail. Injected fakes only; no network."""
import json
import logging
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from starlette.testclient import TestClient

from engine_email.http import create_app
from engine_email.fastmail import ProviderError
from engine_email.models import IntegrationClient, Mailbox
from engine_email.project import ProjectMailService
from engine_email.service import EmailService
from engine_email.store import Store
from test_accounts_support import (ADMIN_HEADERS, READ_HEADERS, SECRET_MARKERS, FakeFastmailProvider, FakeProvider,
    fake_factory, gmail_body, make_settings)
from engine_email.accounts import Accounts, GmailRecord

ID_A, ID_B = "g" + "a" * 16, "g" + "b" * 16


def action(account_id, request_id="req-1", message_id="m1", **extra):
    body = {"request_id": request_id, "account_id": account_id, "action": "message_update", "message_id": message_id,
        "seen": True, "expected_state": "s1"}
    body.update(extra)
    return body


class NoFastmailBase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        FakeProvider.instances = []
        client = IntegrationClient(client_id="paper", secret="i" * 40, workflow_owner="paper", managed_routes=True)
        self.settings = make_settings(self.directory, integrations=(client,))
        self.store = Store(self.settings.database)
        self.accounts = Accounts(self.settings, self.store, gmail_factory=fake_factory)
        self.client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=self.accounts))

    def put(self, account_id=ID_A, **fields):
        return self.client.put("/accounts/" + account_id, headers=ADMIN_HEADERS, json=gmail_body(**fields))


class RoutesTests(NoFastmailBase):
    def test_every_account_route_needs_the_admin_token(self):
        for method, path in (("GET", "/accounts"), ("GET", "/arrivals"), ("PUT", "/accounts/" + ID_A),
                ("DELETE", "/accounts/" + ID_A), ("GET", "/accounts/" + ID_A + "/metadata"),
                ("POST", "/accounts/" + ID_A + "/actions")):
            for headers in ({}, READ_HEADERS, {"Authorization": "Bearer wrong"}):
                response = self.client.request(method, path, headers=headers, json=gmail_body())
                self.assertEqual(response.status_code, 401, (method, path, headers))
        self.put()
        self.assertEqual(self.client.get("/accounts?token=" + "a" * 40, headers=ADMIN_HEADERS).status_code, 401)

    def test_put_registers_and_lists_the_public_record_only(self):
        response = self.put()
        self.assertEqual(response.status_code, 200)
        expected = {"account_id": ID_A, "kind": "gmail", "address": "owner@example.test", "state": "ready"}
        self.assertEqual(response.json(), expected)
        listed = self.client.get("/accounts", headers=ADMIN_HEADERS).json()
        self.assertEqual(listed, {"accounts": [expected]})
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, json.dumps([response.json(), listed]))
        provider = FakeProvider.instances[0]
        self.assertEqual(provider.credentials, SECRET_MARKERS)
        self.assertEqual(provider.timeout, self.settings.timeout)

    def test_address_is_lower_cased_and_put_is_idempotent(self):
        self.put(address="Owner@Example.TEST")
        again = self.put(address="owner@example.test")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(len(FakeProvider.instances), 1)  # same credentials: nothing rebuilt, nothing closed
        self.assertFalse(FakeProvider.instances[0].closed)
        self.assertEqual(again.json()["address"], "owner@example.test")

    def test_changed_credentials_replace_the_account_and_close_the_old_provider(self):
        self.put()
        self.put(refresh_token="REFRESH-TOKEN-MARKER-2")
        first, second = FakeProvider.instances
        self.assertTrue(first.closed)
        self.assertFalse(second.closed)
        self.assertEqual(len(self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"]), 1)

    def test_delete_forgets_the_account_and_its_cursor(self):
        self.put()
        self.assertIsNotNone(self.store.arrival_cursor(ID_A))  # the starting position taken at hand-over
        first = self.client.delete("/accounts/" + ID_A, headers=ADMIN_HEADERS)
        self.assertEqual(first.json(), {"removed": True})
        self.assertIsNone(self.store.arrival_cursor(ID_A))
        self.assertTrue(FakeProvider.instances[0].closed)
        self.assertEqual(self.client.delete("/accounts/" + ID_A, headers=ADMIN_HEADERS).json(), {"removed": False})
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json(), {"accounts": []})
        self.assertEqual(self.client.get("/accounts/" + ID_A + "/metadata", headers=ADMIN_HEADERS).status_code, 404)

    def test_delete_of_an_unknown_account_still_forgets_a_stale_cursor(self):
        self.store.record_arrivals(ID_B, "gmail", "x@example.test", "7", [])
        self.assertEqual(self.client.delete("/accounts/" + ID_B, headers=ADMIN_HEADERS).json(), {"removed": False})
        self.assertIsNone(self.store.arrival_cursor(ID_B))

    def test_invalid_bodies_get_one_fixed_answer_that_never_quotes_the_input(self):
        bad = [gmail_body(kind="fastmail"), gmail_body(address="not-an-address"), gmail_body(client_id=""),
            gmail_body(client_secret="line\nbreak"), gmail_body(refresh_token="x" * 5000), {"kind": "gmail"},
            {**gmail_body(), "extra": "REFRESH-TOKEN-MARKER"}, [], "text"]
        for body in bad:
            response = self.client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=body)
            self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}), body)
        raw = self.client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, content=b"{not json CLIENT-SECRET-MARKER")
        self.assertEqual((raw.status_code, raw.json()), (400, {"error": "invalid_account"}))
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json(), {"accounts": []})
        too_big = self.client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, content=b"x" * 70000)
        self.assertEqual(too_big.status_code, 413)

    def test_reserved_and_malformed_account_ids_are_refused(self):
        for account_id, status, code in (("fastmail", 409, "account_id_reserved"), ("bad.id", 400, "invalid_account_id"),
                ("x" * 300, 400, "invalid_account_id")):
            response = self.client.put("/accounts/" + account_id, headers=ADMIN_HEADERS, json=gmail_body())
            self.assertEqual((response.status_code, response.json()), (status, {"error": code}), account_id)
        self.assertEqual(self.client.delete("/accounts/fastmail", headers=ADMIN_HEADERS).status_code, 409)

    def test_without_the_gmail_provider_file_put_answers_a_fixed_501(self):
        accounts = Accounts(self.settings, self.store)  # default factory: lazy import of engine_email.gmail
        client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=accounts))
        with patch.dict(sys.modules, {"engine_email.gmail": None}):
            response = client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body())
        self.assertEqual((response.status_code, response.json()), (501, {"error": "gmail_not_available"}))
        self.assertEqual(client.get("/accounts", headers=ADMIN_HEADERS).json(), {"accounts": []})

    def test_a_factory_refusing_the_values_is_a_fixed_400(self):
        def refuse(*args, **kwargs):
            raise ValueError("REFRESH-TOKEN-MARKER is unusable")
        client = TestClient(create_app(None, background=False, settings=self.settings, store=self.store,
            accounts=Accounts(self.settings, self.store, gmail_factory=refuse)))
        response = client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body())
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid_account"}))

    def test_credentials_are_never_in_the_database_a_log_line_or_a_repr(self):
        with self.assertNoLogs("engine_email", level=logging.DEBUG):
            self.put()
            self.client.get("/accounts", headers=ADMIN_HEADERS)
            self.client.get("/accounts/" + ID_A + "/metadata", headers=ADMIN_HEADERS)
        for path in Path(self.directory).glob("engine.sqlite3*"):
            data = path.read_bytes()
            for marker in SECRET_MARKERS:
                self.assertNotIn(marker.encode(), data, path.name)
        record = GmailRecord.model_validate(gmail_body())
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, repr(record) + str(record))


class SurfaceTests(NoFastmailBase):
    def test_each_account_serves_only_its_own_mail(self):
        self.put(ID_A, address="a@example.test")
        self.put(ID_B, address="b@example.test", refresh_token="REFRESH-TOKEN-MARKER-B")
        for account_id, address in ((ID_A, "a@example.test"), (ID_B, "b@example.test")):
            base = "/accounts/" + account_id
            self.assertEqual(self.client.get(base + "/metadata", headers=ADMIN_HEADERS).json()["account_id"], account_id)
            self.assertEqual(self.client.get(base, headers=ADMIN_HEADERS).json()["account_id"], account_id)
            self.assertEqual(self.client.get(base + "/identities", headers=ADMIN_HEADERS).json(),
                {"identities": [{"id": "primary", "name": "", "email": address, "replyTo": None, "bcc": None}]})
            self.assertEqual(self.client.get(base + "/messages", headers=ADMIN_HEADERS, params={"q": "x"}).json()["ids"],
                ["m-" + address])
            self.assertEqual(self.client.get(base + "/messages/abc", headers=ADMIN_HEADERS).json()["message"]["owner"],
                address)
        self.assertEqual(self.client.get("/accounts/" + "g" + "c" * 16 + "/metadata", headers=ADMIN_HEADERS).status_code,
            404)

    def test_actions_are_bound_to_the_route_account(self):
        self.put(ID_A, address="a@example.test")
        self.put(ID_B, address="b@example.test")
        done = self.client.post("/accounts/" + ID_A + "/actions", headers=ADMIN_HEADERS, json=action(ID_A))
        self.assertEqual((done.status_code, done.json()["state"]), (200, "completed"))
        self.assertEqual(done.json()["result"]["provider"], {"by": "a@example.test"})
        # The other account's route refuses a body that names the first account.
        crossed = self.client.post("/accounts/" + ID_B + "/actions", headers=ADMIN_HEADERS,
            json=action(ID_A, request_id="req-2"))
        self.assertEqual((crossed.status_code, crossed.json()), (409, {"error": "account_identity_mismatch"}))
        self.assertEqual([call for call in FakeProvider.instances[1].calls if call[0] == "update"], [])

    def test_a_receipt_is_served_only_through_its_own_account(self):
        self.put(ID_A, address="a@example.test")
        self.put(ID_B, address="b@example.test")
        self.client.post("/accounts/" + ID_A + "/actions", headers=ADMIN_HEADERS, json=action(ID_A))
        own = self.client.get("/accounts/" + ID_A + "/actions/req-1", headers=ADMIN_HEADERS)
        self.assertEqual((own.status_code, own.json()["account_id"]), (200, ID_A))
        other = self.client.get("/accounts/" + ID_B + "/actions/req-1", headers=ADMIN_HEADERS)
        self.assertEqual((other.status_code, other.json()), (404, {"error": "operation_not_found"}))
        # Re-using the request id from the other account is a conflict, never a replay of the first account's receipt.
        replay = self.client.post("/accounts/" + ID_B + "/actions", headers=ADMIN_HEADERS, json=action(ID_B))
        self.assertEqual((replay.status_code, replay.json()), (409, {"error": "account_request_conflict"}))

    def test_another_account_can_never_complete_a_pending_send(self):
        self.put(ID_A, address="a@example.test")
        self.put(ID_B, address="b@example.test")
        send = dict(request_id="send-1", account_id=ID_A, action="send", from_address="a@example.test",
            identity_id="primary", to=["x@example.test"], subject="S", body="B")
        payload = json.dumps(send, sort_keys=True)
        self.store.begin_account_operation("send-1", "0" * 64, "send", payload)
        self.store.save_account_operation("send-1", "uncertain", result={"draft_id": "d1"})
        via_b = self.client.get("/accounts/" + ID_B + "/actions/send-1", headers=ADMIN_HEADERS)
        self.assertEqual(via_b.status_code, 404)
        self.assertEqual(FakeProvider.instances[1].submission_calls, 0)
        self.assertEqual(self.store.account_operation("send-1")["state"], "uncertain")
        via_a = self.client.get("/accounts/" + ID_A + "/actions/send-1", headers=ADMIN_HEADERS)
        self.assertEqual((via_a.status_code, via_a.json()["state"]), (200, "completed"))
        self.assertEqual(FakeProvider.instances[0].submission_calls, 1)

    def test_a_reconnect_refusal_through_the_route_is_remembered_and_cleared(self):
        self.put(ID_A)
        provider = FakeProvider.instances[0]
        def refused(*args, **kwargs):
            from test_accounts_support import failing
            raise failing("reconnect_required", 401)
        with patch.object(provider, "account_search", refused):
            response = self.client.get("/accounts/" + ID_A + "/messages", headers=ADMIN_HEADERS)
        self.assertEqual((response.status_code, response.json()), (401, {"error": "reconnect_required"}))
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"][0]["state"],
            "reconnect_required")
        self.assertEqual(self.client.get("/accounts/" + ID_A + "/messages", headers=ADMIN_HEADERS).status_code, 200)
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"][0]["state"], "ready")


class WithoutFastmailTests(NoFastmailBase):
    def test_project_mail_routes_answer_one_fixed_error_after_authentication(self):
        send, integration = {"Authorization": "Bearer " + "s" * 40}, {"Authorization": "Bearer " + "i" * 40}
        # (method, path, the credentials that get the fixed error; every other caller is 401 as before)
        routes = (("GET", "/fastmail", [ADMIN_HEADERS]), ("GET", "/fastmail/folders", [ADMIN_HEADERS]),
            ("POST", "/fastmail/actions", [ADMIN_HEADERS]), ("GET", "/mailboxes", [READ_HEADERS]),
            ("POST", "/sync", [READ_HEADERS]), ("POST", "/sends", [send]), ("GET", "/sends/x", [send]),
            ("POST", "/mailboxes/configure", [ADMIN_HEADERS]), ("POST", "/history/events", [READ_HEADERS]),
            ("GET", "/mailboxes/m/messages", [READ_HEADERS, integration]), ("GET", "/mailboxes/m/search", [READ_HEADERS]),
            ("POST", "/mailboxes/m/send/cancel", [READ_HEADERS]), ("POST", "/integrations/intents", [integration]),
            ("GET", "/integrations/routes", [ADMIN_HEADERS]), ("POST", "/integrations/routes/ensure", [ADMIN_HEADERS]))
        everyone = [ADMIN_HEADERS, READ_HEADERS, send, integration, {}, {"Authorization": "Bearer nope"}]
        for method, path, allowed in routes:
            for headers in everyone:
                response = self.client.request(method, path, headers=headers, json={})
                expected = (409, {"error": "fastmail_not_configured"}) if headers in allowed else (
                    401, {"error": "unauthenticated"})
                self.assertEqual((response.status_code, response.json()), expected, (method, path, headers))
            self.assertEqual(self.client.request(method, path + "?token=" + "a" * 40, headers=allowed[0], json={})
                .status_code, 401, (method, path))

    def test_health_is_unchanged_and_the_engine_is_otherwise_idle(self):
        response = self.client.get("/health/live")
        self.assertEqual(response.json(), {"live": True, "service": "engine-email", "provider": "fastmail"})
        self.assertEqual(self.client.get("/accounts", headers=ADMIN_HEADERS).json(), {"accounts": []})
        self.assertEqual(self.client.get("/arrivals", headers=ADMIN_HEADERS).json(), {"items": [], "latest": 0})


class WithFastmailTests(unittest.TestCase):
    """With a Fastmail provider the legacy routes keep working and Fastmail shows up beside the Gmail accounts."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        FakeProvider.instances = []
        self.settings = make_settings(directory.name, api_token="fastmail-test-token")
        self.store = Store(self.settings.database)
        self.provider = FakeFastmailProvider()
        self.service = EmailService(self.settings, self.store, self.provider)
        self.client = TestClient(create_app(self.service, background=False, gmail_factory=fake_factory))

    def test_legacy_fastmail_route_is_unchanged(self):
        metadata = self.client.get("/fastmail", headers=ADMIN_HEADERS)
        self.assertEqual(metadata.status_code, 200)
        self.assertEqual(metadata.json()["account_id"], "jmap-acct")
        self.assertEqual(self.client.get("/fastmail/folders", headers=ADMIN_HEADERS).json()["folders"][0]["id"], "inbox-1")
        self.assertEqual(self.client.get("/fastmail/actions/none", headers=ADMIN_HEADERS).status_code, 404)
        self.assertEqual(self.client.get("/fastmail", headers=READ_HEADERS).status_code, 401)

    def test_fastmail_is_listed_and_reachable_under_accounts_but_not_removable_or_replaceable(self):
        listed = self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"]
        self.assertEqual(listed, [{"account_id": "fastmail", "kind": "fastmail", "address": "owner@fastmail.test",
            "state": "ready"}])
        for name in ("fastmail", "jmap-acct"):
            self.assertEqual(self.client.get("/accounts/" + name + "/metadata", headers=ADMIN_HEADERS)
                .json()["account_id"], "jmap-acct")
        self.assertEqual(self.client.delete("/accounts/fastmail", headers=ADMIN_HEADERS).status_code, 409)
        self.assertEqual(self.client.put("/accounts/jmap-acct", headers=ADMIN_HEADERS, json=gmail_body()).status_code,
            409)

    def test_project_search_drafts_and_configure_answer_with_their_own_result_and_errors(self):
        box = Mailbox(ref="box", folder_id="f", address="box@example.test", project_id="p")
        self.service.settings = replace(self.settings, mailboxes=(box,))
        for name in ("search", "drafts"):
            with patch.object(ProjectMailService, name, side_effect=[{"from": name}, ProviderError("gone", status=404),
                    ProviderError("down")]) as called:
                answers = [self.client.get(f"/mailboxes/box/{name}?q=x", headers=READ_HEADERS) for _ in range(3)]
            self.assertEqual([(a.status_code, a.json()) for a in answers],
                [(200, {"from": name}), (404, {"error": "gone"}), (502, {"error": "down"})])
            called.assert_called_with(box, {"q": "x"})
            self.assertEqual(self.client.get(f"/mailboxes/none/{name}", headers=READ_HEADERS).status_code, 400)
            self.assertEqual(self.client.get(f"/mailboxes/box/{name}", headers=ADMIN_HEADERS).status_code, 401)
        for headers, body, expected in ((READ_HEADERS, b"{}", (401, "unauthenticated")),
                (ADMIN_HEADERS, b"{}", (400, "invalid_mailbox")), (ADMIN_HEADERS, b" " * 65537, (413, "request_too_large"))):
            answer = self.client.post("/mailboxes/configure", headers=headers, content=body)
            self.assertEqual((answer.status_code, answer.json()["error"]), expected)

    def test_the_fastmail_service_cannot_see_a_gmail_receipt(self):
        self.store.begin_account_operation("g-req", "0" * 64, "message_update",
            json.dumps({"request_id": "g-req", "account_id": ID_A, "action": "message_update"}))
        self.assertEqual(self.client.get("/fastmail/actions/g-req", headers=ADMIN_HEADERS).status_code, 404)
        self.store.begin_account_operation("f-req", "1" * 64, "message_update",
            json.dumps({"request_id": "f-req", "account_id": "jmap-acct", "action": "message_update"}))
        self.assertEqual(self.client.get("/fastmail/actions/f-req", headers=ADMIN_HEADERS).status_code, 200)
        # A ledger row from before accounts carried an id at all is still served, as it always was.
        self.store.begin_account_operation("old-req", "2" * 64, "message_update", json.dumps({"request_id": "old-req"}))
        self.assertEqual(self.client.get("/fastmail/actions/old-req", headers=ADMIN_HEADERS).status_code, 200)

    def test_gmail_and_fastmail_live_side_by_side(self):
        self.assertEqual(self.client.put("/accounts/" + ID_A, headers=ADMIN_HEADERS, json=gmail_body()).status_code, 200)
        listed = self.client.get("/accounts", headers=ADMIN_HEADERS).json()["accounts"]
        self.assertEqual([(item["account_id"], item["kind"]) for item in listed], [("fastmail", "fastmail"), (ID_A, "gmail")])
        self.assertEqual(self.client.get("/fastmail", headers=ADMIN_HEADERS).json()["account_id"], "jmap-acct")
        self.assertEqual(self.client.get("/accounts/" + ID_A + "/metadata", headers=ADMIN_HEADERS).json()["account_id"], ID_A)
        self.assertEqual(self.client.delete("/accounts/" + ID_A, headers=ADMIN_HEADERS).json(), {"removed": True})
        self.assertEqual(self.client.get("/fastmail", headers=ADMIN_HEADERS).status_code, 200)


if __name__ == "__main__":
    unittest.main()
