"""Setting Fastmail up under the extension contract: the key set-up of one secret value, and what follows a token Fastmail
accepts.

``FastmailSetup`` is the extension's ``setup_handler``. It is Qorqbot's ``KeySetup`` for the one value of the manifest, the
Fastmail API token (``api_token``), which the owner types on the Fastmail card or Ordubashy hands in with
``extensions_setup``. Qorqbot supplies the card, the tool and the status; this module supplies what is Fastmail's own:

* the check, before anything is saved: the token is one line of printable characters, Fastmail's JMAP session accepts it and
  shows mail and sending access that is not read-only (the session also names the address and the JMAP account), and there is
  an Ordubashy to connect it for. Then the background worker of the ``fastmail.account_mutation`` program is registered (made
  active again after a disconnect) and the owner's ``manage_fastmail`` grant is made on Ordubashy's profile. A token Fastmail
  refuses is not saved, and a connection that was ready stays exactly as it was;
* after the token is saved, ``connection.json`` beside it: the address and the JMAP account id. The account is then handed to
  the built-in email engine at once (best effort: the engine's own hand-over asks ``mail_accounts`` again every minute);
* disconnect: the account is taken out of the engine (best effort), the grant is taken back, the program's worker is set
  inactive and both files are removed. The token itself stays valid at Fastmail until the owner deletes it there.

The token is never put into a result, an error, a log line or the dashboard: every refusal is a fixed sentence that quotes
nothing, and nothing here keeps the text of an exception that could carry a header."""

from __future__ import annotations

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


class FastmailSetup(KeySetup):
    """``FastmailSetup(folder, fields, *, host, transport=None)``.

    ``folder`` is Fastmail's ``PrivateFolder``. ``host`` supplies ``coordinator()``, ``engine()``, ``register_worker(reactivate)``,
    ``retire_worker()``, ``grant(agent_id)`` and ``revoke(agent_id)``. ``transport`` is an optional ``httpx`` transport for
    Fastmail's session address (tests)."""

    def __init__(self, folder, fields, *, host, transport=None):
        super().__init__(folder, fields, self.verify)
        self.host, self.transport = host, transport
        self.lock = threading.RLock()
        self._found = None

    # -- the state ---------------------------------------------------------------------------------------------------
    def status(self) -> SetupStatus:
        """Ready only while both files are there and read safely; only one of them, or a file that cannot be read, needs
        the token handed in again."""
        with self.lock:
            try:
                record = store.load(self.folder)
                saved = store.present(self.folder)
            except DomainError:
                return SetupStatus("needs_attention", SET_UP_AGAIN)
        if record is not None:
            return SetupStatus("ready", REFUSED if self._refused(record) else "")
        return SetupStatus("needs_attention", SET_UP_AGAIN) if any(saved) else SetupStatus("not_set_up")

    def _refused(self, record) -> bool:
        """Whether Fastmail refuses the saved token, by the engine's own word; False when the engine cannot say (not running)."""
        try:
            states = {item.get("account_id"): item.get("state") for item in self.host.engine().accounts()}
        except Exception:  # noqa: BLE001 - never an exception text, and status never fails because the engine does
            return False
        return states.get(store.registry_id(record["jmap_account_id"])) == "reconnect_required"

    def connection(self) -> dict | None:
        """The connected account's public record plus the engine's ``account_id`` for it, or None when nothing is connected
        (also when the saved files cannot be used: the tools then say so, and ``status`` says needs attention)."""
        record = self._record()
        return store.public(record) if record is not None else None

    def accounts(self) -> tuple:
        """The Fastmail account for the built-in email engine: asked after every engine start; ``()`` while not connected."""
        record = self._record()
        if record is None:
            return ()
        return ({"kind": "fastmail", "account_id": store.registry_id(record["jmap_account_id"]),
                 "api_token": record["api_token"]},)

    # -- checking the token ------------------------------------------------------------------------------------------
    def session(self, token) -> dict:
        """Fastmail's JMAP session for ``token``: the account, the address and what the token allows. Fixed refusals that
        never quote the token or anything Fastmail sent."""
        try:
            with httpx.Client(timeout=30, follow_redirects=False, trust_env=False, transport=self.transport) as client:
                with client.stream("GET", SESSION, headers={"Authorization": "Bearer " + token}) as response:
                    status = response.status_code
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_SESSION_BYTES:
                            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True)
        except httpx.HTTPError:
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None
        if status in (401, 403):
            raise DomainError("invalid_key", NOT_ACCEPTED)
        if status != 200:
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True)
        try:
            data = json.loads(bytes(body))
        except (ValueError, UnicodeError):
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None
        if not isinstance(data, dict):
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True)
        return data

    @staticmethod
    def identity(data) -> dict:
        """The address and the JMAP account of a session, when the token reaches mail and sending and is not read-only; the
        same test the email engine's provider makes before it serves the account."""
        primary = data.get("primaryAccounts")
        account = primary.get(MAIL) if isinstance(primary, dict) else None
        accounts = data.get("accounts")
        available = accounts.get(account) if isinstance(accounts, dict) and isinstance(account, str) else None
        capabilities = data.get("capabilities")
        held = available.get("accountCapabilities") if isinstance(available, dict) else None
        if not (isinstance(account, str) and account and isinstance(capabilities, dict) and isinstance(held, dict)
                and {CORE, MAIL, SUBMISSION} <= set(capabilities) and {MAIL, SUBMISSION} <= set(held)
                and not available.get("isReadOnly")):
            raise DomainError("fastmail_access_required", ACCESS_REQUIRED)
        address = data.get("username")
        if not (isinstance(address, str) and "@" in address and 3 <= len(address.strip()) <= 254):
            raise DomainError("fastmail_error", NO_IDENTITY)
        return {"address": address.strip().lower(), "jmap_account_id": account}

    def verify(self, values) -> None:
        """The check of ``KeySetup``: nothing is saved here. It leaves what ``accept`` saves after the token in ``_found``."""
        token = values["api_token"]
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise DomainError("invalid_key", WRONG_KIND)
        found = self.identity(self.session(token))
        agent_id = self.host.coordinator()
        if not agent_id:
            raise DomainError("operation_unavailable", NO_ORDUBASHY)
        self.host.register_worker(reactivate=True)   # before anything is saved: a failure here leaves the old connection untouched
        self.host.grant(agent_id)                    # the owner's grant of manage_fastmail; one already there is left as it is
        self._found = found

    # -- accepting it ------------------------------------------------------------------------------------------------
    def accept(self, values) -> SetupStatus:
        """Keep the token when ``verify`` accepts it, then the address and account Fastmail named for it. A token that is
        refused changes nothing: the saved token and the identity stay as they were."""
        with self.lock:
            self._found = None
            previous = self._record()
            try:
                outcome = super().accept(values)
                found = self._found
            finally:
                self._found = None
            if found is None:
                return outcome                 # refused: nothing was saved
            store.save_identity(self.folder, found)
            if previous is not None and store.registry_id(previous["jmap_account_id"]) != store.registry_id(found["jmap_account_id"]):
                self._forget(store.registry_id(previous["jmap_account_id"]))     # a token of another account replaced the old one
            self._hand_over()
            LOG.info("Fastmail connected")
            return self.status()

    def disconnect(self) -> SetupStatus:
        with self.lock:
            previous = self._record()        # an unreadable record cannot be named to the engine; it is still removed below
            if previous is not None:
                self._release(store.registry_id(previous["jmap_account_id"]))
            store.delete(self.folder)
            outcome = super().disconnect()
            LOG.info("Fastmail disconnected")
            return outcome

    def _record(self) -> dict | None:
        """The saved record, or None when there is none or it cannot be used."""
        try:
            return store.load(self.folder)
        except DomainError:
            return None

    def _forget(self, account_id):
        """Take an account that is no longer connected out of the engine. Best effort."""
        try:
            self.host.engine().delete_account(account_id)
        except Exception:  # noqa: BLE001 - never an exception text
            LOG.info("Fastmail could not take back the engine's old account")

    def _hand_over(self):
        """Give the engine the account at once, so a replaced token reaches it without waiting for its next restart. Best
        effort: a refusal is not the owner's trouble here; the engine's own hand-over asks ``accounts`` again every minute."""
        for record in self.accounts():
            try:
                self.host.engine().put_account(record)
            except Exception:  # noqa: BLE001 - never an exception text: it could carry the token
                LOG.info("The email engine did not take the Fastmail account now; it is handed over again later")

    def _release(self, account_id):
        """Take the account out of the engine, the grant back from Ordubashy and the program's worker out of use. Each step
        is best effort and independent: the files are removed whatever happens here."""
        def revoke():
            agent_id = self.host.coordinator()
            if agent_id:
                self.host.revoke(agent_id)
        steps = (("the engine", lambda: self.host.engine().delete_account(account_id)),
                 ("the grant", revoke), ("the worker", self.host.retire_worker))
        for name, step in steps:
            try:
                step()
            except Exception:  # noqa: BLE001 - never an exception text
                LOG.info("Fastmail could not take back %s", name)


class RuntimeHost:
    """What connecting needs from the running installation."""

    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
        """The configured Ordubashy, or None when there is none that can act."""
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def engine(self):
        """The built-in email engine's client."""
        from qorqut.mail_engine.client import Engine
        return Engine(self.runtime.paths)

    def register_worker(self, reactivate=False):
        """The maintenance step of the new program: the missing system workers are created, and with ``reactivate`` the
        program's own worker that a disconnect set inactive is made active again. Nobody else's worker changes."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow, reactivate=(PROGRAM,) if reactivate else ())

    def retire_worker(self):
        """Set the program's worker inactive: Fastmail was disconnected, so nothing is proposed or run for it until it is
        connected again. The worker's principal stays, as the jobs it ran refer to it."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            return False
        with self.runtime.database.transaction() as uow:
            return authority.retire_worker(PROGRAM, uow)

    def _change(self, agent_id, changed, key, refusal):
        """``agents_update`` of the profile's Global capabilities, made as the installation owner. ``changed(held, allowed)``
        gives the new list, or None when nothing is to be written."""
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        allowed = GLOBAL_CAPABILITIES | frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "Ordubashy's profile was not found")
        held = [name for name in json.loads(row["profile_json"]).get("scope", {}).get("global_capabilities", ()) if name in allowed]
        wanted = changed(held, allowed)
        if wanted is None:
            return False
        revision = row["revision"]
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"),
            "agents_update", {"agent_id": agent_id, "changes": {"scope": {"kind": "ecosystem", "global_capabilities": sorted(wanted)}}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"{key}-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", refusal)
        return True

    def grant(self, agent_id) -> bool:
        """The owner's grant of ``manage_fastmail`` on the profile of ``agent_id``. A capability already there, or one this
        installation does not know, is left alone; whether anything was written."""
        return self._change(agent_id, lambda held, allowed: {*held, CAPABILITY} if CAPABILITY in allowed and CAPABILITY not in held else None,
                            "fastmail-setup-grant", "The Fastmail access grant was not saved")

    def revoke(self, agent_id) -> bool:
        """The owner's taking back of ``manage_fastmail`` from the profile of ``agent_id``; whether anything was written."""
        return self._change(agent_id, lambda held, allowed: {name for name in held if name != CAPABILITY} if CAPABILITY in held else None,
                            "fastmail-setup-revoke", "The Fastmail access was not taken back")
