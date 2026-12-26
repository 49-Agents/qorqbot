"""The email engine's routes for the one connected Fastmail account, called through the host's ``Engine``.

The engine owns the provider session, account identity, sender-identity verification and the idempotent action ledger; this
client names a small allowlist of its routes (``/accounts/{account_id}/...``) and never exposes a provider method, URL or
credential. A mutation is posted at most once per request id by its caller: an uncertain outcome is recovered only by reading
the engine's receipt.

``host`` is the ``fastmail`` extension: ``host.connection()`` is the public connection record with the engine's ``account_id``
and the ``jmap_account_id`` Fastmail named (None when Fastmail is not connected) and ``host.engine()`` is
``qorqut.mail_engine.client.Engine``. The engine is asked for every call, so a restart or a new account is never held in this
object. Errors are ``DomainError`` with fixed text: they never carry an address, a subject, a body or anything the caller typed.
"""

from __future__ import annotations

import hashlib
import json as jsonlib
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

# One fixed refusal for every tool while Fastmail is not connected. It names the way to connect it and nothing of the caller's.
NOT_CONNECTED = "Fastmail is not connected. When the owner asks for it, set it up with extensions_setup (give the Fastmail API token)."
# What the engine says when an item is not there. The host's client keeps the engine's own plain error name.
NOT_FOUND = frozenset({"not_found", "operation_not_found", "account_message_not_found", "account_thread_not_found",
                       "account_attachment_not_found", "account_folder_not_found"})
MAX_ATTACHMENT_CHUNK = 5 * 1024 * 1024
# The engine's own error names (what ``AccountMailService`` and the Fastmail provider answer with) -> this extension's fixed
# codes. Every code of its own starts with ``fastmail_``: the host refuses two extensions that map the same code to a status.
ENGINE_ERRORS = {
    "account_sender_identity_denied": ("fastmail_sender_identity_denied",
                                       "The sender identity is not an identity of this Fastmail account", False),
    "account_identity_mismatch": ("fastmail_account_mismatch", "The request names a different Fastmail account than the engine's", False),
    "account_request_conflict": ("fastmail_request_conflict", "This request id already holds a different request in the engine ledger", False),
    "account_draft_request_collision": ("fastmail_request_conflict", "A draft for this request id already exists in the account", False),
    "invalid_account_action": ("validation_error", "The engine rejected the action as invalid", False),
    "invalid_account_request": ("validation_error", "The engine rejected the request as invalid", False),
    "request_too_large": ("validation_error", "The request is too large for the engine", False),
    "account_not_found": ("operation_unavailable", "The mail engine does not hold the Fastmail account right now; try again in a moment", True),
}


def action_digest(request_id: str, action: str, payload: dict) -> str:
    """Hash of the exact JSON object posted to the engine (the engine echoes the same digest in its receipt)."""
    value = {**payload, "request_id": request_id, "action": action}
    return hashlib.sha256(jsonlib.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def translate(error: DomainError) -> DomainError:
    """The engine's refusal as this extension's fixed one. A name of the table becomes its code; an item that is not there is
    ``not_found``; anything the engine marked retryable (it is down, restarting or limiting requests) is the one pending
    ``operation_unavailable``, which the durable program keeps waiting on; any other refusal is a plain rejected request."""
    known = ENGINE_ERRORS.get(error.code)
    if known is not None:
        code, message, retryable = known
        return DomainError(code, message, retryable=retryable)
    if error.code in NOT_FOUND:
        return DomainError("not_found", "The Fastmail item does not exist")
    if error.retryable or error.code == "operation_unavailable":
        return DomainError("operation_unavailable", "The Fastmail account is unavailable right now", retryable=True)
    if error.code in {"external_result_invalid", "invalid_request"}:
        return error
    return DomainError("validation_error", "The mail engine rejected the request")


class FastmailClient:
    def __init__(self, host):
        self.host = host

    # -- the connection --------------------------------------------------------------------------------------------
    def connection(self) -> dict | None:
        """The connected account's public record with its engine ``account_id``, or None."""
        connection = self.host.connection()
        if (not isinstance(connection, dict) or not isinstance(connection.get("account_id"), str) or not connection["account_id"]
                or not isinstance(connection.get("jmap_account_id"), str)):
            return None
        return connection

    def account_id(self) -> str:
        """The engine's id of the connected account: the one every route, receipt and frozen action speaks."""
        connection = self.connection()
        if connection is None:
            raise DomainError("operation_unavailable", NOT_CONNECTED)
        return connection["account_id"]

    def engine_account(self, named) -> str:
        """The id to put into an action for the account ``named``. Fastmail used to name its account by the JMAP id; a plan or
        a queued job made then still names it so, and means the account that is connected now. Any other name is kept, so
        the engine refuses it."""
        connection = self.connection()
        if connection is not None and named == connection["jmap_account_id"]:
            return connection["account_id"]
        return named

    # -- transport -------------------------------------------------------------------------------------------------
    def _route(self, path: str) -> str:
        return "/accounts/" + quote(self.account_id(), safe="") + (("/" + path.lstrip("/")) if path else "/metadata")

    def call(self, path, *, params=None, method="GET", json=None, missing=False, **wait):
        """One engine request for the connected account. ``missing`` turns the engine's not-found into ``None``."""
        route = self._route(path)
        try:
            result = self.host.engine().request(method, route, params=params, **({"json": json} if json is not None else {}), **wait)
        except DomainError as exc:
            if missing and exc.code in NOT_FOUND:
                return None
            raise translate(exc) from None
        if not isinstance(result, dict):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    # -- account reads ---------------------------------------------------------------------------------------------
    def capabilities(self):
        return self.call("")

    def folders(self):
        return self.call("folders")

    def identities(self):
        return self.call("identities")

    def search(self, query):
        return self.call("messages", params=query)

    def message(self, identity):
        result = self.call("messages/" + quote(identity, safe=""), missing=True)
        if result is None:
            raise DomainError("not_found", "The provider message no longer exists")
        return result

    def envelope(self, identity):
        """A message without its body and attachments, or None when it is gone."""
        result = self.call("messages/" + quote(identity, safe=""), params={"body": "false"}, missing=True)
        return None if result is None else result["message"]

    def thread(self, identity, *, position=None, limit=None):
        params = {key: value for key, value in (("position", position), ("limit", limit)) if value is not None}
        return self.call("threads/" + quote(identity, safe=""), params=params or None)

    def attachment(self, blob_id, message_id, *, offset=0, limit=MAX_ATTACHMENT_CHUNK):
        """``{"content": bytes, "headers": {...}}``: the engine answers an attachment range with raw bytes and
        ``X-Attachment-Total`` / ``X-Attachment-Offset`` headers, which ``Engine.request(..., binary=True)`` hands back."""
        route = self._route("attachments/" + quote(blob_id, safe=""))
        try:
            result = self.host.engine().request("GET", route, params={"message_id": message_id, "offset": offset, "limit": limit},
                                                binary=True)
        except DomainError as exc:
            raise translate(exc) from None
        if not isinstance(result, dict) or not isinstance(result.get("content"), bytes) or not isinstance(result.get("headers"), dict):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    # -- the account action ledger ---------------------------------------------------------------------------------
    action_digest = staticmethod(action_digest)

    def mutation(self, request_id, action, payload):
        """Post one action. 200 and 202 both carry the engine's receipt; the caller never posts again after an uncertain
        result."""
        return self.call("actions", method="POST", json={**payload, "request_id": request_id, "action": action},
                         # The engine answers after the provider has the files; large ones outlast the usual wait.
                         **({"timeout": 90} if payload.get("attachments") else {}))

    def receipt(self, request_id):
        return self.call("actions/" + quote(request_id, safe=""), missing=True)
