"""A saved password never leaves the service in an agent's browser reply.

``sign-in-fill`` types a saved password into a page without the agent seeing it, but the page then holds it: ``get value``,
``eval``, ``read`` or a file the page wrote would show it. ``BrowserAccess.worker`` hides every saved password (of four
characters or more) in whatever goes back, as ``saved_sign_ins.HIDDEN``. A canary password stands in for a real one."""

import json
from pathlib import Path
import time
import unittest
from unittest import mock

from qorqut_operations.contracts import DomainError
from qorqut import saved_sign_ins
from qorqut.bootstrap import browser
from qorqut.browser import access as access_module

from test_browser_command_batch import ATLAS, ASSIGNMENT, FOLDER, BatchCase, actor, step, write

CANARY = "Canary-pass-7Q"
QUOTED = 'say "hi" \\ ok'
HIDDEN = saved_sign_ins.HIDDEN


class RedactorTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def save(self, password, site="example.com", username="ada"):
        saved_sign_ins.Store(self.root).save(site=site, username=username, password=password)

    def test_no_store_leaves_every_reply_as_it_is(self):
        reply = {"stdout": CANARY, "results": [{"stdout": "x"}]}
        self.assertEqual(saved_sign_ins.redactor(self.root)(reply), reply)

    def test_each_saved_password_is_hidden_as_typed_and_as_json_writes_it(self):
        self.save(CANARY)
        self.save(QUOTED, site="other.com")
        self.save("Grüße-geheim", site="third.com")
        redact = saved_sign_ins.redactor(self.root)
        self.assertEqual(redact(f"value: {CANARY}."), f"value: {HIDDEN}.")
        self.assertEqual(redact(json.dumps({"result": QUOTED})), json.dumps({"result": HIDDEN}))
        self.assertEqual(redact(json.dumps("Grüße-geheim")), json.dumps(HIDDEN))
        self.assertEqual(redact(json.dumps("Grüße-geheim", ensure_ascii=False)), json.dumps(HIDDEN))
        self.assertEqual(redact({"a": [CANARY, {"b": (CANARY,)}], "n": 3}), {"a": [HIDDEN, {"b": [HIDDEN]}], "n": 3})

    def test_a_password_json_escaped_twice_or_more_is_hidden(self):
        # eval of JSON.stringify(form state): the page writes a JSON string, the tool writes it into JSON again, and a
        # batch reply can add a third level.
        password = 'Cnry-7Qx!v9"Zk\\w'
        self.save(password)
        redact = saved_sign_ins.redactor(self.root)
        inner = json.dumps({"value": password})
        twice = json.dumps(inner)
        thrice = json.dumps(json.dumps({"stdout": twice}))
        for reply in (twice, thrice):
            self.assertNotIn("Cnry-7Qx", redact(reply))
            self.assertIn(HIDDEN, redact(reply))

    def test_a_password_html_escaped_or_url_encoded_is_hidden(self):
        import html
        from urllib.parse import quote, quote_plus
        password = 'a<b>"c\'d&e f'
        self.save(password)
        redact = saved_sign_ins.redactor(self.root)
        for form in (html.escape(password), html.escape(html.escape(password)), quote(password, safe=""),
                     quote_plus(password, safe="")):
            self.assertEqual(redact(f"title {form} end"), f"title {HIDDEN} end", form)

    def test_the_forms_browsers_and_replies_write_stacked_are_hidden(self):
        # Each case leaked in a verifier's run or probe: Chrome HTML-escapes a page title and the tab reply puts it in
        # JSON; outerHTML writes an attribute; encodeURIComponent and form encoding leave different symbols alone; a
        # browser writes text with quotes left as they are; a JavaScript JSON level under a Python one.
        import html
        from urllib.parse import quote, quote_plus
        canary, accents, symbols, tilde = 'Cnry-7Qx!v9"Zk\\w', 'Gr\u00fc\u00dfe"geheim', 'ab"<cd&ef', 'Pass~word*42'
        for index, password in enumerate((canary, accents, symbols, tilde)):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        cases = {
            "tab title": json.dumps({"title": "pw " + html.escape(canary).replace("&", "&amp;")}),
            "outerHTML attribute": json.dumps('<input value="' + canary.replace("&", "&amp;").replace('"', "&quot;") + '">'),
            "encodeURIComponent": quote(canary, safe="-_.!~*'()"),
            "form encoding": quote_plus(tilde, safe="*-._"),
            "browser text": symbols.replace("&", "&amp;").replace("<", "&lt;"),
            "JSON under JSON": json.dumps(json.dumps(accents, ensure_ascii=False)),
            "HTML then JSON": json.dumps(html.escape(accents))[1:-1],
            "JSON four times": json.dumps(json.dumps(json.dumps(json.dumps(canary)))),
        }
        for name, reply in cases.items():
            with self.subTest(name):
                hidden = redact(reply)
                self.assertIn(HIDDEN, hidden)
                for piece in ("7Qx!v9", "geheim", "cd&", "word*42", "word%7E"):
                    self.assertNotIn(piece, hidden)

    def test_any_encoding_that_keeps_letters_and_digits_is_hidden(self):
        # A fourth verifier's live leaks at 4b18f22f: a ~ the browser's form encoding writes as %7E, Chrome escaping < in
        # an attribute after a quote, the password in the page address (Chrome encodes only some characters there and
        # writes a backslash in the path as /), and a no-break space written as &nbsp;.
        tilde, attribute, canary, no_break = "Pass~word*42", "Lt5\"<q'w8Rx", 'Cnry-7Qx!v9"Zk\\w', "Nb6\u00a0q9Wz-k"
        spaced = "my pass 99x"
        for index, password in enumerate((tilde, attribute, canary, no_break, spaced)):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        cases = {
            "URLSearchParams": '"p=Pass%7Eword*42"',
            "FormData": "username=&password=Pass%7Eword*42",
            "Chrome attribute": "value=\"Lt5&quot;&lt;q'w8Rx\"",
            "address query": "https://example.com/?p=Cnry-7Qx!v9%22Zk\\w",
            "address path": "https://example.com/Cnry-7Qx!v9%22Zk/w",
            "no-break space": "<b>Nb6&nbsp;q9Wz-k</b>",
            "URL-encoded twice": "Cnry-7Qx%2521v9%2522Zk%255Cw",
            "space as plus": "q=my+pass+99x",
            "space as %20": "my%20pass%2099x",
        }
        for name, reply in cases.items():
            with self.subTest(name):
                self.assertIn(HIDDEN, redact(reply))
                self.assertNotIn("w8Rx", redact(reply))
                self.assertNotIn("7Qx!v9", redact(reply))
                self.assertNotIn("q9Wz", redact(reply))
                self.assertNotIn("word*42", redact(reply))
                self.assertNotIn("pass+99x", redact(reply))

    def test_ordinary_text_with_the_same_words_but_spaces_is_left_alone(self):
        self.save("Pass~word*42")
        self.save('ab"<cd&ef', site="other.com")
        text = "Password reset for Pass word 42. Fill in ab cd ef. Your password must be 8 characters."
        self.assertEqual(saved_sign_ins.redactor(self.root)(text), text)

    def test_a_reply_stays_valid_json_around_a_password_that_starts_or_ends_with_a_symbol(self):
        # A fifth verifier's run: the stretch before or after the letters ran on into the quote and brace that close the
        # JSON value, and the backslash of a following newline.
        for index, password in enumerate(("SuperSecretPassword!", "@dmin123", '"quoted"pass1"')):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        for password in ("SuperSecretPassword!", "@dmin123", '"quoted"pass1"'):
            with self.subTest(password):
                self.assertEqual(json.loads(redact(json.dumps({"v": password, "next": "ok"}))), {"v": HIDDEN, "next": "ok"})
                self.assertEqual(json.loads(json.loads(redact(json.dumps(json.dumps({"v": password}))))), {"v": HIDDEN})
        self.assertEqual(json.loads(redact(json.dumps("Typos (SuperSecretPassword!)\nTypos"))), f"Typos ({HIDDEN})\nTypos")

    def test_a_space_at_either_end_written_as_a_plus_by_form_encoding_is_hidden(self):
        # A sixth verifier's run: URLSearchParams, FormData and a GET form write a space as +.
        from urllib.parse import urlencode
        for index, password in enumerate((" Spc7Qzw", "Spc8Qzw !", "Spc9Qzw ")):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        for password in (" Spc7Qzw", "Spc8Qzw !", "Spc9Qzw "):
            with self.subTest(password):
                reply = redact(urlencode({"p": password, "next": "ok"}))
                self.assertEqual(reply, f"p={HIDDEN}&next=ok")

    def test_a_password_read_back_with_its_outer_white_space_trimmed_is_hidden(self):
        # A seventh verifier's run: a block's innerText, the snapshot and Chrome's address parser drop white space at
        # either end, and the letters then showed.
        passwords = (" Spc7Qzw", "Spc9Qzw ", "  Spc6Qzw  ", "! Spc5Qzw")
        for index, password in enumerate(passwords):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        for password in passwords[:3]:
            with self.subTest(password):
                core = password.strip()
                # A space just before may be taken for the password's own: hidden with it, nothing else is.
                self.assertIn(redact(f"- paragraph: {core}\n- button"),
                              (f"- paragraph: {HIDDEN}\n- button", f"- paragraph:{HIDDEN}\n- button"))
                self.assertEqual(json.loads(redact(json.dumps({"p": core, "next": "ok"}))), {"p": HIDDEN, "next": "ok"})
                self.assertEqual(redact(f"https://example.com/{core}"), f"https://example.com/{HIDDEN}")
        # A symbol before the space is not trimmed by anything, so it stays required: no hiding of bare letters there.
        self.assertEqual(redact("Spc5Qzw"), "Spc5Qzw")
        self.assertEqual(redact("! Spc5Qzw"), HIDDEN)

    def test_a_password_read_back_with_spaces_next_to_an_edge_symbol_collapsed_is_hidden(self):
        # An eighth verifier's run: innerText, the snapshot and get text write two spaces as one.
        for index, password in enumerate(("Spc3Qzw  !", "!  Spc5Qzw", "Spc4Qzw   ?!")):
            self.save(password, site=f"site{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        for collapsed in ("Spc3Qzw !", "! Spc5Qzw", "Spc4Qzw ?!"):
            with self.subTest(collapsed):
                self.assertEqual(redact(f'- StaticText "{collapsed}"\n'), f'- StaticText "{HIDDEN}"\n')
                self.assertEqual(json.loads(redact(json.dumps({"p": collapsed, "next": "ok"}))), {"p": HIDDEN, "next": "ok"})
        # The symbol is still required: the letters alone are not taken for these passwords.
        self.assertEqual(redact("Spc3Qzw"), "Spc3Qzw")

    def test_a_long_run_of_backslashes_is_searched_in_linear_time(self):
        # A password that starts with a symbol once rescanned a run of backslashes from every position.
        import time
        self.save("@dmin123")
        redact = saved_sign_ins.redactor(self.root)
        started = time.monotonic()
        hidden = redact("admin123" + "\\" * 200_000 + "@dmin123")
        self.assertLess(time.monotonic() - started, 2.0)
        # Up to 16 backslashes just before the @ may be read as JSON escaping it, and are hidden with it.
        self.assertTrue(hidden.endswith(HIDDEN))
        self.assertGreaterEqual(hidden.count("\\"), 200_000 - 16)

    def test_a_password_without_special_characters_has_few_forms(self):
        forms = saved_sign_ins.written_forms("Plain-pass-42!")
        self.assertIn("Plain-pass-42!", forms)
        self.assertLessEqual(len(forms), 6)

    def test_text_without_a_passwords_letters_and_digits_is_left_alone_and_fast(self):
        import random
        import string
        import time
        rng = random.Random(7)
        for index in range(300):
            self.save("".join(rng.choice(string.ascii_letters + string.digits + '"\\<>&!~*') for _ in range(16)),
                      site=f"s{index}.com")
        redact = saved_sign_ins.redactor(self.root)
        text = "".join(rng.choice(string.ascii_lowercase + ' "<>&') for _ in range(200_000))
        started = time.monotonic()
        self.assertEqual(redact(text), text)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_password_that_contains_another_is_hidden_whole(self):
        self.save("abcd")
        self.save("abcd-and-more", site="other.com")
        self.assertEqual(saved_sign_ins.redactor(self.root)("x abcd-and-more y abcd"), f"x {HIDDEN} y {HIDDEN}")

    def test_a_password_shorter_than_four_characters_is_not_hidden(self):
        saved_sign_ins.Store(self.root).save(site="example.com", username="ada", password="abc")
        self.assertEqual(saved_sign_ins.redactor(self.root)("abc"), "abc")

    def test_a_store_that_cannot_be_read_lets_no_reply_through(self):
        self.save(CANARY)
        (self.root / "private" / "sign-ins").chmod(0o755)
        self.addCleanup((self.root / "private" / "sign-ins").chmod, 0o700)
        with self.assertRaises(DomainError):
            saved_sign_ins.redactor(self.root)


class ReplyTest(BatchCase):
    """Every reply ``BrowserAccess`` gives an agent, through the handle the agent holds."""

    def setUp(self):
        super().setUp()
        saved_sign_ins.Store(self.root).save(site="the-internet.herokuapp.com", username="tomsmith", password=CANARY)

    def command(self, command):
        return self.access.tool(actor(ATLAS), "command", {"action": "command", "handle": self.handle, "command": command})

    def test_get_value_after_sign_in_fill_shows_the_marker(self):
        self.script = [step(stdout=CANARY + "\n")]
        self.assertEqual(self.command(["get", "value", "e3"])["stdout"], HIDDEN + "\n")

    def test_eval_returning_the_value_shows_the_marker(self):
        self.script = [step(stdout=json.dumps({"value": CANARY, "length": len(CANARY)}))]
        reply = self.command(["eval", "document.querySelector('#password').value"])
        self.assertNotIn(CANARY, json.dumps(reply))
        self.assertEqual(json.loads(reply["stdout"])["value"], HIDDEN)

    def test_read_output_and_stderr_show_the_marker(self):
        self.script = [step(code=1, stdout=f"# Login\npassword: {CANARY}", stderr=f"warning near {CANARY}")]
        reply = self.command(["read"])
        self.assertEqual((reply["stdout"], reply["stderr"]), (f"# Login\npassword: {HIDDEN}", f"warning near {HIDDEN}"))

    def test_every_result_of_a_batch_shows_the_marker(self):
        self.script = [step(stdout="first " + CANARY), step(code=1, stdout=CANARY, stderr=CANARY)]
        reply = self.access.tool(actor(ATLAS), "command", {"action": "command", "handle": self.handle,
                                                           "commands": [["get", "value", "e3"], ["eval", "1"]]})
        self.assertNotIn(CANARY, json.dumps(reply))
        self.assertEqual([entry["stdout"] for entry in reply["results"]], ["first " + HIDDEN, HIDDEN])
        self.assertEqual(reply["results"][1]["stderr"], HIDDEN)

    def test_a_password_across_the_cut_of_long_output_is_hidden_not_left_in_part(self):
        long = "x" * (access_module._STDOUT_PER_COMMAND - 5) + CANARY
        self.script = [step(stdout=long)]
        stdout = self.access.tool(actor(ATLAS), "command", {"action": "command", "handle": self.handle,
                                                            "commands": [["read"]]})["results"][0]["stdout"]
        self.assertNotIn(CANARY[:5], stdout[-10:])

    def test_an_error_message_shows_the_marker(self):
        self.script = [step(raises=browser.BrowserError("failed on " + CANARY))]
        with self.assertRaises(DomainError) as caught:
            self.command(["eval", "1"])
        self.assertEqual((caught.exception.code, caught.exception.message), ("browser_failed", "failed on " + HIDDEN))

    def test_an_artifact_read_inline_shows_the_marker_even_across_a_page_boundary(self):
        self.script = [step(writes=lambda directory: write(directory / "page.txt", "start " + CANARY + " end"))]
        artifact = self.command(["read"])["artifacts"][0]["artifact_handle"]
        whole = self.access.tool(actor(ATLAS), "artifact", {"action": "artifact", "handle": self.handle,
                                                             "artifact_handle": artifact})
        self.assertEqual(whole["content"], "start " + HIDDEN + " end")
        parts = [self.access.tool(actor(ATLAS), "artifact", {"action": "artifact", "handle": self.handle,
                                                              "artifact_handle": artifact, "offset": offset, "limit": 9})["content"]
                 for offset in range(0, len(whole["content"]), 9)]
        self.assertEqual("".join(parts), whole["content"])

    def test_an_image_is_passed_unchanged(self):
        data = b"\x89PNG" + CANARY.encode()
        self.script = [step(writes=lambda directory: (directory.mkdir(parents=True, exist_ok=True),
                                                      (directory / "shot.png").write_bytes(data)))]
        artifact = self.command(["screenshot"])["artifacts"][0]["artifact_handle"]
        reply = self.access.tool(actor(ATLAS), "artifact", {"action": "artifact", "handle": self.handle, "artifact_handle": artifact})
        import base64
        self.assertEqual(base64.b64decode(reply["content_base64"]), data)
        self.assertEqual(reply["_mcp_images"][0]["data"], reply["content_base64"])


class DelegatedTurnTest(BatchCase):
    """A delegated assignment's command: its durable outcome is stored with the password already hidden."""

    def test_the_stored_outcome_and_the_reply_hide_the_password(self):
        saved_sign_ins.Store(self.root).save(site="example.com", username="ada", password=CANARY)
        stored = []

        class Turns:
            clock = staticmethod(lambda: 0)
            _timestamp = staticmethod(lambda _value: 0)

            def begin_action(self, _uow, _turn_id, *, action_id, **_arguments):
                return {"action_id": action_id, "state": "running"}, True

            def settle_action(self, _uow, _turn_id, *, action_id, state, outcome, **_arguments):
                stored.append(outcome)
                return {"action_id": action_id, "state": state}

            def _compact(self, _uow, row):
                return {"id": row["id"], "state": row["state"]}
        self.access.turns = Turns()
        connection = self.access.runtime.database.read
        self.access.runtime.database.transaction = lambda **_arguments: connection()
        with connection() as uow:
            uow.connection.execute("CREATE TABLE browser_turns (id TEXT, state TEXT, lease_until TEXT)")
            uow.connection.execute("INSERT INTO browser_turns VALUES ('turn', 'released', NULL)")
        self.script = [step(stdout=CANARY, stderr=CANARY)]
        reply = self.access._leased_command(actor(ATLAS, assignment=ASSIGNMENT), {"command": ["get", "value", "e3"],
                                            "action_id": f"a{time.time_ns()}"}, turn_id="turn", lease_id="lease",
                                            requester=ASSIGNMENT, generation=1, browser_key="configured:" + ATLAS,
                                            owner_id=ASSIGNMENT, redact=saved_sign_ins.redactor(self.root))
        self.assertEqual(stored, [{"exit_code": 0, "stdout": HIDDEN, "stderr": HIDDEN}])
        self.assertEqual((reply["stdout"], reply["stderr"]), (HIDDEN, HIDDEN))

    def test_worker_hands_its_redactor_to_a_delegated_command(self):
        seen = {}

        def leased(_actor, _body, **arguments):
            seen.update(arguments)
            return {"stdout": CANARY}
        saved_sign_ins.Store(self.root).save(site="example.com", username="ada", password=CANARY)
        with mock.patch.object(self.access, "_worker", lambda *_a, redact, **_k: leased(None, None, redact=redact)):
            self.assertEqual(self.access.worker(actor(ATLAS, assignment=ASSIGNMENT), "command", {})["stdout"], HIDDEN)
        self.assertEqual(seen["redact"]("x" + CANARY), "x" + HIDDEN)


if __name__ == "__main__":
    unittest.main()
