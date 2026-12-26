import json
from urllib.request import ProxyHandler, build_opener

from qorqut_system import processes

CALL_LIMIT = 10  # seconds for one DevTools call


def devtools_json(port, path, timeout=3):
    """What the Chrome on this loopback port answers at ``path``."""
    with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
        return json.load(response)


def connect(address):
    from websockets.sync.client import connect
    return connect(address, proxy=None, max_size=None, open_timeout=5, close_timeout=2)


def page_address(port, tab):
    return f"ws://127.0.0.1:{port}/devtools/page/{tab}"


def connect_tab(port, tab):
    return connect(page_address(port, tab))


def request(number, method, params=None, session=None):
    message = {"id": number, "method": method, "params": params or {}}
    if session is not None:
        message["sessionId"] = session
    return json.dumps(message)


def call(socket, number, method, params=None):
    """The call's result; events before it are skipped and an error reply raises OSError."""
    socket.send(request(number, method, params))
    while True:
        reply = json.loads(socket.recv(timeout=10))
        if reply.get("id") == number:
            if "error" in reply:
                raise OSError(str(reply["error"]))
            return reply.get("result") or {}


def process_identity(pid):
    return processes.identity(pid)


def owns_listener(pid, port, address=None):
    return processes.owns_listener(pid, port, address)
