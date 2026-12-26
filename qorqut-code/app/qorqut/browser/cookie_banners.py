from contextlib import suppress
import json, sys
from pathlib import Path

from . import control

WORLD = "qorqutCookieBanner"
RETRY_AFTER = 5  # seconds


def script() -> str:
    return Path(__file__).with_name("cookie_banners.js").read_text(encoding="utf-8")


def _connect(port):
    return control.connect(control.devtools_json(port, "/json/version")["webSocketDebuggerUrl"])


class Installer:
    def __init__(self, socket, source):
        self.socket, self.source = socket, source
        self.calls, self.awaited = 0, {}  # call ID -> what takes its result and the session of the answer

    def send(self, method, params, session=None, then=None):
        self.calls += 1
        self.socket.send(control.request(self.calls, method, params, session))
        if then:
            self.awaited[self.calls] = then

    def follow(self, kind, session=None):
        self.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True,
                                           "filter": [{"type": kind}]}, session)

    def run_in(self, frame, session):
        def evaluate(result, _session):
            context = result.get("executionContextId")
            if context is not None:
                self.send("Runtime.evaluate", {"expression": self.source, "contextId": context}, session)

        frame = (frame or {}).get("id")
        if isinstance(frame, str):
            self.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": WORLD}, session, evaluate)

    def run_in_tree(self, tree, session):
        self.run_in(tree.get("frame"), session)
        for child in reversed(tree.get("childFrames") or []):
            self.run_in_tree(child or {}, session)

    def start(self):
        self.follow("tab")  # pages are reached through their tabs

    def handle(self, message):
        method, params, session = message.get("method"), message.get("params") or {}, message.get("sessionId")
        if method == "Target.attachedToTarget":
            below, kind = params.get("sessionId"), (params.get("targetInfo") or {}).get("type")
            if kind == "tab":
                self.follow("page", below)
            elif kind in ("page", "iframe"):
                self.send("Page.enable", {}, below)
                self.send("Page.getFrameTree", {}, below,
                          lambda result, session: self.run_in_tree(result.get("frameTree") or {}, session))
                self.follow("iframe", below)
        elif method == "Page.frameNavigated":
            self.run_in(params.get("frame"), session)
        elif message.get("id") in self.awaited:
            self.awaited.pop(message["id"])(message.get("result") or {}, session)


def watch(port, stop, *, connect=_connect):
    try:
        source = script()
    except OSError:
        print("Browser supervisor: the cookie banner script is missing; banners are left alone.", file=sys.stderr)
        return
    reported = False
    while not stop.is_set():
        socket = None
        try:
            socket = connect(port)
            installer = Installer(socket, source)
            installer.start()
            while not stop.is_set():
                with suppress(TimeoutError):
                    installer.handle(json.loads(socket.recv(timeout=1)))
        except Exception as error:
            if socket is None and not reported:
                reported = True
                print(f"Browser supervisor: cookie banners are left alone while Chrome cannot be reached "
                      f"({type(error).__name__}: {error}). It keeps trying; further failures are not logged.", file=sys.stderr)
            stop.wait(RETRY_AFTER)
        finally:
            with suppress(Exception):
                socket.close()
