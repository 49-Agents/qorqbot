"""The ``sign-in-list`` and ``sign-in-fill`` browser commands, through ``BrowserAccess`` as an agent's ``browser_turn`` call.

``agent-browser`` (the ``focus`` step) is the scripted runner of the batch tests, and Chrome is a stand-in DevTools socket that
keeps one page with one focused field; it answers the fill function by the rule that function states, and ``PageScriptTest``
runs the shipped function itself in Node against a stand-in document. The saved sign-ins are the real store on a temporary
instance folder. Every test that fills a password uses a canary and checks that it appears nowhere but in the arguments of
the one fill call sent to the page."""

import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError

from qorqut.browser import idle_tabs, sign_in_fill
from qorqut.saved_sign_ins import Store, matches

from test_browser_command_batch import ATLAS, BatchCase, actor, step

CANARY = "Canary-fill-pw-93b1c!"
TAB = "A1B2C3D4E5F60718293A4B5C6D7E8F90"


class Page:
    """A stand-in for one Chrome tab over DevTools: its address and its focused field. ``after_look`` changes the page
    between the look at the field and the fill call, as a navigation or a script could; ``"gone"`` removes the document
    and with it the isolated world."""

    def __init__(self, url, tag="INPUT", kind="password", *, blocked=False, max_length=None, fail_on=None, after_look=None):
        self.url, self.tag, self.kind, self.blocked = url, tag, kind, blocked
        self.value, self.max_length, self.fail_on, self.after_look = "old text", max_length, fail_on, after_look
        self.sent, self.closed, self.worlds, self.typed = [], False, [], []

    def send(self, text):
        message = json.loads(text)
        self.sent.append(message)
        if message["method"] == self.fail_on:
            raise RuntimeError("socket broke while sending " + text)          # what a careless library could say
        try:
            self._reply = {"id": message["id"], "result": self.answer(message["method"], message["params"])}
        except LookupError as error:
            self._reply = {"id": message["id"], "error": {"code": -32000, "message": str(error)}}

    def answer(self, method, params):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "MAIN", "url": self.url}}}
        if method == "Page.createIsolatedWorld":
            assert params == {"frameId": "MAIN", "worldName": sign_in_fill.WORLD}
            self.worlds.append(len(self.worlds) + 40)
            return {"executionContextId": self.worlds[-1]}
        assert method == "Runtime.callFunctionOn", method
        if params["executionContextId"] not in self.worlds:
            raise LookupError("Cannot find context with specified id")
        assert params["returnByValue"] is True
        arguments = [item["value"] for item in params["arguments"]]
        if params["functionDeclaration"] == sign_in_fill._FOCUSED:
            assert arguments == []
            value = {"url": self.url, "tag": self.tag, "kind": self.kind, "blocked": self.blocked}
            self.change()
        elif params["functionDeclaration"] == sign_in_fill._FILL:
            value = self.fill(*arguments)
        else:
            raise AssertionError("unexpected function " + params["functionDeclaration"])
        return {"result": {"type": "object", "value": value}}

    def change(self):
        if self.after_look == "gone":
            self.worlds.clear()
        elif isinstance(self.after_look, dict):
            for key, value in self.after_look.items():
                setattr(self, key, value)

    def fill(self, site, field, value):
        """What ``_FILL`` does, by its own stated rule (``PageScriptTest`` holds the real function to it)."""
        if not matches(site, self.url):
            return {"refused": "address"}
        if self.tag == "IFRAME":
            return {"refused": "frame"}
        if self.tag != "INPUT" or self.kind not in sign_in_fill._KINDS[field]:
            return {"refused": "field"}
        if self.blocked:
            return {"refused": "blocked"}
        self.typed.append(value)
        self.value = value[:self.max_length] if self.max_length is not None else value     # the selected text is replaced
        return {"ok": True, "length": len(self.value.encode("utf-16-le")) // 2}       # as JS counts: UTF-16 units

    def recv(self, timeout=None):
        return json.dumps(self._reply)

    def close(self):
        self.closed = True

    def inserted(self):
        return list(self.typed)

    def secrets_sent(self):
        """Every place a value was sent: the fill call's arguments only, and never any function's source."""
        return [(message["method"], message["params"].get("arguments")) for message in self.sent
                if message["method"] == "Runtime.callFunctionOn" and message["params"]["functionDeclaration"] == sign_in_fill._FILL]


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
        self.assertEqual(self.page.inserted(), [CANARY])
        self.assertEqual(self.page.value, CANARY)                                        # what was in the field is replaced
        self.assertTrue(self.page.closed)
        self.assertEqual([message["method"] for message in self.page.sent],
                         ["Page.getFrameTree", "Page.createIsolatedWorld", "Runtime.callFunctionOn", "Runtime.callFunctionOn"])
        # The password is an argument of the one fill call, the check and the typing together; no source carries it.
        self.assertEqual(self.page.secrets_sent(), [("Runtime.callFunctionOn",
                                                     [{"value": "google.com"}, {"value": "password"}, {"value": CANARY}])])
        for message in self.page.sent:
            self.assertNotIn(CANARY, json.dumps({key: value for key, value in message["params"].items() if key != "arguments"}))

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

    def test_a_password_with_an_emoji_is_filled_whole_and_reported_filled(self):
        # The page counts an emoji as two units, Python as one character.
        self.store.save(site="google.com", username="ada", password="Emoji\U0001F600Pass42")
        self.page = Page("https://accounts.google.com/")
        code, reply = self.reply("sign-in-fill", "e7", "password")
        self.assertEqual((code, reply.get("filled")), (0, "password"))
        self.assertEqual(self.page.inserted(), ["Emoji\U0001F600Pass42"])

    def test_a_socket_that_breaks_while_typing_says_so_and_carries_no_secret(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.page = Page("https://accounts.google.com/", fail_on="Runtime.callFunctionOn")
        self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.LOST}))
        self.assertTrue(self.page.closed)

    def test_a_page_that_moves_to_another_site_after_the_look_gets_nothing(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.store.save(site="evil.com", username="ada", password="evil-password")
        for after in ({"url": "https://evil.com/login"}, {"url": "http://accounts.google.com/"},
                      {"url": "https://evilgoogle.com/"}, {"kind": "text"}, {"tag": "DIV"}):
            with self.subTest(after):
                self.page = Page("https://accounts.google.com/", after_look=after)
                self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.MOVED}))
                self.assert_nothing_typed()

    def test_a_navigation_that_removes_the_document_after_the_look_types_nothing(self):
        self.store.save(site="google.com", username="ada", password=CANARY)
        self.page = Page("https://accounts.google.com/", after_look="gone")
        self.assertEqual(self.reply("sign-in-fill", "e7", "password"), (1, {"reason": sign_in_fill.LOST}))
        self.assert_nothing_typed()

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


@unittest.skipUnless(shutil.which("node"), "Node runs the page function")
class PageScriptTest(unittest.TestCase):
    """The shipped ``_FILL`` function, run in Node against a stand-in document: the address rule and the field rule it
    applies in the page, and what it answers."""

    HARNESS = r"""
const [declaration, cases] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const fill = eval('(' + declaration + ')');
const out = cases.map(({url, tag, kind, disabled, readOnly, field, site, value, maxLength}) => {
  const address = new URL(url);
  const element = tag === null ? null : {tagName: tag, disabled: !!disabled, readOnly: !!readOnly, value: 'old',
    getAttribute: name => (name === 'type' ? kind : null), selected: false, select() { this.selected = true; }};
  const document = {body: {tagName: 'BODY'}, activeElement: element, execCommand(command, _ui, text) {
    if (command !== 'insertText' || !element) return false;
    element.value = ((element.selected ? '' : element.value) + text).slice(0, maxLength ?? Infinity);
    return true;
  }};
  globalThis.location = {protocol: address.protocol, hostname: address.hostname, href: url};
  globalThis.document = document;
  return {answer: fill(site, field, value), value: element && element.value};
});
process.stdout.write(JSON.stringify(out));
"""

    def run_cases(self, cases):
        defaults = {"tag": "INPUT", "kind": "password", "field": "password", "site": "google.com", "value": CANARY}
        cases = [{**defaults, **case} for case in cases]
        done = subprocess.run(["node", "-e", self.HARNESS], input=json.dumps([sign_in_fill._FILL, cases]),
                              capture_output=True, text=True, timeout=20, check=True)
        return json.loads(done.stdout)

    def test_the_address_rule_in_the_page_is_the_saved_site_rule(self):
        urls = ["https://google.com/", "https://accounts.google.com/x", "https://ACCOUNTS.Google.com./x", "http://google.com/",
                "https://evilgoogle.com/", "https://google.com.evil.com/", "https://example.com/", "https://a.b.google.com:8443/"]
        for url, result in zip(urls, self.run_cases([{"url": url} for url in urls])):
            with self.subTest(url):
                self.assertEqual(result["answer"].get("refused") != "address", matches("google.com", url))

    def test_it_types_only_into_the_right_writable_field_and_answers_only_the_length(self):
        cases = [({"kind": "password"}, {"ok": True, "length": len(CANARY)}, CANARY),
                 ({"kind": "text"}, {"refused": "field"}, "old"),
                 ({"kind": "password", "field": "username", "value": "ada"}, {"refused": "field"}, "old"),
                 ({"kind": "email", "field": "username", "value": "ada"}, {"ok": True, "length": 3}, "ada"),
                 ({"tag": "TEXTAREA"}, {"refused": "field"}, "old"),
                 ({"tag": "IFRAME"}, {"refused": "frame"}, "old"),
                 ({"tag": None}, {"refused": "focus"}, None),
                 ({"disabled": True}, {"refused": "blocked"}, "old"),
                 ({"readOnly": True}, {"refused": "blocked"}, "old"),
                 ({"maxLength": 5}, {"ok": True, "length": 5}, CANARY[:5])]
        results = self.run_cases([dict(case, url="https://accounts.google.com/") for case, _answer, _value in cases])
        for (case, answer, value), result in zip(cases, results):
            with self.subTest(case):
                self.assertEqual((result["answer"], result["value"]), (answer, value))
                self.assertNotIn(CANARY, json.dumps(result["answer"]))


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
