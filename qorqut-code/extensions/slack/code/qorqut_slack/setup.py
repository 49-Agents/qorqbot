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

LOG = logging.getLogger(__name__)  # no result, error or log line may hold a key

FIELDS = (SetupField("app_token", "Slack app token", True), SetupField("user_token", "Slack user token", True))
APP_PREFIX, USER_PREFIX = "xapp-", "xoxp-"
MAX_KEY = 512

WRONG_KIND = "Those are not the two Slack keys: the app token starts with xapp- and the User OAuth Token starts with xoxp-."
NOT_ACCEPTED = "Slack did not accept these keys. Check them and type them again."
UNREACHABLE = "Slack could not be checked. Try again in a moment."
NO_IDENTITY = "Slack did not say which workspace and person these keys belong to."
NO_ORDUBASHY = "Slack is connected for the owner's Ordubashy, and there is none to connect it for yet."
RECONNECT_NOTE = "Slack no longer accepts the saved keys. Type the two Slack keys again."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class SlackSetup(KeySetup):
    def __init__(self, folder, fields, *, host, listener, root, client_factory=client.Slack,
                 open_url=client.open_socket_url):
        super().__init__(folder, fields, self.verify)
        self.host, self.listener, self.root = host, listener, root
        self.client_factory, self.open_url = client_factory, open_url
        self.lock = threading.RLock()
        self._found = None  # the identity verify leaves for accept

    def status(self) -> SetupStatus:
        with self.lock:
            try:
                record, saved = store.load(self.root), store.present(self.root)
            except DomainError:
                return SetupStatus("needs_attention", SET_UP_AGAIN)
        if record is not None:
            return SetupStatus("ready")
        return SetupStatus("needs_attention", SET_UP_AGAIN) if any(saved) else SetupStatus("not_set_up")

    @staticmethod
    def check_keys(app_token, user_token) -> None:
        for token, prefix in ((app_token, APP_PREFIX), (user_token, USER_PREFIX)):
            if not isinstance(token, str) or not token.startswith(prefix) or not len(prefix) < len(token) <= MAX_KEY:
                raise DomainError("invalid_key", WRONG_KIND)

    def verify(self, values) -> None:
        app_token, user_token = values["app_token"], values["user_token"]
        self.check_keys(app_token, user_token)
        try:
            identity = self.client_factory(user_token).auth_test()
            self.open_url(app_token)  # proves the app key and Socket Mode
        except DomainError as problem:
            if problem.code == "slack_reconnect_required":
                raise DomainError("invalid_key", NOT_ACCEPTED) from None
            raise DomainError(problem.code, problem.message, retryable=problem.retryable) from None
        except Exception:  # its text could carry a key
            raise DomainError("operation_unavailable", UNREACHABLE, retryable=True) from None
        keys = store.IDENTITY[:4]
        if not all(isinstance(identity.get(key), str) and identity[key] for key in keys):
            raise DomainError("slack_error", NO_IDENTITY)
        agent_id = self.host.coordinator()
        if not agent_id:
            raise DomainError("operation_unavailable", NO_ORDUBASHY)
        # Both before anything is saved: a failure leaves the old connection as it was.
        self.host.register_worker()
        self.host.grant(agent_id)
        self._found = {**{key: identity[key] for key in keys}, "agent_id": agent_id, "connected_at": _now()}

    def accept(self, values) -> SetupStatus:
        with self.lock:
            self._found, previous = None, self._previous()
            try:
                outcome = super().accept(values)
            finally:
                found, self._found = self._found, None
            if found is None:
                return outcome  # refused: nothing was saved
            store.save_identity(self.root, found)
            if self.listener.running():
                self._stop_listener()
                self.listener.start()
            if previous is not None and previous["user_token"] != values["user_token"]:
                self._revoke(previous["user_token"], "the replaced user key")
            LOG.info("Slack connected")
            return self.status()

    def _stop_listener(self) -> None:
        try:
            self.listener.stop()
        except TimeoutError:
            LOG.warning("The Slack listener is still ending")

    def disconnect(self) -> SetupStatus:
        with self.lock:
            previous = self._previous()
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
        except Exception:  # best effort
            LOG.info("Slack did not confirm the revocation of %s", what)


class RuntimeHost:
    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def register_worker(self):
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow)

    @staticmethod
    def _profile(uow, agent_id):
        """(revision, tool policy overrides)"""
        row = uow.connection.execute(
            "SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "Ordubashy's profile was not found")
        return row["revision"], json.loads(row["profile_json"]).get("tool_policy", {}).get("overrides", {})

    def grant(self, agent_id) -> bool:
        """Grant ``slack_send`` as the installation owner; a decision already there, a deny included, stays."""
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
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is not None:
            with self.runtime.database.transaction() as uow:
                registry.set_status(store.ID, "needs_attention", note, uow=uow)
