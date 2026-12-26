"""Process identity checks and the DevTools port's answers, shared by the agents' managed browsers. Standard library and
the system layer only: a browser's supervisor imports this, and must not need the application for it."""

from contextlib import contextmanager
import json
import time
from urllib.request import ProxyHandler, build_opener

from qorqut_system import locks
from qorqut_system import processes as _processes

CALL_LIMIT = 10          # Seconds Chrome gets to answer one DevTools call.


def devtools_json(port, path, timeout=3):
    """What the Chrome on this loopback DevTools port answers at ``path`` (``/json/list``, ``/json/version``)."""
    with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
        return json.load(response)


def connect(address):
    """A DevTools connection to one address: the browser's own, or a tab's."""
    from websockets.sync import client
    return client.connect(address, proxy=None, max_size=None, open_timeout=5, close_timeout=2)


def connect_tab(port, tab):
    return connect(f"ws://127.0.0.1:{port}/devtools/page/{tab}")


class CdpError(Exception):
    """Chrome refused a DevTools call, or the page stopped answering."""


class Connection:
    """One DevTools connection, to a tab or to the browser itself: calls answered in order."""

    def __init__(self, socket, *, clock=time.monotonic):
        self._socket, self._calls, self._clock = socket, 0, clock

    def call(self, method, params=None, session=None):
        """Make one DevTools call and return its result."""
        self._calls += 1
        number, message = self._calls, {"id": self._calls, "method": method, "params": params or {}}
        if session is not None:
            message["sessionId"] = session
        deadline = self._clock() + CALL_LIMIT
        try:
            self._socket.send(json.dumps(message))
            while True:
                left = deadline - self._clock()
                if left <= 0:
                    raise TimeoutError()
                reply = json.loads(self._socket.recv(timeout=left))
                if reply.get("id") == number:
                    break
                self._received(reply)
        except Exception as error:
            raise CdpError(f"{method}: {type(error).__name__}") from None
        if "error" in reply:
            raise CdpError(f"{method}: {(reply['error'] or {}).get('message')}")
        return reply.get("result") or {}

    def _received(self, message):
        """Something Chrome sent while a call waited for its own answer."""


@contextmanager
def session_command(workspace, endpoint, instance):
    """The ``agent-browser`` session of a command the server runs itself, as ``(session, folder)``, with the session's own
    command lock held as ``bootstrap.browser.run`` holds it: no command of the same agent runs into the middle of this."""
    from qorqut.bootstrap import browser
    from qorqut.bootstrap.client import path_has_symlink
    session = browser.session_name(workspace, endpoint, instance)
    directory = workspace / "work/browser" / session
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path_has_symlink(directory):
        raise browser.BrowserError("Browser work directory crosses a symbolic link.")
    with (directory / "command.lock").open("a") as lock:
        try:
            locks.acquire(lock, wait=False)
        except BlockingIOError:
            raise browser.BrowserError("Another browser command is running in this workspace; wait for it to finish.") from None
        try:
            yield session, directory
        finally:
            locks.release(lock)


def process_identity(pid):
    """Boot identity and process start time prevent mistaking a reused PID for Chrome: the layer's own identity of a
    process, which is its boot identity joined with its start token on every system."""
    return _processes.identity(pid)


def owns_listener(pid, port, address=None):
    """The process holds a listening TCP socket on ``port`` (optionally only on ``address``)."""
    return _processes.owns_listener(pid, port, address)