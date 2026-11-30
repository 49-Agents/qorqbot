"""The Fastmail extension's mail arrival source: new inbox mail recorded by the email engine this extension is configured for.

The host's note writer (``qorqut.mail_engine.arrivals``) asks every source for mail that arrived after its own cursor. This one
asks ``GET /arrivals`` on the engine named in the extension's configuration, with the same administration token as every other
call to that engine, and passes the engine's page on unchanged. An engine built before arrivals existed answers 404 there: that
is "not supported", not an error. Nothing is raised, nothing is reported, and the engine is asked again no more than once an
hour (``latest`` None tells the writer to keep its cursor). Nothing is contacted until ``arrivals`` is called."""

from __future__ import annotations

import json
import time

import httpx

from qorqut_operations.contracts import DomainError

NAME = "fastmail_engine"
RETRY_UNSUPPORTED_SECONDS = 3600
MAX_PAGE_BYTES = 8 * 1024 * 1024


class ArrivalSource:
    """``ArrivalSource(client, *, clock=time.monotonic)``: ``client`` is a callable returning the extension's ``EngineClient``."""

    name = NAME

    def __init__(self, client, *, clock=time.monotonic):
        self.client, self.clock = client, clock
        self.unsupported_until = None

    def arrivals(self, after, limit) -> dict:
        now = self.clock()
        if self.unsupported_until is not None and now < self.unsupported_until:
            return {"items": [], "latest": None}
        engine = self.client()
        try:
            with engine._open() as http:
                with http.stream("GET", "/arrivals", params={"after": int(after), "limit": int(limit)}) as response:
                    status = response.status_code
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_PAGE_BYTES:
                            raise DomainError("external_result_invalid", "The Fastmail engine arrivals page is too large")
        except httpx.HTTPError:
            raise DomainError("operation_unavailable", "The Fastmail engine did not respond", retryable=True) from None
        if status == 404:
            self.unsupported_until = now + RETRY_UNSUPPORTED_SECONDS
            return {"items": [], "latest": None}
        if status in {401, 403}:
            raise DomainError("external_auth_failed", "The Fastmail engine connection requires owner attention")
        if status != 200:
            raise DomainError("operation_unavailable", "The Fastmail engine is unavailable", retryable=True)
        self.unsupported_until = None
        try:
            data = json.loads(bytes(body))
        except (ValueError, UnicodeError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) or type(data.get("latest")) is not int:
            raise DomainError("external_result_invalid", "The Fastmail engine returned an invalid arrivals page")
        return {"items": data["items"], "latest": data["latest"]}
