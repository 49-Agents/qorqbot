"""Google access tokens for the Gmail provider: refresh-token grant, cached, thread-safe.

The engine holds a Google app id, its secret and a lasting refresh key in memory only (Qorqbot hands them over). This module
trades the refresh key for short-lived access tokens at Google's token endpoint and keeps the current one until 60 seconds
before it expires. One refresh runs at a time; concurrent callers wait for it and share its result.

No error, repr or log line here ever carries the id, the secret, the refresh key, an access token or Google's own error text:
a failure is a ``ProviderError`` with a fixed code (and, for a refused refresh, Google's short error name such as
``invalid_grant``). Every assumption about Google's behaviour is marked ``# ASSUMED:``.
"""

from __future__ import annotations

import json
import re
import threading
import time

import httpx

from .fastmail import ProviderError

TOKEN_URL = "https://oauth2.googleapis.com/token"
# The one scope the engine needs for Gmail: read, label, draft, send; Google offers no permanent delete under it.
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
# ``https://mail.google.com/`` is the full-mailbox scope and includes everything gmail.modify allows.
GMAIL_SCOPES_ACCEPTED = frozenset({GMAIL_SCOPE, "https://mail.google.com/"})
EXPIRY_MARGIN_SECONDS = 60
DEFAULT_LIFETIME_SECONDS = 300
MAX_TOKEN_RESPONSE_BYTES = 64 * 1024
_ERROR_NAME = re.compile(r"^[A-Za-z_]{1,60}$")


class GoogleToken:
    """Access-token source for one Google key.

    ``client`` is the engine's own ``httpx.Client`` (tests inject a mock transport through it); ``clock`` is a monotonic
    seconds source and may be replaced after construction.
    """

    def __init__(self, client_id, client_secret, refresh_token, *, client, required_scopes=GMAIL_SCOPES_ACCEPTED,
                 clock=time.monotonic):
        if not all(isinstance(value, str) and value for value in (client_id, client_secret, refresh_token)):
            raise ProviderError("invalid_google_key", status=400)
        self._credentials = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token}
        self._client = client
        self._required = frozenset(required_scopes)
        self.clock = clock
        self._lock = threading.Lock()
        self._access = None
        self._expires_at = 0.0

    def __repr__(self):
        return "GoogleToken()"

    def token(self) -> str:
        """The current access token, refreshed when it has less than 60 seconds left."""
        with self._lock:
            if self._access is not None and self.clock() < self._expires_at - EXPIRY_MARGIN_SECONDS:
                return self._access
            self._access = None
            self._access, self._expires_at = self._refresh()
            return self._access

    def invalidate(self, token=None):
        """Forget the cached token (after Google answered 401 for it). A token another thread already replaced stays."""
        with self._lock:
            if token is None or self._access == token:
                self._access = None
                self._expires_at = 0.0

    def _refresh(self):
        try:
            response = self._client.post(TOKEN_URL, data={**self._credentials, "grant_type": "refresh_token"},
                headers={"Accept": "application/json"})
        except httpx.HTTPError:
            raise ProviderError("unavailable", status=503) from None
        status = response.status_code
        body = response.content if len(response.content) <= MAX_TOKEN_RESPONSE_BYTES else b""
        data = _json(body)
        if status != 200:
            error = data.get("error") if isinstance(data, dict) else None
            name = error if isinstance(error, str) and _ERROR_NAME.fullmatch(error) else None
            detail = {"type": name} if name else None
            if status == 429:
                retry = response.headers.get("Retry-After", "")
                raise ProviderError("rate_limited", status=429, retry_after=min(int(retry), 3600) if retry.isdigit() else None)
            if status >= 500:
                raise ProviderError("unavailable", status=503)
            # ASSUMED: any 4xx from the token endpoint for a refresh-token grant (invalid_grant after a revoked key, a password
            # change or six idle months; invalid_client for a deleted app; unauthorized_client; admin_policy_enforced) means
            # the key cannot be used again until the owner connects again.
            raise ProviderError("reconnect_required", status=401, detail=detail)
        access = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(access, str) or not access:
            raise ProviderError("invalid_google_token_response", status=502)
        scope = data.get("scope")
        # ASSUMED: a refresh response lists the granted scopes in ``scope`` (space separated). When it does and Gmail's scope
        # is missing (the owner unticked it on the consent screen), nothing Gmail can work: report it before any call.
        if isinstance(scope, str) and scope.strip() and not (self._required & set(scope.split())):
            raise ProviderError("scope_missing", status=403)
        lifetime = data.get("expires_in")
        # ASSUMED: ``expires_in`` is whole seconds (3599 in practice); a missing or odd value falls back to five minutes.
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
            lifetime = DEFAULT_LIFETIME_SECONDS
        return access, self.clock() + float(lifetime)


def _json(body):
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None
