"""The Google set-up without a terminal: the private store, Google's OAuth calls, the lifecycle (approval, connect, coming back,
finish, disconnect), the loopback listener, the grant and what disconnecting takes back. Google, the email engine and the installation are
fakes (``httpx.MockTransport`` and small objects); nothing contacts Google or any network (the listener test talks to its own
loopback port only). Every key, code and secret here is an obvious fake."""
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit
import unittest

import httpx

import no_real_clients  # noqa: F401 - before every product import
from qorqut.extension_private import PrivateFolder
from qorqut_operations.contracts import DomainError

# The extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not installed
# in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_google import oauth, setup, store, text  # noqa: E402
from qorqut_google.listener import Listener  # noqa: E402

AGENT = "6f0d8a52-3f4e-4f43-9a0e-2a1f6c1c9b01"
OTHER = "0b9a3c1e-5d2f-4a7b-8c6d-1e2f3a4b5c6d"
CLIENT_ID = "fake-client-id-0001.apps.example"
SECRET = "fake-client-secret-0001"
CODE = "fake-one-time-code-0001"
REFRESH = "fake-refresh-key-0001"
ACCESS = "fake-access-key-0001"
ADDRESS = "Owner@Example.com"
HIDDEN = (SECRET, CODE, REFRESH, ACCESS)


def seen_in(value) -> list:
    """Which hidden values appear anywhere in ``value`` (text, or anything with a readable form)."""
    shown = value if isinstance(value, str) else json.dumps(value, default=str) + repr(value)
    return [item for item in HIDDEN if item in shown]


class FakeGoogle:
    """Google's three endpoints, as an ``httpx`` transport."""

    def __init__(self):
        self.seen, self.unreachable = [], False
        self.token_status, self.token_body, self.profile_status, self.profile_body, self.revoke_status = 200, None, 200, None, 200

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        if self.unreachable:
            raise httpx.ConnectError("unreachable", request=request)
        self.seen.append(request)
        url = str(request.url)
        if url == oauth.TOKEN_URL:
            body = self.token_body if self.token_body is not None else {
                "access_token": ACCESS, "refresh_token": REFRESH, "scope": " ".join(oauth.SCOPES), "token_type": "Bearer", "expires_in": 3599}
            return httpx.Response(self.token_status, json=body)
        if url == oauth.PROFILE_URL:
            body = self.profile_body if self.profile_body is not None else {"emailAddress": ADDRESS}
            return httpx.Response(self.profile_status, json=body)
        if url == oauth.REVOKE_URL:
            return httpx.Response(self.revoke_status)
        raise AssertionError("a request to somewhere that is not one of Google's three endpoints")

    def form(self, url):
        request = next(item for item in self.seen if str(item.url) == url)
        return {name: values[0] for name, values in parse_qs(request.content.decode()).items()}


class FakeEngine:
    def __init__(self):
        self.put, self.deleted, self.state = [], [], "ready"
        self.put_failure = self.delete_failure = self.accounts_failure = None

    def put_account(self, record):
        if self.put_failure:
            raise self.put_failure
        self.put.append(dict(record))
        return {"account_id": record["account_id"], "state": "ready"}

    def delete_account(self, account_id):
        if self.delete_failure:
            raise self.delete_failure
        self.deleted.append(account_id)
        return True

    def accounts(self):
        if self.accounts_failure:
            raise self.accounts_failure
        return [{"account_id": store.account_id(ADDRESS), "kind": "gmail", "address": ADDRESS, "state": self.state}]


class FakeHost:
    def __init__(self):
        self.events = []
        self.workers, self.reactivated, self.grants, self.revokes, self.retired, self.restarts = 0, [], [], [], 0, []
        self.worker_failure = self.grant_failure = self.release_failure = None

    def coordinator(self):
        return AGENT

    def register_worker(self, reactivate=False):
        if self.worker_failure:
            raise self.worker_failure
        self.events.append("worker")
        self.workers += 1
        self.reactivated.append(reactivate)

    def grant(self, agent_id, capabilities):
        if self.grant_failure:
            raise self.grant_failure
        self.events.append("grant")
        self.grants.append((agent_id, tuple(capabilities)))
        return True

    def revoke(self, agent_id, capabilities):
        if self.release_failure:
            raise self.release_failure
        self.revokes.append((agent_id, tuple(capabilities)))
        return True

    def retire_worker(self):
        if self.release_failure:
            raise self.release_failure
        self.retired += 1

    def restart(self, agent_id, notice, key):
        self.events.append("restart")
        self.restarts.append((agent_id, notice, key))
        return True


class FakeListener:
    made = []

    def __init__(self, handle):
        self.handle, self.port, self.closed = handle, 41000 + len(FakeListener.made), False
        FakeListener.made.append(self)

    def close(self):
        self.closed = True

    @property
    def open(self):
        return not self.closed


class Collector(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.folder = PrivateFolder(self.root, "google")
        self.google, self.engine, self.host = FakeGoogle(), FakeEngine(), FakeHost()
        self.refreshed = []
        self.now = [1_000_000.0]
        FakeListener.made = []
        self.log = Collector()
        logger = logging.getLogger("qorqut_google")
        logger.addHandler(self.log)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, self.log)
        self.setup = self.make()

    def make(self, listen=FakeListener):
        return setup.Setup(self.folder, self.host, engine=lambda: self.engine, transport=self.google.transport(),
                           clock=lambda: self.now[0], listen=listen,
                           refresh=lambda: (self.refreshed.append(self.setup.status()["state"]), self.host.events.append("refresh")))

    # one step each of the usual path
    def approve(self, agent=AGENT):
        self.setup.approve(agent, "hash-1")

    def connect(self, agent=AGENT):
        answer = self.setup.connect(agent, CLIENT_ID, SECRET)
        return answer, parse_qs(urlsplit(answer["consent_url"]).query)["state"][0]

    def finished(self):
        self.approve()
        answer, state = self.connect()
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        return answer, state

    def record(self):
        return store.load(self.folder)

    def nothing_hidden(self, *values):
        for value in values:
            self.assertEqual(seen_in(value), [], "a hidden value reached " + repr(value)[:80])
        self.assertEqual(seen_in("\n".join(self.log.lines)), [])


# -- the private store ------------------------------------------------------------------------------------------------------------

RECORD = {"email": ADDRESS.lower(), "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH,
          "scopes": list(oauth.SCOPES), "agent_id": AGENT, "connected_at": "2026-11-29T10:00:00Z"}


class StoreTest(Base):
    def test_a_saved_connection_is_private_and_the_public_view_has_no_key(self):
        store.save(self.folder, RECORD)
        path = self.folder.path / store.CONNECTION
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.folder.path.stat().st_mode), 0o700)
        self.assertEqual(store.load(self.folder), RECORD)
        shown = store.public(RECORD)
        self.assertEqual(set(shown), {"email", "scopes", "agent_id", "connected_at", "account_id"})
        self.assertEqual(shown["account_id"], store.account_id(ADDRESS))
        self.assertEqual(seen_in(shown), [])
        self.assertNotIn(CLIENT_ID, json.dumps(shown))

    def test_the_account_id_is_g_and_sixteen_hex_of_the_lowercased_address(self):
        expected = "g" + hashlib.sha256(b"owner@example.com").hexdigest()[:16]
        self.assertEqual(store.account_id(ADDRESS), expected)
        self.assertEqual(store.account_id("  owner@example.com "), expected)
        from qorqut.mail_engine.client import account_id_for
        self.assertEqual(store.account_id(ADDRESS), account_id_for(ADDRESS))

    def test_nothing_saved_reads_as_none_and_forgetting_twice_is_fine(self):
        self.assertIsNone(store.load(self.folder))
        self.assertIsNone(store.load_pending(self.folder))
        self.assertIsNone(store.load_approval(self.folder))
        store.save(self.folder, RECORD)
        store.forget(self.folder)
        store.forget(self.folder)
        self.assertIsNone(store.load(self.folder))

    def test_a_file_that_is_not_valid_raises_one_fixed_sentence_with_no_value_in_it(self):
        for data in (b"not json " + SECRET.encode(), json.dumps({"email": "x", "client_secret": SECRET}).encode(),
                     json.dumps([SECRET]).encode(), json.dumps({**RECORD, "scopes": []}).encode()):
            self.folder.write(store.CONNECTION, data)
            with self.assertRaises(DomainError) as caught:
                store.load(self.folder)
            self.assertEqual((caught.exception.code, caught.exception.message), ("invalid_configuration", "The saved Google connection is not valid"))
            self.assertEqual(seen_in(str(caught.exception)), [])

    def test_a_record_that_is_not_valid_is_not_saved(self):
        for broken in ({**RECORD, "refresh_token": ""}, {key: value for key, value in RECORD.items() if key != "agent_id"},
                       {**RECORD, "extra": "x"}):
            with self.assertRaises(DomainError):
                store.save(self.folder, broken)
        self.assertIsNone(store.load(self.folder))

    def test_pending_and_approval_round_trip(self):
        pending = {"client_id": CLIENT_ID, "client_secret": SECRET, "verifier": "v" * 50, "state": "s", "port": 41234,
                   "expires_at": 5.0, "agent_id": AGENT}
        store.save_pending(self.folder, pending)
        store.save_approval(self.folder, {"approved_at": "2026-11-29T10:00:00Z", "agent_id": AGENT, "plan": "h"})
        self.assertEqual(store.load_pending(self.folder), pending)
        self.assertEqual(store.load_approval(self.folder)["agent_id"], AGENT)
        store.clear_pending(self.folder)
        store.clear_approval(self.folder)
        self.assertEqual((store.load_pending(self.folder), store.load_approval(self.folder)), (None, None))
        with self.assertRaises(DomainError):
            store.save_pending(self.folder, {**pending, "port": 0})


# -- Google's OAuth -----------------------------------------------------------------------------------------------------------------

class MarkerTest(Base):
    def test_the_calendar_only_marker_is_exactly_format_one_and_nothing_else_is_valid(self):
        self.assertFalse(store.load_calendar_only(self.folder))
        store.save_calendar_only(self.folder)
        self.assertEqual((self.folder.path / store.CALENDAR_ONLY).read_bytes(), json.dumps({"format": 1}, sort_keys=True).encode())
        self.assertEqual(stat.S_IMODE((self.folder.path / store.CALENDAR_ONLY).stat().st_mode), 0o600)
        self.assertTrue(store.load_calendar_only(self.folder))
        for content in (b"{}", b'{"format": 2}', b'{"format": 1, "x": 1}', b"not json", b"[]", b'{"format": true}'):
            self.folder.write(store.CALENDAR_ONLY, content)
            with self.assertRaises(DomainError) as caught:
                store.load_calendar_only(self.folder)
            self.assertEqual(caught.exception.code, "invalid_configuration", content)
        store.clear_calendar_only(self.folder)
        store.clear_calendar_only(self.folder)           # none saved is not an error
        self.assertFalse(store.load_calendar_only(self.folder))


class OauthTest(Base):
    def client(self):
        return oauth.http_client(self.google.transport())

    def exchange(self):
        with self.client() as client:
            return oauth.exchange(client, client_id=CLIENT_ID, client_secret=SECRET, code=CODE, verifier="v" * 50, port=41234)

    def refused(self, **change):
        for name, value in change.items():
            setattr(self.google, name, value)
        with self.assertRaises(DomainError) as caught:
            self.exchange()
        self.assertEqual(seen_in(str(caught.exception)), [])
        return caught.exception

    def test_the_pkce_challenge_is_the_rfc_7636_example(self):
        self.assertEqual(oauth.challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
        verifier = oauth.new_verifier()
        self.assertTrue(43 <= len(verifier) <= 128)
        self.assertNotEqual(verifier, oauth.new_verifier())

    def test_the_consent_address_asks_for_both_scopes_offline_with_a_forced_consent_screen(self):
        url = oauth.consent_url(CLIENT_ID, 41234, "the-state", "v" * 50)
        parts = urlsplit(url)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", oauth.AUTH_URL)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        self.assertEqual(query, {
            "client_id": CLIENT_ID, "redirect_uri": "http://127.0.0.1:41234", "response_type": "code",
            "scope": "https://www.googleapis.com/auth/gmail.modify https://www.googleapis.com/auth/calendar",
            "state": "the-state", "code_challenge": oauth.challenge("v" * 50), "code_challenge_method": "S256",
            "access_type": "offline", "prompt": "consent"})
        self.assertNotIn("drive", url)
        self.assertEqual(seen_in(url), [])

    def test_the_address_the_browser_ended_on_is_read_only_when_it_is_this_set_ups_loopback(self):
        good = f"http://127.0.0.1:41234/?state=s1&code={CODE}&scope=x"
        self.assertEqual(oauth.parse_return(good, 41234), {"state": "s1", "code": CODE})
        self.assertEqual(oauth.parse_return(f" http://localhost:41234/?error=access_denied&state=s1 ", 41234),
                         {"error": "access_denied", "state": "s1"})
        for bad in (good.replace("41234", "41235"), good.replace("http:", "https:"), good.replace("127.0.0.1", "evil.example"),
                    "not an address " + CODE, "", None, 5, f"http://127.0.0.1:99999999/?code={CODE}"):
            with self.assertRaises(DomainError) as caught:
                oauth.parse_return(bad, 41234)
            self.assertEqual(caught.exception.message, oauth.BAD_ADDRESS)
            self.assertEqual(seen_in(str(caught.exception)), [])

    def test_the_exchange_sends_the_verifier_and_returns_the_key_and_the_scopes(self):
        got = self.exchange()
        self.assertEqual(got, {"refresh_token": REFRESH, "access_token": ACCESS, "scopes": list(oauth.SCOPES)})
        self.assertEqual(self.google.form(oauth.TOKEN_URL), {
            "grant_type": "authorization_code", "code": CODE, "code_verifier": "v" * 50, "client_id": CLIENT_ID,
            "client_secret": SECRET, "redirect_uri": "http://127.0.0.1:41234"})

    def test_google_refusals_become_fixed_sentences_that_never_quote_google(self):
        for word, sentence in oauth.REFUSALS.items():
            error = self.refused(token_status=400, token_body={"error": word, "error_description": "quoted " + SECRET})
            self.assertEqual((error.code, error.message), ("operation_failed", sentence))
        self.assertEqual(self.refused(token_status=400, token_body={"error": "odd " + SECRET}).message, oauth.UNKNOWN)
        self.assertEqual(self.refused(token_status=500, token_body={"x": 1}).message, oauth.UNKNOWN)

    def test_no_lasting_key_or_a_missing_scope_is_a_failure(self):
        scopes = " ".join(oauth.SCOPES)
        self.assertEqual(self.refused(token_status=200, token_body={"access_token": ACCESS, "scope": scopes}).message, oauth.NO_KEY)
        for granted in (oauth.SCOPES[0], oauth.SCOPES[1], "", "openid"):
            error = self.refused(token_body={"access_token": ACCESS, "refresh_token": REFRESH, "scope": granted})
            self.assertEqual(error.message, oauth.NO_SCOPE)
        self.assertEqual(self.refused(token_body={"access_token": ACCESS, "refresh_token": REFRESH}).message, oauth.NO_SCOPE)

    def test_an_unreachable_google_is_a_retryable_failure_with_no_value_in_it(self):
        self.google.unreachable = True
        error = self.refused()
        self.assertEqual((error.code, error.message, error.retryable), ("operation_unavailable", oauth.UNREACHABLE, True))

    def test_the_address_comes_from_the_gmail_profile(self):
        with self.client() as client:
            self.assertEqual(oauth.profile_address(client, ACCESS), "owner@example.com")
        request = self.google.seen[-1]
        self.assertEqual(request.headers["authorization"], "Bearer " + ACCESS)
        for status, body in ((401, {"error": "x"}), (200, {}), (200, {"emailAddress": "no-at-sign"}), (200, [1])):
            self.google.profile_status, self.google.profile_body = status, body
            with self.client() as client, self.assertRaises(DomainError) as caught:
                oauth.profile_address(client, ACCESS)
            self.assertEqual(caught.exception.message, oauth.NO_ADDRESS)

    def test_revoke_is_best_effort(self):
        with self.client() as client:
            self.assertTrue(oauth.revoke(client, REFRESH))
        self.assertEqual(self.google.form(oauth.REVOKE_URL), {"token": REFRESH})
        self.google.revoke_status = 400
        with self.client() as client:
            self.assertFalse(oauth.revoke(client, REFRESH))
        self.google.unreachable = True
        with self.client() as client:
            self.assertFalse(oauth.revoke(client, REFRESH))


# -- the lifecycle ------------------------------------------------------------------------------------------------------------------

class SetupTest(Base):
    def test_the_state_walks_from_not_set_up_to_connected(self):
        view = self.setup.status()
        self.assertEqual((view["state"], view["note"]), ("not_set_up", text.NOTES["not_set_up"]))
        self.assertIsNone(self.setup.connection())
        self.approve()
        self.assertEqual(self.setup.status()["state"], "approved")
        self.assertEqual(self.setup.next_step(self.setup.status()), text.INSTRUCTIONS)
        answer, state = self.connect()
        self.assertEqual(self.setup.status()["state"], "waiting_for_google")
        self.assertEqual(self.setup.next_step(self.setup.status()), text.WAITING)
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        view = self.setup.status()
        self.assertEqual((view["state"], view["email"], view["connected_at"]), ("connected", ADDRESS.lower(), self.record()["connected_at"]))
        self.assertEqual(self.setup.connection()["account_id"], store.account_id(ADDRESS))
        self.assertIsNone(self.setup.next_step(view))

    def test_connect_needs_an_unused_approval_given_for_the_same_agent(self):
        for agent in (AGENT, OTHER):
            with self.assertRaises(DomainError) as caught:
                self.setup.connect(agent, CLIENT_ID, SECRET)
            self.assertEqual((caught.exception.code, caught.exception.message), ("forbidden", text.NOT_APPROVED))
        self.approve()
        with self.assertRaises(DomainError) as caught:
            self.setup.connect(OTHER, CLIENT_ID, SECRET)
        self.assertEqual(caught.exception.code, "forbidden")
        self.assertEqual(FakeListener.made, [])
        self.assertIsNone(store.load_pending(self.folder))

    def test_connect_checks_its_arguments_without_quoting_them(self):
        self.approve()
        for client_id, client_secret in (("", SECRET), (CLIENT_ID, "  "), (None, SECRET), (CLIENT_ID, 5), (CLIENT_ID, SECRET + "x" * 3000)):
            with self.assertRaises(DomainError) as caught:
                self.setup.connect(AGENT, client_id, client_secret)
            self.assertEqual(caught.exception.code, "validation_error")
            self.assertEqual(seen_in(str(caught.exception)), [])
        self.assertEqual(FakeListener.made, [])

    def test_connect_stores_the_pending_connect_and_returns_the_consent_address_only(self):
        self.approve()
        answer, state = self.connect()
        pending = store.load_pending(self.folder)
        listener = FakeListener.made[0]
        self.assertEqual((pending["port"], pending["state"], pending["agent_id"]), (listener.port, state, AGENT))
        self.assertEqual(pending["expires_at"], self.now[0] + 15 * 60)
        self.assertEqual(stat.S_IMODE((self.folder.path / store.PENDING).stat().st_mode), 0o600)
        query = parse_qs(urlsplit(answer["consent_url"]).query)
        self.assertEqual(query["code_challenge"], [oauth.challenge(pending["verifier"])])
        self.assertEqual(query["redirect_uri"], [f"http://127.0.0.1:{listener.port}"])
        self.assertEqual((answer["state"], answer["expires_in_minutes"], answer["next"]), ("waiting_for_google", 15, text.WAITING))
        self.nothing_hidden(answer)
        self.assertNotIn(pending["verifier"], json.dumps(answer))

    def test_the_right_return_connects_and_every_step_after_the_save_runs(self):
        self.approve()
        _, state = self.connect()
        verifier = store.load_pending(self.folder)["verifier"]
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        self.assertEqual(self.google.form(oauth.TOKEN_URL)["code_verifier"], verifier)
        record = self.record()
        self.assertEqual(record, {**RECORD, "connected_at": record["connected_at"]})
        self.assertEqual(stat.S_IMODE((self.folder.path / store.CONNECTION).stat().st_mode), 0o600)
        self.assertEqual(self.engine.put, [{"kind": "gmail", "account_id": store.account_id(ADDRESS), "address": ADDRESS.lower(),
                                            "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH}])
        self.assertEqual((self.host.workers, self.host.grants), (1, [(AGENT, ("manage_gmail", "manage_calendar"))]))
        self.assertEqual(self.host.restarts, [(AGENT, text.CONNECTED_NOTICE, "google-connected:" + store.account_id(ADDRESS))])
        self.assertIsNone(store.load_approval(self.folder))           # the approval is used up
        self.assertIsNone(store.load_pending(self.folder))
        self.assertTrue(FakeListener.made[0].closed)
        self.assertEqual(self.setup.accounts(), ({"kind": "gmail", "account_id": store.account_id(ADDRESS), "address": ADDRESS.lower(),
                                                  "client_id": CLIENT_ID, "client_secret": SECRET, "refresh_token": REFRESH},))
        self.nothing_hidden(self.setup.status(), self.setup.connection(), self.host.restarts)

    def test_a_wrong_or_missing_state_or_an_expired_connect_is_refused_and_changes_nothing(self):
        self.approve()
        _, state = self.connect()
        for query in ({"state": "wrong", "code": CODE}, {"code": CODE}, {}, {"state": "", "code": CODE}):
            self.assertEqual(self.setup.handle_return(query), "refused")
        self.assertEqual((self.setup.status()["state"], self.google.seen), ("waiting_for_google", []))
        self.now[0] += 15 * 60 + 1
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "refused")
        self.assertEqual(self.setup.status()["state"], "approved")      # the expired connect is gone, the approval is not
        self.assertIsNone(store.load_pending(self.folder))
        self.assertIsNone(self.record())

    def test_google_refusing_the_code_saves_nothing_ends_the_attempt_and_says_why_in_a_fixed_sentence(self):
        self.approve()
        _, state = self.connect()
        self.google.token_status, self.google.token_body = 400, {"error": "invalid_grant", "error_description": CODE}
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "failed")
        self.assertIsNone(self.record())
        self.assertIsNone(store.load_pending(self.folder))
        self.assertIsNotNone(store.load_approval(self.folder))          # the approval is kept: connect can be run again
        view = self.setup.status()
        self.assertEqual((view["state"], view["problem"]), ("approved", oauth.REFUSALS["invalid_grant"]))
        self.assertEqual((self.engine.put, self.host.grants, self.host.restarts), ([], [], []))
        self.nothing_hidden(view)

    def test_the_owner_not_approving_the_permissions_ends_the_attempt(self):
        self.approve()
        _, state = self.connect()
        self.assertEqual(self.setup.handle_return({"state": state, "error": "access_denied"}), "failed")
        self.assertEqual(self.setup.status()["problem"], oauth.REFUSALS["access_denied"])
        self.assertEqual(self.google.seen, [])

    def test_a_missing_scope_saves_nothing(self):
        self.approve()
        _, state = self.connect()
        self.google.token_body = {"access_token": ACCESS, "refresh_token": REFRESH, "scope": oauth.SCOPES[0]}
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "failed")
        self.assertEqual((self.record(), self.setup.status()["problem"]), (None, oauth.NO_SCOPE))

    def test_an_unreachable_google_keeps_the_attempt_so_finish_can_try_again(self):
        self.approve()
        answer, state = self.connect()
        port = FakeListener.made[0].port
        self.google.unreachable = True
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "failed")
        self.assertEqual(self.setup.status()["state"], "waiting_for_google")
        self.assertIsNone(self.record())
        self.google.unreachable = False
        view = self.setup.finish(AGENT, f"http://127.0.0.1:{port}/?state={state}&code={CODE}")
        self.assertEqual((view["state"], view["email"]), ("connected", ADDRESS.lower()))

    def test_finish_connects_from_the_address_the_browser_ended_on(self):
        self.approve()
        _, state = self.connect()
        port = FakeListener.made[0].port
        view = self.setup.finish(AGENT, f"http://127.0.0.1:{port}/?state={state}&code={CODE}&scope=x")
        self.assertEqual((view["state"], view["note"]), ("connected", text.CONNECTED_NOTE))
        self.assertEqual(self.record()["refresh_token"], REFRESH)
        self.assertEqual(len(self.engine.put), 1)
        self.nothing_hidden(view)

    def test_finish_refuses_a_stranger_a_foreign_address_a_wrong_state_and_nothing_waiting(self):
        with self.assertRaises(DomainError) as caught:
            self.setup.finish(AGENT, "http://127.0.0.1:41000/?state=x&code=" + CODE)
        self.assertEqual(caught.exception.message, text.NOTHING_WAITING)
        self.approve()
        _, state = self.connect()
        port = FakeListener.made[0].port
        with self.assertRaises(DomainError) as caught:
            self.setup.finish(OTHER, f"http://127.0.0.1:{port}/?state={state}&code={CODE}")
        self.assertEqual(caught.exception.code, "forbidden")
        for address, message in ((f"https://evil.example/?state={state}&code={CODE}", oauth.BAD_ADDRESS),
                                 (f"http://127.0.0.1:{port}/?state=other&code={CODE}", oauth.WRONG_STATE),
                                 (f"http://127.0.0.1:{port + 1}/?state={state}&code={CODE}", oauth.BAD_ADDRESS)):
            with self.assertRaises(DomainError) as caught:
                self.setup.finish(AGENT, address)
            self.assertEqual(caught.exception.message, message)
            self.nothing_hidden(str(caught.exception))
        self.assertEqual((self.google.seen, self.setup.status()["state"]), ([], "waiting_for_google"))

    def test_a_second_connect_replaces_the_waiting_one(self):
        self.approve()
        _, first = self.connect()
        _, second = self.connect()
        self.assertTrue(FakeListener.made[0].closed)
        self.assertFalse(FakeListener.made[1].closed)
        self.assertEqual(self.setup.handle_return({"state": first, "code": CODE}), "refused")
        self.assertEqual(self.setup.handle_return({"state": second, "code": CODE}), "ok")

    def test_another_account_is_added_with_its_own_approval_while_the_first_goes_on(self):
        self.finished()
        with self.assertRaises(DomainError) as caught:
            self.setup.connect(AGENT, CLIENT_ID, SECRET)
        self.assertEqual(caught.exception.message, text.NOT_APPROVED)
        self.approve()
        view = self.setup.status()
        self.assertEqual((view["state"], [item["email"] for item in view["accounts"]]), ("approved", [ADDRESS.lower()]))
        self.assertEqual(self.setup.file_status().state, "ready")          # the first account's tools stay
        second = "second@example.com"
        self.google.profile_body = {"emailAddress": second}
        _, state = self.connect()
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        self.assertEqual([item["email"] for item in self.setup.connections()], [ADDRESS.lower(), second])
        self.assertEqual([item["address"] for item in self.setup.accounts()], [ADDRESS.lower(), second])
        self.assertEqual([item["email"] for item in self.setup.status()["accounts"]], [ADDRESS.lower(), second])
        self.assertIn(second, self.setup.file_status().note)
        # One leaves and the other keeps its access; the last one takes it along.
        with self.assertRaises(DomainError):
            self.setup.disconnect("nobody@example.com")
        self.assertEqual(self.setup.disconnect(ADDRESS)["email"], second)
        self.assertEqual((self.engine.deleted, self.host.revokes, self.host.retired), ([store.account_id(ADDRESS)], [], 0))
        self.assertEqual(self.setup.disconnect(second)["state"], "not_set_up")
        self.assertEqual((self.host.revokes, self.host.retired), ([(AGENT, ("manage_gmail",))], 1))
        self.assertEqual(sorted(os.listdir(self.folder.path)), [])

    def test_the_card_names_an_account_google_refuses_and_stays_ready(self):
        self.finished()
        self.engine.state = "reconnect_required"
        view = self.setup.file_status()
        self.assertEqual((view.state, view.note), ("ready", text.refused_note([ADDRESS.lower()])))
        self.engine.state = "ready"
        self.assertEqual(self.setup.file_status().note, text.connected_note([ADDRESS.lower()]))

    def test_connecting_the_same_account_again_replaces_its_key(self):
        self.finished()
        self.google.token_body = {"access_token": ACCESS, "refresh_token": "fake-refresh-key-0002", "scope": " ".join(oauth.SCOPES),
                                  "token_type": "Bearer", "expires_in": 3599}
        self.finished()
        self.assertEqual([item["refresh_token"] for item in store.load_all(self.folder)], ["fake-refresh-key-0002"])

    def test_a_second_approval_before_the_first_is_used_is_refused(self):
        self.approve()
        with self.assertRaises(DomainError) as caught:
            self.setup.require_startable()
        self.assertEqual(caught.exception.message, text.ALREADY_APPROVED)

    def test_the_engine_not_running_does_not_undo_the_connection(self):
        self.engine.put_failure = DomainError("operation_unavailable", "The mail engine is not running", retryable=True)
        self.approve()
        _, state = self.connect()
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "ok")
        self.assertEqual(self.record()["refresh_token"], REFRESH)        # saved: the engine is handed it at its next start
        self.assertEqual(self.setup.accounts()[0]["refresh_token"], REFRESH)
        self.assertEqual(len(self.host.restarts), 1)

    def test_the_result_of_finish_says_when_the_engine_was_not_reached(self):
        self.engine.put_failure = DomainError("operation_unavailable", "x", retryable=True)
        self.approve()
        _, state = self.connect()
        port = FakeListener.made[0].port
        view = self.setup.finish(AGENT, f"http://127.0.0.1:{port}/?state={state}&code={CODE}")
        self.assertTrue(view["note"].endswith(text.ENGINE_LATER))

    def test_a_failed_grant_is_given_again_by_the_next_status_for_that_agent(self):
        self.host.grant_failure = DomainError("operation_unavailable", "x")
        self.finished()
        self.assertEqual((self.host.grants, len(self.host.restarts)), ([], 1))
        self.host.grant_failure = None
        self.setup.repair(OTHER)
        self.assertEqual(self.host.grants, [])
        self.setup.repair(AGENT)
        self.assertEqual(self.host.grants, [(AGENT, ("manage_gmail", "manage_calendar"))])
        # the status check registers the program worker again as well, and never reactivates one the owner set inactive
        self.assertEqual((self.host.workers, self.host.reactivated), (2, [True, False]))

    def test_a_failed_worker_registration_does_not_skip_the_grant_and_the_next_status_registers_it_again(self):
        self.host.worker_failure = DomainError("operation_unavailable", "x")
        self.finished()
        self.assertEqual((self.host.workers, self.host.grants), (0, [(AGENT, ("manage_gmail", "manage_calendar"))]))
        self.assertEqual(len(self.host.restarts), 1)
        self.host.worker_failure = None
        self.setup.repair(AGENT)
        self.assertEqual((self.host.workers, self.host.reactivated), (1, [False]))

    def test_a_failure_of_one_step_after_the_save_never_hides_the_connection(self):
        self.host.worker_failure = self.host.grant_failure = DomainError("operation_unavailable", "x " + REFRESH)
        self.finished()
        self.assertEqual(self.setup.status()["state"], "connected")
        self.nothing_hidden(self.setup.status(), self.setup.connection())

    def test_the_status_the_card_keeps_is_refreshed_after_the_grant_and_before_the_notice(self):
        self.finished()
        self.assertEqual(self.host.events[-4:], ["worker", "grant", "refresh", "restart"])
        self.assertEqual(self.refreshed, ["approved", "waiting_for_google", "connected"])

    def test_the_status_the_card_shows_comes_from_the_files_alone(self):
        self.engine.accounts_failure = AssertionError("the engine must not be asked")
        self.assertEqual(self.setup.file_status().state, "not_set_up")
        self.approve()
        self.assertEqual(self.setup.file_status().state, "setting_up")
        _, state = self.connect()
        self.assertEqual(self.setup.file_status().state, "setting_up")
        self.setup.handle_return({"state": state, "code": CODE})
        view = self.setup.file_status()
        self.assertEqual(view.state, "ready")
        self.assertEqual(seen_in(view.note), [])
        self.engine.state = "reconnect_required"          # the engine's word is the tool's, not the card's
        self.assertEqual(self.setup.file_status().state, "ready")
        self.folder.write(store.CONNECTION, b"{}")
        self.assertEqual(self.setup.file_status().state, "needs_attention")

    def test_the_status_of_the_files_does_not_remove_an_expired_connect_and_an_unused_approval_still_counts(self):
        self.approve()
        self.connect()
        self.now[0] += 16 * 60
        self.assertEqual(self.setup.file_status().state, "setting_up")     # the approval is not used up
        self.assertIsNotNone(self.folder.read(store.PENDING))               # reading removes nothing
        store.clear_approval(self.folder)
        self.assertEqual(self.setup.file_status().state, "not_set_up")
        self.assertIsNotNone(self.folder.read(store.PENDING))

    def test_the_calendar_only_marker_makes_the_files_ready_and_is_cleared_by_disconnect_and_by_a_real_connection(self):
        store.save_calendar_only(self.folder)
        self.assertEqual(self.setup.file_status().state, "ready")
        self.assertIsNone(self.setup.connection())
        self.assertEqual(self.setup.accounts(), ())
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertFalse(store.load_calendar_only(self.folder))
        self.assertEqual((self.host.revokes, self.host.retired, self.engine.deleted, self.google.seen), ([], 0, [], []))
        store.save_calendar_only(self.folder)
        self.finished()
        self.assertFalse(store.load_calendar_only(self.folder))

    def test_cancel_ends_what_is_open_and_leaves_a_saved_key(self):
        self.approve()
        self.connect()
        self.assertEqual(self.setup.cancel()["state"], "not_set_up")
        self.assertTrue(FakeListener.made[0].closed)
        self.assertEqual(sorted(os.listdir(self.folder.path)), [])
        self.finished()
        self.assertEqual(self.setup.cancel()["state"], "connected")
        self.assertIsNotNone(self.record())
        self.assertEqual((self.engine.deleted, self.host.revokes, self.host.retired), ([], [], 0))

    def test_the_engines_word_reconnect_required_is_needs_attention(self):
        self.finished()
        self.assertEqual(self.setup.status()["state"], "connected")
        self.engine.state = "reconnect_required"
        view = self.setup.status()
        self.assertEqual((view["state"], view["email"]), ("needs_attention", ADDRESS.lower()))
        self.assertEqual(self.setup.next_step(view), text.NEEDS_ATTENTION)
        self.engine.accounts_failure = DomainError("operation_unavailable", "x")      # an engine that cannot say: connected
        self.assertEqual(self.setup.status()["state"], "connected")

    def test_a_saved_file_that_cannot_be_used_is_needs_attention_and_not_connected(self):
        self.folder.write(store.CONNECTION, b"{}")
        self.assertEqual(self.setup.status()["state"], "needs_attention")
        self.assertIsNone(self.setup.connection())
        self.assertEqual(self.setup.accounts(), ())

    def test_disconnect_asks_the_engine_revokes_the_key_and_forgets_everything(self):
        self.finished()
        view = self.setup.disconnect()
        self.assertEqual(view["state"], "not_set_up")
        self.assertEqual(self.engine.deleted, [store.account_id(ADDRESS)])
        self.assertEqual(self.google.form(oauth.REVOKE_URL), {"token": REFRESH})
        self.assertEqual((self.record(), self.setup.connection(), self.setup.accounts()), (None, None, ()))
        self.assertEqual(sorted(os.listdir(self.folder.path)), [])
        # and a new set-up starts from the beginning
        self.setup.approve(AGENT, "h3")
        self.assertEqual(self.setup.status()["state"], "approved")

    def test_only_ordubashy_is_granted_gmail_and_calendar_and_loses_gmail_on_disconnect(self):
        self.finished()
        both = ("manage_gmail", "manage_calendar")
        self.assertEqual(self.host.grants, [(AGENT, both)])
        self.host.grants.clear()
        self.setup.repair(AGENT)
        self.assertEqual(self.host.grants, [(AGENT, both)])
        self.setup.disconnect()
        self.assertEqual(self.host.revokes, [(AGENT, ("manage_gmail",))])

    def test_disconnect_takes_back_gmail_access_and_retires_the_program_worker_but_not_the_calendar_grant(self):
        self.finished()
        self.setup.disconnect()
        self.assertEqual((self.host.revokes, self.host.retired), ([(AGENT, ("manage_gmail",))], 1))
        self.assertEqual(self.refreshed[-1], "not_set_up")

    def test_what_cannot_be_taken_back_does_not_stop_the_disconnect_or_name_a_value(self):
        self.finished()
        self.host.release_failure = DomainError("operation_unavailable", "x " + REFRESH)
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertIsNone(self.record())
        self.nothing_hidden(self.setup.status())

    def test_the_disconnect_the_card_runs_does_not_refresh_the_status_it_returns_itself(self):
        self.finished()
        before = len(self.refreshed)
        self.assertEqual(self.setup.disconnect(refresh=False)["state"], "not_set_up")
        self.assertEqual(len(self.refreshed), before)

    def test_disconnect_while_waiting_closes_the_listener_and_drops_the_approval(self):
        self.approve()
        self.connect()
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertEqual((self.host.revokes, self.host.retired), ([], 0))
        self.assertTrue(FakeListener.made[0].closed)
        self.assertEqual(sorted(os.listdir(self.folder.path)), [])
        self.assertEqual(self.google.seen, [])
        self.assertEqual(self.engine.deleted, [])

    def test_disconnect_with_the_engine_stopped_still_forgets_but_an_engine_refusal_keeps_the_record(self):
        self.finished()
        self.engine.delete_failure = DomainError("invalid_state", "engine said no: " + REFRESH)
        with self.assertRaises(DomainError) as caught:
            self.setup.disconnect()
        self.assertEqual(seen_in(str(caught.exception)), [])
        self.assertIsNotNone(self.record())
        self.engine.delete_failure = DomainError("operation_unavailable", "The mail engine is not running", retryable=True)
        self.google.unreachable = True       # Google not answering the revoke does not matter either
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertIsNone(self.record())

    def test_disconnect_removes_a_saved_file_that_cannot_be_used_which_is_what_the_card_offers_it_for(self):
        self.folder.write(store.CONNECTION, b"{}")
        self.assertEqual(self.setup.status()["state"], "needs_attention")
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertFalse((self.folder.path / store.CONNECTION).exists())
        self.assertEqual((self.engine.deleted, self.google.seen, self.host.revokes, self.host.retired), ([], [], [], 0))

    def test_disconnect_with_nothing_connected_changes_nothing(self):
        self.assertEqual(self.setup.disconnect()["state"], "not_set_up")
        self.assertEqual((self.engine.deleted, self.google.seen), ([], []))

    def test_no_result_error_or_log_line_of_a_whole_run_holds_a_key_a_secret_or_a_code(self):
        results = []
        self.approve()
        answer, state = self.connect()
        results += [answer, self.setup.status()]
        self.google.token_status, self.google.token_body = 400, {"error": "invalid_client", "error_description": SECRET + CODE}
        self.assertEqual(self.setup.handle_return({"state": state, "code": CODE}), "failed")
        results.append(self.setup.status())
        self.google.token_status, self.google.token_body = 200, None
        _, state = self.connect()
        port = FakeListener.made[-1].port
        for bad in (f"http://127.0.0.1:{port}/?state=zzz&code={CODE}", f"http://evil.example/?code={CODE}"):
            with self.assertRaises(DomainError) as caught:
                self.setup.finish(AGENT, bad)
            results.append(str(caught.exception))
        results.append(self.setup.finish(AGENT, f"http://127.0.0.1:{port}/?state={state}&code={CODE}"))
        results += [self.setup.status(), self.setup.connection(), self.host.restarts, self.setup.disconnect()]
        self.nothing_hidden(*results)


# -- the loopback listener ----------------------------------------------------------------------------------------------------------

class ListenerTest(Base):
    def get(self, port, target, host=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.putrequest("GET", target, skip_host=host is not None)
            if host is not None:
                connection.putheader("Host", host)
            connection.endheaders()
            response = connection.getresponse()
            return response.status, response.read().decode(), dict(response.getheaders())
        finally:
            connection.close()

    def wait_for(self, check):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.01)
        raise AssertionError("condition not reached")

    def test_the_real_listener_connects_on_the_right_state_and_ignores_strangers(self):
        self.setup = self.make(listen=Listener)
        self.addCleanup(self.setup.stop)
        self.approve()
        answer, state = self.connect()
        port = urlsplit(parse_qs(urlsplit(answer["consent_url"]).query)["redirect_uri"][0]).port
        self.assertEqual(self.get(port, "/favicon.ico")[0], 404)
        self.assertEqual(self.get(port, f"/?state={state}&code={CODE}", host="evil.example")[0], 404)
        status, body, headers = self.get(port, f"/?state=wrong&code={CODE}")
        self.assertEqual((status, text.PAGE_REFUSED in body), (400, True))
        self.assertEqual(self.setup.status()["state"], "waiting_for_google")
        status, body, headers = self.get(port, f"/?state={state}&code={CODE}&scope=x")
        self.assertEqual((status, text.PAGE_OK in body), (200, True))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(seen_in(body), [])
        self.wait_for(lambda: self.setup.status()["state"] == "connected")
        self.assertEqual(self.record()["email"], ADDRESS.lower())
        self.wait_for(lambda: self.setup.listener is None)
        with self.assertRaises(OSError):                  # one shot: the listener is closed after the right request
            self.wait_for(lambda: self.get(port, "/") and False)

    def test_a_failed_return_shows_the_fixed_failure_page(self):
        self.setup = self.make(listen=Listener)
        self.addCleanup(self.setup.stop)
        self.google.token_status, self.google.token_body = 400, {"error": "invalid_grant"}
        self.approve()
        answer, state = self.connect()
        port = urlsplit(parse_qs(urlsplit(answer["consent_url"]).query)["redirect_uri"][0]).port
        status, body, _ = self.get(port, f"/?state={state}&code={CODE}")
        self.assertEqual((status, text.PAGE_FAILED in body), (200, True))
        self.assertEqual(seen_in(body), [])

    def test_the_listener_binds_loopback_only_and_closes_after_its_lifetime(self):
        listener = Listener(lambda query: "ok", lifetime=0.2)
        self.addCleanup(listener.close)
        self.assertEqual(listener.server.server_address[0], "127.0.0.1")
        self.assertTrue(listener.open)
        self.wait_for(lambda: not listener.open)

    def test_a_handler_that_raises_answers_the_failure_page_without_the_reason(self):
        def boom(query):
            raise RuntimeError("reason " + CODE)
        listener = Listener(boom)
        self.addCleanup(listener.close)
        status, body, _ = self.get(listener.port, f"/?state=s&code={CODE}")
        self.assertEqual((status, text.PAGE_FAILED in body, seen_in(body)), (200, True, []))


# -- who may call the tools; the policy -------------------------------------------------------------------------------------------------

class _Unit:
    def __enter__(self):
        return NS(connection=None)

    def __exit__(self, *_):
        return False


class AccessTest(unittest.TestCase):
    def caller(self, ctx, coordinator=AGENT):
        from unittest import mock
        app = NS(current_context=lambda ctx, uow: ctx, database=NS(read=lambda: _Unit()))
        with mock.patch("qorqut.management.identity.configured_ordubashy", return_value=coordinator):
            return setup.SetupTool(app, NS()).caller(ctx, NS())

    def test_only_the_configured_global_ordubashy_in_person(self):
        from qorqut_operations.contracts import InvocationContext, Principal
        agent = InvocationContext(Principal(AGENT, "agent"), source="mcp")
        self.assertEqual(self.caller(agent), AGENT)
        for refused in (InvocationContext(Principal(OTHER, "agent"), source="mcp"),
                        InvocationContext(Principal(AGENT, "human"), source="dashboard")):
            with self.assertRaises(DomainError) as caught:
                self.caller(refused)
            self.assertEqual((caught.exception.code, caught.exception.message), ("forbidden", text.ONLY_ORDUBASHY))
        with self.assertRaises(DomainError):
            self.caller(agent, coordinator=None)

    def test_each_action_takes_only_its_own_arguments(self):
        check = setup.SetupTool._check
        for good in ({"action": "status"}, {"action": "disconnect"}, {"action": "connect", "client_id": "a", "client_secret": "b"},
                     {"action": "finish", "address": "a"}):
            check(good)
        for bad in ({"action": "status", "client_secret": SECRET}, {"action": "connect", "client_id": "a"},
                    {"action": "connect", "client_id": "a", "client_secret": SECRET, "address": "x"}, {"action": "finish"},
                    {"action": "disconnect", "address": CODE}):
            with self.assertRaises(DomainError) as caught:
                check(bad)
            self.assertEqual((caught.exception.code, seen_in(str(caught.exception))), ("validation_error", []))

    def test_the_policy_gives_set_up_to_ordubashy_alone_and_always_holds_the_approval(self):
        from qorqut.composition.policy import resolve_operation_policy
        from qorqut.extensions import ExtensionSet
        from qorqut.composition.catalog import builtin_registry
        from qorqut_google.extension import create
        registry = builtin_registry(ExtensionSet((create(),)))
        for role, start, tool in (("ordubashy", "signoff", "allow"), ("session", "deny", "deny"), ("learning-applier", "deny", "deny")):
            self.assertEqual(resolve_operation_policy(text.START_TOOL, {}, {}, registry, role_id=role, scope="global").mode, start, role)
            self.assertEqual(resolve_operation_policy(text.SETUP_TOOL, {}, {}, registry, role_id=role, scope="global").mode, tool, role)
        self.assertEqual(resolve_operation_policy(text.START_TOOL, {}, {text.START_TOOL: "allow"}, registry, role_id="ordubashy",
                                                  scope="global").mode, "signoff")      # an allow override never skips the card
        self.assertEqual(resolve_operation_policy(text.START_TOOL, {}, {text.START_TOOL: "deny"}, registry, role_id="ordubashy",
                                                  scope="global").mode, "deny")
        self.assertEqual(resolve_operation_policy(text.SETUP_TOOL, {}, {text.SETUP_TOOL: "deny"}, registry, role_id="ordubashy",
                                                  scope="global").mode, "deny")

    def test_the_tool_descriptions_carry_everything_set_up_needs_and_stay_short(self):
        for description in (text.START_DESCRIPTION, text.SETUP_DESCRIPTION):
            self.assertLess(len(description) / 4, 200)
        for word in ("google_setup_start", "connect", "client_id", "client_secret", "finish", "address", "disconnect", "status"):
            self.assertIn(word, text.SETUP_DESCRIPTION + text.START_DESCRIPTION)
        self.assertNotIn("click", text.INSTRUCTIONS.lower())
        self.assertEqual(seen_in(text.INSTRUCTIONS + text.SETUP_DESCRIPTION + text.START_DESCRIPTION), [])


# -- the grant -------------------------------------------------------------------------------------------------------------------------

class GrantTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from private_thread_runtime import build_runtime
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rt = build_runtime(Path(directory.name))
        self.addCleanup(self.rt.database.close)
        self.calls = []
        self.answer = NS(status="ok", error=None)
        self.runtime = NS(database=self.rt.database, registry=NS(extension_global_capabilities=frozenset({"manage_gmail"})),
                          application=NS(invoke=lambda *args: self.calls.append(args) or self.answer))
        self.host = setup.RuntimeHost(self.runtime)
        self.agent = self.rt.coordinator.principal_id

    def scope(self, capabilities):
        with self.rt.database.transaction() as uow:
            uow.connection.execute("UPDATE agent_profiles SET profile_json=json_set(profile_json,'$.scope.global_capabilities',json(?)) "
                                   "WHERE agent_id=?", (json.dumps(capabilities), self.agent))

    def test_the_owner_adds_the_missing_capabilities_through_agents_update_at_the_profiles_revision(self):
        self.scope(["read_global_context", "manage_ideas"])             # a retired name is not written back
        self.assertTrue(self.host.grant(self.agent, setup.GRANTS))
        (context, operation, arguments, options), = self.calls
        self.assertEqual(operation, "agents_update")
        self.assertEqual(arguments, {"agent_id": self.agent, "changes": {"scope": {"kind": "ecosystem", "global_capabilities":
                                     ["manage_calendar", "manage_gmail", "read_global_context"]}}})
        with self.rt.database.read() as uow:
            revision = uow.connection.execute("SELECT revision FROM agent_profiles WHERE agent_id=?", (self.agent,)).fetchone()[0]
            owner = uow.repository("installation").get("service")["owner_principal_id"]
        self.assertEqual((options.expected_revision, context.principal_id, context.principal_kind), (revision, owner, "human"))
        self.assertTrue({"manage_gmail", "manage_calendar"} <= set(context.global_capabilities))
        self.assertIn(self.agent, options.idempotency_key)

    def test_a_profile_that_has_them_is_left_alone(self):
        self.scope(["read_global_context", "manage_gmail", "manage_calendar"])
        self.assertFalse(self.host.grant(self.agent, setup.GRANTS))
        self.assertEqual(self.calls, [])

    def test_a_capability_the_installation_does_not_know_is_not_asked_for(self):
        self.runtime.registry.extension_global_capabilities = frozenset()
        self.assertTrue(self.host.grant(self.agent, setup.GRANTS))
        self.assertEqual(self.calls[0][2]["changes"]["scope"]["global_capabilities"], ["manage_calendar", "read_global_context"])

    def test_a_refusal_is_a_fixed_error_and_a_missing_profile_is_not_found(self):
        self.answer = NS(status="rejected", error=NS(message="x " + SECRET))
        with self.assertRaises(DomainError) as caught:
            self.host.grant(self.agent, setup.GRANTS)
        self.assertEqual(seen_in(str(caught.exception)), [])
        with self.assertRaises(DomainError) as caught:
            self.host.grant(OTHER, setup.GRANTS)
        self.assertEqual(caught.exception.code, "not_found")

    def test_the_restart_is_skipped_when_there_is_no_managed_chat(self):
        self.assertFalse(self.host.restart(self.agent, "n", "k"))


if __name__ == "__main__":
    unittest.main()
