from __future__ import annotations

import json
import re
import uuid

MAX_LINE = 4 * 1024 * 1024          # bytes; holds a JSON-escaped message of MAX_TEXT_BYTES
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_DECISION_BYTES = 64 * 1024
DEFAULT_CONFIRM_SECONDS = 3.0
DEFAULT_EVENT_LIMIT = 200
MAX_EVENT_LIMIT = 1000

OPS = ("hello", "status", "send", "lookup", "interrupt", "answer", "command", "close", "events")
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")

REJECT_SESSION_STARTING = "session_starting"
REJECT_SESSION_CLOSING = "session_closing"
REJECT_SESSION_CLOSED = "session_closed"
REJECT_TURN_RUNNING = "turn_running"
REJECT_HOST_BUSY = "host_busy"
REJECT_FENCED = "fenced"
REJECT_UNSUPPORTED_COMMAND = "unsupported_command"

ERROR_BAD_REQUEST = "bad_request"
ERROR_UNAUTHORIZED = "unauthorized"
ERROR_UNKNOWN_OP = "unknown_op"
ERROR_TOO_LARGE = "too_large"
ERROR_INTERNAL = "internal"


class ProtocolError(ValueError):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


def _check(valid, message, code=ERROR_BAD_REQUEST):
    if not valid:
        raise ProtocolError(code, message)


def encode(message: dict) -> bytes:
    line = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    _check(len(line) <= MAX_LINE, "message too large", ERROR_TOO_LARGE)
    return line


def decode(line: bytes) -> dict:
    _check(len(line) <= MAX_LINE + 1, "line too long", ERROR_TOO_LARGE)
    try:
        message = json.loads(line.decode())
    except ValueError:
        raise ProtocolError(ERROR_BAD_REQUEST, "not valid JSON") from None
    _check(isinstance(message, dict), "not a JSON object")
    return message


class LineReader:
    def __init__(self, connection, limit: int = MAX_LINE):
        self._connection, self._limit = connection, limit
        self._held = bytearray()

    def readline(self):
        """The next line without its newline, None at the end of the stream; errors of the socket pass through."""
        while (end := self._held.find(b"\n")) < 0:
            _check(len(self._held) <= self._limit, "line too long", ERROR_TOO_LARGE)
            chunk = self._connection.recv(65536)
            if not chunk:
                rest, self._held = bytes(self._held), bytearray()
                return rest or None
            self._held += chunk
        line = bytes(self._held[:end])
        del self._held[:end + 1]
        return line


def request(op: str, request_id, token: str, /, **arguments) -> dict:
    given = {name: value for name, value in arguments.items() if value is not None}
    return {"id": request_id, "op": op, "token": token, **given}


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def _printable(value, limit):
    return isinstance(value, str) and re.fullmatch(r"[\x21-\x7e]{1,%d}" % limit, value) is not None


def _message_uuid(message):
    value = message.get("message_uuid")
    _check(isinstance(value, str), "message_uuid must be a UUID string")
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ProtocolError(ERROR_BAD_REQUEST, "message_uuid must be a UUID") from None


def _flag(message, name):
    value = message.get(name)
    _check(value is None or isinstance(value, bool), name + " must be true or false")
    return bool(value)


def _number(message, name, default, low, high):
    value = message.get(name)
    if value is None:
        return default
    _check(isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high,
           f"{name} must be a number from {low} to {high}")
    return value


def sanitize_decision(decision):
    """An object keeps only these four keys, so a caller cannot rewrite the tool call or grant standing permissions."""
    if not isinstance(decision, dict):
        return decision
    kept = {name: decision[name] for name in ("behavior", "message", "interrupt", "answers") if name in decision}
    behavior = kept.get("behavior")
    _check(behavior is None or isinstance(behavior, str) and behavior.strip().lower() in ("allow", "deny"),
           "behavior must be allow or deny")
    for name, kind, wanted in (("message", str, "a string"), ("interrupt", bool, "true or false"),
                               ("answers", dict, "an object")):
        _check(name not in kept or isinstance(kept[name], kind), f"{name} must be {wanted}")
    return kept


def _send_arguments(message):
    text = message.get("text")
    _check(isinstance(text, str) and text.strip(), "text must be a non-empty string")
    _check(len(text.encode()) <= MAX_TEXT_BYTES, "text too large", ERROR_TOO_LARGE)
    return {"text": text, "message_uuid": _message_uuid(message), "steer": _flag(message, "steer"),
            "confirm_seconds": float(_number(message, "confirm_seconds", DEFAULT_CONFIRM_SECONDS, 0, 10.0))}


def _answer_arguments(message):
    target, decision = message.get("request_id"), message.get("decision")
    _check(_printable(target, 200), "request_id must be a printable string")
    _check(isinstance(decision, (bool, str, dict)), "decision must be a boolean, a string or an object")
    _check(len(json.dumps(decision)) <= MAX_DECISION_BYTES, "decision too large", ERROR_TOO_LARGE)
    return {"request_id": target, "decision": sanitize_decision(decision)}


def _command_arguments(message):
    name, model, effort = (message.get(key) for key in ("name", "model", "effort"))
    _check(name in ("compact", "model"), "name must be compact or model")
    _check(model is None or isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}", model),
           "model must be a plain model name")
    _check(effort is None or effort in EFFORTS, "effort must be one of " + ", ".join(EFFORTS))
    _check(name == "compact" or model is not None or effort is not None, "model needs a model or an effort")
    return {"name": name, "model": model, "effort": effort}


def validate_request(message: dict):
    """``(id, op, arguments)`` with canonical uuids and defaults filled in; the token is the caller's to check."""
    request_id, op = message.get("id"), message.get("op")
    if isinstance(request_id, int) and not isinstance(request_id, bool):
        request_id = str(request_id)
    _check(_printable(request_id, 64), "id must be a short printable string")
    _check(op in OPS, "unknown operation", ERROR_UNKNOWN_OP)
    arguments: dict = {}
    if op == "send":
        arguments = _send_arguments(message)
    elif op == "lookup":
        arguments = {"message_uuid": _message_uuid(message), "fence": _flag(message, "fence")}
    elif op == "answer":
        arguments = _answer_arguments(message)
    elif op == "command":
        arguments = _command_arguments(message)
    elif op == "close":
        arguments["mode"] = message.get("mode", "graceful")
        _check(arguments["mode"] in ("graceful", "now", "after_turn"), "mode must be graceful, now or after_turn")
    elif op == "events":
        arguments = {"since": int(_number(message, "since", 0, 0, 2 ** 53)),
                     "limit": int(_number(message, "limit", DEFAULT_EVENT_LIMIT, 1, MAX_EVENT_LIMIT))}
    return request_id, op, arguments


def ok(request_id, /, **fields) -> dict:
    return {"id": request_id, "status": "ok", **fields}


def rejected(request_id, reason: str, /, **fields) -> dict:
    return {"id": request_id, "status": "rejected", "reason": reason, **fields}


def error(request_id, code: str, message: str = "") -> dict:
    return {"id": request_id, "status": "error", "error": code, "message": message or code}


def check_response(message: dict, request_id) -> dict:
    answered, status = message.get("id"), message.get("status")
    _check(answered == request_id or answered is None and status == "error", "response does not match the request")
    _check(status in ("ok", "rejected", "error"), "response has no status")
    return message
