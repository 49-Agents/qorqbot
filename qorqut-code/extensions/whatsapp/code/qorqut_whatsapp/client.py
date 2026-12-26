from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import socket
import time
from contextlib import closing
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import private_files
from qorqut_system.errors import LayerError

SIGN_PREFIX = "qorqut-whatsapp-managed/v1"
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ACCOUNT_REF = re.compile(r"^[a-f0-9]{64}$")
CHAT_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}@(s\.whatsapp\.net|lid|g\.us)$")
MAX_TEXT_BYTES = 16384
SECRET_MIN, SECRET_MAX = 32, 4096
RESPONSE_LIMIT = 16384
SEND_TIMEOUT = 32.0
MEDIA_TIMEOUT = 260.0  # the helper gives a file send 240 s
STATES = ("accepted", "unknown")
REFUSED = {
    401: ("operation_unavailable", "The personal WhatsApp connector rejected the host credential"),
    409: ("forbidden", "The personal WhatsApp connector refused the request or account"),
    503: ("operation_unavailable", "The personal WhatsApp connector is not ready; nothing was sent"),
    400: ("validation_error", "The personal WhatsApp connector rejected the request; nothing was sent"),
}
INVALID_RESPONSE = "The personal WhatsApp connector returned an invalid response"


class UnknownOutcome(Exception):
    """A send reached the helper without a complete answer; only a receipt lookup may settle it."""


def request_id_for_job(job_id: str) -> str:
    value = "qorqut-job-" + job_id
    if not isinstance(job_id, str) or REQUEST_ID.fullmatch(value) is None:
        raise DomainError("invalid_plan", "WhatsApp send job has no valid identity")
    return value


def _go_string(value: str) -> str:
    """Go's encoding/json of a string with HTML escaping, byte for byte."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise DomainError("validation_error", "Text must be valid Unicode") from None
    encoded = json.dumps(value, ensure_ascii=False)
    for char in "<>&\u2028\u2029":
        encoded = encoded.replace(char, f"\\u{ord(char):04x}")
    return encoded


def _fingerprint(*values) -> str:
    return hashlib.sha256(f"[{','.join(map(_go_string, values))}]".encode()).hexdigest()


def payload_fingerprint(chat_id: str, text: str) -> str:
    return _fingerprint(chat_id, text)


def media_fingerprint(chat_id: str, kind: str, sha256: str, filename: str, mime: str, caption: str) -> str:
    return _fingerprint(chat_id, kind, sha256, filename, mime, caption)


def validate_chat_id(chat_id) -> None:
    if not isinstance(chat_id, str) or CHAT_ID.fullmatch(chat_id) is None:
        raise DomainError("validation_error", "chat_id must be an exact direct or group chat ID from whatsapp_read")


def validate_payload(chat_id, text) -> None:
    validate_chat_id(chat_id)
    if not isinstance(text, str) or not text.strip():
        raise DomainError("validation_error", "text must be nonempty")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise DomainError("validation_error", "text must be valid Unicode") from None
    if size > MAX_TEXT_BYTES:
        raise DomainError("validation_error", "text must be at most 16384 UTF-8 bytes")


def read_secret(path) -> bytes:
    target = Path(path)
    unavailable = DomainError("operation_unavailable", "The personal WhatsApp send credential is unavailable")
    try:
        if not target.is_absolute() or not target.is_file() or target.is_symlink():
            raise unavailable
        info = private_files.stat_entry(target.parent, target.name)
        if (not private_files.is_private_and_mine(info) or private_files.mode_of(info, mask=0o100)
                or not SECRET_MIN <= info.st_size <= SECRET_MAX + 1):
            raise unavailable
        raw = target.read_bytes()
    except (OSError, LayerError):
        raise unavailable from None
    secret = raw.removesuffix(b"\n")
    if not SECRET_MIN <= len(secret) <= SECRET_MAX:
        raise unavailable
    return secret


def sign(secret: bytes, method: str, path: str, timestamp: str, body: bytes) -> str:
    parts = (SIGN_PREFIX, method, path, timestamp, hashlib.sha256(body).hexdigest())
    return hmac.new(secret, "".join(part + "\n" for part in parts).encode(), hashlib.sha256).hexdigest()


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("whatsapp.local", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _refused_before_sending(data: bytes) -> bool:
    """Only an explicit "sent": false body proves that a failed send request sent nothing."""
    try:
        value = json.loads(data)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("sent") is False


class ManagedWhatsApp:
    def __init__(self, config: dict, *, clock=time.time):
        self.socket, self.secret_file, self.account_ref = (config[key] for key in
                                                           ("socket", "secret_file", "account_ref"))
        self.clock = clock

    def _exchange(self, route: str, payload: dict, *, timeout: float, sending: bool = False) -> dict:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        stamp = str(int(self.clock()))
        headers = {"Content-Type": "application/json", "X-Qorqut-Timestamp": stamp,
                   "X-Qorqut-Signature": sign(read_secret(self.secret_file), "POST", route, stamp, body)}
        with closing(UnixConnection(self.socket, timeout)) as connection:
            try:
                connection.connect()
            except OSError:
                raise DomainError("operation_unavailable", "The personal WhatsApp connector is unavailable") from None
            try:
                connection.request("POST", route, body=body, headers=headers)
                reply = connection.getresponse()
                data = reply.read(RESPONSE_LIMIT + 1)
            except (OSError, http.client.HTTPException):
                if sending:
                    raise UnknownOutcome() from None
                raise DomainError("operation_unavailable", "The personal WhatsApp connector did not answer") from None
        status = reply.status
        if sending and status != 200 and not _refused_before_sending(data):
            raise UnknownOutcome()
        if status in REFUSED:
            raise DomainError(*REFUSED[status])
        if status == 200 and len(data) <= RESPONSE_LIMIT:
            try:
                value = json.loads(data)
            except ValueError:
                value = None
            if isinstance(value, dict):
                return value
        if sending:
            raise UnknownOutcome()
        raise DomainError("external_result_invalid", INVALID_RESPONSE)

    def account(self) -> dict:
        value = self._exchange("/managed/account", {}, timeout=5)
        ref = value.get("account_ref")
        if not isinstance(ref, str) or ACCOUNT_REF.fullmatch(ref) is None or value.get("managed_send") is not True:
            raise DomainError("external_result_invalid", "The connector did not report managed sending")
        return {"account_ref": ref, "connected": value.get("connected") is True}

    def chat(self, chat_id: str) -> dict:
        value = self._exchange("/managed/chat", {"chat_id": chat_id}, timeout=5)
        name = value.get("name", "")
        if not isinstance(value.get("known"), bool) or not isinstance(name, str):
            raise DomainError("external_result_invalid", "The connector returned an invalid chat description")
        return {"known": value["known"], "name": name[:200]}

    def _submit(self, route: str, payload: dict, timeout: float) -> dict:
        value = self._exchange(route, payload, timeout=timeout, sending=True)
        receipt = value.get("receipt")
        if value.get("found") is not True or not isinstance(receipt, dict):
            raise UnknownOutcome()
        return receipt

    def send(self, request_id: str, chat_id: str, text: str, account_ref: str) -> dict:
        payload = {"request_id": request_id, "chat_id": chat_id, "text": text, "account_ref": account_ref}
        return self._submit("/managed/send", payload, SEND_TIMEOUT)

    def send_media(self, request_id: str, chat_id: str, kind: str, sha256: str, filename: str, mime: str,
                   caption: str, account_ref: str) -> dict:
        payload = {"request_id": request_id, "account_ref": account_ref, "chat_id": chat_id, "kind": kind,
                   "file_sha256": sha256, "filename": filename, "mime": mime, "caption": caption}
        return self._submit("/managed/send-media", payload, MEDIA_TIMEOUT)

    def receipt(self, request_id: str, account_ref: str) -> dict | None:
        value = self._exchange("/managed/receipt", {"request_id": request_id, "account_ref": account_ref}, timeout=10)
        if value.get("found") is False:
            return None
        receipt = value.get("receipt")
        if value.get("found") is not True or not isinstance(receipt, dict):
            raise DomainError("external_result_invalid", "The connector returned an invalid receipt lookup")
        return receipt


def check_receipt(receipt, *, request_id: str, chat_id: str, account_ref: str, text: str = None,
                  fingerprint: str = None) -> dict:
    if isinstance(receipt, dict):
        expected = {"request_id": request_id, "chat_id": chat_id, "account_ref": account_ref,
                    "fingerprint": payload_fingerprint(chat_id, text) if fingerprint is None else fingerprint}
        state, message_id, sent_at = receipt.get("state"), receipt.get("message_id"), receipt.get("sent_at", 0)
        if (all(receipt.get(key) == value for key, value in expected.items()) and state in STATES
                and isinstance(message_id, str) and 1 <= len(message_id) <= 256
                and type(sent_at) is int and sent_at >= 0):
            return {"request_id": request_id, "message_id": message_id, "state": state, "sent_at": sent_at,
                    "account_ref": account_ref, "fingerprint": receipt["fingerprint"]}
    raise DomainError("external_result_invalid", "The personal WhatsApp connector returned a receipt for another request")
