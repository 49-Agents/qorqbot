"""The ``sign-in-list`` and ``sign-in-fill`` browser commands, through ``BrowserAccess`` as an agent's ``browser_turn`` call.

``agent-browser`` (the ``focus`` step) is the scripted runner of the batch tests, and Chrome is a stand-in DevTools socket that
keeps one page with one focused field. The saved sign-ins are the real store on a temporary instance folder. Every test that
fills a password uses a canary and checks that it appears nowhere but in the one ``Input.insertText`` sent to the page."""

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.browser import idle_tabs, sign_in_fill
from qorqut.saved_sign_ins import Store

from test_browser_command_batch import ATLAS, BatchCase, actor, step

CANARY = "Canary-fill-pw-93b1c!"
TAB = "A1B2C3D4E5F60718293A4B5C6D7E8F90"


class Page:
    """A stand-in for one Chrome tab over DevTools: its address and its focused field."""

    def __init__(self, url, tag="INPUT", kind="password", *, blocked=False, max_length=None, fail_on=None):
        self.url, self.tag, self.kind, self.blocked = url, tag, kind, blocked
        self.value, self.max_length, self.fail_on = "old text", max_length, fail_on
        self.sent, self.selected, self.closed = [], False, False

    def send(self, text):
        message = json.loads(text)
        self.sent.append(message)
        if message["method"] == self.fail_on:
            raise RuntimeError("socket broke while sending " + text)          # what a careless library could say
        self._reply = {"id": message["id"], "result": self.answer(message["method"], message["params"])}

    def answer(self, method, params):
        if method == "Input.insertText":
            text = params["text"]
            self.value = (self.value if not self.selected else "") + text
            if self.max_length is not None:
                self.value = self.value[:self.max_length]
            return {}
        expression = params["expression"]
        if expression == sign_in_fill._FOCUSED:
            value = {"url": self.url, "tag": self.tag, "kind": self.kind, "blocked": self.blocked}
        elif expression == sign_in_fill._SELECT:
            self.selected, value = True, True
        elif expression == sign_in_fill._LENGTH:
            value = len(self.value)
        else:
            raise AssertionError("unexpected expression " + expression)
        return {"result": {"type": "object", "value": value}}

    def recv(self, timeout=None):
        return json.dumps(self._reply)

    def close(self):
        self.closed = True

    def inserted(self):
        return [message["params"]["text"] for message in self.sent if message["method"] == "Input.insertText"]


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class FillCase(BatchCase):
    def setUp(self):
        super().setUp()
        root = Path(os.path.realpath(self.root))
        self.access.runtime.paths = SimpleNamespace(runtime=root, instance_root=root)
        self.store = Store(root)
        self.page = Page("https://accounts.google.com/v3/signin/challenge/pwd")
        self.connected = []

        def connect(port, tab):
            self.connected.append((port, tab))
            return self.page
        for owner, name, value in ((sign_in_fill, "_connect", connect), (idle_tabs, "note_use", lambda session: TAB)):
            patcher = mock.patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.records = Records()
        root_logger = logging.getLogger()
        level = root_logger.level
        root_logger.addHandler(self.records)
        root_logger.setLevel(logging.DEBUG)
        self.addCleanup(root_logger.setLevel, level)
        self.addCleanup(root_logger.removeHandler, self.records)

    def command(self, *words):
        return self.access.tool(actor(ATLAS), "command", {"action": "command", "handle": self.handle, "command": list(words)})

    def reply(self, *words):
        """The command's parsed reply, after checking that the canary password is nowhere in what came back or was logged."""
        result = self.command(*words)
        self.assert_no_canary(json.dumps(result))
        self.assertEqual(result["stdout"].count("\n"), 1)
        return result["exit_code"], json.loads(result["stdout"])

    def assert_no_canary(self, *texts):
        for text in (*texts, *self.records.lines, *(json.dumps(call) for call in self.ran)):
            self.assertNotIn(CANARY, text)

    def assert_nothing_typed(self):
        self.assertEqual(self.page.inserted(), [])


class FillTest(FillCase):
    def test_the_password_is_typed_into_the_focused_password_field_and_never_comes_back(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        code, reply = self.reply("sign-in-fill", "e7", "password")
        self.assertEqual(code, 0)
        self.assertEqual(reply, {"filled": "password", "site": "google.com", "username": "ada@example.com",
                                 "next": sign_in_fill.FILL_NEXT["password"]})
        self.assertEqual([call["command"] for call in self.ran], [["focus", "e7"]])      # the ref is focused by agent-browser
        self.assertEqual(self.connected, [(20400, TAB)])                                  # then the session's own tab
        self.assertEqual(self.page.inserted(), [CANARY])                                  # the only place the password goes
        self.assertEqual(self.page.value, CANARY)                                        # what was in the field is replaced
        self.assertTrue(self.page.closed)
        self.assertEqual([message["method"] for message in self.page.sent],
                         ["Runtime.evaluate", "Runtime.evaluate", "Input.insertText", "Runtime.evaluate"])

    def test_the_username_goes_into_an_email_or_text_field(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        for kind in ("email", "text", "tel"):
            with self.subTest(kind):
                self.page = Page("https://accounts.google.com/", kind=kind)
                code, reply = self.reply("sign-in-fill", "e3", "username")
                self.assertEqual((code, reply["filled"]), (0, "username"))
                self.assertEqual(self.page.inserted(), ["ada@example.com"])

    def test_a_page_that_is_not_https_or_not_the_site_gets_nothing(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        for url, reason in (("http://accounts.google.com/", sign_in_fill.NOT_HTTPS),
                            ("https://evilgoogle.com/login", sign_in_fill.NONE_SAVED),
                            ("https://google.com.evil.com/login", sign_in_fill.NONE_SAVED),
                            ("https://example.com/", sign_in_fill.NONE_SAVED)):
            with self.subTest(url):
                self.page = Page(url)
                code, reply = self.reply("sign-in-fill", "e7", "password")
                self.assertEqual((code, reply), (1, {"reason": reason}))
                self.assert_nothing_typed()

    def test_a_password_never_goes_into_a_field_that_shows_it_and_a_username_never_into_a_password_field(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        for field, tag, kind, reason in (("password", "INPUT", "text", sign_in_fill.WRONG_FIELD["password"]),
                                         ("password", "TEXTAREA", "", sign_in_fill.WRONG_FIELD["password"]),
                                         ("password", "DIV", "", sign_in_fill.WRONG_FIELD["password"]),
                                         ("username", "INPUT", "password", sign_in_fill.WRONG_FIELD["username"]),
                                         ("password", "IFRAME", "", sign_in_fill.IN_FRAME)):
            with self.subTest(field=field, tag=tag, kind=kind):
                self.page = Page("https://accounts.google.com/", tag=tag, kind=kind)
                code, reply = self.reply("sign-in-fill", "e7", field)
                self.assertEqual((code, reply), (1, {"reason": reason}))
                self.assert_nothing_typed()

    def test_a_disabled_field_gets_nothing(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.page = Page("https://accounts.google.com/", blocked=True)
        self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.DISABLED}))
        self.assert_nothing_typed()

    def test_several_accounts_for_a_site_need_the_username_and_name_only_the_usernames(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        self.store.save(site="google.com", username="grace@example.com", password="second-secret")
        code, reply = self.reply("sign-in-fill", "e7", "password")
        self.assertEqual(code, 1)
        self.assertTrue(reply["reason"].startswith(sign_in_fill.SEVERAL))
        self.assertIn("ada@example.com, grace@example.com", reply["reason"])
        self.assertNotIn("second-secret", reply["reason"])
        self.assert_nothing_typed()
        self.assertEqual(self.reply("sign-in-fill", "e7", "password", "nobody@example.com"),
                         (1, {"reason": sign_in_fill.NOT_THIS_USERNAME}))
        code, reply = self.reply("sign-in-fill", "e7", "password", "Ada@Example.com")
        self.assertEqual((code, reply["username"]), (0, "ada@example.com"))
        self.assertEqual(self.page.inserted(), [CANARY])

    def test_a_field_that_keeps_only_part_of_the_value_is_reported(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.page = Page("https://accounts.google.com/", max_length=5)
        code, reply = self.reply("sign-in-fill", "e7", "password")
        self.assertEqual((code, reply["reason"]), (1, sign_in_fill.NOT_TAKEN))

    def test_a_socket_that_breaks_while_typing_says_so_and_carries_no_secret(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.page = Page("https://accounts.google.com/", fail_on="Input.insertText")
        self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.LOST}))
        self.assertTrue(self.page.closed)

    def test_a_ref_that_cannot_be_focused_stops_before_the_tab_is_reached(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.script = [step(code=1, stdout="", stderr="Element not found: @e99")]
        result = self.command("sign-in-fill", "e99", "password")
        self.assertEqual((result["exit_code"], json.loads(result["stdout"])), (1, {"reason": sign_in_fill.NOT_FOCUSED}))
        self.assertIn("Element not found", result["stderr"])
        self.assertEqual(self.connected, [])

    def test_no_saved_sign_in_says_how_to_get_one(self):
        self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.NONE_SAVED}))

    def test_a_browser_that_is_not_on_this_computer_is_refused(self):
        run = sign_in_fill.runner(self.access.runtime)
        code, out, _ = run(self.root, ["sign-in-fill", "e1", "password"], target=("ws://remote.example:9222", "/x"))
        self.assertEqual((code, json.loads(out)), (1, {"reason": sign_in_fill.NOT_LOCAL}))
        self.assertEqual(self.ran, [])


class ListTest(FillCase):
    def test_the_list_names_sites_and_usernames_and_never_a_password(self):
        self.store.save(site="google.com", username="ada@example.com", password=CANARY)
        self.store.save(site="the-internet.herokuapp.com", username="tomsmith", password=CANARY + "2")
        code, reply = self.reply("sign-in-list")
        self.assertEqual(code, 0)
        self.assertEqual(reply, {"sign_ins": [{"site": "google.com", "username": "ada@example.com"},
                                              {"site": "the-internet.herokuapp.com", "username": "tomsmith"}],
                                 "next": sign_in_fill.LIST_NEXT})
        self.assertEqual(self.ran, [])                       # nothing reaches agent-browser or the page

    def test_an_empty_list_says_how_to_get_one(self):
        self.assertEqual(self.reply("sign-in-list"), (0, {"sign_ins": [], "next": sign_in_fill.NONE_SAVED}))


class CommandShapeTest(FillCase):
    def test_a_malformed_command_is_refused_before_anything_runs(self):
        for words in (["sign-in-fill"], ["sign-in-fill", "e1"], ["sign-in-fill", "#password", "password"],
                      ["sign-in-fill", "e1", "secret"], ["sign-in-fill", "e1", "password", "ada", "extra"],
                      ["sign-in-fill", "e1", "password", " "], ["sign-in-list", "google.com"]):
            with self.subTest(words):
                with self.assertRaises(DomainError) as refused:
                    self.command(*words)
                self.assertEqual(refused.exception.code, "validation_error")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.connected, [])

    def test_both_go_in_a_call_of_their_own(self):
        for command in (["sign-in-fill", "e1", "password"], ["sign-in-list"]):
            with self.subTest(command):
                with self.assertRaises(DomainError) as refused:
                    self.batch([["click", "e1"], command])
                self.assertIn(f"commands[1]: {command[0]} goes in a call of its own", refused.exception.message)
        self.assertEqual(self.ran, [])


if __name__ == "__main__":
    unittest.main()
