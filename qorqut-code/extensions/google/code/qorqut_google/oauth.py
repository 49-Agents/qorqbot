import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from qorqut_operations.contracts import DomainError

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
SCOPES = ("https://www.googleapis.com/auth/gmail.modify", "https://www.googleapis.com/auth/calendar")
LOOPBACK = "127.0.0.1"
TIMEOUT = 30.0

REFUSALS = {"invalid_client": "Google did not accept the app id and secret. Check both and run connect again.",
    "invalid_grant": "Google did not accept the approval code. It may have expired or been used already; run connect again.",
    "redirect_uri_mismatch": "Google did not accept the return address. The app must be a Desktop app; run connect again.",
    "invalid_request": "Google did not accept the request. Run connect again.",
    "access_denied": "The permissions were not approved on the Google page. Run connect again and approve them all.",}
UNKNOWN = "Google did not accept the approval. Run connect again."
UNREACHABLE = "Google could not be reached. Try again in a moment."
NO_KEY = "Google did not give a lasting key. Run connect again and approve every permission on the Google page."
NO_SCOPE = "Not every permission was approved on the Google page. Run connect again and approve them all."
NO_ADDRESS = "Google did not say which account was connected. Run connect again."
BAD_ADDRESS = "That is not the address the browser ended on after Google's page. Give the whole address, unchanged."
WRONG_STATE = "That address does not belong to this set-up. Run connect again and use the address Google's page ends on."


def new_verifier() -> str:
    return secrets.token_urlsafe(64)


def challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def redirect_uri(port: int) -> str:
    return f"http://{LOOPBACK}:{port}"


def consent_url(client_id: str, port: int, state: str, verifier: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri(port), "response_type": "code", "scope": " ".join(SCOPES),
        "state": state, "code_challenge": challenge(verifier), "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent"})


def returned(query: str) -> dict:
    return {name: values[0] for name, values in parse_qs(query).items() if name in {"code", "state", "error"}}


def parse_return(address, port: int) -> dict:
    parts = host = found = None
    if isinstance(address, str):
        try:
            parts = urlsplit(address.strip())
            host, found = parts.hostname, parts.port
        except ValueError:
            parts = None
    if parts is None or parts.scheme != "http" or host not in {LOOPBACK, "localhost"} or found != port:
        raise DomainError("validation_error", BAD_ADDRESS)
    return returned(parts.query)


def json_field(response, name):
    try:
        return response.json().get(name)
    except (ValueError, AttributeError):
        return None


def _send(send, *args, **kwargs):
    try:
        return send(*args, **kwargs)
    except httpx.HTTPError:
        raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None


def exchange(client, *, client_id, client_secret, code, verifier, port) -> dict:
    response = _send(client.post, TOKEN_URL, data={
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier, "client_id": client_id,
        "client_secret": client_secret, "redirect_uri": redirect_uri(port)})
    if response.status_code != 200:
        word = json_field(response, "error")
        raise DomainError("operation_failed", REFUSALS.get(word, UNKNOWN) if isinstance(word, str) else UNKNOWN)
    try:
        body = response.json()
    except ValueError:
        raise DomainError("operation_failed", UNKNOWN) from None
    if not isinstance(body, dict):
        raise DomainError("operation_failed", UNKNOWN)
    refresh, access, granted = body.get("refresh_token"), body.get("access_token"), body.get("scope")
    if not all(isinstance(key, str) and key for key in (refresh, access)):
        raise DomainError("operation_failed", NO_KEY)
    if not isinstance(granted, str) or not set(SCOPES) <= set(granted.split()):
        raise DomainError("operation_failed", NO_SCOPE)
    return {"refresh_token": refresh, "access_token": access, "scopes": list(SCOPES)}


def profile_address(client, access_token) -> str:
    response = _send(client.get, PROFILE_URL, headers={"Authorization": "Bearer " + access_token})
    address = json_field(response, "emailAddress") if response.status_code == 200 else None
    if not isinstance(address, str) or "@" not in address:
        raise DomainError("operation_failed", NO_ADDRESS)
    return address.strip().lower()


def revoke(client, token) -> bool:
    try:
        return _send(client.post, REVOKE_URL, data={"token": token}).status_code == 200
    except DomainError:
        return False


def http_client(transport=None) -> httpx.Client:
    return httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=False)
