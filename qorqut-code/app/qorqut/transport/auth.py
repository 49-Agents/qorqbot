import base64
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlsplit

from qorqut.agents.models import GLOBAL_CAPABILITIES
from qorqut.bootstrap.client import path_has_symlink
from qorqut_operations.contracts import DomainError, Principal, canonical_bytes
from qorqut_system import locks, private_files

SESSION_SECONDS = 12 * 60 * 60

_CREDENTIAL = ("SELECT c.*, p.kind, p.display_name, p.active principal_active FROM credentials c "
               "JOIN principals p ON p.id=c.principal_id WHERE ")
_unauthenticated = partial(DomainError, "unauthenticated")


def _token_hash(authorization, name, article="An"):
    if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
        raise _unauthenticated(f"{article} {name} bearer credential is required")
    token = authorization.removeprefix("Bearer ")
    if not 32 <= len(token) <= 512 or any(map(str.isspace, token)):
        raise _unauthenticated(f"Invalid {name} credential")
    return hashlib.sha256(token.encode()).hexdigest()


def _by_token(connection, token_hash):
    return connection.execute(_CREDENTIAL + "c.token_hash=?", (token_hash,)).fetchone()


def _require_live(row, kind, now, label, expiry_label=None):
    """``now`` is in epoch seconds."""
    if row is None or row["kind"] != kind or not row["principal_active"] or row["revoked_at"]:
        raise _unauthenticated(f"{label} credential is invalid or revoked")
    if row["expires_at"]:
        try:
            expires = datetime.fromisoformat(row["expires_at"]).timestamp()
        except (ValueError, TypeError):
            raise _unauthenticated(f"{expiry_label or label} credential expiry is invalid") from None
        if expires <= now:
            raise _unauthenticated(f"{label} credential has expired")


def _agent_registration(connection, row, now):
    _require_live(row, "agent", now, "Scoped agent", "Scoped")
    agent_id = row["principal_id"]
    profile = connection.execute("SELECT status FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
    if profile is None or profile["status"] != "active":
        raise _unauthenticated("Agent profile is inactive")
    registration = connection.execute(
        "SELECT id FROM machine_registrations WHERE principal_id=? AND credential_id=?", (agent_id, row["id"])).fetchone()
    if registration is None:
        raise _unauthenticated("Credential is not bound to a current machine registration")
    return registration["id"]


def current_agent_credential(connection, actor, *, now):
    row = None
    if actor.credential_id:
        row = connection.execute(_CREDENTIAL + "c.id=? AND c.principal_id=?",
                                 (actor.credential_id, actor.principal.id)).fetchone()
    if _agent_registration(connection, row, now) != actor.registration_id:
        raise _unauthenticated("Credential is not bound to this machine registration")


def human_global_capabilities(principal_id, uow, *, additional=()):
    installation = uow.repository("installation").get("service")
    principal = uow.repository("principals").get(principal_id)
    owner = (installation and installation["owner_principal_id"] == principal_id
             and principal and principal["active"] and principal["kind"] == "human")
    return GLOBAL_CAPABILITIES.union(additional) if owner else frozenset()


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Every binding comes from the stored credential, never from the client."""

    principal: Principal
    credential_id: str | None = None
    registration_id: str | None = None
    browser_session_id: str | None = None
    project_id: str | None = None
    expert_session_id: str | None = None
    expert_class_id: str | None = None
    oncall_session_id: str | None = None
    integration_id: str | None = None
    integration_slug: str | None = None
    project_ids: frozenset[str] = frozenset()


class Authentication:
    def __init__(self, database, paths, *, bootstrap_token="", signing_key=None, clock=time.time, integration_adapter=None):
        """``integration_adapter(uow, credential_row)`` answers ``(integration_id, slug, project_ids)`` or None."""
        self.database, self.paths, self.clock = database, paths, clock
        self.bootstrap_token, self.integration_adapter = bootstrap_token, integration_adapter
        self._key = signing_key

    def _stored_key(self):
        path = self.paths.runtime / "browser-session.key"
        folder = path.parent
        if path_has_symlink(path):
            raise DomainError("authority_invalid", "Session signing material is not at its registered path")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = locks.open_lock(folder, path.with_suffix(".lock").name)
        try:
            lock.acquire()
            with suppress(FileExistsError):
                private_files.create_entry(folder, path.name, secrets.token_bytes(48))
            with os.fdopen(private_files.open_read(folder, path.name), "rb") as stream:
                if private_files.is_private(private_files.stat_folder(stream.fileno())):
                    return stream.read(4096)
            raise DomainError("authority_invalid", "Session signing material must have mode 0600")
        finally:
            lock.release()
            lock.close()

    def _signature(self, body):
        if self._key is None:
            self._key = self._stored_key()
        if not isinstance(self._key, bytes) or len(self._key) < 32:
            raise DomainError("authority_invalid", "Session signing material is invalid")
        return hmac.new(self._key, body.encode(), hashlib.sha256).hexdigest()

    def installation_owner(self, *, connection=None):
        """``(principal, installation id, installation revision)``."""
        if connection is None:
            with self.database.read() as uow:
                return self.installation_owner(connection=uow.connection)
        row = connection.execute(
            "SELECT p.*, i.installation_id, i.revision installation_revision FROM installation i "
            "JOIN principals p ON p.id=i.owner_principal_id WHERE i.id='service'").fetchone()
        if row is None or row["kind"] != "human" or not row["active"]:
            raise _unauthenticated("An active installation owner must be registered")
        return Principal(row["id"], "human", row["display_name"]), row["installation_id"], row["installation_revision"]

    def _owner_claims(self):
        owner, installation, revision = self.installation_owner()
        return owner, {"v": 1, "principal_id": owner.id, "installation_id": installation, "installation_revision": revision}

    def issue_browser(self):
        claims = {**self._owner_claims()[1], "session_id": secrets.token_urlsafe(24),
                  "expires": int(self.clock()) + SESSION_SECONDS}
        body = base64.urlsafe_b64encode(canonical_bytes(claims)).decode().rstrip("=")
        return f"{body}.{self._signature(body)}"

    def browser(self, cookie):
        try:
            if not isinstance(cookie, str) or len(cookie) > 2048:
                raise ValueError
            body, signature = cookie.split(".")
            if not hmac.compare_digest(signature, self._signature(body)):
                raise ValueError
            value = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            owner, claims = self._owner_claims()
            if value["expires"] <= self.clock() or any(value[key] != claim for key, claim in claims.items()):
                raise ValueError
            return AuthenticatedPrincipal(owner, browser_session_id=value["session_id"])
        except (ValueError, KeyError, TypeError):
            raise _unauthenticated("The owner session is missing, invalid, or expired") from None

    def agent(self, authorization):
        digest = _token_hash(authorization, "scoped agent", "A")
        with self.database.read() as uow:
            row = _by_token(uow.connection, digest)
            registration = _agent_registration(uow.connection, row, self.clock())
            return AuthenticatedPrincipal(Principal(row["principal_id"], "agent", row["display_name"]), row["id"], registration)

    def _owner_bearer(self, authorization, name, credential_binding, *, may_expire=True):
        """``(owner, credential id, binding)``; ``credential_binding`` answers None for a credential of any other kind."""
        digest, label = _token_hash(authorization, name), name[0].upper() + name[1:]
        with self.database.read() as uow:
            row = _by_token(uow.connection, digest)
            binding = credential_binding(row["metadata_json"]) if row else None
            usable = binding is not None and (may_expire or not row["expires_at"])
            _require_live(row if usable else None, "human", self.clock(), label)
            owner = self.installation_owner(connection=uow.connection)[0]
            if row["principal_id"] != owner.id:
                raise _unauthenticated(f"{label} credential is invalid or revoked")
            return owner, row["id"], binding

    def owner_session(self, authorization):
        from qorqut.owner_sessions import credential_binding
        owner, credential_id, binding = self._owner_bearer(authorization, "owner-session", credential_binding)
        return AuthenticatedPrincipal(owner, credential_id, project_id=binding["project_id"])

    def expert_session(self, authorization):
        from qorqut.expert_agents.credentials import credential_binding
        owner, credential_id, binding = self._owner_bearer(authorization, "expert-session", credential_binding)
        return AuthenticatedPrincipal(owner, credential_id, expert_session_id=binding["session_id"],
                                      expert_class_id=binding["class_id"])

    def oncall_session(self, authorization):
        from qorqut.oncall.credentials import credential_binding
        owner, credential_id, binding = self._owner_bearer(authorization, "On-call", credential_binding, may_expire=False)
        return AuthenticatedPrincipal(owner, credential_id, oncall_session_id=binding["session_id"])

    def verify_bootstrap_token(self, token):
        return isinstance(token, str) and bool(self.bootstrap_token) and hmac.compare_digest(token, self.bootstrap_token)

    def credential_kind(self, authorization):
        """Also of revoked credentials; authenticates nobody."""
        try:
            digest = _token_hash(authorization, "")
        except DomainError:
            return None
        with self.database.read() as uow:
            row = _by_token(uow.connection, digest)
        return row["kind"] if row else None

    def integration(self, authorization):
        if self.integration_adapter is None:
            raise _unauthenticated("No integration is registered")
        digest = _token_hash(authorization, "integration")
        with self.database.read() as uow:
            row = _by_token(uow.connection, digest)
            _require_live(row, "integration", self.clock(), "Integration")
            identity = self.integration_adapter(uow, row)
        if identity is None:
            raise _unauthenticated("The integration is not registered or is disabled")
        integration_id, slug, projects = identity
        return AuthenticatedPrincipal(
            Principal(row["principal_id"], "integration", row["display_name"]), row["id"], integration_id=integration_id,
            integration_slug=slug, project_ids=frozenset(projects))


def _default_port(scheme):
    return 443 if scheme == "https" else 80


def normalize_origin(value):
    try:
        parts = urlsplit(value)
        host, extra = parts.hostname, (parts.username, parts.password, parts.query, parts.fragment)
        if parts.scheme not in ("http", "https") or not host or any(extra) or parts.path not in ("", "/"):
            raise ValueError
        host = f"[{host}]" if ":" in host else host
        return f"{parts.scheme}://{host.lower()}:{parts.port or _default_port(parts.scheme)}"
    except (ValueError, TypeError):
        raise DomainError("invalid_origin", "An explicit HTTP(S) service origin is required") from None


def _supplied_origin(request):
    supplied = request.headers.get("origin")
    return None if supplied is None else normalize_origin(supplied)


class OriginPolicy:
    def __init__(self, origins):
        self.origins = frozenset(map(normalize_origin, origins))
        if not self.origins:
            raise ValueError("At least one service origin is required")
        self.authorities = frozenset(urlsplit(origin).netloc for origin in self.origins)

    def _serving(self, authority):
        try:
            host = urlsplit("//" + authority)
            if not host.hostname or any((host.username, host.password, host.path, host.query, host.fragment)):
                return []
            return [origin for origin in self.origins for parts in [urlsplit(origin)]
                    if parts.hostname == host.hostname.lower() and parts.port == (host.port or _default_port(parts.scheme))]
        except ValueError:
            return []

    def request_origin(self, request):
        matches = self._serving(request.headers.get("host", ""))
        if not matches:
            raise DomainError("invalid_host", "This host is not a configured service origin")
        supplied = _supplied_origin(request)
        if supplied in matches:
            return supplied
        return min(matches, key=lambda origin: (not origin.startswith(request.url.scheme + ":"), origin))

    def validate(self, request, *, mutation=False):
        origin, supplied = self.request_origin(request), _supplied_origin(request)
        if supplied is not None and supplied not in self.origins:
            raise DomainError("invalid_origin", "This browser origin is not permitted")
        if mutation and (supplied != origin or request.headers.get("sec-fetch-site") not in (None, "same-origin")):
            raise DomainError("csrf_required", "Owner mutations require the same browser origin")
