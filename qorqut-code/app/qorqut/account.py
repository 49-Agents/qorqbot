from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

from qorqut_operations.contracts import DomainError, utc_now
from qorqut_system import locks, private_files

ACCOUNT_FILE = "account.json"
DEFAULT_API = "https://api.qorqbot.com"
DOWNLOAD_PAGE = "https://qorqbot.com/downloads/"
COMMERCIAL_FREE_UNTIL = "2027-01-01"
TIMEOUT = 10
# all intervals are in seconds
HEARTBEAT_EVERY = 20 * 3600
RELEASE_EVERY = 6 * 3600
CHECK_NOW_EVERY = 10
LICENSE_EVERY = 6 * 3600
LICENSE_RETRY = 15 * 60
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[Tt ][0-9:.]+(?:[Zz]|[+-]\d{2}:?\d{2})?)?$")
PRICES = {"monthly", "yearly"}
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")
USES = {"personal", "work"}

_lock = threading.Lock()
_release_cache: dict = {}  # "checked", "asked" (monotonic), "latest", "succeeded" (epoch), "failed"
_heartbeat_started: dict = {}  # str(runtime directory) -> monotonic time of the last attempt
_license_started: dict = {}


def _environment(environ):
    return os.environ if environ is None else environ


def api_base(environ=None) -> str:
    return (_environment(environ).get("QORQBOT_ACCOUNT_API") or DEFAULT_API).rstrip("/")


def required(environ=None) -> bool:
    """Released builds require sign-in; a source checkout only with QORQBOT_ACCOUNT=on."""
    choice = (_environment(environ).get("QORQBOT_ACCOUNT") or "").strip().lower()
    if choice in ("off", "0", "false", "no"):
        return False
    return choice in ("on", "1", "true", "yes") or _facts(environ)["app_version"] != "dev"


def path(runtime_directory) -> Path:
    return Path(runtime_directory) / ACCOUNT_FILE


def _read(runtime_directory) -> dict:
    file = path(runtime_directory)
    if not file.exists():
        return {"version": 1}
    try:
        saved = json.loads(file.read_text())
    except (ValueError, OSError):
        saved = None
    if isinstance(saved, dict) and saved.get("version") == 1:
        return saved
    raise DomainError("configuration_unavailable", "The Qorqbot account file could not be read")


def _write(runtime_directory, saved: dict) -> None:
    file = path(runtime_directory)
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.with_suffix(".lock").open("a") as lock, locks.held(lock):
        private_files.replace_entry(file.parent, file.name, json.dumps(saved).encode(), mode=0o600, prefix=".account-")


def _amend(runtime_directory, change) -> bool:
    """Apply `change` to the saved record under the lock; when it returns False nothing is written."""
    with _lock:
        saved = _read(runtime_directory)
        if change(saved) is False:
            return False
        _write(runtime_directory, saved)
    return True


def install_id(runtime_directory) -> str:
    with _lock:
        saved = _read(runtime_directory)
        if not isinstance(saved.get("install_id"), str):
            saved["install_id"] = str(uuid.uuid4())
            _write(runtime_directory, saved)
        return saved["install_id"]


def _facts(environ=None):
    from qorqut.connectors import host_platform
    from qorqut.owner_settings import _payload_version
    root = _environment(environ).get("QORQUT_FOLDER_ROOT")
    version = _payload_version(root) if root and Path(root).is_absolute() else None
    return {"app_version": version or "dev", "platform": host_platform()}


def _call(method, route, body=None, token=None, environ=None):
    """One request; unreachable or 5xx is `provider_unavailable`, a refusal keeps the service's message."""
    request = urllib.request.Request(
        api_base(environ) + route, data=None if body is None else json.dumps(body).encode(), method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Qorqbot"})
    if token:
        request.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read() or b"{}")
        except ValueError:
            detail = None
        if error.code >= 500:
            raise DomainError("provider_unavailable", "The Qorqbot sign-in service is not responding", retryable=True)
        detail = detail if isinstance(detail, dict) else {}
        code, message = detail.get("error"), detail.get("message")
        if error.code == 401:
            raise DomainError("unauthenticated", message or "Sign in to Qorqbot again", details={"service_code": code})
        raise DomainError("validation_error", message or "The sign-in service refused the request",
                          details={"service_code": code, "status": error.code})
    except (OSError, ValueError):
        raise DomainError("provider_unavailable", "Qorqbot cannot reach its sign-in service", retryable=True)


def _server_license(saved) -> dict | None:
    cached, account = saved.get("server_license"), saved.get("account")
    if isinstance(cached, dict) and isinstance(account, dict) and cached.get("email") == account.get("email"):
        return cached
    return None


def _license_view(saved, account) -> dict:
    cached = _server_license(saved) or {}
    paid = cached.get("paid") if isinstance(cached.get("paid"), bool) else None
    return {"commercial_free_until": cached.get("commercial_free_until") or COMMERCIAL_FREE_UNTIL,
            "commercial": bool(account and account.get("use") == "work"),
            "known": paid is not None, "paid": paid,
            "paid_until": cached.get("paid_until") if paid else None,
            "price": cached.get("price") if paid else None,
            "status": cached.get("status"), "checked": cached.get("fetched_at")}


def _due(table, key, now, every):
    """Whether `every` seconds passed since the attempt noted under `key`; if so, note this one."""
    if now - table.get(key, -every) < every:
        return False
    table[key] = now
    return True


def owner_view(runtime_directory, environ=None) -> dict:
    """The account without its token; starts whatever background checks are due."""
    saved = _read(runtime_directory)
    account = saved.get("account") if isinstance(saved.get("account"), dict) else None
    signed_in = bool(saved.get("token") and account)
    shown = {key: account.get(key) for key in ("email", "use", "company", "created")} if account else None
    view = {"signed_in": signed_in, "account": shown, "required": required(environ) and not signed_in,
            "license": _license_view(saved, shown), "update": update_view(environ)}
    now, key, jobs = time.monotonic(), str(runtime_directory), []
    with _lock:
        if (signed_in and time.time() - float(saved.get("heartbeat_at") or 0) > HEARTBEAT_EVERY
                and _due(_heartbeat_started, key, now, 3600)):
            jobs.append((_heartbeat_quietly, (runtime_directory, environ)))
        if signed_in:
            cached = _server_license(saved)
            stale = cached is None or time.time() - float(cached.get("fetched_at") or 0) > LICENSE_EVERY
            if stale and _due(_license_started, key, now, LICENSE_RETRY):
                jobs.append((_license_quietly, (runtime_directory, environ)))
        if _due(_release_cache, "checked", now, RELEASE_EVERY):
            jobs.append((_refresh_release, (environ,)))
    for target, args in jobs:
        threading.Thread(target=target, args=args, daemon=True).start()
    return view


def _email(value) -> str:
    if not isinstance(value, str) or not EMAIL.match(value.strip()):
        raise DomainError("validation_error", "Enter a valid email address")
    return value.strip().lower()


def start(runtime_directory, body, environ=None) -> dict:
    email = _email(body.get("email") if isinstance(body, dict) else None)
    _call("POST", "/v1/auth/email/start",
          {"email": email, "client": "desktop", "install_id": install_id(runtime_directory)}, environ=environ)
    return {"sent": True, "email": email}


def verify(runtime_directory, body, environ=None) -> dict:
    if not isinstance(body, dict):
        raise DomainError("validation_error", "Sign-in details must be an object")
    email = _email(body.get("email"))
    code, use, company = body.get("code"), body.get("use"), body.get("company")
    code = code.replace("-", "").replace(" ", "") if isinstance(code, str) else ""
    if not re.fullmatch(r"\d{6}", code):
        raise DomainError("validation_error", "Enter the 6-digit code from the email")
    if use not in USES:
        raise DomainError("validation_error", "Choose personal or work use")
    if use == "work" and not (isinstance(company, str) and company.strip() and len(company) <= 200):
        raise DomainError("validation_error", "Enter your company name")
    reply = _call("POST", "/v1/auth/email/verify", {
        "email": email, "code": code, "install_id": install_id(runtime_directory), **_facts(environ), "use": use,
        "company": company.strip() if use == "work" else None, "marketing_ok": body.get("marketing_ok") is True,
    }, environ=environ)
    if not (isinstance(reply, dict) and isinstance(reply.get("token"), str) and isinstance(reply.get("account"), dict)):
        raise DomainError("provider_unavailable", "The sign-in service sent an unexpected reply", retryable=True)

    def sign_in(saved):
        saved.update({"token": reply["token"], "account": reply["account"], "signed_in_at": utc_now(),
                      "heartbeat_at": time.time()})
        if not _server_license(saved):  # a paid licence belongs to the email, so the same email keeps it
            saved.pop("server_license", None)

    _amend(runtime_directory, sign_in)
    return owner_view(runtime_directory, environ)


def _forget(saved):
    for key in ("token", "account", "server_license"):
        saved.pop(key, None)


def logout(runtime_directory, environ=None) -> dict:
    with _lock:
        saved = _read(runtime_directory)
        token = saved.get("token")
        _forget(saved)
        _write(runtime_directory, saved)
    if token:
        try:
            _call("POST", "/v1/auth/logout", {}, token=token, environ=environ)
        except DomainError:
            pass
    return owner_view(runtime_directory, environ)


def _as_session(runtime_directory, token, request):
    """(answered, `request()`); a rejected token signs out unless a newer sign-in replaced it."""
    try:
        return True, request()
    except DomainError as error:
        if error.code == "unauthenticated":
            _amend(runtime_directory, lambda saved: _forget(saved) if saved.get("token") == token else False)
        return False, None


def heartbeat(runtime_directory, environ=None) -> bool:
    token = _read(runtime_directory).get("token")
    if not token:
        return False

    def request():
        return _call("POST", "/v1/heartbeat", {"install_id": install_id(runtime_directory), **_facts(environ)},
                     token=token, environ=environ)

    if not _as_session(runtime_directory, token, request)[0]:
        return False
    _amend(runtime_directory, lambda saved: saved.update({"heartbeat_at": time.time()}))
    return True


def _license_fields(reply) -> dict | None:
    """Each field only with its expected shape; None (learn nothing) without a `license` object."""
    given = reply.get("license") if isinstance(reply, dict) else None
    if not isinstance(given, dict):
        return None

    free, until, price, status = map(given.get, ("commercial_free_until", "paid_until", "price", "status"))
    return {"commercial_free_until": free if isinstance(free, str) and DATE.match(free) else None,
            "paid": given["paid"] if isinstance(given.get("paid"), bool) else None,
            "paid_until": until if isinstance(until, str) and ISO_DATE.match(until) else None,
            "price": price if isinstance(price, str) and price in PRICES else None,
            "status": status if isinstance(status, str) and re.fullmatch(r"[A-Za-z0-9_ -]{1,40}", status) else None}


def refresh_license(runtime_directory, environ=None) -> bool:
    saved = _read(runtime_directory)
    token, account = saved.get("token"), saved.get("account")
    if not token or not isinstance(account, dict):
        return False
    reply = _as_session(runtime_directory, token, lambda: _call("GET", "/v1/me", token=token, environ=environ))[1]
    fields = _license_fields(reply)
    if fields is None:
        return False

    def keep(current):
        if current.get("token") != token:
            return False
        current["server_license"] = {**fields, "email": account.get("email"), "fetched_at": time.time()}

    return _amend(runtime_directory, keep)


def _license_quietly(runtime_directory, environ):
    try:
        refresh_license(runtime_directory, environ)
    except Exception:
        pass


def _heartbeat_quietly(runtime_directory, environ):
    try:
        heartbeat(runtime_directory, environ)
    except Exception:
        pass


def _version_key(text):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?", str(text or ""))
    if not match:
        return None
    *numbers, preview = match.groups()
    return (*map(int, numbers), int(not preview), preview or "")


def _refresh_release(environ=None):
    try:
        latest = _call("GET", "/v1/releases/latest", environ=environ)
    except DomainError:
        latest = None
    answered = isinstance(latest, dict) and isinstance(latest.get("version"), str)
    if answered:
        _release_cache.update(latest=latest, succeeded=time.time())
    _release_cache["failed"] = not answered


def check_release_now(environ=None):
    with _lock:
        if not _due(_release_cache, "asked", time.monotonic(), CHECK_NOW_EVERY):
            return
    _refresh_release(environ)


def release_check():
    """`at` is the epoch time of the last answer, or None."""
    return {"at": _release_cache.get("succeeded"), "failed": bool(_release_cache.get("failed"))}


def update_view(environ=None):
    latest = _release_cache.get("latest")
    if not latest:
        return None
    offered, installed = _version_key(latest.get("version")), _version_key(_facts(environ)["app_version"])
    if offered is None or installed is None or offered <= installed:
        return None
    return {"version": latest["version"].lstrip("v"), "url": DOWNLOAD_PAGE, "notes_url": latest.get("notes_url")}
