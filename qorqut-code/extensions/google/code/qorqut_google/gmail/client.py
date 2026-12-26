"""The email engine's routes for one connected Gmail account, called through the host's ``Engine``.

The engine owns the provider session, the sender-identity checks and the idempotent action ledger; this client names a small
allowlist of its routes (``/accounts/{account_id}/...``) and never exposes a provider method, URL or credential. A mutation is
posted at most once per request id by its caller: an uncertain outcome is recovered only by reading the engine's receipt.

``host`` is the ``google`` extension (see ``hooks.Gmail``): ``host.connections()`` are the public records of the connected
accounts, each with its ``account_id`` (none when Gmail is not connected). ``GmailClient(host).at(account_id)`` calls for that
account; a client that names none calls for the only one, and refuses to choose when several are connected. ``host.engine()`` is ``qorqut.mail_engine.client.Engine``. The engine is
asked for every call, so a restart or a new account is never held in this object. Errors are ``DomainError`` with fixed text:
they never carry an address, a subject, a body or anything the caller typed.
"""

from __future__ import annotations

import hashlib
import json as jsonlib
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

# One fixed refusal for every tool while Google is not connected. It names the tool that sets it up and nothing of the caller's.
NOT_CONNECTED = "Gmail is not connected. When the owner asks for it, set it up with google_setup (action status)."
RECONNECT = ("Google no longer accepts the saved access for Gmail. Ask the owner to reconnect it: "
             "run google_setup (action status) and follow what it returns.")
WHICH_ACCOUNT = ("Several Gmail accounts are connected: give account_id. google_gmail_capabilities_get without account_id lists "
                 "them.")
OTHER_ACCOUNT = "account_id is not a connected Gmail account"
MISSING = frozenset({"operation_not_found", "not_found"})
MAX_ATTACHMENT_CHUNK = 5 * 1024 * 1024
# The engine's own error names (what ``AccountMailService`` and the Gmail provider answer with) -> this extension's fixed codes.
# Every code starts with ``google_`` or is a host default: the host refuses two extensions that map the same code to a status.
ENGINE_ERRORS = {
    "account_sender_identity_denied": ("google_sender_identity_denied",
                                       "The sender identity is not an identity of the connected Gmail account", False),
    "account_identity_mismatch": ("google_account_mismatch", "The request names a different Gmail account than the engine's", False),
    "account_request_conflict": ("google_request_conflict", "This request id already holds a different request in the engine ledger", False),
    "account_draft_request_collision": ("google_request_conflict", "A draft for this request id already exists in the account", False),
    "invalid_account_action": ("validation_error", "The engine rejected the action as invalid", False),
    "invalid_account_request": ("validation_error", "The engine rejected the request as invalid", False),
    "request_too_large": ("validation_error", "The request is too large for the engine", False),
    "reconnect_required": ("google_reconnect_required", RECONNECT, False),
    "gmail_api_not_enabled": ("google_api_not_enabled",
                              "The Gmail API is not switched on in the owner's Google project; google_setup (action status) says how", False),
    "scope_missing": ("google_scope_missing", "The saved Google access does not allow this; the owner must reconnect it with google_setup", False),
    "not_found": ("not_found", "The Gmail item does not exist", False),
    "account_not_found": ("operation_unavailable", "The mail engine does not hold the Gmail account right now; try again in a moment", True),
    "not_supported": ("operation_unavailable", "Gmail does not support this action", False),
    "rate_limited": ("operation_unavailable", "Google is limiting requests right now; try again later", True),
    "unavailable": ("operation_unavailable", "Gmail is unavailable right now", True),
}


def action_digest(request_id: str, action: str, payload: dict) -> str:
    """Hash of the exact JSON object posted to the engine (the engine echoes the same digest in its receipt)."""
    value = {**payload, "request_id": request_id, "action": action}
    return hashlib.sha256(jsonlib.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def translate(error: DomainError) -> DomainError:
    """The engine's refusal as this extension's fixed one; a code it does not know passes through unchanged."""
    known = ENGINE_ERRORS.get(error.code)
    if known is None:
        return error
    code, message, retryable = known
    return DomainError(code, message, retryable=retryable)


class GmailClient:
    def __init__(self, host, account=None):
        self.host, self.account = host, account

    def at(self, account) -> "GmailClient":
        """The client of the account with this engine id."""
        return GmailClient(self.host, account)

    # -- the connections -------------------------------------------------------------------------------------------
    def connections(self) -> list:
        """The public records of the connected accounts, each with its engine ``account_id``."""
        return [item for item in self.host.connections()
                if isinstance(item, dict) and isinstance(item.get("account_id"), str) and item["account_id"]]

    def connection(self) -> dict | None:
        """The record of this client's account, or None when it is not connected; without a named account the only one's."""
        found = [item for item in self.connections() if self.account is None or item["account_id"] == self.account]
        if len(found) > 1:
            raise DomainError("validation_error", WHICH_ACCOUNT)
        return found[0] if found else None

    def account_id(self) -> str:
        connection = self.connection()
        if connection is None:
            if self.connections():
                raise DomainError("google_account_mismatch", OTHER_ACCOUNT)
            raise DomainError("operation_unavailable", NOT_CONNECTED)
        return connection["account_id"]

    # -- transport -------------------------------------------------------------------------------------------------
    def _route(self, path: str) -> str:
        return "/accounts/" + quote(self.account_id(), safe="") + (("/" + path.lstrip("/")) if path else "/metadata")

    def call(self, path, *, params=None, method="GET", json=None, missing=False, **wait):
        """One engine request for this client's account. ``missing`` turns the engine's not-found into ``None``."""
        route = self._route(path)
        try:
            result = self.host.engine().request(method, route, params=params, **({"json": json} if json is not None else {}), **wait)
        except DomainError as exc:
            if missing and exc.code in MISSING:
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

    def attachment(self, attachment_id, message_id, *, offset=0, limit=MAX_ATTACHMENT_CHUNK):
        """``{"content": bytes, "headers": {...}}``: the engine answers an attachment range with raw bytes and
        ``X-Attachment-Total`` / ``X-Attachment-Offset`` headers, which ``Engine.request(..., binary=True)`` hands back."""
        try:
            result = self.host.engine().request("GET", self._route("attachments/" + quote(attachment_id, safe="")),
                                                params={"message_id": message_id, "offset": offset, "limit": limit}, binary=True)
        except DomainError as exc:
            raise translate(exc) from None
        if not isinstance(result, dict) or not isinstance(result.get("content"), bytes) or not isinstance(result.get("headers"), dict):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    # -- the account action ledger ---------------------------------------------------------------------------------
    action_digest = staticmethod(action_digest)

    def mutation(self, request_id, action, payload):
        """Post one action. The caller never posts again after an uncertain result."""
        return self.call("actions", method="POST", json={**payload, "request_id": request_id, "action": action},
                         # The engine answers after Google has the files; large ones outlast the usual wait.
                         **({"timeout": 90} if payload.get("attachments") else {}))

    def receipt(self, request_id):
        return self.call("actions/" + quote(request_id, safe=""), missing=True)
