from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import urlsplit

from . import text
from .oauth import LOOPBACK, returned

LIFETIME = 15 * 60  # seconds
MAX_REQUEST_LINE = 8192


class Listener:
    def __init__(self, handle, *, lifetime=LIFETIME):
        self.handle = handle  # takes the query dict, returns "ok", "failed" or "refused" (which keeps listening)
        self.closed = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            server_version = "Qorqbot"
            sys_version = ""
            log_message = log_error = lambda self, *_: None  # the address holds the one-time code

            def _send(self, status, message):
                body = f"<!doctype html><meta charset=utf-8><title>Qorqbot</title><p>{message}</p>".encode()
                self.send_response(status)
                for name, value in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))),
                                    ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                                    ("X-Content-Type-Options", "nosniff")):
                    self.send_header(name, value)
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
                try:
                    verdict = owner.handle(returned(parts.query))
                except Exception:  # nothing of the request may reach a log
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
