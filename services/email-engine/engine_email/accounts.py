"""In-memory registry of the mail accounts this engine serves: the Fastmail account of the environment (only when it is
configured) and any number of Gmail and Fastmail accounts that Qorqbot hands over at run time.

Credentials live here, in memory, and nowhere else: never in SQLite, a log line, an error text or a response. Every account
gets its own ``AccountMailService`` bound to its own provider, so one account can never reach another account's mail."""

import hashlib
import hmac
import json
import logging
import threading
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from .account import ACCOUNT_ID_PATTERN, AccountMailService
from .fastmail import Fastmail, ProviderError
from .models import FastmailAccountSettings, address

FASTMAIL_ID = "fastmail"  # The registry's fixed name for the Fastmail account taken from the environment.
STATES = ("ready", "reconnect_required", "unreachable")
_LOG = logging.getLogger(__name__)


class AccountError(Exception):
    """A registry refusal. ``code`` is a fixed word; it never carries request data."""

    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def _credential(value):
    if not value or any(character in value for character in "\r\n\x00"):
        raise ValueError("Invalid credential")
    return value


class GmailRecord(BaseModel):
    """Body of ``PUT /accounts/{account_id}``. The three credential fields never leave the engine's memory."""
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    kind: Literal["gmail"]
    address: str
    client_id: str = Field(min_length=1, max_length=512, repr=False)
    client_secret: str = Field(min_length=1, max_length=512, repr=False)
    refresh_token: str = Field(min_length=1, max_length=2048, repr=False)

    _address = field_validator("address")(address)
    _credentials = field_validator("client_id", "client_secret", "refresh_token")(_credential)

    def fingerprint(self):
        data = json.dumps([self.address, self.client_id, self.client_secret, self.refresh_token]).encode()
        return hashlib.sha256(data).digest()


class FastmailRecord(BaseModel):
    """Body of ``PUT /accounts/{account_id}`` for a Fastmail account: its own id (the route's), its JMAP bearer token and,
    optionally, the JMAP account to use (default: the login's primary mail account). The token never leaves the engine's memory."""
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    kind: Literal["fastmail"]
    account_id: str
    api_token: str = Field(min_length=1, max_length=512, repr=False)
    jmap_account_id: str | None = Field(default=None, pattern=ACCOUNT_ID_PATTERN.pattern)

    _token = field_validator("api_token")(_credential)

    def fingerprint(self):
        data = json.dumps(["fastmail", self.api_token, self.jmap_account_id]).encode()
        return hashlib.sha256(data).digest()


# What ``PUT /accounts/{account_id}`` accepts: told apart by ``kind``.
ACCOUNT_RECORD = TypeAdapter(Annotated[GmailRecord | FastmailRecord, Field(discriminator="kind")])


def state_for(error):
    """The coarse account state a failure maps to: a revoked or refused credential needs a new connection, anything
    else (network, rate limit, provider outage, unexpected answer) is 'unreachable'."""
    if getattr(error, "code", None) == "reconnect_required" or getattr(error, "status", None) == 401:
        return "reconnect_required"
    return "unreachable"


def safe_code(error):
    """A fixed word for a log line: the provider's error code when it is one, else a generic one."""
    code = getattr(error, "code", None)
    if isinstance(code, str) and 1 <= len(code) <= 60 and all(c.isalnum() or c == "_" for c in code):
        return code
    return "unavailable"


class Account:
    """One registered account. ``lock`` serialises arrival passes for it; ``state`` is the last known health."""

    def __init__(self, account_id, kind, provider, service, *, address=None, fingerprint=None):
        self.account_id, self.kind, self.provider, self.service = account_id, kind, provider, service
        self._address, self.fingerprint = address, fingerprint
        self.state = "ready"
        self.lock = threading.Lock()
        self.removed = False  # set under ``lock`` when the account is forgotten; a pass then writes nothing

    def resolved_address(self):
        """The mailbox address. Gmail: fixed at connect. Fastmail: the JMAP login name, else the first own identity."""
        if self._address:
            return self._address
        session = self.provider.session()
        name = session.get("username") if isinstance(session, dict) else None
        if isinstance(name, str) and "@" in name:
            self._address = name.strip().lower()
            return self._address
        for identity in self.provider.account_identities():
            email = identity.get("email") if isinstance(identity, dict) else None
            if isinstance(email, str) and "@" in email and not email.startswith("*"):
                self._address = email.strip().lower()
                return self._address
        raise ProviderError("account_address_unknown")

    def address_or_empty(self):
        try:
            return self.resolved_address()
        except Exception:
            return self._address or ""

    def public(self):
        return {"account_id": self.account_id, "kind": self.kind, "address": self.address_or_empty(),
            "state": self.state}

    def observe(self, error=None):
        """A request through this account's own route just finished. Only the two states a user action can prove are
        set here (a refused credential, or healthy again); a transient failure leaves the state to the arrival pass."""
        if error is None:
            self.state = "ready"
        elif state_for(error) == "reconnect_required":
            self.state = "reconnect_required"


class Accounts:
    """Thread-safe registry. ``fastmail`` is ``(provider, AccountMailService)`` or None when Fastmail is not configured in the
    environment. Handed-over accounts, Gmail or Fastmail, are kept by registry id. ``gmail_factory(account_id, address,
    client_id, client_secret, refresh_token, timeout=)`` and ``fastmail_factory(FastmailAccountSettings)`` make their providers
    (tests pass their own)."""

    def __init__(self, settings, store, *, fastmail=None, gmail_factory=None, fastmail_factory=None):
        self.settings, self.store = settings, store
        self._gmail_factory, self._fastmail_factory = gmail_factory, fastmail_factory
        self._lock = threading.RLock()
        self._registered = {}
        self._fastmail = None
        if fastmail is not None:
            provider, service = fastmail
            self._fastmail = Account(FASTMAIL_ID, "fastmail", provider, service)

    @property
    def fastmail(self):
        return self._fastmail

    def get(self, account_id):
        """Look up by registry id. The Fastmail account answers to ``fastmail`` and to its pinned JMAP account id."""
        with self._lock:
            found = self._registered.get(account_id)
            if found is not None:
                return found
            if self._fastmail is not None and account_id in {FASTMAIL_ID, self.store.bound_account_id()}:
                return self._fastmail
        return None

    def snapshot(self):
        with self._lock:
            return ([self._fastmail] if self._fastmail is not None else []) + [
                self._registered[key] for key in sorted(self._registered)]

    def listing(self):
        return [entry.public() for entry in self.snapshot()]

    def _build_gmail(self, account_id, record):
        factory = self._gmail_factory
        if factory is None:
            try:
                from .gmail import Gmail  # Lazy: the engine still starts when the Gmail provider file is absent.
            except ImportError as exc:
                raise AccountError("gmail_not_available", 501) from exc
            factory = Gmail
        try:
            return factory(account_id, record.address, record.client_id, record.client_secret,
                record.refresh_token, timeout=self.settings.timeout)
        except (ValueError, TypeError, ProviderError) as exc:
            raise AccountError("invalid_account", 400) from exc

    def _build_fastmail(self, account_id, record):
        """The provider of a registered Fastmail account, built from this account's own values; the engine's ``Settings`` stays out of it."""
        values = FastmailAccountSettings(api_token=record.api_token, account_id=record.jmap_account_id or "",
            timeout=self.settings.timeout)
        try:
            return (self._fastmail_factory or Fastmail)(values)
        except (ValueError, TypeError, ProviderError) as exc:
            raise AccountError("invalid_account", 400) from exc

    def _checked(self, account_id):
        if not isinstance(account_id, str) or not ACCOUNT_ID_PATTERN.fullmatch(account_id):
            raise AccountError("invalid_account_id", 400)
        if account_id == FASTMAIL_ID or account_id == self.store.bound_account_id():
            raise AccountError("account_id_reserved", 409)

    def put(self, account_id, record):
        """Register or replace the account a validated ``PUT`` body describes. Returns ``(account, changed)``."""
        if isinstance(record, FastmailRecord):
            return self.put_fastmail(account_id, record)
        return self.put_gmail(account_id, record)

    def put_gmail(self, account_id, record):
        """Register or replace a Gmail account. Returns ``(account, changed)``. The same credentials again change nothing."""
        self._checked(account_id)
        return self._register(account_id, "gmail", record, self._build_gmail, address=record.address)

    def put_fastmail(self, account_id, record):
        """Register or replace a Fastmail account. Returns ``(account, changed)``. The same values again change nothing. The
        record names the account by the id of the route; any other id in it is refused."""
        self._checked(account_id)
        if record.account_id != account_id:
            raise AccountError("invalid_account", 400)
        return self._register(account_id, "fastmail", record, self._build_fastmail)

    def _register(self, account_id, kind, record, build, *, address=None):
        fingerprint = record.fingerprint()
        with self._lock:
            current = self._registered.get(account_id)
            if current is not None and current.kind == kind and hmac.compare_digest(current.fingerprint, fingerprint):
                return current, False
            provider = build(account_id, record)
            service = AccountMailService(self.settings, self.store, provider, account_key=account_id,
                protected=lambda: set())
            entry = Account(account_id, kind, provider, service, address=address, fingerprint=fingerprint)
            self._registered[account_id] = entry
        if current is not None:
            self._close(current.provider)
        return entry, True

    def remove(self, account_id):
        """Forget a handed-over account and its arrival cursor. The Fastmail account of the environment is not removable."""
        if account_id == FASTMAIL_ID or account_id == self.store.bound_account_id():
            raise AccountError("account_not_removable", 409)
        with self._lock:
            entry = self._registered.pop(account_id, None)
        if entry is not None:
            with entry.lock:  # waits for a pass in flight, so it cannot write the cursor back afterwards
                entry.removed = True
                self.store.forget_arrival_cursor(account_id)
        else:
            self.store.forget_arrival_cursor(account_id)
        if entry is not None:
            self._close(entry.provider)
        return entry is not None

    @staticmethod
    def _close(provider):
        close = getattr(provider, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                _LOG.warning("Closing a replaced mail account provider failed")

    def close(self):
        """Close the providers of the handed-over accounts. The environment's Fastmail provider belongs to the engine service and is closed there."""
        with self._lock:
            entries, self._registered = list(self._registered.values()), {}
        for entry in entries:
            self._close(entry.provider)


__all__ = ["ACCOUNT_RECORD", "Account", "AccountError", "Accounts", "FASTMAIL_ID", "FastmailRecord", "GmailRecord", "STATES",
    "safe_code", "state_for"]
