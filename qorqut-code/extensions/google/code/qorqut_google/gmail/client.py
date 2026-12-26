import hashlib
import json as jsonlib
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

NOT_CONNECTED = "Gmail is not connected. When the owner asks for it, set it up with google_setup (action status)."
RECONNECT = "Google no longer accepts the saved access for Gmail. Ask the owner to reconnect it: run google_setup (action status) and follow what it returns."
WHICH_ACCOUNT = "Several Gmail accounts are connected: give account_id. google_gmail_capabilities_get without account_id lists them."
OTHER_ACCOUNT = "account_id is not a connected Gmail account"
MISSING = frozenset({"operation_not_found", "not_found"})
MAX_ATTACHMENT_CHUNK = 5 * 1024 * 1024
# engine error code -> (our code, message, retryable); no code may collide with another extension's
ENGINE_ERRORS = {
    "account_sender_identity_denied": ("google_sender_identity_denied", "The sender identity is not an identity of the connected Gmail account", False),
    "account_identity_mismatch": ("google_account_mismatch", "The request names a different Gmail account than the engine's", False),
    "account_request_conflict": ("google_request_conflict", "This request id already holds a different request in the engine ledger", False),
    "account_draft_request_collision": ("google_request_conflict", "A draft for this request id already exists in the account", False),
    "invalid_account_action": ("validation_error", "The engine rejected the action as invalid", False),
    "invalid_account_request": ("validation_error", "The engine rejected the request as invalid", False),
    "request_too_large": ("validation_error", "The request is too large for the engine", False),
    "reconnect_required": ("google_reconnect_required", RECONNECT, False),
    "gmail_api_not_enabled": ("google_api_not_enabled", "The Gmail API is not switched on in the owner's Google project; google_setup (action status) says how", False),
    "scope_missing": ("google_scope_missing", "The saved Google access does not allow this; the owner must reconnect it with google_setup", False),
    "not_found": ("not_found", "The Gmail item does not exist", False),
    "account_not_found": ("operation_unavailable", "The mail engine does not hold the Gmail account right now; try again in a moment", True),
    "not_supported": ("operation_unavailable", "Gmail does not support this action", False),
    "rate_limited": ("operation_unavailable", "Google is limiting requests right now; try again later", True),
    "unavailable": ("operation_unavailable", "Gmail is unavailable right now", True),}


def action_digest(request_id: str, action: str, payload: dict) -> str:
    value = {**payload, "request_id": request_id, "action": action}
    return hashlib.sha256(jsonlib.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _path(kind, identity):
    return kind + "/" + quote(identity, safe="")


class GmailClient:
    def __init__(self, host, account=None):
        self.host, self.account = host, account

    def at(self, account) -> "GmailClient":
        return GmailClient(self.host, account)

    def connections(self) -> list:
        return [item for item in self.host.connections()
                if isinstance(item, dict) and isinstance(item.get("account_id"), str) and item["account_id"]]

    def connection(self) -> dict | None:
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

    def _route(self, path):
        return "/accounts/" + quote(self.account_id(), safe="") + (("/" + path.lstrip("/")) if path else "/metadata")

    def _request(self, send, missing=False):
        try:
            result = send()
        except DomainError as error:
            if missing and error.code in MISSING:
                return None
            if known := ENGINE_ERRORS.get(error.code):
                raise DomainError(known[0], known[1], retryable=known[2]) from None
            raise error from None
        if not isinstance(result, dict):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    def call(self, path, *, params=None, method="GET", json=None, missing=False, **wait):
        route, body = self._route(path), {} if json is None else {"json": json}
        return self._request(lambda: self.host.engine().request(method, route, params=params, **body, **wait), missing)

    def capabilities(self):
        return self.call("")

    def folders(self):
        return self.call("folders")

    def identities(self):
        return self.call("identities")

    def search(self, query):
        return self.call("messages", params=query)

    def message(self, identity):
        result = self.call(_path("messages", identity), missing=True)
        if result is None:
            raise DomainError("not_found", "The provider message no longer exists")
        return result

    def envelope(self, identity):
        result = self.call(_path("messages", identity), params={"body": "false"}, missing=True)
        return None if result is None else result["message"]

    def thread(self, identity, *, position=None, limit=None):
        params = {key: value for key, value in (("position", position), ("limit", limit)) if value is not None}
        return self.call(_path("threads", identity), params=params or None)

    def attachment(self, attachment_id, message_id, *, offset=0, limit=MAX_ATTACHMENT_CHUNK):
        # The engine answers a range with raw bytes and X-Attachment-Total/-Offset headers.
        # The route stays an argument of the call: engine() is asked, and may refuse, before the account is resolved.
        result = self._request(lambda: self.host.engine().request(
            "GET", self._route(_path("attachments", attachment_id)),
            params={"message_id": message_id, "offset": offset, "limit": limit}, binary=True))
        if not isinstance(result.get("content"), bytes) or not isinstance(result.get("headers"), dict):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    action_digest = staticmethod(action_digest)

    def mutation(self, request_id, action, payload):
        # The engine answers only after Google has the files.
        wait = {"timeout": 90} if payload.get("attachments") else {}
        return self.call("actions", method="POST", json={**payload, "request_id": request_id, "action": action}, **wait)

    def receipt(self, request_id):
        return self.call(_path("actions", request_id), missing=True)
