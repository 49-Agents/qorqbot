"""The three Slack read tools through the real engine and the real ``Slack`` client over ``httpx.MockTransport``: shapes,
bounds, name resolution, mention rewriting, access and error mapping. Nothing contacts Slack."""
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs
import unittest

import httpx

from qorqut_operations.contracts import plain

sys.path.insert(0, str(Path(__file__).resolve().parent))
from slack_runtime import USER_TOKEN, Env  # noqa: E402

from qorqut_slack import reads  # noqa: E402
from qorqut_slack.client import Slack  # noqa: E402

USERS = {"U1": "Owner", "U0DANA": "Dana", "U0LEE": "Lee"}


class FakeApi:
    """Slack's Web API for the methods the reads use; ``self.seen`` is every (method, form) it was asked."""

    def __init__(self):
        self.seen, self.replies = [], {}

    def __call__(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.seen.append((method, form, request.headers["authorization"]))
        if method in self.replies:
            reply = self.replies[method]
            return httpx.Response(200, json=reply(form) if callable(reply) else reply)
        if method == "users.info":
            name = USERS.get(form["user"])
            if name is None:
                return httpx.Response(200, json={"ok": False, "error": "user_not_found"})
            return httpx.Response(200, json={"ok": True, "user": {"id": form["user"], "profile": {"display_name": name}}})
        return httpx.Response(200, json={"ok": False, "error": "unknown_method"})

    def count(self, method):
        return sum(1 for seen in self.seen if seen[0] == method)


class Base(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.env = Env(self, factory=lambda token: Slack(token, transport=httpx.MockTransport(self.api)))

    def call(self, name, args=None, ctx=None):
        return self.env.ok(name, args or {}, ctx)


class ConversationsTest(Base):
    def setUp(self):
        super().setUp()
        self.api.replies["conversations.list"] = lambda form: {"ok": True, "channels": [
            {"id": "C100", "name": "finance", "is_channel": True, "is_member": True},
            {"id": "C101", "name": "random", "is_channel": True, "is_member": False},
            {"id": "G100", "name": "secret-plans", "is_private": True, "is_group": True, "is_member": True},
            {"id": "D200", "is_im": True, "user": "U0DANA"},
            {"id": "D201", "is_im": True, "user": "U0LEE"},
            {"id": "G200", "name": "mpdm-a--b-1", "is_mpim": True, "is_private": True}]}

    def test_all_conversations_have_id_name_kind_and_membership_and_dms_are_named_by_the_person(self):
        out = self.call("slack_conversations")
        self.assertEqual(out["conversations"], [
            {"id": "C100", "name": "finance", "kind": "channel", "member": True},
            {"id": "C101", "name": "random", "kind": "channel", "member": False},
            {"id": "G100", "name": "secret-plans", "kind": "group", "member": True},
            {"id": "D200", "name": "Dana", "kind": "im", "member": True},
            {"id": "D201", "name": "Lee", "kind": "im", "member": True},
            {"id": "G200", "name": "mpdm-a--b-1", "kind": "mpim", "member": True}])
        self.assertFalse(out["more"])
        first = self.api.seen[0]
        self.assertEqual(first[2], "Bearer " + USER_TOKEN)
        self.assertEqual(first[1]["types"], "public_channel,private_channel,mpim,im")

    def test_kind_selects_the_slack_types_and_query_filters_by_name_case_insensitively(self):
        self.call("slack_conversations", {"kind": "channels"})
        self.call("slack_conversations", {"kind": "direct_messages"})
        listed = [seen[1]["types"] for seen in self.api.seen if seen[0] == "conversations.list"]
        self.assertEqual(listed[:2], ["public_channel,private_channel", "mpim,im"])
        self.assertEqual([c["id"] for c in self.call("slack_conversations", {"query": "DANA"})["conversations"]], ["D200"])
        self.assertEqual([c["id"] for c in self.call("slack_conversations", {"query": "e"})["conversations"]],
                         ["C100", "G100", "D201"])

    def test_a_limit_cuts_the_list_and_says_more_exist(self):
        out = self.call("slack_conversations", {"limit": 2})
        self.assertEqual([c["id"] for c in out["conversations"]], ["C100", "C101"])
        self.assertTrue(out["more"])
        self.assertIn("narrow", out["note"])

    def test_pages_are_followed_until_the_limit_or_the_end(self):
        pages = {None: {"ok": True, "channels": [{"id": "C100", "name": "a", "is_channel": True, "is_member": True}],
                        "response_metadata": {"next_cursor": "p2"}},
                 "p2": {"ok": True, "channels": [{"id": "C101", "name": "b", "is_channel": True, "is_member": True}],
                        "response_metadata": {"next_cursor": ""}}}
        self.api.replies["conversations.list"] = lambda form: pages[form.get("cursor")]
        out = self.call("slack_conversations")
        self.assertEqual([c["id"] for c in out["conversations"]], ["C100", "C101"])
        self.assertEqual(self.api.count("conversations.list"), 2)

    def test_names_are_cached_between_calls(self):
        self.call("slack_conversations")
        before = self.api.count("users.info")
        self.assertEqual(before, 2)
        self.call("slack_conversations")
        self.assertEqual(self.api.count("users.info"), before)

    def test_an_unknown_person_shows_the_id_and_name_lookups_are_bounded(self):
        self.api.replies["conversations.list"] = {"ok": True, "channels": [
            {"id": "D%03d" % i, "is_im": True, "user": "U0X%03d" % i} for i in range(150)]}
        out = self.call("slack_conversations", {"limit": 200})
        self.assertEqual(len(out["conversations"]), 150)
        self.assertEqual(self.api.count("users.info"), reads.MAX_NAME_LOOKUPS)
        self.assertEqual(out["conversations"][0]["name"], "U0X000")      # unknown to Slack: the id stands in


class MessagesTest(Base):
    def setUp(self):
        super().setUp()
        self.api.replies["conversations.history"] = {"ok": True, "has_more": True, "messages": [
            {"ts": "1700000002.000000", "user": "U0LEE", "text": "second <@U0DANA> and <@U0DANA|dana> see <#C100|finance>",
             "thread_ts": "1700000002.000000", "reply_count": 3},
            {"ts": "1700000001.000000", "user": "U0DANA", "text": "first"},
            {"ts": "1700000003.000000", "bot_id": "B1", "subtype": "bot_message", "text": "bot says hi"}]}

    def test_messages_are_oldest_first_with_names_and_rewritten_mentions(self):
        out = self.call("slack_messages", {"conversation_id": "C100"})
        self.assertEqual(out["conversation_id"], "C100")
        self.assertEqual([m["ts"] for m in out["messages"]], ["1700000001.000000", "1700000002.000000", "1700000003.000000"])
        self.assertEqual(out["messages"][0], {"ts": "1700000001.000000", "author": "Dana", "text": "first", "thread_ts": None,
                                              "reply_count": 0})
        self.assertEqual(out["messages"][1]["author"], "Lee")
        self.assertEqual(out["messages"][1]["text"], "second @Dana and @Dana see #finance")
        self.assertEqual((out["messages"][1]["thread_ts"], out["messages"][1]["reply_count"]), ("1700000002.000000", 3))
        self.assertEqual(out["messages"][2]["author"], "bot")
        self.assertTrue(out["more"])
        self.assertNotIn("<@", json.dumps(out))

    def test_the_arguments_become_slack_bounds_and_a_thread_reads_its_replies(self):
        self.call("slack_messages", {"conversation_id": "C100", "limit": 5, "before": "1700000009.000000", "after": "1700000000.000000"})
        form = self.api.seen[0][1]
        self.assertEqual((self.api.seen[0][0], form["channel"], form["limit"], form["latest"], form["oldest"]),
                         ("conversations.history", "C100", "5", "1700000009.000000", "1700000000.000000"))
        self.api.replies["conversations.replies"] = {"ok": True, "messages": [{"ts": "1700000002.000000", "user": "U0LEE", "text": "p"}]}
        out = self.call("slack_messages", {"conversation_id": "C100", "thread_ts": "1700000002.000000"})
        self.assertEqual([s[0] for s in self.api.seen if s[0].startswith("conversations.")][-1], "conversations.replies")
        self.assertFalse(out["more"])

    def test_a_limit_cuts_the_messages(self):
        out = self.call("slack_messages", {"conversation_id": "C100", "limit": 2})
        self.assertEqual(len(out["messages"]), 2)

    def test_the_answer_is_bounded_and_says_it_was_cut(self):
        big = "x" * 30000
        self.api.replies["conversations.history"] = {"ok": True, "messages": [
            {"ts": "17000000%02d.000000" % i, "user": "U0LEE", "text": big} for i in range(20)]}
        out = self.call("slack_messages", {"conversation_id": "C100", "limit": 20})
        self.assertLess(len(json.dumps(out)), reads.MAX_RESULT_BYTES)
        self.assertLess(len(out["messages"]), 20)
        self.assertTrue(out["more"])
        self.assertIn("cut", out["note"])

    def test_bad_arguments_are_refused_before_slack_is_asked(self):
        for args in ({"conversation_id": "nope"}, {"conversation_id": "C100", "limit": 101}, {"conversation_id": "C100", "before": "x"},
                     {"conversation_id": "C100", "thread_ts": "x"}, {}):
            self.assertEqual(self.env.code("slack_messages", args), "validation_error", args)
        self.assertEqual(self.api.seen, [])

    def test_an_unknown_conversation_and_missing_scope_and_rate_limit_map_to_codes(self):
        for word, code in (("channel_not_found", "not_found"), ("missing_scope", "slack_missing_scope"),
                           ("invalid_auth", "slack_reconnect_required"), ("boom", "slack_error")):
            self.api.replies["conversations.history"] = {"ok": False, "error": word}
            self.assertEqual(self.env.code("slack_messages", {"conversation_id": "C100"}), code, word)

    def test_a_failed_name_lookup_does_not_fail_the_read(self):
        self.api.replies["users.info"] = {"ok": False, "error": "missing_scope"}
        out = self.call("slack_messages", {"conversation_id": "C100"})
        self.assertEqual(out["messages"][0]["author"], "U0DANA")
        self.assertLess(self.api.count("users.info"), 4)     # the first refusal stops the lookups of this answer


class SearchTest(Base):
    def setUp(self):
        super().setUp()
        self.api.replies["search.messages"] = {"ok": True, "messages": {"total": 40, "paging": {"total": 40, "page": 1, "pages": 2},
            "matches": [{"channel": {"id": "C100", "name": "finance"}, "user": "U0DANA", "username": "dana", "ts": "1700000001.000000",
                         "text": "budget for <@U0LEE>", "permalink": "https://acme.slack.com/archives/C100/p1"},
                        {"channel": {"id": "D200", "name": "U0DANA"}, "user": "U9", "username": "ghost", "ts": "1700000002.000000",
                         "text": "budget again", "permalink": "https://acme.slack.com/archives/D200/p2"}]}}

    def test_matches_carry_conversation_author_ts_text_and_permalink(self):
        out = self.call("slack_search", {"query": "budget", "limit": 2})
        self.assertEqual((self.api.seen[0][0], self.api.seen[0][1]["query"], self.api.seen[0][1]["count"]),
                         ("search.messages", "budget", "2"))
        self.assertEqual(out["total"], 40)
        self.assertEqual(out["matches"][0], {"conversation_id": "C100", "conversation": "finance", "author": "Dana",
                                             "ts": "1700000001.000000", "text": "budget for @Lee",
                                             "permalink": "https://acme.slack.com/archives/C100/p1"})
        self.assertEqual(out["matches"][1]["author"], "U9")

    def test_the_answer_is_bounded(self):
        self.api.replies["search.messages"] = {"ok": True, "messages": {"total": 50, "matches": [
            {"channel": {"id": "C100", "name": "f"}, "user": "U0LEE", "ts": "1700000000.%06d" % i, "text": "y" * 30000,
             "permalink": "p"} for i in range(50)]}}
        out = self.call("slack_search", {"query": "y", "limit": 50})
        self.assertLess(len(json.dumps(out)), reads.MAX_RESULT_BYTES)
        self.assertLess(len(out["matches"]), 50)
        self.assertIn("cut", out["note"])

    def test_the_query_and_limit_are_checked(self):
        for args in ({}, {"query": ""}, {"query": "a", "limit": 51}):
            self.assertEqual(self.env.code("slack_search", args), "validation_error", args)


class AccessAndRegistrationTest(Base):
    def test_nobody_but_the_bound_ordubashy_reads(self):
        for name, args in (("slack_conversations", {}), ("slack_messages", {"conversation_id": "C100"}), ("slack_search", {"query": "a"})):
            for ctx in (self.env.owner, self.env.worker, self.env.rt.other, self.env.project_ctx(), self.env.delegated_ctx()):
                self.assertNotEqual(self.env.code(name, args, ctx), "ok", (name, ctx.principal_id))
        self.assertEqual(self.api.seen, [])

    def test_the_tools_are_global_reads_on_the_central_mcp(self):
        registry = self.env.rt.application.registry
        for name in reads.NAMES:
            descriptor = registry.get(name)
            self.assertEqual((descriptor.effect_kind, descriptor.supports_signoff, set(descriptor.exposure), set(descriptor.scope_kinds),
                              descriptor.external_read, descriptor.default_mode), ("read", False, {"mcp"}, {"global"}, True, "allow"))
        entries = self.env.reads.catalog_entries()
        self.assertEqual([(e.name, e.supports_signoff, e.effect_kind, set(e.exposure)) for e in entries],
                         [(n, False, "read", {"mcp"}) for n in reads.NAMES])
        self.assertIs(self.env.reads.register(self.env.rt.application.registry.__class__()), self.env.reads)
        self.assertIn("slack_conversations", registry.get("slack_messages").description)

    def test_not_set_up_the_reads_say_so_and_ask_nobody(self):
        env = Env(self, connected=False, factory=lambda token: Slack(token, transport=httpx.MockTransport(self.api)))
        self.assertEqual(env.code("slack_conversations", {}), "operation_unavailable")
        self.assertEqual(self.api.seen, [])


if __name__ == "__main__":
    unittest.main()
