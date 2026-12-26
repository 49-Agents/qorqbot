from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from qorqut_operations.contracts import DomainError

from qorqut.private_files import read_private_file

from .client import engine_invalid

FILE = "external-engine.json"
KEYS = frozenset({"engine_url", "admin_token_file"})
MIN_TOKEN = 32
ROUTE_FIELDS = frozenset({"route_id", "revision", "generation", "client_id", "project_id", "mailbox_ref", "purpose",
                          "sender_ref", "active", "state", "ready", "blocker"})


def _bad_token():
    return DomainError("operation_unavailable", "The external email engine token is invalid")


def engine_url(value):
    parsed = urlsplit(value) if isinstance(value, str) else None
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except (AttributeError, ValueError):
        ip = None
    if (ip is None or parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
            or not (ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10"))):
        raise DomainError("invalid_installation", "The external email engine needs an explicit loopback or Tailscale IP origin")
    return value.rstrip("/")


@dataclass(frozen=True)
class ExternalEngine:
    engine_url: str
    admin_token_file: Path

    def admin_token(self):
        try:
            raw = read_private_file(self.admin_token_file, max_bytes=4097, directory_check=False)
        except DomainError:
            raise DomainError("operation_unavailable", "The external email engine token file is unavailable") from None
        token = raw.decode("ascii", "replace").strip()
        if len(token) < MIN_TOKEN or not token.isascii() or len(token) > 4096:
            raise _bad_token()
        return token


def parse(value):
    if not isinstance(value, dict) or set(value) != KEYS:
        raise DomainError("invalid_installation", "The external email engine record needs exactly engine_url and admin_token_file")
    token = value["admin_token_file"]
    if not isinstance(token, str) or not Path(token).is_absolute() or "\0" in token or ".." in Path(token).parts:
        raise DomainError("invalid_installation", "The external email engine token file must be an absolute file path")
    return ExternalEngine(engine_url(value["engine_url"]), Path(token))


def load(folder):
    try:
        data = folder.read(FILE)
        return None if data is None else parse(json.loads(data))
    except (DomainError, ValueError):
        return None


def route_view(data):
    return (isinstance(data, dict) and ROUTE_FIELDS <= set(data) and type(data["generation"]) is int
            and type(data["revision"]) is int and type(data["active"]) is bool and type(data["ready"]) is bool
            and data["state"] in {"provisioning", "ready", "uncertain", "failed", "disabled"})


def _json(response):
    try:
        return response.json()
    except ValueError:
        return None


class RouteClient:
    def __init__(self, config, *, client_factory=httpx.Client, token=None):
        self.config, self.client_factory, self._token = config, client_factory, token

    @property
    def token(self):
        if self._token is None:
            self._token = self.config.admin_token()
        if len(self._token) < MIN_TOKEN:
            raise _bad_token()
        return self._token

    def _send(self, request):
        try:
            with self.client_factory(base_url=self.config.engine_url, headers={"Authorization": "Bearer " + self.token},
                                     timeout=30, follow_redirects=False, trust_env=False) as client:
                response = request(client)
        except httpx.HTTPError:
            raise DomainError("email_unavailable", "The Fastmail engine did not respond", retryable=True) from None
        if response.status_code in {401, 403}:
            raise DomainError("external_auth_failed", "The Fastmail engine connection requires owner attention")
        return response

    def route_change(self, action, body):
        if action not in {"ensure", "deactivate"}:
            raise DomainError("operation_unavailable", "Managed integration routes are not configured")
        response = self._send(lambda client: client.post("/integrations/routes/" + action, json=body))
        data = _json(response) if len(response.content) <= 65536 else None
        if response.status_code in {400, 404, 409}:
            code = data.get("error") if isinstance(data, dict) else None
            raise DomainError(code if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 64
                              else "route_rejected", "The Fastmail engine refused the route change")
        if response.status_code != 200 or not route_view(data):
            raise DomainError("email_unavailable", "The Fastmail engine route change is unconfirmed", retryable=True)
        return data

    def routes(self, client_id):
        response = self._send(lambda client: client.get("/integrations/routes", params={"client_id": client_id}))
        data = _json(response)
        if (response.status_code != 200 or not isinstance(data, dict) or not isinstance(data.get("routes"), list)
                or not all(map(route_view, data["routes"]))):
            raise engine_invalid("an invalid route listing")
        return data["routes"]
