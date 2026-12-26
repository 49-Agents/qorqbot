"""The page is given its stylesheets as one answer; the files stay as they are, and a mistake in one of them stays in it."""
from pathlib import Path
import tempfile
import unittest

from qorqut.service.stylesheets import JOINED, Stylesheets, closed

PAGE = ('<script src="/js/start.js"></script>\n<link rel="stylesheet" href="/app.css">\n<link rel="stylesheet" href="/css/a.css">\n'
        '<link rel="stylesheet" href="/css/gone.css">\n<script src="/js/core.js"></script>\n')


class StylesheetsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "css").mkdir()
        self.write("index.html", PAGE)
        self.write("app.css", "a { color: red }")
        self.write("css/a.css", "b { color: blue }")
        self.sheets = Stylesheets(self.root)

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def test_one_link_stands_for_them_and_follows_an_edit(self):
        self.assertEqual(self.sheets.index(), '<script src="/js/start.js"></script>\n<link rel="stylesheet" href="%s">\n'
                         '<script src="/js/core.js"></script>\n' % JOINED)
        body, etag = self.sheets.joined()
        self.assertLess(body.index(b"/* /app.css */\na { color: red }"), body.index(b"/* /css/a.css */\nb { color: blue }"))
        self.assertEqual(self.sheets.joined()[1], etag)
        self.write("css/a.css", "b { color: green }")
        self.assertIn(b"green", self.sheets.joined()[0])
        self.assertNotEqual(self.sheets.joined()[1], etag)

    def test_a_stylesheet_that_must_stand_alone_leaves_the_page_as_it_is(self):
        self.write("css/a.css", '@import "/css/b.css";')
        self.assertEqual(self.sheets.index(), PAGE)
        self.assertIsNone(self.sheets.joined())

    def test_what_a_file_leaves_open_ends_with_it(self):
        for text, end in (("a { b: c }", "\n{}\n"), ("@media (x) { a { b: c", "\n}}{}\n"), ("a { b: (c } d", "\n)}{}\n"),
                          ("a { } /* open {", "*/\n{}\n"), ('a::after { content: "}{" } /* { */', "\n{}\n"), (r"a\{ { b: url(data:{) }", "\n{}\n")):
            self.assertEqual(closed(text), text + end)


if __name__ == "__main__":
    unittest.main()
