"""An agent reads the words of an HTML Gmail message, not its markup; the source stays one argument away."""
import unittest

import sys
from pathlib import Path as _Path

# The Google extension is a built-in folder beside the host (qorqut-code/extensions/google, its code under code/); it is not
# installed in the test environment.
sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "extensions" / "google" / "code"))

from qorqut_google.gmail.readable import FORMATS, is_html, readable, text_of

HTML = """<!DOCTYPE html><html><head><title>Hidden</title><style>p{color:red}</style></head>
<body><div style="display:none">Preview&zwnj;&nbsp;</div>
<table><tr><td><img src="https://cdn.example/logo.png" alt="Example  logo"></td></tr>
<tr><td><h1>Your booking is confirmed</h1><p>Table for 2 &amp; a corner seat.</p>
<p><a href="https://example.com/manage?token=abc">Manage your booking</a></p>
<ul><li>Bring ID</li></ul><script>track()</script></td></tr></table></body></html>"""


def message(content, label="Text"):
    return {"message": {"id": "m1", "subject": "Booking", "bodyTruncated": False, "attachments": [],
                        "body": {"contentType": label, "content": content}}, "expected_state": "s1"}


class ReadableTests(unittest.TestCase):
    def test_html_becomes_its_words_links_and_image_descriptions(self):
        text = text_of(HTML)

        for kept in ("[image: Example logo]", "Your booking is confirmed", "Table for 2 & a corner seat.",
                     "Manage your booking <https://example.com/manage?token=abc>", "- Bring ID"):
            self.assertIn(kept, text)
        for dropped in ("Hidden", "color:red", "track()", "<h1>", "<td>"):
            self.assertNotIn(dropped, text)

    def test_a_head_that_is_never_closed_does_not_hide_the_message(self):
        for head in ("<head><title/></head>", "<head><title/>", "<head><style>p{color:red}</style>"):
            with self.subTest(head=head):
                self.assertEqual(text_of(f"<html>{head}<body><p>Your booking is confirmed</p></body></html>"),
                                 "Your booking is confirmed")

    def test_a_message_read_says_the_markup_was_removed_and_how_to_read_the_source(self):
        body = readable(message(HTML))["message"]["body"]

        self.assertEqual((body["contentType"], body["markup_removed"], body["source_characters"], body["read_source"]),
                         ("Text", True, len(HTML), "body_format=source"))

    def test_source_format_and_plain_text_are_returned_untouched(self):
        original = message(HTML, "HTML")
        plain = message("Hi,\n\nuse <b>bold</b> or a <p> tag, and 2 < 3.")

        self.assertIs(readable(original, "source"), original)
        self.assertEqual(readable(plain), plain)
        self.assertFalse(is_html(plain["message"]["body"]["content"]))
        self.assertEqual(FORMATS, ("text", "source"))

    def test_every_message_of_a_page_is_converted(self):
        page = {"thread": {"messages": [message(HTML)["message"], message("plain reply")["message"]]}}

        first, second = readable(page)["thread"]["messages"]
        self.assertTrue(first["body"]["markup_removed"])
        self.assertEqual(second["body"], {"contentType": "Text", "content": "plain reply"})


if __name__ == "__main__":
    unittest.main()
