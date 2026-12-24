"""Setting Slack up under the extension contract: the key set-up of two secret values, and what follows a pair of keys Slack
accepts.

``SlackSetup`` is the extension's ``setup_handler``. It is Qorqbot's ``KeySetup`` for the two values of the manifest, the
app-level token (``app_token``, ``xapp-``) and the User OAuth Token (``user_token``, ``xoxp-``), which the owner types on the
Slack card or Ordubashy hands in with ``extensions_setup``. Qorqbot supplies the card, the tool and the status; this module
supplies what is Slack's own:

* the check, before anything is saved: both keys are the kind they should be, Slack accepts the user key (``auth.test``, which
  also names the workspace and the person) and the app key (``apps.connections.open``, which proves it and Socket Mode; the
  address is discarded), and there is an Ordubashy to connect it for. Then the background worker of the ``slack.send``
  program is registered and the owner's ``slack_send`` Signoff grant is made (the send policy is default deny, as
  WhatsApp's is). Keys Slack refuses are not saved, and a connection that was ready stays exactly as it was;
* after the keys are saved, ``connection.json`` beside them: the workspace and the person, the configured Ordubashy of that
  moment, and when. A running listener then restarts on the new keys, and a replaced user key is ended at Slack, best effort;
* disconnect: the listener stops, the user key is revoked (best effort), and both files are removed.

The keys are never put into a result, an error, a log line or the dashboard: every refusal is a fixed sentence that quotes
nothing, and every Slack error the client raises is already free of tokens.

The listener is the extension's one service (``slack_listener``). Qorqbot runs it only while Slack is ready and switched on
for an agent, so switching it off stops it and the connection is kept."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import threading

from qorqut_operations.contracts import DomainError

from qorqut.extension_contract import SetupField
from qorqut.extension_setup import SET_UP_AGAIN, KeySetup
from qorqut.extensions import SetupStatus

from . import client, store
from .operations import OPERATION

LOG = logging.getLogger(__name__)

FIELDS = (SetupField("app_token", "Slack app token", True), SetupField("user_token", "Slack user token", True))
APP_PREFIX, USER_PREFIX = "xapp-", "xoxp-"
MAX_KEY = 512

WRONG_KIND = ("Those are not the two Slack keys: the app token starts with xapp- and the User OAuth Token starts with xoxp-.")
NOT_ACCEPTED = "Slack did not accept these keys. Check them and type them again."
UNREACHABLE = "Slack could not be checked. Try again in a moment."
NO_IDENTITY = "Slack did not say which workspace and person these keys belong to."
NO_ORDUBASHY = "Slack is connected for the owner's Ordubashy, and there is none to connect it for yet."
# What the card shows when Slack no longer accepts the saved app key (the listener found out; see ``RuntimeHost.attention``).
RECONNECT_NOTE = "Slack no longer accepts the saved keys. Type the two Slack keys again."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class SlackSetup(KeySetup):
    """``SlackSetup(folder, fields, *, host, listener, root, client_factory=client.Slack, open_url=client.open_socket_url)``.

    ``folder`` is Slack's ``PrivateFolder`` and ``root`` the instance folder the tools read the record from. ``host`` supplies
    ``coordinator()``, ``register_worker()`` and ``grant(agent_id)``; ``listener`` is the Socket Mode listener, restarted
    after a replacement and stopped by a disconnect. Both Slack clients are injectable for tests."""

    def __init__(self, folder, fields, *, host, listener, root, client_factory=client.Slack, open_url=client.open_socket_url):
        super().__init__(folder, fields, self.verify)
        self.host, self.listener, self.root = host, listener, root
        self.client_factory, self.open_url = client_factory, open_url
        self.lock = threading.RLock()
        self._found = None

    # -- the state ---------------------------------------------------------------------------------------------------
    def status(self) -> SetupStatus:
        """Ready only while both files are there and read safely; only one of them, or a file that cannot be read, needs
        the keys typed again."""
        with self.lock:
            try:
                record = store.load(self.root)
                saved = store.present(self.root)
            except DomainError:
                return SetupStatus("needs_attention", SET_UP_AGAIN)
        if record is not None:
            return SetupStatus("ready")
        return SetupStatus("needs_attention", SET_UP_AGAIN) if any(saved) else SetupStatus("not_set_up")

    # -- checking the keys -------------------------------------------------------------------------------------------
    @staticmethod
    def check_keys(app_token, user_token) -> None:
        """Fixed refusals that never quote a value."""
        for token, prefix in ((app_token, APP_PREFIX), (user_token, USER_PREFIX)):
            if not isinstance(token, str) or not token.startswith(prefix) or not len(prefix) < len(token) <= MAX_KEY:
                raise DomainError("invalid_key", WRONG_KIND)

    def verify(self, values) -> None:
        """The check of ``KeySetup``: nothing is saved here. It leaves what ``accept`` saves after the keys in ``_found``."""
        app_token, user_token = values["app_token"], values["user_token"]
        self.check_keys(app_token, user_token)
        try:
            identity = self.client_factory(user_token).auth_test()
            self.open_url(app_token)       # proves the app-level key and Socket Mode; the address is single-use
        except DomainError as problem:
            if problem.code == "slack_reconnect_required":
                raise DomainError("invalid_key", NOT_ACCEPTED) from None
            raise DomainError(problem.code, problem.message, retryable=problem.retryable) from None
        except Exception:  # noqa: BLE001 - never an exception text: it could carry a key
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None
        if not all(isinstance(identity.get(key), str) and identity[key] for key in ("team_id", "team_name", "user_id", "user_name")):
            raise DomainError("slack_error", NO_IDENTITY)
        agent_id = self.host.coordinator()
        if not agent_id:
            raise DomainError("operation_unavailable", NO_ORDUBASHY)
        self.host.register_worker()        # before anything is saved: a failure here leaves the old connection untouched
        self.host.grant(agent_id)          # the owner's Signoff grant for slack_send; a deny already there is kept
        self._found = {"team_id": identity["team_id"], "team_name": identity["team_name"], "user_id": identity["user_id"],
                       "user_name": identity["user_name"], "agent_id": agent_id, "connected_at": _now()}

    # -- accepting them ----------------------------------------------------------------------------------------------
    def accept(self, values) -> SetupStatus:
        """Keep the two keys when ``verify`` accepts them, then the identity Slack named for them. Keys that are refused
        change nothing: the saved keys, the identity and a running listener all stay as they were."""
        with self.lock:
            self._found = None
            previous = self._previous()
            try:
                outcome = super().accept(values)
                found = self._found
            finally:
                self._found = None
            if found is None:
                return outcome                 # refused: nothing was saved
            store.save_identity(self.root, found)
            if self.listener.running():
                self._stop_listener()
                self.listener.start()          # the keys it connects with are the new ones
            if previous is not None and previous["user_token"] != values["user_token"]:
                self._revoke(previous["user_token"], "the replaced user key")
            LOG.info("Slack connected")
            return self.status()

    def _stop_listener(self):
        """For a set-up step, which goes on either way: the thread was told to end and will."""
        try:
            self.listener.stop()
        except TimeoutError:
            LOG.warning("The Slack listener is still ending")

    def disconnect(self) -> SetupStatus:
        with self.lock:
            previous = self._previous()        # an unreadable record cannot be revoked; it is still removed below
            self._stop_listener()
            if previous is not None:
                self._revoke(previous["user_token"], "the user key")
            store.delete(self.root)
            outcome = super().disconnect()
            LOG.info("Slack disconnected")
            return outcome

    def _previous(self) -> dict | None:
        try:
            return store.load(self.root)
        except DomainError:
            return None

    def _revoke(self, user_token, what):
        try:
            self.client_factory(user_token).revoke()
        except Exception:  # noqa: BLE001 - best effort; the connection stands or goes whatever Slack answers
            LOG.info("Slack did not confirm the revocation of %s", what)


class RuntimeHost:
    """What connecting needs from the running installation."""

    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
        """The configured Ordubashy, or None when there is none that can act."""
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def register_worker(self):
        """The maintenance step of every new program: create missing system workers, never reactivate a disabled one."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow)

    @staticmethod
    def _profile(uow, agent_id):
        row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "Ordubashy's profile was not found")
        return row["revision"], json.loads(row["profile_json"]).get("tool_policy", {}).get("overrides", {})

    def grant(self, agent_id) -> bool:
        """The owner's grant of ``slack_send`` (mode signoff) on the Ordubashy profile, made as the installation owner through
        ``permissions_set``. An explicit decision already there, a deny included, is left as it is."""
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            revision, overrides = self._profile(uow, agent_id)
        if OPERATION in overrides:
            return overrides[OPERATION] != "deny"
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=GLOBAL_CAPABILITIES, source="dashboard"),
            "permissions_set", {"agent_id": agent_id, "overrides": {**overrides, OPERATION: "signoff"}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"slack-setup-grant-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", "The Slack send grant was not saved")
        return True

    def attention(self, note):
        """Show Slack as needing attention, with ``note``, on its card and to Ordubashy. Qorqbot then stops the listener, and
        the owner's next accepted keys make it ready again."""
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is None:
            return
        with self.runtime.database.transaction() as uow:
            registry.set_status(store.ID, "needs_attention", note, uow=uow)
