from __future__ import annotations

import hashlib
import ipaddress
import json as jsonlib
import re
from urllib.parse import urlsplit

import httpx

from qorqut_operations.contracts import DomainError

from . import files

ENDPOINT_FILE = "endpoint.json"
MAX_RESULT_BYTES = 25 * 1024 * 1024
ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
JMAP_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
ENGINE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
MIN_TOKEN = 32


def engine_directory(paths):
    return paths.instance_root.joinpath("private", "extensions", "mail")


def account_id_for(address) -> str:
    return "g" + hashlib.sha256(str(address).strip().lower().encode()).hexdigest()[:16]


def _unavailable(message="The mail engine is not running"):
    return DomainError("operation_unavailable", message, retryable=True)


def _invalid_result(message="The mail engine returned an invalid result"):
    return DomainError("external_result_invalid", message)


def _loopback(url):
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        return False
    return bool(address.is_loopback and parts.scheme == "http" and parts.port and parts.path in {"", "/"}
                and not (parts.username or parts.password or parts.query or parts.fragment))


def _account_id(value):
    if not isinstance(value, str) or not ACCOUNT_ID.fullmatch(value):
        raise DomainError("validation_error", "The mail account id is not valid")
    return value


def _account(record):
    fastmail = isinstance(record, dict) and record.get("kind") == "fastmail"
    fields = ("account_id", "api_token") if fastmail else ("address", "client_id", "client_secret", "refresh_token")
    if not (isinstance(record, dict) and (fastmail or record.get("kind", "gmail") == "gmail")
            and all(isinstance(record.get(name), str) and record[name].strip() for name in fields)):
        raise DomainError("validation_error",
                          "A Fastmail account needs an account id and an API token" if fastmail else
                          "A Gmail account needs an address, a client id, a client secret and a refresh key")
    account_id = _account_id(record["account_id"] if fastmail
                             else record.get("account_id") or account_id_for(record["address"]))
    body = {"kind": "fastmail" if fastmail else "gmail", **{name: record[name] for name in fields}}
    if fastmail and (jmap := record.get("jmap_account_id")) is not None:
        if not (isinstance(jmap, str) and JMAP_ACCOUNT_ID.fullmatch(jmap)):
            raise DomainError("validation_error", "The Fastmail account id is not valid")
        body["jmap_account_id"] = jmap
    return account_id, body


def _refusal(response):
    try:
        data = jsonlib.loads(response.read()[:65536] or b"null")
    except (ValueError, UnicodeError, httpx.HTTPError):
        data = None
    code = data.get("error") if isinstance(data, dict) else None
    status = response.status_code
    if status == 401:  # the engine restarted since the endpoint file was read
        return _unavailable("The mail engine restarted; try again in a moment")
    if status == 404 and code in (None, "not_found"):
        return DomainError("not_found", "The mail engine has no such thing")
    if not (isinstance(code, str) and ENGINE_CODE.fullmatch(code)):
        code = "rate_limited" if status == 429 else "operation_unavailable" if status >= 500 else "validation_error"
    return DomainError(code, "The mail engine refused the request", retryable=status == 429 or status >= 500)


class Engine:
    """Reads the endpoint file on every call, so an engine restart never leaves a stale address or token."""

    def __init__(self, paths, *, transport=None):
        self.paths, self.transport = paths, transport

    def endpoint(self) -> dict:
        try:
            raw = files.read_private(engine_directory(self.paths) / ENDPOINT_FILE, max_bytes=4096)
            data = jsonlib.loads(raw) if raw else None
        except (DomainError, ValueError, UnicodeError):
            raise _unavailable("The mail engine endpoint is not available") from None
        if isinstance(data, dict) and _loopback(data.get("url")):
            token = data.get("token")
            if isinstance(token, str) and len(token) >= MIN_TOKEN and token.isascii():
                return data
        raise _unavailable()

    def request(self, method, path, *, params=None, json=None, timeout=30, binary=False):
        """The JSON object answered, or with ``binary`` ``{"content": bytes, "headers": dict}``."""
        if (not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/")
                or any(mark in path for mark in ("?", "#", "\\", "://", "\0"))):
            raise DomainError("invalid_request", "The mail engine path is not valid")
        endpoint = self.endpoint()
        body = bytearray()
        try:
            with httpx.Client(base_url=endpoint["url"], headers={"Authorization": "Bearer " + endpoint["token"]},
                              timeout=timeout, follow_redirects=False, trust_env=False,
                              transport=self.transport) as client:
                with client.stream(method, path, params=params, json=json) as response:
                    if response.status_code >= 400:
                        raise _refusal(response)
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_RESULT_BYTES:
                            raise _invalid_result("The mail engine result exceeds the bounded size")
        except httpx.HTTPError:
            raise _unavailable("The mail engine did not respond") from None
        if binary:
            return {"content": bytes(body), "headers": dict(response.headers)}
        try:
            data = jsonlib.loads(body)
        except (ValueError, UnicodeError):
            data = None
        if not isinstance(data, dict):
            raise _invalid_result()
        return data

    def accounts(self) -> list:
        found = self.request("GET", "/accounts").get("accounts")
        if not isinstance(found, list):
            raise _invalid_result()
        return found

    def put_account(self, record) -> dict:
        account_id, body = _account(record)
        return self.request("PUT", "/accounts/" + account_id, json=body)

    def delete_account(self, account_id) -> bool:
        return bool(self.request("DELETE", "/accounts/" + _account_id(account_id)).get("removed"))

    def arrivals(self, after, limit) -> dict:
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise DomainError("validation_error", "The arrivals page is not valid")
        data = self.request("GET", "/arrivals", params={"after": after, "limit": limit})
        items, latest = data.get("items"), data.get("latest")
        if not isinstance(items, list) or type(latest) is not int:
            raise _invalid_result()
        return {"items": items, "latest": latest}
