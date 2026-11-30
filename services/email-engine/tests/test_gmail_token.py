"""Access tokens for the Gmail provider: caching, expiry margin, single refresh, error mapping, no secret in any text.

Offline: a mock transport stands in for Google. All values are synthetic.
"""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

import httpx

from engine_email.fastmail import ProviderError
from engine_email.gmail import Gmail
from engine_email.google_token import GoogleToken
from test_gmail_fake import ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, FakeGoogle

SECRETS = (CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, "test-access-")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def provider(google):
    gmail = Gmail("g0123456789abcdef", ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, transport=google.transport)
    return gmail


def assert_clean(test, error):
    """Nothing about the key may appear in an error: its text, attributes or detail."""
    text = " ".join([str(error), repr(error), repr(vars(error))])
    for secret in SECRETS:
        test.assertNotIn(secret, text)


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        self.gmail = provider(self.google)
        self.addCleanup(self.gmail.close)
        self.clock = Clock()
        self.gmail._token.clock = self.clock

    def test_token_is_cached_between_calls(self):
        for _ in range(3):
            self.gmail.account_identities()
        self.assertEqual(len(self.google.token_requests), 1)
        self.assertEqual(self.google.token_requests[0], {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH_TOKEN, "grant_type": "refresh_token"})

    def test_token_is_renewed_sixty_seconds_before_it_expires(self):
        self.google.expires_in = 3600
        first = self.gmail._token.token()
        self.clock.now += 3600 - 61          # 61 seconds left: still cached
        self.assertEqual(self.gmail._token.token(), first)
        self.clock.now += 2                  # 59 seconds left: renewed
        second = self.gmail._token.token()
        self.assertNotEqual(second, first)
        self.assertEqual(len(self.google.token_requests), 2)

    def test_a_response_without_a_lifetime_is_kept_for_five_minutes(self):
        self.google.expires_in = "soon"
        self.gmail._token.token()
        self.clock.now += 300 - 61
        self.gmail._token.token()
        self.assertEqual(len(self.google.token_requests), 1)
        self.clock.now += 2
        self.gmail._token.token()
        self.assertEqual(len(self.google.token_requests), 2)

    def test_concurrent_callers_share_one_refresh(self):
        barrier = threading.Barrier(8)

        def fetch(_):
            barrier.wait(timeout=10)
            return self.gmail._token.token()
        with ThreadPoolExecutor(8) as pool:
            tokens = list(pool.map(fetch, range(8)))
        self.assertEqual(len(set(tokens)), 1)
        self.assertEqual(len(self.google.token_requests), 1)

    def test_a_rejected_access_token_is_refreshed_once_and_the_request_repeated(self):
        self.gmail.account_identities()
        self.google.revoke_access()           # Google now answers 401 to the cached token
        self.assertEqual(self.gmail.account_identities()[0]["email"], ADDRESS)
        self.assertEqual(len(self.google.token_requests), 2)
        self.assertEqual(len(self.google.calls("GET", "/settings/sendAs")), 3)

    def test_a_second_401_is_reconnect_required_not_a_loop(self):
        self.google.fail("GET", "/settings/sendAs", 401, times=2)
        with self.assertRaises(ProviderError) as caught:
            self.gmail.account_identities()
        self.assertEqual((caught.exception.code, caught.exception.status), ("reconnect_required", 401))
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(len(self.google.calls("GET", "/settings/sendAs")), 2)
        assert_clean(self, caught.exception)

    def test_refused_refresh_means_reconnect_required(self):
        for status, error in ((400, "invalid_grant"), (401, "invalid_client"), (400, "unauthorized_client"),
                (400, "admin_policy_enforced")):
            with self.subTest(error=error):
                self.google.token_error = (status, {"error": error, "error_description": "token for " + ADDRESS})
                self.gmail._token.invalidate()
                with self.assertRaises(ProviderError) as caught:
                    self.gmail._token.token()
                self.assertEqual((caught.exception.code, caught.exception.status), ("reconnect_required", 401))
                self.assertEqual(caught.exception.detail, {"type": error})
                self.assertNotIn(ADDRESS, repr(vars(caught.exception)))
                assert_clean(self, caught.exception)

    def test_throttled_and_failing_token_endpoint(self):
        self.google.token_error = (429, {"error": "rate_limit_exceeded"})
        with self.assertRaises(ProviderError) as caught:
            self.gmail._token.token()
        self.assertEqual(caught.exception.code, "rate_limited")
        self.google.token_error = (503, {"error": "backend_error"})
        with self.assertRaises(ProviderError) as caught:
            self.gmail._token.token()
        self.assertEqual((caught.exception.code, caught.exception.status), ("unavailable", 503))

    def test_unreachable_token_endpoint_is_unavailable(self):
        def refuse(request):
            raise httpx.ConnectError("no route", request=request)
        client = httpx.Client(transport=httpx.MockTransport(refuse))
        self.addCleanup(client.close)
        source = GoogleToken(CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, client=client)
        with self.assertRaises(ProviderError) as caught:
            source.token()
        self.assertEqual(caught.exception.code, "unavailable")
        assert_clean(self, caught.exception)

    def test_missing_gmail_scope_is_reported_before_any_gmail_call(self):
        self.google.granted_scope = "https://www.googleapis.com/auth/calendar"
        with self.assertRaises(ProviderError) as caught:
            self.gmail.account_identities()
        self.assertEqual((caught.exception.code, caught.exception.status), ("scope_missing", 403))
        self.assertEqual(self.google.requests, [])

    def test_a_refresh_answer_that_names_no_scope_is_accepted(self):
        self.google.granted_scope = ""
        self.assertEqual(self.gmail.account_identities()[0]["email"], ADDRESS)

    def test_the_wider_mailbox_scope_is_accepted(self):
        self.google.granted_scope = "https://mail.google.com/"
        self.assertEqual(self.gmail.account_identities()[0]["email"], ADDRESS)

    def test_refresh_failure_inside_an_api_call_surfaces_as_that_error(self):
        self.google.token_error = (400, {"error": "invalid_grant"})
        with self.assertRaises(ProviderError) as caught:
            self.gmail.account_folders()
        self.assertEqual(caught.exception.code, "reconnect_required")
        self.assertEqual(self.google.requests, [])

    def test_wrong_key_is_refused_by_google(self):
        wrong = Gmail("g0123456789abcdef", ADDRESS, CLIENT_ID, CLIENT_SECRET, "another-refresh-token",
            transport=self.google.transport)
        self.addCleanup(wrong.close)
        with self.assertRaises(ProviderError) as caught:
            wrong.account_identities()
        self.assertEqual(caught.exception.code, "reconnect_required")
        assert_clean(self, caught.exception)

    def test_no_text_of_the_provider_shows_the_key(self):
        self.gmail.account_identities()
        for text in (repr(self.gmail), repr(self.gmail._token), str(self.gmail._token)):
            for secret in SECRETS:
                self.assertNotIn(secret, text)
        self.assertNotIn("test-access-", repr(vars(self.gmail).get("_session", "")))

    def test_an_incomplete_key_is_refused_at_construction(self):
        for args in (("", CLIENT_SECRET, REFRESH_TOKEN), (CLIENT_ID, None, REFRESH_TOKEN), (CLIENT_ID, CLIENT_SECRET, "")):
            with self.subTest(args=len(args)):
                with self.assertRaises(ProviderError) as caught:
                    Gmail("g0123456789abcdef", ADDRESS, *args, transport=self.google.transport)
                self.assertEqual(caught.exception.code, "invalid_google_key")
        with self.assertRaises(ProviderError):
            Gmail("bad id", ADDRESS, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN)
        with self.assertRaises(ProviderError):
            Gmail("g0123456789abcdef", "not-an-address", CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN)


if __name__ == "__main__":
    unittest.main()
