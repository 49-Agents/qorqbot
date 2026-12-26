from __future__ import annotations

from qorqut_agentic.behavior.instructions import from_prepared as prepared_instructions

import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
import json
from pathlib import Path
import random
import sys
import threading
import time

import httpx

from qorqut_operations.contracts import DomainError
from .client import auth_headers, load_registration

# Seconds. The window bounds discovery, backoff and execution of one request together.
RETRY_WINDOW = 60
HTTP_REQUEST_TIMEOUT = 60
BACKOFF = (.25, .5, 1, 2, 5)
MAX_MESSAGE = 2 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
SAFE_METHODS = frozenset({"ping", "tools/list", "resources/list", "resources/templates/list",
                          "resources/read", "prompts/list", "prompts/get"})
_BUSY = "MCP recovery is in progress; this request was not dispatched"


class Unavailable(Exception):
    def __init__(self, *, undispatched=False):
        self.undispatched = undispatched


class ExpiredSession(Unavailable):
    pass


class ReconnectBridge:
    def __init__(self, registration_path, *, client=None, clock=time.monotonic, sleep=time.sleep, emit=None, background=False):
        self.registration_path = Path(registration_path)
        self.client = client or httpx.Client(follow_redirects=False, trust_env=False)
        self.clock, self.sleep = clock, sleep
        self.emit = emit or (lambda message: None)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.background = background
        self.repair = self.session = self.protocol = self.initialize = None
        self.generation = 0
        self.read_tools, self.listing_tools = set(), set()
        self.discovered = self.initialized_notice = False
        from .bridge_binding import BridgeBinding
        self.binding = BridgeBinding(load_registration(self.registration_path))

    def request_snapshot(self):
        registration = load_registration(self.registration_path)
        headers = {**auth_headers(registration), **self.binding.headers(), "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        return registration["service_url"] + "/mcp", headers, self.session, self.generation

    def post(self, message, deadline, snapshot=None):
        endpoint, headers, session, _ = snapshot or self.request_snapshot()
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise Unavailable(undispatched=True)
        limit = min(HTTP_REQUEST_TIMEOUT, remaining)
        response_deadline = self.clock() + limit
        try:
            with self.client.stream("POST", endpoint, json=message, headers=headers,
                                    timeout=httpx.Timeout(limit)) as response:
                status = response.status_code
                if status in (401, 403):
                    raise DomainError("forbidden", "MCP access was refused; check agent preparation and grants")
                if status == 404 and session:
                    raise ExpiredSession(undispatched=True)
                if status in (429, 500, 502, 503, 504):
                    raise Unavailable()
                if status >= 400:
                    raise DomainError("mcp_protocol_error", "The MCP endpoint refused this request")
                if status in (202, 204):
                    return None
                payload = bytearray()
                for chunk in response.iter_bytes():
                    payload.extend(chunk)
                    if len(payload) > MAX_RESPONSE:
                        raise DomainError("mcp_protocol_error", "MCP response exceeds its size limit")
                    if self.clock() >= response_deadline:
                        raise Unavailable()
                try:
                    value = json.loads(payload)
                except ValueError:
                    raise DomainError("mcp_protocol_error", "MCP returned invalid JSON") from None
                if not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or value.get("id") != message.get("id"):
                    raise DomainError("mcp_protocol_error", "MCP returned an invalid response")
                if message.get("method") == "initialize" and "result" in value:
                    self.session = response.headers.get("mcp-session-id")
                    self.protocol = value["result"].get("protocolVersion")
                    value["result"].setdefault("capabilities", {}).setdefault("tools", {})["listChanged"] = True
                return value
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise Unavailable(undispatched=True) from None
        except httpx.HTTPError:
            raise Unavailable() from None

    def reconnect(self, deadline):
        """Initialize, acknowledge and discover again before requests resume."""
        if self.initialize is None:
            raise DomainError("mcp_not_initialized", "Initialize MCP before calling tools")
        self.reset_connection()
        reads = set()
        try:
            response = self.post(self.initialize, deadline)
            if not response or "result" not in response:
                raise DomainError("mcp_initialization_failed", "MCP initialization was refused")
            self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, deadline)
            cursor = None
            while True:
                listing = self.post({"jsonrpc": "2.0", "id": "qorqut-reconnect-tools", "method": "tools/list",
                                     "params": {"cursor": cursor} if cursor else {}}, deadline)
                if not listing or "result" not in listing:
                    raise DomainError("mcp_discovery_failed", "MCP tool discovery was refused")
                reads.update(self.read_names(listing))
                cursor = listing["result"].get("nextCursor")
                if not cursor:
                    break
        except BaseException:  # a half-repaired connection does not count
            self.reset_connection()
            raise
        self.read_tools = reads
        self.initialized_notice = self.discovered = True
        self.emit({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def reset_connection(self):
        self.generation += 1
        self.session = self.protocol = None
        self.read_tools.clear()
        self.listing_tools.clear()
        self.initialized_notice = self.discovered = False

    @staticmethod
    def read_names(listing):
        return {tool["name"] for tool in listing["result"].get("tools", [])
                if tool.get("annotations", {}).get("readOnlyHint") is True}

    def schedule_repair(self):
        if (not self.background or self.initialize is None or self.stop.is_set()
                or self.repair is not None and self.repair.is_alive()):
            return

        def repair():
            failures = 0
            while not self.stop.wait(BACKOFF[min(failures, 4)] * random.uniform(.9, 1.1)):
                try:
                    with self.lock:
                        if not self.discovered:
                            self.reconnect(self.clock() + HTTP_REQUEST_TIMEOUT)
                    return
                except Unavailable:
                    failures += 1
                except (DomainError, OSError, ValueError):
                    return  # a real denial stays

        self.repair = threading.Thread(target=repair, name="qorqut-mcp-repair", daemon=True)
        self.repair.start()

    def close(self):
        self.stop.set()
        if self.repair is not None:
            self.repair.join()
        self.client.close()

    @contextmanager
    def _held(self, deadline):
        """Yield whether the lock was taken before ``deadline``."""
        held = self.lock.acquire(timeout=max(0, deadline - self.clock()))
        try:
            yield held
        finally:
            if held:
                self.lock.release()

    def handle(self, message, deadline=None):
        deadline = self.clock() + RETRY_WINDOW if deadline is None else deadline
        with self._held(deadline) as held:
            if not held or self.clock() >= deadline:
                return self.failure(message, _BUSY)
            return self._handle(message, deadline)

    def parallel_candidate(self, message, deadline):
        """A call of a discovered read-only tool, which may run beside others."""
        with self._held(deadline) as held:
            params = message.get("params")
            return (held and self.clock() < deadline and "id" in message and message.get("method") == "tools/call"
                    and isinstance(params, dict) and isinstance(params.get("name"), str)
                    and params["name"] != "operations_batch" and self.session is not None and self.discovered
                    and params["name"] in self.read_tools)

    def handle_read(self, message, deadline):
        with self._held(deadline) as held:
            if not held or self.clock() >= deadline:
                return self.failure(message, _BUSY)
            if not self.discovered or message["params"]["name"] not in self.read_tools:
                return self.failure(message, self.instruction("connection-refused"))
            try:
                snapshot = self.request_snapshot()
            except (DomainError, OSError, ValueError):
                return self.failure(message, self.instruction("connection-refused"))
        try:
            return self.post(message, deadline, snapshot)  # outside the lock
        except Unavailable:
            with self._held(deadline) as held:
                if not held or self.clock() >= deadline:
                    return self.failure(message, self.instruction("connection-unavailable"))
                if snapshot[3] == self.generation:
                    self.reset_connection()
                return self._handle(message, deadline, require_read=True)
        except (DomainError, OSError, ValueError):
            return self.failure(message, self.instruction("connection-refused"))

    def is_safe(self, message):
        """Whether the request only reads, so it may be sent again."""
        name = message.get("params", {}).get("name")
        return message["method"] in SAFE_METHODS or (
            message["method"] == "tools/call" and isinstance(name, str) and name in self.read_tools)

    def _handle(self, message, deadline, require_read=False):
        method = message.get("method")
        if not method:  # this endpoint sends no requests of its own
            return None
        if not isinstance(method, str) or not isinstance(message.get("params", {}), dict):
            return self.failure(message, "Invalid MCP request parameters")
        if method == "initialize":
            self.initialize = message
            self.reset_connection()
        safe = self.is_safe(message)
        needs_reconnect = method != "initialize" and self.session is None and self.initialize is not None
        retried_expired = uncertain = False
        attempt = 0
        while True:
            try:
                if needs_reconnect:
                    self.reconnect(deadline)
                    needs_reconnect = False
                    if uncertain:
                        return self.failure(message, self.instruction("connection-uncertain-write"))
                    safe = self.is_safe(message)  # discovery may have been empty before; never after a lost write
                if require_read and (not self.discovered or message["params"]["name"] not in self.read_tools):
                    return self.failure(message, self.instruction("connection-refused"))
                response = self.post(message, deadline)
                if method == "notifications/initialized":
                    self.initialized_notice = True
                if method == "tools/list" and response and "result" in response:
                    if not message.get("params", {}).get("cursor"):
                        self.listing_tools.clear()
                    self.listing_tools.update(self.read_names(response))
                    if not response["result"].get("nextCursor"):
                        self.read_tools = set(self.listing_tools)
                        self.discovered = self.initialized_notice
                return response
            except Unavailable as error:
                # A lost reply to a write never proves that it did not run.
                if not needs_reconnect:
                    uncertain = not safe and not error.undispatched and method == "tools/call"
                needs_reconnect = method != "initialize"
                if isinstance(error, ExpiredSession) and not retried_expired:
                    retried_expired = True
                    continue  # a replacement service is healthy: no backoff
                attempt += 1
                self.sleep(min(BACKOFF[min(attempt - 1, 4)], max(0, deadline - self.clock())))
                if self.clock() >= deadline:
                    self.reset_connection()
                    self.schedule_repair()
                    return self.failure(message, self.instruction("connection-unavailable")
                                        + (self.instruction("connection-pending-outcome") if uncertain else ""))
            except (DomainError, OSError, ValueError):
                return self.failure(message, self.instruction("connection-refused")
                    + (self.instruction("connection-possible-write") if method == "tools/call" and not safe else ""))

    def instruction(self, key):
        try:
            return prepared_instructions(self.registration_path).render(key)
        except (OSError, ValueError, KeyError):
            # Never substitute other behavioral instructions.
            return "Prepared agent instructions are unavailable."

    @staticmethod
    def failure(message, text):
        if "id" not in message:
            return None
        if message.get("method") == "tools/call":
            return {"jsonrpc": "2.0", "id": message["id"],
                    "result": {"isError": True, "content": [{"type": "text", "text": text}]}}
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32000, "message": text}}


def run(registration_path, *, stream=sys.stdin.buffer, output=sys.stdout, client=None):
    output_lock = threading.Lock()

    def emit(message):
        with output_lock:
            output.write(json.dumps(message, separators=(",", ":")) + "\n")
            output.flush()

    def answer(response):
        if response is not None:
            emit(response)

    bridge = ReconnectBridge(registration_path, client=client, emit=emit, background=True)
    pending = set()
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qorqut-mcp-read")

    def deliver(message, deadline):
        answer(bridge.handle_read(message, deadline))

    def settle(**options):
        """Wait for reads, all of them by default, and raise what one raised."""
        if pending:
            done, _ = wait(pending, **options)
            pending.difference_update(done)
            for future in done:
                future.result()

    try:
        while raw := stream.readline(MAX_MESSAGE + 1):
            deadline = bridge.clock() + RETRY_WINDOW
            if len(raw) > MAX_MESSAGE:
                return 1
            try:
                message = json.loads(raw)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError
            except ValueError:
                settle()
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid MCP request"}})
                continue
            if not bridge.parallel_candidate(message, deadline):
                settle()
                answer(bridge.handle(message, deadline))
                continue
            while len(pending) >= 4:
                settle(return_when=FIRST_COMPLETED)
            if bridge.clock() >= deadline:
                answer(bridge.failure(message, _BUSY))
            else:
                pending.add(executor.submit(deliver, message, deadline))
    finally:
        try:
            settle()
        finally:
            try:
                executor.shutdown(wait=True)
            finally:
                bridge.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Prepared Qorqut MCP connection with release recovery")
    parser.add_argument("--registration", required=True, type=Path)
    return run(parser.parse_args().registration)


if __name__ == "__main__":
    raise SystemExit(main())
