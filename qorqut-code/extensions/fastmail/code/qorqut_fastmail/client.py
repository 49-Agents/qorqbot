import hashlib
import json
from urllib.parse import quote

from qorqut_operations.contracts import DomainError

NOT_CONNECTED = "Fastmail is not connected. When the owner asks for it, set it up with extensions_setup (give the Fastmail API token)."
NOT_FOUND = frozenset({"not_found", "operation_not_found", "account_message_not_found", "account_thread_not_found",
                       "account_attachment_not_found", "account_folder_not_found"})
MAX_ATTACHMENT_CHUNK = 5 * 1024 * 1024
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


def action_digest(request_id, action, payload):
    """Must equal the digest the engine echoes in its receipt."""
    value = {**payload, "request_id": request_id, "action": action}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def engine_invalid(what):
    return DomainError("external_result_invalid", "The Fastmail engine returned " + what)


def translate(error):
    if known := ENGINE_ERRORS.get(error.code):
        return DomainError(known[0], known[1], retryable=known[2])
    if error.code in NOT_FOUND:
        return DomainError("not_found", "The Fastmail item does not exist")
    if error.retryable or error.code == "operation_unavailable":
        return DomainError("operation_unavailable", "The Fastmail account is unavailable right now", retryable=True)
    if error.code in {"external_result_invalid", "invalid_request"}:
        return error
    return DomainError("validation_error", "The mail engine rejected the request")


class FastmailClient:
    action_digest = staticmethod(action_digest)

    def __init__(self, host):
        self.host = host

    def connection(self):
        found = self.host.connection()
        if (isinstance(found, dict) and isinstance(found.get("account_id"), str) and found["account_id"]
                and isinstance(found.get("jmap_account_id"), str)):
            return found
        return None

    def account_id(self):
        if (found := self.connection()) is None:
            raise DomainError("operation_unavailable", NOT_CONNECTED)
        return found["account_id"]

    def engine_account(self, named):
        """Old plans and jobs name the account by its JMAP id; that means the connected account."""
        found = self.connection()
        return found["account_id"] if found is not None and named == found["jmap_account_id"] else named

    def _send(self, method, path, valid, missing=False, **options):
        route = "/accounts/" + quote(self.account_id(), safe="") + ("/" + path.lstrip("/") if path else "/metadata")
        try:
            result = self.host.engine().request(method, route, **options)
        except DomainError as exc:
            if missing and exc.code in NOT_FOUND:
                return None
            raise translate(exc) from None
        if not valid(result):
            raise DomainError("external_result_invalid", "The email engine returned an invalid result")
        return result

    def call(self, path, *, params=None, method="GET", json=None, missing=False, **wait):
        if json is not None:
            wait["json"] = json
        return self._send(method, path, lambda result: isinstance(result, dict), missing, params=params, **wait)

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
        result = self.call("messages/" + quote(identity, safe=""), params={"body": "false"}, missing=True)
        return None if result is None else result["message"]

    def thread(self, identity, *, position=None, limit=None):
        params = {key: value for key, value in (("position", position), ("limit", limit)) if value is not None}
        return self.call("threads/" + quote(identity, safe=""), params=params or None)

    def attachment(self, blob_id, message_id, *, offset=0, limit=MAX_ATTACHMENT_CHUNK):
        """{"content": bytes, "headers": dict}; headers carry X-Attachment-Total and X-Attachment-Offset."""
        return self._send("GET", "attachments/" + quote(blob_id, safe=""),
                          lambda result: (isinstance(result, dict) and isinstance(result.get("content"), bytes)
                                          and isinstance(result.get("headers"), dict)),
                          params={"message_id": message_id, "offset": offset, "limit": limit}, binary=True)

    def mutation(self, request_id, action, payload):
        # Posting files outlasts the usual wait.
        return self.call("actions", method="POST", json={**payload, "request_id": request_id, "action": action},
                         **({"timeout": 90} if payload.get("attachments") else {}))

    def receipt(self, request_id):
        return self.call("actions/" + quote(request_id, safe=""), missing=True)
