"""The Slack Web API client against httpx.MockTransport: normalized shapes, every error mapping, no secret in any error."""
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs

import httpx

from qorqut_operations.contracts import DomainError

# The extension is bundled source beside the host (qorqut-code/extensions/slack/code); it is not installed in the test environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "extensions" / "slack" / "code"))

from qorqut_slack import client, manifest  # noqa: E402

TOKEN = "xoxp-SECRETTOKEN-123"
APP = "xapp-1-SECRETAPP-456"


def slack(handler, token=TOKEN):
    return client.Slack(token, transport=httpx.MockTransport(handler))


def reply(body, status=200, headers=None):
    return lambda request: httpx.Response(status, json=body, headers=headers)


def form(request):
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


class Shapes(unittest.TestCase):
    def test_auth_test_sends_bearer_to_the_method_url(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"ok": True, "team_id": "T1", "team": "Acme", "user_id": "U1", "user": "owner",
                                             "url": "https://x", "bot_id": None})
        self.assertEqual(slack(handler).auth_test(), {"team_id": "T1", "team_name": "Acme", "user_id": "U1", "user_name": "owner"})
        self.assertEqual(str(seen[0].url), "https://slack.com/api/auth.test")
        self.assertEqual(seen[0].headers["authorization"], "Bearer " + TOKEN)
        self.assertNotIn(TOKEN, seen[0].content.decode())

    def test_conversations_are_normalized_and_cursor_passes(self):
        seen = []
        body = {"ok": True, "channels": [
            {"id": "C1", "name": "general", "is_channel": True, "is_member": True},
            {"id": "G1", "name": "secret", "is_private": True, "is_group": True, "is_member": False},
            {"id": "D1", "is_im": True, "user": "U2"},
            {"id": "G2", "name": "mpdm-a--b-1", "is_mpim": True, "is_private": True}],
            "response_metadata": {"next_cursor": "abc"}}

        def handler(request):
            seen.append(form(request))
            return httpx.Response(200, json=body)
        out = slack(handler).conversations("public_channel,im", cursor="c0", limit=50)
        self.assertEqual(seen[0]["types"], "public_channel,im")
        self.assertEqual((seen[0]["cursor"], seen[0]["limit"]), ("c0", "50"))
        self.assertEqual(out["next_cursor"], "abc")
        self.assertEqual([c["kind"] for c in out["conversations"]], ["channel", "group", "im", "mpim"])
        self.assertEqual(out["conversations"][0], {"id": "C1", "name": "general", "kind": "channel", "is_member": True, "user_id": None})
        self.assertEqual(out["conversations"][2]["user_id"], "U2")
        self.assertTrue(out["conversations"][2]["is_member"])
        self.assertNotIn("response_metadata", json.dumps(out))

    def test_empty_cursor_means_no_more(self):
        out = slack(reply({"ok": True, "channels": [], "response_metadata": {"next_cursor": ""}})).conversations("im")
        self.assertIsNone(out["next_cursor"])

    def test_info(self):
        out = slack(reply({"ok": True, "channel": {"id": "C1", "name": "general", "is_member": True}})).info("C1")
        self.assertEqual(out["id"], "C1")

    def test_history_is_oldest_first_and_passes_bounds(self):
        seen = []
        messages = [{"ts": "3.0", "user": "U1", "text": "c", "type": "message", "blocks": [1]},
                    {"ts": "1.0", "user": "U2", "text": "a", "thread_ts": "1.0", "reply_count": 2},
                    {"ts": "2.0", "bot_id": "B1", "text": "b", "subtype": "bot_message"}]

        def handler(request):
            seen.append((request.url.path, form(request)))
            return httpx.Response(200, json={"ok": True, "messages": messages, "has_more": True})
        out = slack(handler).history("C1", limit=3, oldest="0.5", latest="9.9")
        self.assertEqual(seen[0][0], "/api/conversations.history")
        self.assertEqual(seen[0][1], {"channel": "C1", "limit": "3", "oldest": "0.5", "latest": "9.9"})
        self.assertEqual([m["ts"] for m in out["messages"]], ["1.0", "2.0", "3.0"])
        self.assertEqual(out["messages"][0]["reply_count"], 2)
        self.assertTrue(out["messages"][1]["bot"])
        self.assertFalse(out["messages"][2]["bot"])
        self.assertTrue(out["has_more"])
        self.assertNotIn("blocks", json.dumps(out))

    def test_history_with_thread_uses_replies(self):
        seen = []

        def handler(request):
            seen.append((request.url.path, form(request)))
            return httpx.Response(200, json={"ok": True, "messages": [{"ts": "1.0", "text": "p"}, {"ts": "2.0", "text": "r"}]})
        out = slack(handler).history("C1", limit=10, thread_ts="1.0")
        self.assertEqual(seen[0][0], "/api/conversations.replies")
        self.assertEqual(seen[0][1]["ts"], "1.0")
        self.assertEqual([m["text"] for m in out["messages"]], ["p", "r"])

    def test_search(self):
        body = {"ok": True, "messages": {"total": 7, "paging": {"page": 2, "pages": 3}, "matches": [
            {"channel": {"id": "C1", "name": "general"}, "user": "U1", "username": "bob", "ts": "1.0", "text": "hi",
             "permalink": "https://a.slack.com/archives/C1/p1", "iid": "x"}]}}
        seen = []

        def handler(request):
            seen.append(form(request))
            return httpx.Response(200, json=body)
        out = slack(handler).search("hello", count=5, page=2)
        self.assertEqual((seen[0]["query"], seen[0]["count"], seen[0]["page"]), ("hello", "5", "2"))
        self.assertEqual(out, {"matches": [{"conversation_id": "C1", "conversation_name": "general", "user_id": "U1",
                                            "username": "bob", "ts": "1.0", "text": "hi",
                                            "permalink": "https://a.slack.com/archives/C1/p1"}],
                               "total": 7, "page": 2, "pages": 3})

    def test_user_prefers_display_name(self):
        out = slack(reply({"ok": True, "user": {"id": "U1", "name": "handle", "real_name": "Real",
                                                 "profile": {"display_name": "Disp", "email": "a@b"}}})).user("U1")
        self.assertEqual(out, {"id": "U1", "name": "Disp", "bot": False})
        out = slack(reply({"ok": True, "user": {"id": "U1", "name": "handle", "is_bot": True, "profile": {}}})).user("U1")
        self.assertEqual(out, {"id": "U1", "name": "handle", "bot": True})

    def test_open_dm_post_and_revoke(self):
        seen = []

        def handler(request):
            seen.append((request.url.path, form(request)))
            if request.url.path.endswith("conversations.open"):
                return httpx.Response(200, json={"ok": True, "channel": {"id": "D9ABC"}})
            if request.url.path.endswith("chat.postMessage"):
                return httpx.Response(200, json={"ok": True, "channel": "D9ABC", "ts": "5.5", "message": {"text": "x"}})
            return httpx.Response(200, json={"ok": True, "revoked": True})
        api = slack(handler)
        self.assertEqual(api.open_dm("U2"), {"conversation_id": "D9ABC"})
        self.assertEqual(seen[0][1], {"users": "U2"})
        self.assertEqual(api.post("D9ABC", "hello", thread_ts="1.0"), {"conversation_id": "D9ABC", "ts": "5.5"})
        self.assertEqual(seen[1][1], {"channel": "D9ABC", "text": "hello", "thread_ts": "1.0"})
        self.assertEqual(api.revoke(), {"revoked": True})

    def test_post_validates_before_any_request(self):
        calls = []
        api = slack(lambda request: calls.append(request) or httpx.Response(200, json={"ok": True}))
        with self.assertRaises(DomainError):
            api.post("nope", "hello")
        self.assertEqual(calls, [])

    def test_open_socket_url_uses_the_app_token(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"ok": True, "url": "wss://wss-primary.slack.com/link/?ticket=1"})
        url = client.open_socket_url(APP, transport=httpx.MockTransport(handler))
        self.assertEqual(url, "wss://wss-primary.slack.com/link/?ticket=1")
        self.assertEqual(seen[0].headers["authorization"], "Bearer " + APP)
        self.assertEqual(seen[0].url.path, "/api/apps.connections.open")

    def test_open_socket_url_refuses_a_non_wss_address(self):
        with self.assertRaises(DomainError):
            client.open_socket_url(APP, transport=httpx.MockTransport(reply({"ok": True, "url": "http://evil"})))


class Errors(unittest.TestCase):
    def failure(self, handler, call=lambda api: api.auth_test()):
        with self.assertRaises(DomainError) as caught:
            call(slack(handler))
        error = caught.exception
        for text in (str(error), error.message, json.dumps(error.to_dict())):
            self.assertNotIn("SECRET", text)
            self.assertNotIn("xoxp", text)
        return error

    def test_dead_keys_need_a_reconnect(self):
        for word in ("invalid_auth", "token_revoked", "account_inactive", "not_authed"):
            error = self.failure(reply({"ok": False, "error": word}))
            self.assertEqual(error.code, "slack_reconnect_required", word)
            self.assertFalse(error.retryable)

    def test_reconnect_error_applies_to_the_socket_address_too(self):
        with self.assertRaises(DomainError) as caught:
            client.open_socket_url(APP, transport=httpx.MockTransport(reply({"ok": False, "error": "invalid_auth"})))
        self.assertEqual(caught.exception.code, "slack_reconnect_required")
        self.assertNotIn("SECRET", str(caught.exception))

    def test_missing_scope(self):
        error = self.failure(reply({"ok": False, "error": "missing_scope", "needed": "im:history", "provided": "x"}))
        self.assertEqual(error.code, "slack_missing_scope")
        self.assertNotIn("im:history", error.message)

    def test_http_429_is_retryable_with_retry_after(self):
        error = self.failure(reply({"ok": False, "error": "ratelimited"}, 429, {"Retry-After": "12"}))
        self.assertEqual((error.code, error.retryable, dict(error.details)), ("slack_rate_limited", True, {"retry_after": 12}))

    def test_ratelimited_word_on_200(self):
        error = self.failure(reply({"ok": False, "error": "ratelimited"}, 200, {"Retry-After": "3"}))
        self.assertEqual((error.code, error.retryable, dict(error.details)), ("slack_rate_limited", True, {"retry_after": 3}))

    def test_rate_limit_without_a_usable_header_still_gives_seconds(self):
        error = self.failure(reply({}, 429, {"Retry-After": "soon"}))
        self.assertEqual(error.code, "slack_rate_limited")
        self.assertGreaterEqual(error.details["retry_after"], 1)

    def test_not_found_words(self):
        for word in ("channel_not_found", "not_in_channel", "user_not_found"):
            error = self.failure(reply({"ok": False, "error": word}), lambda api: api.history("C123", limit=1))
            self.assertEqual(error.code, "not_found", word)

    def test_network_failure_is_unavailable_and_retryable(self):
        def boom(request):
            raise httpx.ConnectError("connect failed for " + TOKEN)
        error = self.failure(boom)
        self.assertEqual((error.code, error.retryable), ("operation_unavailable", True))

    def test_timeout_is_unavailable(self):
        def slow(request):
            raise httpx.ReadTimeout("timed out")
        self.assertEqual(self.failure(slow).code, "operation_unavailable")

    def test_5xx_is_unavailable_and_retryable(self):
        error = self.failure(reply({"error": "oops " + TOKEN}, 503))
        self.assertEqual((error.code, error.retryable), ("operation_unavailable", True))

    def test_other_refusal_carries_only_the_word(self):
        error = self.failure(reply({"ok": False, "error": "is_archived"}))
        self.assertEqual(error.code, "slack_error")
        self.assertIn("is_archived", error.message)

    def test_hostile_error_word_is_not_echoed(self):
        error = self.failure(reply({"ok": False, "error": "bad " + TOKEN}))
        self.assertEqual(error.code, "slack_error")

    def test_unreadable_reply(self):
        error = self.failure(lambda request: httpx.Response(200, text="<html>" + TOKEN))
        self.assertEqual(error.code, "slack_error")

    def test_redirect_is_not_followed(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={"Location": "https://evil.example/"})
        self.assertEqual(self.failure(handler).code, "slack_error")
        self.assertEqual(seen, ["https://slack.com/api/auth.test"])

    def test_errors_never_carry_message_text_or_recipient(self):
        for word in ("channel_not_found", "invalid_auth", "missing_scope", "is_archived"):
            with self.assertRaises(DomainError) as caught:
                slack(reply({"ok": False, "error": word})).post("D1234567", "SECRET MESSAGE to U999RECIP")
            self.assertNotIn("SECRET MESSAGE", json.dumps(caught.exception.to_dict()))
            self.assertNotIn("D1234567", json.dumps(caught.exception.to_dict()))
            self.assertNotIn("U999RECIP", json.dumps(caught.exception.to_dict()))


class Payload(unittest.TestCase):
    def test_valid(self):
        client.validate_payload("C0123ABCD", "x")
        client.validate_payload("D12", "x" * 4000)
        client.validate_payload("G0123ABCD", "line\nbreak")

    def test_bad_channel_ids(self):
        for bad in ("", "c0123", "U0123ABC", "C1", "C" + "A" * 21, "C01 23", None, 5):
            with self.assertRaises(DomainError) as caught:
                client.validate_payload(bad, "hi")
            self.assertEqual(caught.exception.code, "validation_error")

    def test_bad_text_and_messages_do_not_quote_the_value(self):
        for bad in ("", "x" * 4001, None, 5):
            with self.assertRaises(DomainError) as caught:
                client.validate_payload("C0123ABCD", bad)
            self.assertNotIn("xxxx", json.dumps(caught.exception.to_dict()))
        with self.assertRaises(DomainError) as caught:
            client.validate_payload("zz-secret-id", "hi")
        self.assertNotIn("zz-secret-id", json.dumps(caught.exception.to_dict()))


class Manifest(unittest.TestCase):
    def test_scopes_events_and_flags_as_designed(self):
        data = json.loads(manifest.text())
        self.assertEqual(data["display_information"], {"name": "Qorqbot"})
        self.assertEqual(data["oauth_config"]["scopes"], {"user": [
            "channels:history", "groups:history", "im:history", "mpim:history", "channels:read", "groups:read", "im:read",
            "mpim:read", "users:read", "search:read", "chat:write", "im:write"]})
        self.assertNotIn("bot", data["oauth_config"]["scopes"])
        self.assertNotIn("features", data)
        self.assertEqual(data["settings"], {"event_subscriptions": {"user_events": [
            "message.channels", "message.groups", "message.im", "message.mpim"]}, "socket_mode_enabled": True,
            "org_deploy_enabled": False, "token_rotation_enabled": False})


if __name__ == "__main__":
    unittest.main()
