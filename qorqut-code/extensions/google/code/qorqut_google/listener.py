"""The one-shot loopback listener Google's consent page returns to.

``Listener(handle)`` binds ``127.0.0.1`` on a free port, answers only ``GET /`` and lives at most ``lifetime`` seconds
(15 minutes). ``handle(query)`` receives ``{"code"?, "state"?, "error"?}`` and answers ``"ok"``, ``"failed"`` or
``"refused"``; a ``"refused"`` request (no or a wrong ``state``) leaves the listener open for the right one, anything else ends
it after the answer is sent. The pages are fixed text: the code, the state and the address never appear in an answer, an
error or a log line, and the server itself logs nothing.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import parse_qs, urlsplit

from . import text
from .oauth import LOOPBACK

LIFETIME = 15 * 60
KEPT = {"code", "state", "error"}
MAX_REQUEST_LINE = 8192


def _page(message: str) -> bytes:
    return ("<!doctype html><meta charset=utf-8><title>Qorqbot</title><p>" + message + "</p>").encode()


class Listener:
    def __init__(self, handle, *, lifetime=LIFETIME):
        self.handle = handle
        self.closed = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            server_version = "Qorqbot"
            sys_version = ""

            def log_message(self, *_):      # the address holds the one-time code
                return

            def log_error(self, *_):
                return

            def _send(self, status, message):
                body = _page(message)
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                try:
                    parts = urlsplit(self.path)
                except ValueError:
                    return self._send(400, text.PAGE_REFUSED)
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
                if parts.path != "/" or host not in {LOOPBACK, "localhost"} or len(self.path) > MAX_REQUEST_LINE:
                    return self._send(404, text.PAGE_REFUSED)
                query = {name: values[0] for name, values in parse_qs(parts.query).items() if name in KEPT and values}
                try:
                    verdict = owner.handle(query)
                except Exception:       # noqa: BLE001 - nothing of the request may reach a log
                    verdict = "failed"
                if verdict == "refused":
                    return self._send(400, text.PAGE_REFUSED)
                self._send(200, text.PAGE_OK if verdict == "ok" else text.PAGE_FAILED)
                owner.close()

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.2},
                                       name="google-setup-listener", daemon=True)
        self.timer = threading.Timer(lifetime, self.close)
        self.timer.daemon = True
        self.thread.start()
        self.timer.start()

    def close(self):
        """Stop listening; safe to call from any thread, more than once."""
        if self.closed.is_set():
            return
        self.closed.set()
        self.timer.cancel()
        threading.Thread(target=self._stop, name="google-setup-listener-stop", daemon=True).start()

    def _stop(self):
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()

    @property
    def open(self) -> bool:
        return not self.closed.is_set()
