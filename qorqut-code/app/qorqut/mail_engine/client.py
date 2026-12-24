"""How Qorqbot talks to the built-in email engine: one small client over the engine's private HTTP.

The engine's address and administration token are in ``<instance>/private/extensions/mail/endpoint.json`` (written by
``supervisor.MailEngine`` at every engine start, readable only by this user). ``Engine`` reads that file on EVERY call, so a
caller never holds an address or a token that an engine restart has made stale, and the same client works in the service
process and in a background worker. Every failure is a ``DomainError``: an engine that is not running or does not answer is
``operation_unavailable`` (retryable); the engine's own refusals keep the engine's plain error name and a fixed message, and
no error carries a request value, an address, a credential or any text the engine sent.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json as jsonlib
import re
from urllib.parse import quote, urlsplit

import httpx

from qorqut_operations.contracts import DomainError

from . import files

# The private folder of the ``mail`` extension (``qorqut-code/extensions/mail``); an installation made before that extension kept
# these files in ``private/mail-engine/``, and ``qorqut.bootstrap.mail_carry_over`` moves them.
DIRECTORY = ("extensions", "mail")
ENDPOINT_FILE = "endpoint.json"
MAX_RESULT_BYTES = 25 * 1024 * 1024
ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
JMAP_ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
ENGINE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MIN_TOKEN = 32
GMAIL_FIELDS = ("address", "client_id", "client_secret", "refresh_token")
FASTMAIL_FIELDS = ("account_id", "api_token")


def engine_directory(paths):
    """``<instance>/private/extensions/mail``: the engine's endpoint file, its database and the arrival cursors."""
    return paths.instance_root.joinpath("private", *DIRECTORY)


def account_id_for(address) -> str:
    """The engine's account id of a Gmail address: ``g`` and the first 16 hex characters of SHA-256 of the lower-cased address."""
    return "g" + hashlib.sha256(str(address).strip().lower().encode()).hexdigest()[:16]


def _unavailable(message="The mail engine is not running"):
    return DomainError("operation_unavailable", message, retryable=True)


def _loopback(url) -> bool:
    parsed = urlsplit(url) if isinstance(url, str) else None
    try:
        ip = ipaddress.ip_address(parsed.hostname) if parsed is not None and parsed.hostname else None
    except ValueError:
        ip = None
    return bool(ip is not None and ip.is_loopback and parsed.scheme == "http" and parsed.port
                and not (parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}))


def _gmail_body(record):
    """``(account_id, body)`` of a Gmail record, or a ``validation_error`` that names no value."""
    if not isinstance(record, dict) or record.get("kind", "gmail") != "gmail" or not all(
            isinstance(record.get(name), str) and record[name].strip() for name in GMAIL_FIELDS):
        raise DomainError("validation_error", "A Gmail account needs an address, a client id, a client secret and a refresh key")
    account_id = record.get("account_id") or account_id_for(record["address"])
    if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
        raise DomainError("validation_error", "The mail account id is not valid")
    return account_id, {"kind": "gmail", **{name: record[name] for name in GMAIL_FIELDS}}


def _fastmail_body(record):
    """``(account_id, body)`` of a Fastmail record, or a ``validation_error`` that names no value. The id is the record's
    own: nothing is derived from an address."""
    jmap = record.get("jmap_account_id")
    if not all(isinstance(record.get(name), str) and record[name].strip() for name in FASTMAIL_FIELDS):
        raise DomainError("validation_error", "A Fastmail account needs an account id and an API token")
    if not ACCOUNT_ID.fullmatch(record["account_id"]):
        raise DomainError("validation_error", "The mail account id is not valid")
    if jmap is not None and not (isinstance(jmap, str) and JMAP_ACCOUNT_ID.fullmatch(jmap)):
        raise DomainError("validation_error", "The Fastmail account id is not valid")
    body = {"kind": "fastmail", **{name: record[name] for name in FASTMAIL_FIELDS}}
    return record["account_id"], {**body, **({"jmap_account_id": jmap} if jmap is not None else {})}


class Engine:
    """``Engine(paths, *, transport=None)``: ``paths`` is the instance's ``InstancePaths``; ``transport`` is an optional
    ``httpx`` transport (tests)."""

    def __init__(self, paths, *, transport=None):
        self.paths, self.transport = paths, transport

    # -- the endpoint ----------------------------------------------------------------------------------------------
    def endpoint(self) -> dict:
        """``{url, token, pid, started_at}`` from the endpoint file, or ``operation_unavailable`` when the file is missing,
        not private, not readable or not an engine on a loopback address."""
        try:
            raw = files.read_private(engine_directory(self.paths) / ENDPOINT_FILE, max_bytes=4096)
            data = jsonlib.loads(raw) if raw else None
        except (DomainError, ValueError, UnicodeError):
            raise _unavailable("The mail engine endpoint is not available") from None
        if (not isinstance(data, dict) or not _loopback(data.get("url")) or not isinstance(data.get("token"), str)
                or len(data["token"]) < MIN_TOKEN or not data["token"].isascii()):
            raise _unavailable()
        return data

    # -- one request -----------------------------------------------------------------------------------------------
    def request(self, method, path, *, params=None, json=None, timeout=30, binary=False):
        """One request to the engine, answered with its parsed JSON object. With ``binary=True`` the body is returned as
        ``{"content": bytes, "headers": dict}`` instead (an attachment)."""
        if (not isinstance(path, str) or not path.startswith("/") or any(mark in path for mark in ("?", "#", "\\", "://", "\0"))
                or ".." in path.split("/")):
            raise DomainError("invalid_request", "The mail engine path is not valid")
        endpoint = self.endpoint()
        try:
            with httpx.Client(base_url=endpoint["url"], headers={"Authorization": "Bearer " + endpoint["token"]}, timeout=timeout,
                              follow_redirects=False, trust_env=False, transport=self.transport) as client:
                with client.stream(method, path, params=params, **({"json": json} if json is not None else {})) as response:
                    if response.status_code >= 400:
                        raise self._refusal(response)
                    body = self._read(response)
        except httpx.HTTPError:
            raise _unavailable("The mail engine did not respond") from None
        if binary:
            return {"content": body, "headers": dict(response.headers)}
        try:
            data = jsonlib.loads(body)
        except (ValueError, UnicodeError):
            raise DomainError("external_result_invalid", "The mail engine returned an invalid result") from None
        if not isinstance(data, dict):
            raise DomainError("external_result_invalid", "The mail engine returned an invalid result")
        return data

    @staticmethod
    def _read(response) -> bytes:
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_RESULT_BYTES:
                raise DomainError("external_result_invalid", "The mail engine result exceeds the bounded size")
        return bytes(body)

    @staticmethod
    def _refusal(response) -> DomainError:
        """The fixed ``DomainError`` for a non-success status. The engine's own error name is passed through when it is a
        plain lowercase name; its text and everything else it sent is dropped."""
        status = response.status_code
        try:
            body = b"".join(response.iter_bytes())[:65536]
            data = jsonlib.loads(body) if body else None
        except (ValueError, UnicodeError, httpx.HTTPError):
            data = None
        code = data.get("error") if isinstance(data, dict) else None
        if status == 401:
            # The token read from the endpoint file is no longer the engine's: it restarted since. Try again.
            return _unavailable("The mail engine restarted; try again in a moment")
        if status == 404 and code in {None, "not_found"}:
            return DomainError("not_found", "The mail engine has no such thing")
        retryable = status == 429 or status >= 500
        if not (isinstance(code, str) and ENGINE_CODE.fullmatch(code)):
            code = "rate_limited" if status == 429 else "operation_unavailable" if status >= 500 else "validation_error"
        return DomainError(code, "The mail engine refused the request", retryable=retryable)

    # -- the calls Qorqbot makes -----------------------------------------------------------------------------------
    def accounts(self) -> list:
        """The engine's accounts: ``[{account_id, kind, address, state}]`` (no credentials)."""
        data = self.request("GET", "/accounts")
        found = data.get("accounts")
        if not isinstance(found, list):
            raise DomainError("external_result_invalid", "The mail engine returned an invalid result")
        return found

    def put_account(self, record) -> dict:
        """Hand the engine one account. A Gmail record has ``address``, ``client_id``, ``client_secret`` and ``refresh_token``
        (and ``account_id``, otherwise derived from the address). A Fastmail record has ``kind`` ``"fastmail"``, its own
        ``account_id`` (never derived) and ``api_token``, and may name a ``jmap_account_id``. Idempotent: the same id is
        replaced. The engine keeps the credentials in memory only. Returns the engine's public record of the account."""
        if isinstance(record, dict) and record.get("kind") == "fastmail":
            account_id, body = _fastmail_body(record)
        else:
            account_id, body = _gmail_body(record)
        return self.request("PUT", "/accounts/" + quote(account_id, safe=""), json=body)

    def delete_account(self, account_id) -> bool:
        """Remove one account and its arrival cursor from the engine; whether it was there."""
        if not isinstance(account_id, str) or not ACCOUNT_ID.fullmatch(account_id):
            raise DomainError("validation_error", "The mail account id is not valid")
        return bool(self.request("DELETE", "/accounts/" + quote(account_id, safe="")).get("removed"))

    def arrivals(self, after, limit) -> dict:
        """New inbox mail the engine recorded after ``seq`` ``after``, oldest first: ``{"items": [...], "latest": int}``."""
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise DomainError("validation_error", "The arrivals page is not valid")
        data = self.request("GET", "/arrivals", params={"after": after, "limit": limit})
        items, latest = data.get("items"), data.get("latest")
        if not isinstance(items, list) or type(latest) is not int:
            raise DomainError("external_result_invalid", "The mail engine returned an invalid result")
        return {"items": items, "latest": latest}
