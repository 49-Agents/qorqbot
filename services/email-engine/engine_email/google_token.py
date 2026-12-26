import re
import threading
import time

import httpx

from .fastmail import ProviderError, json_object, retry_seconds

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
GMAIL_SCOPES_ACCEPTED = frozenset({GMAIL_SCOPE, "https://mail.google.com/"})


class GoogleToken:
    def __init__(self, client_id, client_secret, refresh_token, *, client, required_scopes=GMAIL_SCOPES_ACCEPTED,
            clock=time.monotonic):
        """clock counts seconds."""
        self._form = {"client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token,
            "grant_type": "refresh_token"}
        if not all(isinstance(value, str) and value for value in self._form.values()):
            raise ProviderError("invalid_google_key", status=400)
        self._client, self._scopes, self.clock = client, frozenset(required_scopes), clock
        self._lock = threading.Lock()
        self._access, self._expires_at = None, 0.0

    def __repr__(self):
        return "GoogleToken()"

    def token(self) -> str:
        with self._lock:  # Callers that arrive during a refresh wait for it and share its token.
            if self._access is None or self.clock() >= self._expires_at - 60:
                self._access = None
                self._access, self._expires_at = self._refresh()
            return self._access

    def invalidate(self, token=None):
        """Forgets the cached token; one that already replaced the given token stays."""
        with self._lock:
            if token is None or token == self._access:
                self._access = None

    def _refresh(self):
        try:
            response = self._client.post(TOKEN_URL, data=self._form, headers={"Accept": "application/json"})
        except httpx.HTTPError:
            raise ProviderError("unavailable", status=503) from None
        status = response.status_code
        data = json_object(response.content) if len(response.content) <= 64 * 1024 else None
        data = data or {}
        if status == 429:
            raise ProviderError("rate_limited", status=429, retry_after=retry_seconds(response))
        if status >= 500:
            raise ProviderError("unavailable", status=503)
        if status != 200:
            # Google refuses a refresh for good: only a new consent of the owner helps.
            name = data.get("error")
            known = isinstance(name, str) and re.fullmatch("[A-Za-z_]{1,60}", name)
            raise ProviderError("reconnect_required", status=401, detail={"type": name} if known else None)
        access, scope, lifetime = data.get("access_token"), data.get("scope"), data.get("expires_in")
        if not isinstance(access, str) or not access:
            raise ProviderError("invalid_google_token_response", status=502)
        if isinstance(scope, str) and scope.strip() and not self._scopes & set(scope.split()):
            raise ProviderError("scope_missing", status=403)
        if type(lifetime) not in {int, float} or lifetime <= 0:
            lifetime = 300
        return access, self.clock() + float(lifetime)
