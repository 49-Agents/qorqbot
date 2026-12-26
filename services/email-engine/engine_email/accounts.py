import hashlib
import hmac
import json
import logging
import re
import threading
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, TypeAdapter, field_validator

from .account import ACCOUNT_ID, AccountMailService
from .fastmail import Fastmail, ProviderError, own_address
from .models import LINE_BREAKS, Email, FastmailAccountSettings, Strict

FASTMAIL_ID = "fastmail"  # The Fastmail account of the environment; any other id was registered at run time.
STATES = ("ready", "reconnect_required", "unreachable")
LOG = logging.getLogger(__name__)


class AccountError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def credential(value):
    if LINE_BREAKS.search(value):
        raise ValueError("Invalid credential")
    return value


class Record(Strict):
    model_config = ConfigDict(hide_input_in_errors=True)

    def _digest(self, *values):
        return hashlib.sha256(json.dumps(values).encode()).digest()


class GmailRecord(Record):
    kind: Literal["gmail"]
    address: Email
    client_id: str = Field(min_length=1, max_length=512, repr=False)
    client_secret: str = Field(min_length=1, max_length=512, repr=False)
    refresh_token: str = Field(min_length=1, max_length=2048, repr=False)

    credentials = field_validator("client_id", "client_secret", "refresh_token")(credential)

    def fingerprint(self):
        return self._digest(self.address, self.client_id, self.client_secret, self.refresh_token)


class FastmailRecord(Record):
    kind: Literal["fastmail"]
    account_id: str
    api_token: str = Field(min_length=1, max_length=512, repr=False)
    jmap_account_id: str | None = Field(default=None, pattern=ACCOUNT_ID)

    credentials = field_validator("api_token")(credential)

    def fingerprint(self):
        return self._digest("fastmail", self.api_token, self.jmap_account_id)


ACCOUNT_RECORD = TypeAdapter(Annotated[GmailRecord | FastmailRecord, Field(discriminator="kind")])


def state_for(error):
    refused = getattr(error, "code", None) == "reconnect_required" or getattr(error, "status", None) == 401
    return "reconnect_required" if refused else "unreachable"


def safe_code(error):
    """The error's code when it is a plain word that may be logged."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and re.fullmatch(r"\w{1,60}", code) else "unavailable"


class Account:
    def __init__(self, account_id, kind, provider, service, *, address=None, fingerprint=None):
        self.account_id, self.kind, self.provider, self.service = account_id, kind, provider, service
        self._address, self.fingerprint = address, fingerprint
        self.state = "ready"
        self.lock = threading.Lock()  # Held for a whole arrival pass.
        self.removed = False

    def resolved_address(self):
        if not self._address:
            session = self.provider.session()
            self._address = own_address(session.get("username") if isinstance(session, dict) else None) or next(filter(None, (
                own_address(item.get("email")) for item in self.provider.account_identities() if isinstance(item, dict))), None)
        if not self._address:
            raise ProviderError("account_address_unknown")
        return self._address

    def address_or_empty(self):
        try:
            return self.resolved_address()
        except Exception:
            return ""

    def public(self):
        return {"account_id": self.account_id, "kind": self.kind, "address": self.address_or_empty(), "state": self.state}

    def observe(self, error=None):
        """Records what a request of a user proved; a passing failure is left to the arrival pass."""
        state = "ready" if error is None else state_for(error)
        if state != "unreachable":
            self.state = state


class Accounts:
    def __init__(self, settings, store, *, fastmail=None, gmail_factory=None, fastmail_factory=None):
        """fastmail is the (provider, service) pair of the environment's account, if there is one."""
        self.settings, self.store = settings, store
        self._gmail_factory, self._fastmail_factory = gmail_factory, fastmail_factory
        self._lock = threading.RLock()
        self._registered = {}
        self._fastmail = Account(FASTMAIL_ID, "fastmail", *fastmail) if fastmail is not None else None

    @property
    def fastmail(self):
        return self._fastmail

    def _reserved(self, account_id):
        return account_id in {FASTMAIL_ID, self.store.bound_account_id()}

    def get(self, account_id):
        with self._lock:
            return self._registered.get(account_id) or (self._fastmail if self._reserved(account_id) else None)

    def snapshot(self):
        with self._lock:
            entries = [self._registered[key] for key in sorted(self._registered)]
        return entries if self._fastmail is None else [self._fastmail, *entries]

    def listing(self):
        return [entry.public() for entry in self.snapshot()]

    def _gmail(self, account_id, record):
        factory = self._gmail_factory
        if factory is None:
            try:
                from .gmail import Gmail as factory
            except ImportError as exc:
                raise AccountError("gmail_not_available", 501) from exc
        return factory(account_id, record.address, record.client_id, record.client_secret, record.refresh_token,
            timeout=self.settings.timeout)

    def _fastmail_provider(self, account_id, record):
        return (self._fastmail_factory or Fastmail)(FastmailAccountSettings(api_token=record.api_token,
            account_id=record.jmap_account_id or "", timeout=self.settings.timeout))

    def put(self, account_id, record):
        """Registers or replaces an account; returns (account, changed)."""
        return (self.put_fastmail if isinstance(record, FastmailRecord) else self.put_gmail)(account_id, record)

    def put_gmail(self, account_id, record):
        return self._register(account_id, record, self._gmail, record.address)

    def put_fastmail(self, account_id, record):
        return self._register(account_id, record, self._fastmail_provider)

    def _register(self, account_id, record, build, address=None):
        if not isinstance(account_id, str) or not re.fullmatch(ACCOUNT_ID, account_id):
            raise AccountError("invalid_account_id")
        if self._reserved(account_id):
            raise AccountError("account_id_reserved", 409)
        if getattr(record, "account_id", account_id) != account_id:
            raise AccountError("invalid_account")
        fingerprint = record.fingerprint()
        with self._lock:
            current = self._registered.get(account_id)
            if current and current.kind == record.kind and hmac.compare_digest(current.fingerprint, fingerprint):
                return current, False
            try:
                provider = build(account_id, record)
            except (ValueError, TypeError, ProviderError) as exc:
                raise AccountError("invalid_account") from exc
            service = AccountMailService(self.settings, self.store, provider, account_key=account_id, protected=set)
            entry = self._registered[account_id] = Account(account_id, record.kind, provider, service,
                address=address, fingerprint=fingerprint)
        if current:
            self._close(current.provider)
        return entry, True

    def remove(self, account_id):
        """Forgets a registered account and its arrival position; False when there was none."""
        if self._reserved(account_id):
            raise AccountError("account_not_removable", 409)
        with self._lock:
            entry = self._registered.pop(account_id, None)
        if entry is None:
            self.store.forget_arrival_cursor(account_id)
            return False
        with entry.lock:  # A pass in flight ends first, so it cannot save its position afterwards.
            entry.removed = True
            self.store.forget_arrival_cursor(account_id)
        self._close(entry.provider)
        return True

    @staticmethod
    def _close(provider):
        try:
            getattr(provider, "close", lambda: None)()
        except Exception:
            LOG.warning("Closing a replaced mail account provider failed")

    def close(self):
        """Closes the registered accounts; the environment's provider belongs to the email service."""
        with self._lock:
            entries, self._registered = self._registered.values(), {}
        for entry in entries:
            self._close(entry.provider)
