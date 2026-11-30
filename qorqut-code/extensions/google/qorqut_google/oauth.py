"""Google's OAuth for an installed app: the consent address, the code exchange, the address behind the key, the revoke.

Only ``httpx`` talks to Google, through a transport the caller may replace (tests use ``httpx.MockTransport``). The calls
are made one at a time and never retried. No error here carries a value Google or the owner sent: a Google answer is read
for its short ``error`` word only, and that word is mapped to a fixed sentence, so the one-time code, the app secret, the
refresh key and the address never reach an error, a result or a log line.

Everything marked ``# ASSUMED:`` is what Google's public documentation says and was not run against Google.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from qorqut_operations.contracts import DomainError

# ASSUMED: Google's OAuth 2.0 endpoints for installed apps (the authorization page, the token endpoint, the revoke endpoint).
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
# ASSUMED: the Gmail API's profile call answers ``{"emailAddress": ...}`` for the signed-in account.
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
# Drive is NOT asked for now (DESIGN.md, Lane D 4).
SCOPES = ("https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar")
LOOPBACK = "127.0.0.1"
TIMEOUT = 30.0

# The words Google's token endpoint puts in ``error`` mapped to fixed sentences; any other word reads as the last entry.
REFUSALS = {
    "invalid_client": "Google did not accept the app id and secret. Check both and run connect again.",
    "invalid_grant": "Google did not accept the approval code. It may have expired or been used already; run connect again.",
    "redirect_uri_mismatch": "Google did not accept the return address. The app must be a Desktop app; run connect again.",
    "invalid_request": "Google did not accept the request. Run connect again.",
    "access_denied": "The permissions were not approved on the Google page. Run connect again and approve them all.",
}
UNKNOWN = "Google did not accept the approval. Run connect again."
UNREACHABLE = "Google could not be reached. Try again in a moment."
NO_KEY = "Google did not give a lasting key. Run connect again and approve every permission on the Google page."
NO_SCOPE = "Not every permission was approved on the Google page. Run connect again and approve them all."
NO_ADDRESS = "Google did not say which account was connected. Run connect again."
BAD_ADDRESS = "That is not the address the browser ended on after Google's page. Give the whole address, unchanged."
WRONG_STATE = "That address does not belong to this set-up. Run connect again and use the address Google's page ends on."


def new_verifier() -> str:
    """A PKCE verifier: 86 URL-safe characters (RFC 7636 asks for 43 to 128)."""
    return secrets.token_urlsafe(64)


def challenge(verifier: str) -> str:
    """The PKCE S256 challenge of ``verifier``: unpadded base64url of its SHA-256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def redirect_uri(port: int) -> str:
    # ASSUMED: a Desktop client accepts the loopback address with any port as its return address.
    return f"http://{LOOPBACK}:{port}"


def consent_url(client_id: str, port: int, state: str, verifier: str) -> str:
    """Google's consent page for this app: offline access (a lasting key) and a forced consent screen, so a key is given
    every time, with the PKCE challenge and the ``state`` this set-up checks on return."""
    query = urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri(port), "response_type": "code", "scope": " ".join(SCOPES),
        "state": state, "code_challenge": challenge(verifier), "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent"})
    return f"{AUTH_URL}?{query}"


def parse_return(address, port: int) -> dict:
    """The query of the address the owner's browser ended on after Google's page: ``{"code"?, "state"?, "error"?}``.

    The address must be the loopback address of this set-up's own port (``127.0.0.1`` or ``localhost``, plain ``http``);
    anything else is refused with a fixed sentence that does not repeat it (the address holds the one-time code)."""
    try:
        parts = urlsplit(address.strip()) if isinstance(address, str) else None
        host, found = (parts.hostname, parts.port) if parts is not None else (None, None)
    except ValueError:
        parts = host = found = None
    if parts is None or parts.scheme != "http" or host not in {LOOPBACK, "localhost"} or found != port:
        raise DomainError("validation_error", BAD_ADDRESS)
    query = parse_qs(parts.query, keep_blank_values=False)
    return {name: values[0] for name, values in query.items() if name in {"code", "state", "error"} and values and values[0]}


def _refusal(response) -> DomainError:
    """Read only Google's short ``error`` word; never the description, never the body."""
    try:
        word = response.json().get("error")
    except (ValueError, AttributeError):
        word = None
    return DomainError("operation_failed", REFUSALS.get(word, UNKNOWN) if isinstance(word, str) else UNKNOWN)


def _post(client, url, data):
    try:
        return client.post(url, data=data)
    except httpx.HTTPError:
        raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None


def exchange(client, *, client_id, client_secret, code, verifier, port) -> dict:
    """Trade the one-time ``code`` for the lasting key: ``{"refresh_token", "access_token", "scopes": [...]}``.

    Fails, saving nothing, when Google refuses, when no lasting key comes back, or when either of the two scopes of
    ``SCOPES`` was not granted."""
    response = _post(client, TOKEN_URL, {
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier, "client_id": client_id,
        "client_secret": client_secret, "redirect_uri": redirect_uri(port)})
    if response.status_code != 200:
        raise _refusal(response)
    try:
        body = response.json()
    except ValueError:
        raise DomainError("operation_failed", UNKNOWN) from None
    if not isinstance(body, dict):
        raise DomainError("operation_failed", UNKNOWN)
    refresh, access = body.get("refresh_token"), body.get("access_token")
    if not isinstance(refresh, str) or not refresh or not isinstance(access, str) or not access:
        raise DomainError("operation_failed", NO_KEY)
    # ASSUMED: ``scope`` in the token answer is the space-separated list of scopes the owner approved.
    granted = body.get("scope")
    granted = granted.split() if isinstance(granted, str) else []
    if not set(SCOPES) <= set(granted):
        raise DomainError("operation_failed", NO_SCOPE)
    return {"refresh_token": refresh, "access_token": access, "scopes": [scope for scope in SCOPES]}


def profile_address(client, access_token) -> str:
    """The Gmail address the key belongs to, from the signed-in account's Gmail profile."""
    try:
        response = client.get(PROFILE_URL, headers={"Authorization": "Bearer " + access_token})
    except httpx.HTTPError:
        raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None
    if response.status_code != 200:
        raise DomainError("operation_failed", NO_ADDRESS)
    try:
        address = response.json().get("emailAddress")
    except (ValueError, AttributeError):
        address = None
    if not isinstance(address, str) or "@" not in address or not address.strip():
        raise DomainError("operation_failed", NO_ADDRESS)
    return address.strip().lower()


def revoke(client, token) -> bool:
    """Tell Google to forget the key. Best effort: whether Google answered 200, never an error, never a value."""
    try:
        return _post(client, REVOKE_URL, {"token": token}).status_code == 200
    except DomainError:
        return False


def http_client(transport=None) -> httpx.Client:
    """The one client for a call or two: no redirects followed, a bounded time, nothing remembered."""
    return httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False)
