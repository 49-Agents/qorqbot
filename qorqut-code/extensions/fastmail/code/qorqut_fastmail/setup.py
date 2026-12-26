"""Key set-up of the Fastmail API token. No result, error or log line may carry the token or exception text."""

import json
import logging
import re
import threading

import httpx

from qorqut_operations.contracts import DomainError

from qorqut.extension_contract import SetupField
from qorqut.extension_setup import SET_UP_AGAIN, KeySetup
from qorqut.extensions import SetupStatus

from . import store
from .operations import CAPABILITY, PROGRAM

LOG = logging.getLogger(__name__)

FIELDS = (SetupField("api_token", "Fastmail API token", True),)
SESSION = "https://api.fastmail.com/jmap/session"
CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"
TOKEN = re.compile(r"[!-~]{8,512}")
MAX_SESSION_BYTES = 1024 * 1024

WRONG_KIND = "That is not a Fastmail API token: it is one line with no spaces."
NOT_ACCEPTED = "Fastmail did not accept this token. Check it and hand it in again."
UNREACHABLE = "Fastmail could not be checked. Try again in a moment."
ACCESS_REQUIRED = ("This token must allow mail and sending and must not be read-only. Make a new token with that access in "
                   "Fastmail and hand it in again.")
NO_IDENTITY = "Fastmail did not say which account this token belongs to."
REFUSED = "Fastmail no longer accepts the saved token. Hand in a new one."
NO_ORDUBASHY = "Fastmail is connected for the owner's Ordubashy, and there is none to connect it for yet."


def _unreachable():
    return DomainError("operation_unavailable", UNREACHABLE, retryable=True)


def _attempt(step, *message):
    try:
        step()
    except Exception:  # noqa: BLE001
        LOG.info(*message)


class FastmailSetup(KeySetup):
    def __init__(self, folder, fields, *, host, transport=None):
        super().__init__(folder, fields, self.verify)
        self.host, self.transport = host, transport
        self.lock = threading.RLock()
        self._found = None

    def _record(self):
        try:
            return store.load(self.folder)
        except DomainError:
            return None

    def status(self):
        with self.lock:
            try:
                record, saved = store.load(self.folder), store.present(self.folder)
            except DomainError:
                return SetupStatus("needs_attention", SET_UP_AGAIN)
        if record is None:
            return SetupStatus("needs_attention", SET_UP_AGAIN) if any(saved) else SetupStatus("not_set_up")
        try:
            states = {item.get("account_id"): item.get("state") for item in self.host.engine().accounts()}
        except Exception:  # noqa: BLE001
            states = {}
        refused = states.get(store.registry_id(record["jmap_account_id"])) == "reconnect_required"
        return SetupStatus("ready", REFUSED if refused else "")

    def connection(self):
        record = self._record()
        return None if record is None else store.public(record)

    def accounts(self):
        if (record := self._record()) is None:
            return ()
        return ({"kind": "fastmail", "account_id": store.registry_id(record["jmap_account_id"]),
                 "api_token": record["api_token"]},)

    def session(self, token):
        try:
            with httpx.Client(timeout=30, follow_redirects=False, trust_env=False, transport=self.transport) as client:
                with client.stream("GET", SESSION, headers={"Authorization": "Bearer " + token}) as response:
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_SESSION_BYTES:
                            raise _unreachable()
        except httpx.HTTPError:
            raise _unreachable() from None
        if response.status_code in (401, 403):
            raise DomainError("invalid_key", NOT_ACCEPTED)
        try:
            data = json.loads(bytes(body)) if response.status_code == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise _unreachable()
        return data

    @staticmethod
    def identity(data):
        def mapping(value):
            return value if isinstance(value, dict) else {}

        account = mapping(data.get("primaryAccounts")).get(MAIL)
        available = mapping(mapping(data.get("accounts")).get(account) if isinstance(account, str) else None)
        capabilities, held = data.get("capabilities"), available.get("accountCapabilities")
        if not (isinstance(account, str) and account and isinstance(capabilities, dict) and isinstance(held, dict)
                and {CORE, MAIL, SUBMISSION} <= set(capabilities) and {MAIL, SUBMISSION} <= set(held)
                and not available.get("isReadOnly")):
            raise DomainError("fastmail_access_required", ACCESS_REQUIRED)
        address = data.get("username")
        if not (isinstance(address, str) and "@" in address and 3 <= len(address.strip()) <= 254):
            raise DomainError("fastmail_error", NO_IDENTITY)
        return {"address": address.strip().lower(), "jmap_account_id": account}

    def verify(self, values):
        """KeySetup's check before saving; leaves the identity in _found for accept."""
        token = values["api_token"]
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise DomainError("invalid_key", WRONG_KIND)
        found = self.identity(self.session(token))
        if not (agent_id := self.host.coordinator()):
            raise DomainError("operation_unavailable", NO_ORDUBASHY)
        self.host.register_worker(reactivate=True)      # first: a failure leaves the old connection untouched
        self.host.grant(agent_id)
        self._found = found

    def accept(self, values):
        with self.lock:
            self._found = None
            previous = self._record()
            try:
                outcome = super().accept(values)
                found = self._found
            finally:
                self._found = None
            if found is None:
                return outcome
            store.save_identity(self.folder, found)
            old = previous and store.registry_id(previous["jmap_account_id"])
            if old and old != store.registry_id(found["jmap_account_id"]):
                _attempt(lambda: self.host.engine().delete_account(old), "Fastmail could not take back the engine's old account")
            for record in self.accounts():
                _attempt(lambda: self.host.engine().put_account(record),
                         "The email engine did not take the Fastmail account now; it is handed over again later")
            LOG.info("Fastmail connected")
            return self.status()

    def disconnect(self):
        def revoke():
            if agent_id := self.host.coordinator():
                self.host.revoke(agent_id)

        with self.lock:
            if previous := self._record():
                account_id = store.registry_id(previous["jmap_account_id"])
                for name, step in (("the engine", lambda: self.host.engine().delete_account(account_id)),
                                   ("the grant", revoke), ("the worker", self.host.retire_worker)):
                    _attempt(step, "Fastmail could not take back %s", name)
            store.delete(self.folder)
            outcome = super().disconnect()
            LOG.info("Fastmail disconnected")
            return outcome


class RuntimeHost:
    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def engine(self):
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def register_worker(self, reactivate=False):
        if (authority := getattr(self.runtime.programs, "authority", None)) is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow, reactivate=(PROGRAM,) if reactivate else ())

    def retire_worker(self):
        if (authority := getattr(self.runtime.programs, "authority", None)) is None:
            return False
        with self.runtime.database.transaction() as uow:
            return authority.retire_worker(PROGRAM, uow)

    def _change(self, agent_id, add, key, refusal):
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal

        allowed = GLOBAL_CAPABILITIES | frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?",
                                         (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "Ordubashy's profile was not found")
        profile = json.loads(row["profile_json"])
        held = {name for name in profile.get("scope", {}).get("global_capabilities", ()) if name in allowed}
        if CAPABILITY not in allowed or (CAPABILITY in held) == add:
            return False
        revision = row["revision"]
        changes = {"scope": {"kind": "ecosystem", "global_capabilities": sorted(held ^ {CAPABILITY})}}
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"),
            "agents_update", {"agent_id": agent_id, "changes": changes},
            InvocationOptions(expected_revision=revision, idempotency_key=f"{key}-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", refusal)
        return True

    def grant(self, agent_id):
        return self._change(agent_id, True, "fastmail-setup-grant", "The Fastmail access grant was not saved")

    def revoke(self, agent_id):
        return self._change(agent_id, False, "fastmail-setup-revoke", "The Fastmail access was not taken back")
