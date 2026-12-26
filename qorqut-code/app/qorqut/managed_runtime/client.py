from __future__ import annotations

import socket
import time
from contextlib import closing
from pathlib import Path

from qorqut_system import channel, processes

from . import protocol, state as layout

DEFAULT_TIMEOUT = 5.0
SEND_TIMEOUT = 10.0
LOOKUP_TIMEOUT = 2.0


class HostUnavailable(RuntimeError):
    """``sent``: the request may have reached the host, so ``lookup`` has to say what became of it."""

    def __init__(self, reason: str, message: str = "", *, sent: bool = False):
        super().__init__(message or reason)
        self.reason = reason
        self.sent = sent


class HostClient:
    """One connection per call; every call returns an "ok" or "rejected" reply or raises HostUnavailable."""

    def __init__(self, state_dir, *, timeout: float = DEFAULT_TIMEOUT, expect_instance: str | None = None,
                 verify_peer: bool = True):
        self.state_dir, self.timeout = Path(state_dir), timeout
        self.instance, self.verify_peer = expect_instance, verify_peer

    def hello(self, timeout=None) -> dict:
        return self._call("hello", timeout)

    def status(self, timeout=None) -> dict:
        return self._call("status", timeout)

    def send(self, text: str, message_uuid: str, steer: bool = False, *, confirm_seconds=None,
             timeout=SEND_TIMEOUT) -> dict:
        return self._call("send", timeout, text=text, message_uuid=message_uuid, steer=bool(steer),
                          confirm_seconds=confirm_seconds)

    def lookup(self, message_uuid: str, fence: bool = False, *, timeout=LOOKUP_TIMEOUT) -> dict:
        """With ``fence`` a uuid the host has not seen is never accepted afterwards."""
        return self._call("lookup", timeout, message_uuid=message_uuid, fence=bool(fence))

    def interrupt(self, timeout=None) -> dict:
        return self._call("interrupt", timeout)

    def answer(self, request_id: str, decision, timeout=None) -> dict:
        return self._call("answer", timeout, request_id=request_id, decision=decision)

    def command(self, name: str, *, model=None, effort=None, timeout=None) -> dict:
        return self._call("command", timeout, name=name, model=model, effort=effort)

    def close(self, mode: str = "graceful", timeout=None) -> dict:
        return self._call("close", timeout, mode=mode)

    def events(self, since: int = 0, limit=None, timeout=None) -> dict:
        return self._call("events", timeout, since=int(since), limit=limit)

    def _locate(self):
        record = layout.read_host(self.state_dir)
        if record is None:
            raise HostUnavailable("no_host", "no host record")
        if record["state"] not in layout.LIVE_STATES:
            raise HostUnavailable("not_running", "the host is not running")
        if record.get("protocol") != layout.PROTOCOL:
            raise HostUnavailable("protocol", "unsupported host protocol")
        if self.instance not in (None, record.get("instance")):
            raise HostUnavailable("instance_changed", "another host instance is running")
        token = layout.read_token(self.state_dir)
        if token is None:
            raise HostUnavailable("no_token", "no control token")
        path = record.get("socket_path") if record.get("socket_fallback") else str(self.state_dir / layout.SOCKET_FILE)
        if not (isinstance(path, str) and isinstance(record.get("host_pid"), int)):
            raise HostUnavailable("no_host", "incomplete host record")
        return record, token, path

    def _call(self, op: str, timeout, **arguments) -> dict:
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        record, token, path = self._locate()
        if self.instance is None:
            self.instance = record.get("instance")

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout
            return left

        with closing(channel.new_socket()) as connection:
            try:
                channel.connect_socket(connection, path, timeout=remaining())
            except socket.timeout:
                raise HostUnavailable("timeout", "connecting timed out") from None
            except OSError:
                raise HostUnavailable("unreachable", "cannot connect to the host") from None
            expected = record["host_pid"], processes.effective_user_id()
            if self.verify_peer and tuple(layout.peer_credentials(connection)) != expected:
                raise HostUnavailable("unverified", "the socket is not held by the recorded host")
            request_id = protocol.new_request_id()
            try:
                data = protocol.encode(protocol.request(op, request_id, token, **arguments))
            except protocol.ProtocolError:
                raise HostUnavailable("protocol", "request too large") from None
            try:
                connection.settimeout(remaining())
                connection.sendall(data)
                reply = self._reply(connection, request_id, remaining)
            except socket.timeout:
                raise HostUnavailable("timeout", "the host did not answer in time", sent=True) from None
            except protocol.ProtocolError:
                raise HostUnavailable("protocol", "invalid reply from the host", sent=True) from None
            except OSError:
                raise HostUnavailable("connection_lost", "the connection to the host was lost", sent=True) from None
        if reply["status"] == "error":
            refused = reply.get("error") == protocol.ERROR_UNAUTHORIZED
            raise HostUnavailable("refused" if refused else "protocol", f"the host answered: {reply.get('error')}", sent=True)
        if op in ("hello", "status") and reply["status"] == "ok" and any(
                reply.get(key) != record.get(key) for key in ("instance", "host_pid")):
            raise HostUnavailable("unverified", "the host does not match its record", sent=True)
        return reply

    @staticmethod
    def _reply(connection, request_id, remaining):
        connection.settimeout(remaining())
        line = protocol.LineReader(connection).readline()
        if line is None:
            raise HostUnavailable("connection_lost", "the host closed the connection", sent=True)
        return protocol.check_response(protocol.decode(line), request_id)
