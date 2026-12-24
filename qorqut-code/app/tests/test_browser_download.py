"""The ``download`` browser command: the file a page gives, saved into the agent's own folder.

Two kinds of test. The unit ones script Chrome's answers over a stand-in socket: which folder Chrome is told to download
into, and what the command says when Chrome cancels a download or starts none. The others run a real headless Chrome
beside a local web server: a PDF open in the tab itself, the same PDF answered compressed, and a link that Chrome
downloads instead of showing. The click of the second form is a stand-in program that clicks the element over DevTools,
because ``agent-browser`` itself is not installed here; everything else on that path is the command and Chrome."""

import functools
import gzip
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import http.server
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.request import ProxyHandler, build_opener

from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import agent_browser, browser
from qorqut.browser import agent_browsers, download, idle_tabs

AGENT = "8fdca155-2f3b-4735-800f-41624c6d26cc"
INSTANCE = f"configured:{AGENT}"
ENDPOINT = "http://127.0.0.1:20450"
GUID = "11111111-2222-4333-8444-555555555555"
CHROME = "/usr/bin/google-chrome"

PDF = (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\n"
       b"endobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n")
ATTACHMENT = b"%PDF-1.7\n" + bytes(range(256)) * 12 + b"\n%%EOF\n"
PAGE = ("<!doctype html><html><body><p>A report is ready.</p>"
        "<a id='e12' href='/attachment.pdf'>Download the report</a></body></html>")

# What Chrome sends over a browser-level connection, in order: the answer to a call by its number, an event, or a pause in
# which nothing arrives.
TIMEOUT = object()


class Wire:
    """A DevTools socket scripted with what Chrome would send, in order."""

    def __init__(self, *script):
        self.script, self.sent, self.closed = list(script), [], False

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self, timeout=None):
        if not self.script:
            raise TimeoutError()
        item = self.script.pop(0)
        if item is TIMEOUT:
            raise TimeoutError()
        return json.dumps(item() if callable(item) else item)

    def close(self):
        self.closed = True

    def calls(self, method):
        return [message.get("params") or {} for message in self.sent if message.get("method") == method]


class Time:
    def __init__(self):
        self.now = 1000.0

    def clock(self):
        return self.now


class FolderCase(unittest.TestCase):
    """An agent's workspace with its downloads folder, and a runtime that only names its files."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()     # the temporary folder is behind a symbolic link on macOS
        self.workspace = self.root / "workspace"
        self.downloads = self.workspace / download.FOLDER
        self.downloads.mkdir(parents=True)
        self.runtime = SimpleNamespace(paths=SimpleNamespace(runtime=self.root / "runtime"))
        self.clock = Time()

    def staged(self):
        """The staging folder the command made for Chrome to write into."""
        return [entry for entry in self.downloads.iterdir() if entry.is_dir()]

    def run_command(self, wire, command, click=None, *, mapping=None, instance=INSTANCE):
        self.addresses = []
        patches = [mock.patch.object(download, "agent_workspace_of", return_value=self.workspace),
                   mock.patch.object(idle_tabs, "before_command"),
                   mock.patch.object(download, "_browser_address",
                                     return_value="ws://127.0.0.1:20450/devtools/browser/x")]
        if mapping is not None:
            patches.append(mock.patch.object(agent_browsers, "outside_private_mounts", side_effect=mapping))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        def connect(address):
            self.addresses.append(address)
            return wire
        session = browser.session_name(self.workspace, ENDPOINT, instance)
        reply = download.on_tab(ENDPOINT, session, True, ref=command[1] if len(command) > 1 else None,
                                folder=self.downloads, click=click, connect=connect, clock=self.clock.clock)
        return (0 if "saved" in reply else 1), reply


class ArgumentsTest(unittest.TestCase):
    def test_the_two_forms_of_the_command_pass(self):
        for command in (["download"], ["download", "e12"], ["download", "@e12"],
                        ["download", "e2"], ["download", "f1e3"], ["download", "b4e12"]):
            self.assertTrue(download.is_command(command), command)
            browser.validate_arguments(list(command))

    def test_a_ref_reads_the_same_in_the_translator_as_a_click_ref(self):
        for ref in ("e12", "@e12", "f1e3"):
            self.assertEqual(agent_browser.translate(["click", ref], "http://cdp"), ["click", agent_browser._ref(ref)])

    def test_anything_else_is_a_mistake_about_which_form_was_meant(self):
        for command in (["download", "e12", "e13"], ["download", "/tmp/report.pdf"], ["download", "../report.pdf"],
                        ["download", "report.pdf"], ["download", "--path", "/tmp/report.pdf"], ["download", "--ref=e12"],
                        ["download", "https://shop.example/report.pdf"]):
            with self.subTest(command=command):
                with self.assertRaises(browser.BrowserError) as refused:
                    browser.validate_arguments(list(command))
                self.assertIn("download", str(refused.exception))
                with self.assertRaises(DomainError) as refused:
                    download.is_command(command)
                self.assertEqual(refused.exception.code, "validation_error")
                self.assertIn("download", str(refused.exception))

    def test_the_tool_is_never_given_the_command(self):
        with self.assertRaises(ValueError) as refused:
            agent_browser.translate(["download", "e12"], "http://cdp")
        self.assertIn("server", str(refused.exception))

    def test_waiting_for_a_download_stays_closed(self):
        with self.assertRaises(browser.BrowserError) as refused:
            browser.validate_arguments(["wait", "--download"])
        self.assertIn("closed on purpose", str(refused.exception))


class ClickedTest(FolderCase):
    """The second form with Chrome scripted: the folder Chrome is told about, and the download's end."""

    def click_into(self, data=ATTACHMENT, name=GUID):
        def click():
            staging, = self.staged()
            (staging / name).write_bytes(data)
            return None
        return click

    def test_chrome_is_told_the_folder_by_its_path_outside_the_private_mounts(self):
        wire = Wire({"id": 1, "result": {}},
                    lambda: {"method": "Browser.downloadWillBegin",
                             "params": {"guid": GUID, "suggestedFilename": "report.pdf", "url": "https://shop.example/r.pdf"}},
                    lambda: {"method": "Browser.downloadProgress",
                             "params": {"guid": GUID, "state": "completed", "totalBytes": len(ATTACHMENT),
                                        # Chrome's own path, outside the private mounts: the command must not read it.
                                        "filePath": "/chrome-only/the-report.pdf"}},
                    {"id": 2, "result": {}})
        code, reply = self.run_command(wire, ["download", "e12"], click=self.click_into(),
                                       mapping=lambda path: Path("/elsewhere") / Path(path).relative_to(self.workspace))
        self.assertEqual(self.addresses, ["ws://127.0.0.1:20450/devtools/browser/x"])     # the browser, not one tab
        told = wire.calls("Browser.setDownloadBehavior")[0]
        self.assertEqual((told["behavior"], told["eventsEnabled"]), ("allowAndName", True))
        self.assertEqual(Path(told["downloadPath"]).parent, Path("/elsewhere") / download.FOLDER)
        self.assertTrue(Path(told["downloadPath"]).name.startswith(download.STAGING))
        self.assertEqual(reply["name"], "report.pdf")
        self.assertEqual(Path(reply["saved"]).read_bytes(), ATTACHMENT)
        self.assertEqual(reply["starts_with"], "%PDF")
        self.assertEqual(wire.calls("Browser.setDownloadBehavior")[-1], {"behavior": "default"})
        self.assertEqual([entry.name for entry in self.downloads.iterdir()], ["report.pdf"])
        self.assertEqual(self.staged(), [])
        self.assertTrue(wire.closed)

    def test_a_canceled_download_is_reported_as_not_saved_and_writes_nothing(self):
        wire = Wire({"id": 1, "result": {}},
                    {"method": "Browser.downloadWillBegin", "params": {"guid": GUID, "suggestedFilename": "report.pdf"}},
                    {"method": "Browser.downloadProgress", "params": {"guid": GUID, "state": "canceled", "receivedBytes": 0}},
                    {"id": 2, "result": {}})
        code, reply = self.run_command(wire, ["download", "e12"], click=self.click_into(data=b""))
        self.assertEqual(code, 1)
        self.assertEqual(reply["reason"], download.CANCELED)
        self.assertIn("next", reply)
        self.assertNotIn("saved", reply)
        self.assertEqual([entry.name for entry in self.downloads.iterdir()], [])
        self.assertEqual(wire.calls("Browser.setDownloadBehavior")[-1], {"behavior": "default"})
        self.assertTrue(wire.closed)

    def test_a_click_that_starts_no_download_says_the_file_may_be_in_a_tab(self):
        wire = Wire({"id": 1, "result": {}}, TIMEOUT, {"id": 2, "result": {}})
        code, reply = self.run_command(wire, ["download", "e12"], click=lambda: None)
        self.assertEqual(code, 1)
        self.assertEqual(reply["reason"], download.NO_DOWNLOAD)
        self.assertIn("download with no argument", reply["next"])
        self.assertIn("tab-select", reply["next"])
        self.assertEqual([entry.name for entry in self.downloads.iterdir()], [])

    def test_a_click_that_does_not_work_keeps_the_click_s_reason(self):
        wire = Wire({"id": 1, "result": {}}, {"id": 2, "result": {}})
        code, reply = self.run_command(wire, ["download", "e12"], click=lambda: download._failed(download.CLICK_FAILED))
        self.assertEqual((code, reply["reason"]), (1, download.CLICK_FAILED))
        self.assertEqual(wire.calls("Browser.setDownloadBehavior")[-1], {"behavior": "default"})


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Pages(http.server.SimpleHTTPRequestHandler):
    """The local site: a PDF, a page with a link to one, and the download link itself."""

    def do_GET(self):
        try:
            self.answer()
        except (BrokenPipeError, ConnectionResetError):
            pass        # Chrome gave the download up, and a write to its closed socket is no news

    def answer(self):
        if self.path == "/compressed.pdf":
            body = gzip.compress(PDF)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/attachment.pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'attachment; filename="report.pdf"')
            self.send_header("Content-Length", str(len(ATTACHMENT)))
            self.end_headers()
            self.wfile.write(ATTACHMENT)
            return
        super().do_GET()

    def log_message(self, *arguments):
        pass


CLICK = '''#!PYTHON
"""A stand-in for agent-browser's click: it clicks the element the snapshot ref names, over DevTools."""
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit


def bound_tab(session):
    places = [Path(os.environ["XDG_RUNTIME_DIR"]) / "agent-browser", Path.home() / ".agent-browser"]
    places += [Path(part) for part in os.environ.get("QORQUT_BROWSER_SESSION_DIRECTORIES", "").split(os.pathsep) if part]
    for place in places:
        try:
            return json.loads((place / (session + ".target")).read_text())["targetId"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    sys.exit("no tab")


arguments = sys.argv[1:]
endpoint = arguments[arguments.index("--cdp") + 1]
session = arguments[arguments.index("--session") + 1]
ref = arguments[-1].lstrip("@")
from websockets.sync.client import connect
socket = connect("ws://127.0.0.1:%d/devtools/page/%s" % (urlsplit(endpoint).port, bound_tab(session)),
                 proxy=None, max_size=None, open_timeout=5)
socket.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                        "params": {"expression": "document.getElementById(%r).click()" % ref, "returnByValue": True}}))
while json.loads(socket.recv(timeout=10)).get("id") != 1:
    pass
socket.close()
'''


@unittest.skipUnless(os.access(CHROME, os.X_OK), f"the download command is checked against a real Chrome at {CHROME}")
class ChromeTest(unittest.TestCase):
    """One real headless Chrome and one local web server for what only a real browser proves."""

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="qorqut-download-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)      # Chrome's own children may still be writing for a moment
        cls.sessions = cls.root / "agent-browser"
        cls.sessions.mkdir()
        cls.pages = cls.root / "pages"
        cls.pages.mkdir()
        (cls.pages / "file.pdf").write_bytes(PDF)
        (cls.pages / "page.html").write_text(PAGE)
        cls.site = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(Pages, directory=str(cls.pages)))
        cls.site.daemon_threads = True
        cls.addClassCleanup(cls.site.server_close)
        cls.addClassCleanup(cls.site.shutdown)
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        cls.site_url = f"http://127.0.0.1:{cls.site.server_address[1]}"
        cls.port = free_port()
        cls.chrome = subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={cls.port}",
                                       f"--user-data-dir={cls.root / 'profile'}", "--no-first-run",
                                       "--no-default-browser-check", "about:blank"],
                                      env={**{name: value for name, value in os.environ.items()
                                              if not name.startswith("XDG_")}, "HOME": str(cls.root / "home")},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        cls.addClassCleanup(cls.stop_chrome)
        cls.endpoint = f"http://127.0.0.1:{cls.port}"
        deadline = time.monotonic() + 30
        while True:
            try:
                build_opener(ProxyHandler({})).open(cls.endpoint + "/json/version", timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline or cls.chrome.poll() is not None:
                    raise AssertionError("the headless Chrome this test starts did not answer")
                time.sleep(0.1)
        with build_opener(ProxyHandler({})).open(cls.endpoint + "/json/version", timeout=3) as answer:
            cls.browser_ws = json.load(answer)["webSocketDebuggerUrl"]
        cls.click = cls.root / "click"
        cls.click.write_text(CLICK.replace("PYTHON", sys.executable))
        cls.click.chmod(0o755)
        cls.environment = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(cls.root)})
        cls.environment.start()
        cls.addClassCleanup(cls.environment.stop)

    @classmethod
    def stop_chrome(cls):
        try:
            os.killpg(cls.chrome.pid, signal.SIGKILL)       # Chrome's own processes go with it
        except OSError:
            pass
        cls.chrome.wait()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.workspace = Path(folder.name).resolve() / "workspace"
        (self.workspace / "work").mkdir(parents=True)
        self.downloads = self.workspace / download.FOLDER
        self.runtime = SimpleNamespace(paths=SimpleNamespace(runtime=self.root / "runtime"))

    # Chrome over its own DevTools port, as the command finds it: one tab per test, and the session bound to it.
    def _call(self, socket_, method, params=None):
        socket_.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            reply = json.loads(socket_.recv(timeout=10))
            if reply.get("id") == 1:
                return reply

    def _page(self, target):
        return websockets_connect(f"ws://127.0.0.1:{self.port}/devtools/page/{target}")

    def tab(self, url):
        socket_ = websockets_connect(self.browser_ws)
        try:
            target = self._call(socket_, "Target.createTarget", {"url": url})["result"]["targetId"]
        finally:
            socket_.close()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                page = self._page(target)
            except OSError:
                page = None
            if page is not None:
                try:
                    state = self._call(page, "Runtime.evaluate", {"expression": "document.readyState + ' ' + location.href",
                                                                  "returnByValue": True})["result"]["result"].get("value")
                finally:
                    page.close()
                if isinstance(state, str) and state.startswith("complete") and state.endswith(url):
                    return target
            time.sleep(0.05)
        self.fail(f"the page {url} did not load in the headless Chrome")

    def bind(self, target):
        session = browser.session_name(self.workspace, self.endpoint, INSTANCE)
        (self.sessions / f"{session}.target").write_text(json.dumps({"targetId": target}))
        return session

    def run_command(self, target, command):
        self.bind(target)
        with mock.patch.object(download, "agent_workspace_of", return_value=self.workspace):
            code, out, errors = download.runner(self.runtime, AGENT)(
                self.workspace, command, target=(self.endpoint, self.click), instance=INSTANCE, capture=True, pinned=True)
        self.assertEqual((errors, out.count("\n"), out.endswith("\n")), ("", 1, True))     # one JSON line
        return code, json.loads(out)

    def files(self):
        return sorted(entry.name for entry in self.downloads.iterdir()) if self.downloads.exists() else []

    # What only a real browser proves.
    def test_the_document_open_in_the_tab_is_saved_whole(self):
        target = self.tab(f"{self.site_url}/file.pdf")
        code, reply = self.run_command(target, ["download"])
        self.assertEqual(code, 0, reply)
        self.assertEqual((reply["name"], reply["bytes"], reply["type"], reply["starts_with"]),
                         ("file.pdf", len(PDF), "application/pdf", "%PDF"))
        self.assertEqual(Path(reply["saved"]).read_bytes(), PDF)
        self.assertEqual(Path(reply["saved"]).parent, self.downloads)
        self.assertEqual(self.files(), ["file.pdf"])            # the staging folder is gone

    def test_a_compressed_document_is_saved_as_the_bytes_it_holds(self):
        """The site's Content-Length counts its compressed answer; the file must still be the whole, decoded document."""
        target = self.tab(f"{self.site_url}/compressed.pdf")
        code, reply = self.run_command(target, ["download"])
        self.assertEqual(code, 0, reply)
        self.assertEqual((reply["name"], reply["bytes"]), ("compressed.pdf", len(PDF)))
        self.assertEqual(Path(reply["saved"]).read_bytes(), PDF)
        self.assertEqual(self.files(), ["compressed.pdf"])

    def test_the_file_a_link_downloads_is_saved_whole_and_chrome_is_left_as_it_was(self):
        target = self.tab(f"{self.site_url}/page.html")
        code, reply = self.run_command(target, ["download", "e12"])
        self.assertEqual(code, 0, reply)
        self.assertEqual((reply["name"], reply["bytes"]), ("report.pdf", len(ATTACHMENT)))
        self.assertEqual(Path(reply["saved"]).read_bytes(), ATTACHMENT)
        self.assertEqual(self.files(), ["report.pdf"])          # the staging folder is gone
        # Downloading is back to Chrome's own default: the next click of the link lands in Chrome's downloads folder, not
        # in the agent's.
        page = self._page(target)
        try:
            self._call(page, "Runtime.evaluate", {"expression": "document.getElementById('e12').click()"})
        finally:
            page.close()
        default = self.root / "home" / "Downloads"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (default / "report.pdf").exists():
            time.sleep(0.05)
        self.assertEqual((default / "report.pdf").read_bytes(), ATTACHMENT)
        self.assertEqual(self.files(), ["report.pdf"])

    def test_a_second_save_of_the_same_name_gets_a_number(self):
        target = self.tab(f"{self.site_url}/page.html")
        first = self.run_command(target, ["download", "e12"])
        second = self.run_command(target, ["download", "e12"])
        self.assertEqual((first[0], second[0]), (0, 0), (first[1], second[1]))
        self.assertEqual(self.files(), ["report (2).pdf", "report.pdf"])
        self.assertEqual(second[1]["name"], "report (2).pdf")
        for name in self.files():
            self.assertEqual((self.downloads / name).read_bytes(), ATTACHMENT)


def websockets_connect(address):
    from websockets.sync.client import connect
    return connect(address, proxy=None, max_size=None, open_timeout=5, close_timeout=2)