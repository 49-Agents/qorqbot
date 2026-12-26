from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from qorqut_operations.errors import DomainError
from qorqut_operations.storage.safe_io import read_bytes
from qorqut_system import private_files

# Seconds. Healthy requests may wait for configuration resolution and SQLite contention.
BOOTSTRAP_TIMEOUT = 15.0
REQUEST_TIMEOUT = 5.0


def path_has_symlink(path: Path) -> bool:
    return any(part.is_symlink() for part in (path, *path.parents))


def receipt_path(registration, session_id) -> Path:
    name = hashlib.sha256(session_id.encode()).hexdigest() + ".json"
    return Path(registration["workspace"]) / ".qorqut/delivery" / name


def service_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise DomainError("invalid_registration", "Service URL must be an explicit HTTP(S) endpoint without credentials")
    if url.path.rstrip("/") not in ("", "/mcp"):
        raise DomainError("invalid_registration", "Service URL must identify the shared service or /mcp")
    return f"{url.scheme}://{url.netloc}"


def load_registration(path: Path) -> dict:
    path = Path(path)
    if path_has_symlink(path) or not path.is_file():
        raise DomainError("missing_registration", "Prepared local registration is missing")
    try:
        registration = json.loads(read_bytes(path, limit=1024 * 1024))
    except (OSError, ValueError) as exc:
        raise DomainError("invalid_registration", "Cannot read the prepared local registration") from exc
    required = {"schema_version", "registration_id", "agent_id", "workspace", "service_url", "credential_file"}
    if not isinstance(registration, dict) or not required <= registration.keys() or registration["schema_version"] != 1:
        raise DomainError("invalid_registration", "Unsupported prepared local registration")
    if type(registration.get("capture_transcripts", False)) is not bool:
        raise DomainError("invalid_registration", "Transcript capture selection must be a boolean")
    workspace = Path(registration["workspace"])
    if not workspace.is_absolute() or path.resolve() != workspace.resolve() / ".qorqut/registration.json":
        raise DomainError("registration_conflict", "Local registration does not match its prepared workspace")
    if registration["credential_file"] != ".qorqut/credential":
        raise DomainError("invalid_registration", "Credential must use the prepared folder's scoped file")
    registration["service_url"] = service_url(registration["service_url"])
    return registration


def auth_headers(registration: dict) -> dict[str, str]:
    credential = Path(registration["workspace"]) / registration["credential_file"]
    if (path_has_symlink(credential) or not credential.is_file()
            or not private_files.is_private(private_files.stat_folder(credential))):
        raise DomainError("missing_credential", "Scoped credential is missing or must have mode 0600")
    try:
        token = read_bytes(credential, limit=1024, private=True).decode().strip()
    except OSError as exc:
        raise DomainError("missing_credential", "Cannot read the scoped credential") from exc
    if not 32 <= len(token) <= 512 or any(char.isspace() or ord(char) < 33 for char in token):
        raise DomainError("invalid_credential", "Scoped credential has invalid format")
    return {"Authorization": "Bearer " + token}


class BootstrapClient:
    def __init__(self, registration: dict, *, timeout: float = 45):
        self.registration = registration
        self.timeout = timeout
        self.binding = None
        path = Path(registration["workspace"]) / ".qorqut/session-binding.json"
        try:
            if not path_has_symlink(path):
                value = json.loads(path.read_text())
                if value["registration_id"] == registration["registration_id"] and type(value["generation"]) is int:
                    self.binding = value
        except (OSError, ValueError, KeyError):
            pass

    def post(self, route: str, data: dict) -> dict:
        # On first use: it loads HTTP, TLS and mail parsing, which the per-tool-call hooks never need.
        from urllib.request import HTTPRedirectHandler, Request, build_opener

        class NoRedirects(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        began = time.monotonic()
        if ("binding_generation" not in data and self.binding is not None
                and (route.startswith("/api/agent/inbox/") or route == "/api/agent/checkpoint")
                and self.binding["session_id"] == data.get("consumer_id", data.get("session_id"))):
            data = {**data, "binding_generation": self.binding["generation"]}
        request = Request(self.registration["service_url"] + route,
                          data=json.dumps(data, separators=(",", ":")).encode(),
                          headers={**auth_headers(self.registration), "Content-Type": "application/json"}, method="POST")
        response = None
        try:
            try:
                response = build_opener(NoRedirects()).open(request, timeout=self.timeout)
            except HTTPError as exc:
                response = exc  # its bounded JSON body carries the domain code
            with response:
                payload = response.read(1_000_001)
                if len(payload) > 1_000_000:
                    raise DomainError("bootstrap_unavailable", "Bootstrap response exceeds the bounded size")
                value = json.loads(payload)
        except (HTTPError, URLError, OSError, ValueError) as exc:
            status = getattr(response, "status", None)
            if status in (401, 403):
                raise DomainError("invalid_credential" if status == 401 else "forbidden",
                                  "The service refused this agent identity") from exc
            # Exception strings can hold URLs and headers, so only a fixed reason is passed on.
            reason = ("timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError)
                      else "connection" if isinstance(exc, (URLError, OSError)) else "invalid_response")
            raise DomainError("bootstrap_unavailable", "The shared service did not return a valid bootstrap response",
                              retryable=isinstance(exc, (URLError, OSError)) or status in (502, 503, 504),
                              details={"reason": reason, "elapsed_ms": round((time.monotonic() - began) * 1000)}) from exc
        if response.status >= 400 and (not isinstance(value, dict) or value.get("status") != "error"):
            raise DomainError("bootstrap_unavailable", "The shared service refused the request",
                              retryable=response.status in (502, 503, 504))
        if not isinstance(value, dict):
            raise DomainError("bootstrap_unavailable", "Invalid bootstrap response")
        if value.get("status") != "error":
            return value.get("data", value)
        error = value.get("error", {})
        if (not isinstance(error, dict) or not isinstance(error.get("code", ""), str)
                or not isinstance(error.get("message", ""), str)):
            raise DomainError("bootstrap_unavailable", "Invalid service error response")
        # Only a machine-readable reason code of the service's details is relayed.
        details = error.get("details")
        reason = details.get("reason") if isinstance(details, dict) else None
        safe = isinstance(reason, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", reason)
        raise DomainError(error.get("code", "bootstrap_unavailable"), error.get("message", "Bootstrap was refused"),
                          retryable=error.get("retryable") is True, details={"reason": reason} if safe else None)


def write_json_private(path: Path, value: dict) -> None:
    write_text_private(path, json.dumps(value, sort_keys=True, separators=(",", ":")))


def write_text_private(path: Path, text: str) -> None:
    if path_has_symlink(path):
        raise DomainError("projection_conflict", "Local receipts cannot follow symlinks")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)  # an existing folder keeps its mode
    # The layer also sets the readers of the file on Windows, and bytes keep the writer's line breaks.
    private_files.replace_entry(path.parent, path.name, text.encode("utf-8"))
