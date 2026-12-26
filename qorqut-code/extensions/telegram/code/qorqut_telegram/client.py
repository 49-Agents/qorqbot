import json
from pathlib import Path
import socket

from qorqut.private_files import read_private_file


class GatewayError(Exception):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code, self.retryable = code, retryable


def _call(socket_path, secret_file, timeout, action, fields):
    secret = read_private_file(Path(secret_file), max_bytes=512).decode("utf-8").strip()
    request = json.dumps({"version": 1, "action": action, "secret": secret, **fields}, separators=(",", ":"))
    data = b""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        try:
            connection.connect(str(socket_path))
            connection.sendall(request.encode() + b"\n")
            while b"\n" not in data and len(data) <= 64 * 1024 and (chunk := connection.recv(4096)):
                data += chunk
        except OSError as exc:
            raise GatewayError("unavailable", "The Telegram gateway is unreachable", retryable=True) from exc
    try:
        response = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
    except ValueError as exc:
        raise GatewayError("invalid_response", "The gateway returned an invalid response", retryable=True) from exc
    if isinstance(response, dict) and response.get("ok") is True:
        return response["result"]
    error = (response or {}).get("error") or {}
    raise GatewayError(error.get("code", "error"), error.get("message", "The gateway refused the request"), bool(error.get("retryable")))


def notify(socket_path, secret_file, *, event_key, title, text, reason, link=None, state="firing", timeout=10.0):
    fields = {"event_key": event_key, "title": title, "text": text, "reason": reason, "state": state}
    return _call(socket_path, secret_file, timeout, "notify", fields if link is None else {**fields, "link": link})


def notification_status(socket_path, secret_file, *, event_key, timeout=10.0):
    return _call(socket_path, secret_file, timeout, "status", {"event_key": event_key})
