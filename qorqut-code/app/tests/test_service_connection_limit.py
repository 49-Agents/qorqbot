"""The service accepts every connection a dashboard page opens at once, next to the streams that stay open."""
from pathlib import Path
import re
import unittest

from qorqut.service import main as service_main

PAGE = Path(__file__).resolve().parents[2] / "dashboard" / "index.html"


class ConnectionLimitTest(unittest.TestCase):
    def test_two_page_loads_and_the_open_streams_fit_under_the_limit(self):
        # Behind an HTTP/2 front every script and stylesheet of the page is its own connection, all opened together.
        files = len(re.findall(r'<script[^>]+src=|<link[^>]+rel="stylesheet"', PAGE.read_text(encoding="utf-8")))
        self.assertGreater(files, 100)
        limit = service_main.server_config(None, "127.0.0.1", 0).limit_concurrency
        self.assertGreaterEqual(limit, 2 * files + 100)
        self.assertLess(limit, 1024 - 200)  # sockets are open files, and the usual soft limit is 1024


if __name__ == "__main__":
    unittest.main()
