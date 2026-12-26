"""Read tokens: a repeated read still runs in full; only the delivery of an unchanged result is left out."""

import base64
import hashlib
import hmac
import re
import secrets

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_operations.contracts import DomainError, canonical_bytes

OPERATIONS = frozenset({"tasks_get", "tasks_list"})
TOKEN_SCHEMA = {
    "type": "string", "maxLength": 46, "pattern": r"^(?:|r1\.[A-Za-z0-9_-]{43})$",
    "description": instruction_text('mcp-reads-optional-revalidation-task-reads-only-send')}


def split(name, arguments, detail):
    """An empty token asks for a first one; None: not opted in."""
    arguments = dict(arguments)
    if "if_read_token" not in arguments:
        return arguments, None
    token, problem = arguments.pop("if_read_token"), None
    if name not in OPERATIONS or detail == "text":
        problem = "supports JSON task reads only; never context, approvals or messages"
    elif not isinstance(token, str) or not re.fullmatch(TOKEN_SCHEMA["pattern"], token):
        problem = "must be empty or an issued r1 token"
    if problem:
        raise DomainError("validation_error", "if_read_token " + problem)
    return arguments, token


class ReadRevalidation:
    def __init__(self, *, key=None):
        self.key = secrets.token_bytes(32) if key is None else key

    def present(self, *, requested, binding, canonical, presented):
        # A result with warnings or a refresh signal is always delivered whole.
        if (requested is None or canonical.get("status") != "ok" or canonical.get("warnings")
                or canonical.get("context_refresh_required")):
            return presented
        signed = canonical_bytes({
            "version": 1, "binding": binding, "presented_data": presented.get("data"),
            "canonical": {key: value for key, value in canonical.items() if key != "request_id"}})
        digest = hmac.digest(self.key, signed, hashlib.sha256)
        token = "r1." + base64.urlsafe_b64encode(digest).decode().rstrip("=")
        if hmac.compare_digest(requested, token):
            return {**presented, "data": {"not_modified": True}, "read_state": {"unchanged": True}}
        return {**presented, "read_state": {"token": token, "unchanged": False}}
