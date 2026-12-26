"""An agent reads the words of an HTML message, not its markup; the source stays one argument away."""
import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[2] / "extensions" / "fastmail" / "code" / "qorqut_fastmail" / "readable.py"
spec = importlib.util.spec_from_file_location("qorqut_fastmail_readable", PATH)
readable_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(readable_module)
readable, text_of, is_html = readable_module.readable, readable_module.text_of, readable_module.is_html
short_links = readable_module.short_links
TRACKING = "?u=" + "a1B2" * 30

HTML = """<!DOCTYPE html><html><head><title>Hidden title</title><style>p{color:red}</style></head>
<body><div style="display:none">Preview&zwnj;&nbsp;&zwnj;&nbsp;</div>
<table><tr><td><img src="https://cdn.example/logo.png" alt="Example  logo"><img src="spacer.gif"></td></tr>
<tr><td><h1>Your booking is confirmed</h1><p>Table for 2 &amp; a corner seat,<br>Friday at 8:30&nbsp;PM.</p>
<p><a href="https://example.com/manage?token=abc">Manage your booking</a> or write to
<a href="mailto:help@example.com">help@example.com</a>. <a href="#top">Back to top</a></p>
<ul><li>Bring ID</li><li>Arrive early</li></ul><script>track()</script></td></tr></table></body></html>"""


class ReadableBodyTests(unittest.TestCase):
    def message(self, content, label="Text"):
        # The engine labels an HTML-only message "Text", so the label is not what decides.
        return {"message": {"id": "m1", "subject": "Booking", "bodyTruncated": False, "attachments": [],
                            "body": {"contentType": label, "content": content}}, "expected_state": "s1"}

    def test_html_becomes_its_words_links_and_image_descriptions(self):
        text = text_of(HTML)

        self.assertEqual(text, "\n".join([
            "Preview",
            "",
            "[image: Example logo]",
            "",
            "Your booking is confirmed",
            "",
            "Table for 2 & a corner seat,",
            "Friday at 8:30 PM.",
            "",
            "Manage your booking <https://example.com/manage?token=abc> or write to",
            "help@example.com. Back to top",
            "",
            "- Bring ID",
            "",
            "- Arrive early"]))

    def test_a_head_that_is_never_closed_does_not_hide_the_message(self):
        for head in ("<head><title/></head>", "<head><title/>", "<head><style>p{color:red}</style>"):
            with self.subTest(head=head):
                self.assertEqual(text_of(f"<html>{head}<body><p>Your booking is confirmed</p></body></html>"),
                                 "Your booking is confirmed")

    def test_a_message_read_returns_the_text_and_says_the_markup_was_removed(self):
        result = readable(self.message(HTML))

        body = result["message"]["body"]
        self.assertEqual(body["content"], text_of(HTML))
        self.assertEqual(body["contentType"], "Text")
        self.assertEqual((body["markup_removed"], body["source_characters"], body["read_source"]),
                         (True, len(HTML), "body_format=source"))
        self.assertNotIn("<", body["content"].replace("<https://example.com/manage?token=abc>", ""))
        # Everything that is not the body is returned as it was.
        self.assertEqual({key: value for key, value in result["message"].items() if key != "body"},
                         {key: value for key, value in self.message(HTML)["message"].items() if key != "body"})
        self.assertEqual(result["expected_state"], "s1")

    def test_source_format_returns_the_message_untouched(self):
        original = self.message(HTML, "HTML")

        self.assertIs(readable(original, "source"), original)

    def test_plain_text_is_left_alone_even_when_it_mentions_tags(self):
        plain = "Hi,\n\nuse <b>bold</b> or a <p> tag, and 2 < 3.\n\n> quoted line\nThanks"
        original = self.message(plain)

        self.assertFalse(is_html(plain))
        self.assertEqual(readable(original), original)

    def test_every_message_of_a_thread_page_is_converted(self):
        thread = {"thread": {"id": "t1", "messages": [self.message(HTML)["message"], self.message("plain reply")["message"]]}}

        result = readable(thread)

        first, second = result["thread"]["messages"]
        self.assertTrue(first["body"]["markup_removed"])
        self.assertEqual(second["body"], {"contentType": "Text", "content": "plain reply"})


class ShortLinkTests(unittest.TestCase):
    def mail(self, content, keywords=None, truncated=False):
        return {"id": "m1", "bodyTruncated": truncated, "keywords": {"$canunsubscribe": True} if keywords is None else keywords,
                "body": {"contentType": "Text", "content": content}}

    def test_a_long_address_keeps_its_host_and_a_short_path_and_is_numbered(self):
        long_path = "/" + "p" * 40
        content = (f"Offer <https://news.example.com/open{TRACKING}> or https://click.example.org:8443{long_path}{TRACKING}\n"
                   "Short (https://example.com/a) stays.")

        body = short_links(self.mail(content))["body"]

        self.assertEqual(body["content"], "Offer <[cut link 1: https news.example.com/open]> or "
                         "[cut link 2: https click.example.org:8443]\nShort (https://example.com/a) stays.")
        self.assertEqual((body["links_cut"], body["read_links"]), (2, "body_format=text"))

    def test_an_address_below_the_length_stays_whole(self):
        edge = "https://example.com/" + "a" * (readable_module.LONG_ADDRESS - 20)
        self.assertEqual(len(edge), readable_module.LONG_ADDRESS)
        for address, cut in ((edge[:-1], None), (edge, 1), ("https://example.com/" + "a" * 37, None)):
            self.assertEqual(short_links(self.mail(f"see {address} now"))["body"].get("links_cut"), cut, len(address))

    def test_other_mail_a_cut_off_body_and_an_unclear_address_stay_as_they_are(self):
        content = f"Your link: https://example.com/reset{TRACKING}"
        for mail in (self.mail(content, keywords={"$seen": True}), self.mail(content, keywords={}),
                     self.mail(content, truncated=True)):
            self.assertIs(short_links(mail), mail)
        # A host that hides behind user information or another alphabet is never rewritten into a friendlier one.
        for address in (f"https://bank.example.com@evil.example.net/x{TRACKING}", f"https://bаnk.example.com/x{TRACKING}",
                        f"https://example.com/x{TRACKING}|more"):
            mail = self.mail(f"see {address} now")
            self.assertIs(short_links(mail), mail, address)


if __name__ == "__main__":
    unittest.main()
