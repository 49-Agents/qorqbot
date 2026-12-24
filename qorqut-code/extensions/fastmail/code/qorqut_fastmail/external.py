"""Paper's managed sender routes on an email engine that runs on its own.

Fastmail's mail tools only ever talk to the built-in email engine. Paper's explicit optional sender route is different: it asks
an engine that was set up with integration clients and managed routes, which only an engine an operator runs on its own has.
That engine is named by one optional private file of this extension, ``external-engine.json`` in its private folder::

    {"engine_url": "http://127.0.0.1:8787", "admin_token_file": "/absolute/private/engine-admin-token"}

The carry-over of an installation made before Fastmail came under the extension contract writes it from the old selection entry;
nothing else writes or reads it. ``engine_url`` must name an explicit loopback or Tailscale IP origin, and ``admin_token_file`` is
an absolute private file (mode 0600) holding the engine's administration token. The file is read when ``route_client()`` is asked
for, the token only when a request needs it, and neither is ever logged or put into an error. Without the file there is no
route client and Paper's route worker stays inert."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from qorqut_operations.contracts import DomainError

from qorqut.private_files import read_private_file

FILE = "external-engine.json"
KEYS = frozenset({"engine_url", "admin_token_file"})
MIN_TOKEN = 32
ROUTE_FIELDS = frozenset({"route_id", "revision", "generation", "client_id", "project_id", "mailbox_ref", "purpose",
                          "sender_ref", "active", "state", "ready", "blocker"})


def engine_url(value) -> str:
    """The engine URL: an http(s) origin with an explicit loopback or Tailscale IP, no credentials, path, query or fragment."""
    parsed = urlsplit(value) if isinstance(value, str) else None
    try:
        ip = ipaddress.ip_address(parsed.hostname) if parsed is not None and parsed.hostname else None
    except ValueError:
        ip = None
    if (parsed is None or ip is None or parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
            or not (ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10"))):
        raise DomainError("invalid_installation", "The external email engine needs an explicit loopback or Tailscale IP origin")
    return value.rstrip("/")


@dataclass(frozen=True)
class ExternalEngine:
    engine_url: str
    admin_token_file: Path

    def admin_token(self) -> str:
        """The engine administration token, read now from its private file (a symlink or a group/world-readable file is refused)."""
        try:
            raw = read_private_file(self.admin_token_file, max_bytes=4097, directory_check=False)
            token = raw.decode("ascii", "replace").strip()
        except DomainError:
            raise DomainError("operation_unavailable", "The external email engine token file is unavailable") from None
        if len(token) < MIN_TOKEN or not token.isascii() or len(token) > 4096:
            raise DomainError("operation_unavailable", "The external email engine token is invalid")
        return token


def parse(value) -> ExternalEngine:
    """The engine a record names, or ``DomainError``: exactly the two keys, a valid origin and an absolute token file path."""
    if not isinstance(value, dict) or set(value) != KEYS:
        raise DomainError("invalid_installation", "The external email engine record needs exactly engine_url and admin_token_file")
    token = value["admin_token_file"]
    if not isinstance(token, str) or not Path(token).is_absolute() or "\0" in token or ".." in Path(token).parts:
        raise DomainError("invalid_installation", "The external email engine token file must be an absolute file path")
    return ExternalEngine(engine_url(value["engine_url"]), Path(token))


def load(folder) -> ExternalEngine | None:
    """The engine ``external-engine.json`` of Fastmail's private folder names, or None when there is no such file or it is not a
    valid record (Paper's route worker then stays inert)."""
    try:
        data = folder.read(FILE)
        return parse(json.loads(data)) if data is not None else None
    except (DomainError, ValueError):
        return None


def route_view(data) -> bool:
    return (isinstance(data, dict) and ROUTE_FIELDS <= set(data) and type(data["generation"]) is int
            and type(data["revision"]) is int and type(data["active"]) is bool and type(data["ready"]) is bool
            and data["state"] in {"provisioning", "ready", "uncertain", "failed", "disabled"})


class RouteClient:
    """Paper's managed integration sender routes of the external engine, with its administration token."""

    def __init__(self, config: ExternalEngine, *, client_factory=httpx.Client, token: str | None = None):
        self.config, self.client_factory, self._token = config, client_factory, token

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = self.config.admin_token()
        if len(self._token) < MIN_TOKEN:
            raise DomainError("operation_unavailable", "The external email engine token is invalid")
        return self._token

    def _open(self):
        return self.client_factory(base_url=self.config.engine_url, headers={"Authorization": "Bearer " + self.token},
                                   timeout=30, follow_redirects=False, trust_env=False)

    def route_change(self, action, body):
        """Ensure or deactivate one managed integration route of the engine; its refusals keep their own code."""
        if action not in {"ensure", "deactivate"}:
            raise DomainError("operation_unavailable", "Managed integration routes are not configured")
        try:
            with self._open() as client:
                response = client.post("/integrations/routes/" + action, json=body)
        except httpx.HTTPError:
            raise DomainError("email_unavailable", "The Fastmail engine did not respond", retryable=True) from None
        try:
            data = response.json() if len(response.content) <= 65536 else None
        except ValueError:
            data = None
        if response.status_code in {401, 403}:
            raise DomainError("external_auth_failed", "The Fastmail engine connection requires owner attention")
        if response.status_code in {400, 404, 409}:
            code = data.get("error") if isinstance(data, dict) else None
            raise DomainError(code if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 64
                              else "route_rejected", "The Fastmail engine refused the route change")
        if response.status_code != 200 or not route_view(data):
            raise DomainError("email_unavailable", "The Fastmail engine route change is unconfirmed", retryable=True)
        return data

    def routes(self, client_id):
        try:
            with self._open() as client:
                response = client.get("/integrations/routes", params={"client_id": client_id})
        except httpx.HTTPError:
            raise DomainError("email_unavailable", "The Fastmail engine did not respond", retryable=True) from None
        if response.status_code in {401, 403}:
            raise DomainError("external_auth_failed", "The Fastmail engine connection requires owner attention")
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code != 200 or not isinstance(data, dict) or not isinstance(data.get("routes"), list) \
                or not all(route_view(item) for item in data["routes"]):
            raise DomainError("external_result_invalid", "The Fastmail engine returned an invalid route listing")
        return data["routes"]
