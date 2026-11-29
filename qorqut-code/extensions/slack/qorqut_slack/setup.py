"""Connecting the owner's Slack from a conversation: ``slack_setup`` and the ``slack_listener`` service object.

The extension ships in every installation and stays dormant until Ordubashy sets it up: no stored record, no listener thread
and nothing that contacts Slack. ``Setup`` is the whole lifecycle:

* ``start`` returns the app manifest and says which two keys Ordubashy brings back from the Slack pages;
* ``connect`` checks both keys (prefixes, ``auth.test`` with the user token, ``apps.connections.open`` with the app token),
  registers the background worker of the ``slack.send`` program, makes the owner's ``slack_send`` Signoff grant (the send
  policy is default deny, as WhatsApp's is), saves the private record and starts the listener. A failed
  check saves nothing and leaves an existing connection exactly as it was;
* ``disconnect`` revokes the user token (best effort), stops the listener and deletes the record.

The two keys are arguments of ``connect``. The engine keeps a call's arguments only in the in-memory plan of the running call
(a non-Signoff tool without file effects stores the input hash and the result, nothing else), so nothing here puts them into
a result, an error, a log line or the dashboard: the schema carries no limits or patterns (a schema message would quote the
value) and the checks use fixed messages. Every Slack error the client raises is already free of tokens.

``Setup`` is also the service object of ``slack_listener``: ``start``, ``stop`` and ``running`` as WhatsApp's setup is for its
receiver."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import threading

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, plain

from . import client, manifest, store
from .operations import OPERATION, PROGRAM

LOG = logging.getLogger(__name__)

TOOL = "slack_setup"
APP_PREFIX, USER_PREFIX = "xapp-", "xoxp-"
MAX_KEY = 512

NOTES = {
    "not_set_up": "Slack isn't connected.",
    "connected": "Slack is connected. Ordubashy can read your Slack, and a message is sent only after you approve it.",
    "needs_attention": "Slack is connected but needs attention. Ordubashy can reconnect it.",
}
ATTENTION = {
    "store_refused": "The saved Slack connection file can't be read safely on this computer.",
    "reconnect_required": "Slack no longer accepts the saved keys.",
    "stopped": "The Slack connection is not running.",
}
BRING_BACK = ("Bring back two keys: the app-level token (starts with xapp-, scope connections:write) and, after installing the "
              "app to the workspace, the User OAuth Token (starts with xoxp-).",
              "Pass them to connect as app_token and user_token; never repeat them in chat, notes or files.")
CONNECTED_NEXT = "Tell the owner in one line that Slack is connected and that any message you propose is sent only after they approve it."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Setup:
    """``Setup(paths, listener, host, *, client_factory=Slack, open_url=client.open_socket_url)``; ``paths.instance_root``
    locates the private record. ``host`` supplies ``register_worker()``, ``grant(agent_id)`` and ``send_ready(agent_id)``; both clients are injectable for tests."""

    def __init__(self, paths, listener, host, *, client_factory=client.Slack, open_url=client.open_socket_url):
        self.paths, self.listener, self.host = paths, listener, host
        self.client_factory, self.open_url = client_factory, open_url
        self.lock = threading.RLock()

    @property
    def root(self):
        return self.paths.instance_root

    # -- service lifecycle ---------------------------------------------------------------------------------------------
    def start(self):
        with self.lock:
            self.listener.start()      # dormant (no record) starts nothing

    def stop(self, timeout=5):
        self.listener.stop(timeout)

    def running(self) -> bool:
        return self.listener.running()

    # -- the state ---------------------------------------------------------------------------------------------------
    def status(self) -> dict:
        """``{state, note, workspace?, user?, connected_at?, reason?, listener?}``; never a key."""
        with self.lock:
            return self._status()

    def _status(self) -> dict:
        try:
            record = store.load(self.root)
        except DomainError:
            return {"state": "needs_attention", "reason": "store_refused", "note": ATTENTION["store_refused"]}
        if record is None:
            return {"state": "not_set_up", "note": NOTES["not_set_up"]}
        listener = self.listener.state()
        reason = (listener["last_error"] if listener["last_error"] in ("store_refused", "reconnect_required")
                  else None if self.listener.running() else "stopped")
        view = {"state": "needs_attention" if reason else "connected", "workspace": record["team_name"],
                "user": record["user_name"], "connected_at": record["connected_at"], "listener": listener}
        if reason:
            view.update(reason=reason, note=ATTENTION[reason])
        else:
            view["note"] = NOTES["connected"]
            view["sending_through_approval"] = bool(self.host.send_ready(record["agent_id"]))
        return view

    def begin(self) -> dict:
        """What ``start`` answers: the state, the manifest text and the two sentences about the keys to bring back."""
        return {**{key: value for key, value in self.status().items() if key in ("state", "note")},
                "manifest": manifest.text(), "bring_back": list(BRING_BACK)}

    # -- connect and disconnect --------------------------------------------------------------------------------------------
    @staticmethod
    def check_keys(app_token, user_token) -> None:
        """Fixed refusals that never quote a value."""
        for token, prefix, field in ((app_token, APP_PREFIX, "app_token"), (user_token, USER_PREFIX, "user_token")):
            if not isinstance(token, str) or not token.startswith(prefix) or not len(prefix) < len(token) <= MAX_KEY:
                raise DomainError("validation_error", f"The {field} is missing or is not the expected kind of Slack key",
                                  field_errors={field: "Not the expected kind of Slack key"})

    def connect(self, agent_id, app_token, user_token) -> dict:
        self.check_keys(app_token, user_token)
        with self.lock:
            try:
                identity = self.client_factory(user_token).auth_test()
                self.open_url(app_token)       # proves the app-level key and Socket Mode; the address is single-use
            except DomainError:
                raise
            except Exception:  # noqa: BLE001 - never an exception text: it could carry a key
                raise DomainError("operation_unavailable", "Slack could not be checked. Try again in a moment.", retryable=True) from None
            if not all(isinstance(identity.get(key), str) and identity[key]
                       for key in ("team_id", "team_name", "user_id", "user_name")):
                raise DomainError("slack_error", "Slack did not say which workspace and person these keys belong to")
            self.host.register_worker()        # before saving: a failure here leaves the old connection untouched
            self.host.grant(agent_id)          # the owner's Signoff grant for slack_send; a deny already there is kept
            record = {"team_id": identity["team_id"], "team_name": identity["team_name"], "user_id": identity["user_id"],
                      "user_name": identity["user_name"], "agent_id": agent_id, "app_token": app_token,
                      "user_token": user_token, "connected_at": _now()}
            try:
                previous = store.load(self.root)
            except DomainError:
                previous = None                # an unreadable old record is simply replaced
            self.listener.stop()
            try:
                store.save(self.root, record)
            finally:
                self.listener.start()          # the saved record (the new one, or the old one if saving failed)
            if previous is not None and previous["user_token"] != user_token:
                try:                           # the replaced key is no longer kept anywhere: end it at Slack too
                    self.client_factory(previous["user_token"]).revoke()
                except Exception:  # noqa: BLE001 - best effort; the new connection stands whatever Slack answers
                    LOG.info("Slack did not confirm the revocation of the replaced user token")
            LOG.info("Slack connected")
            return self._status()

    def disconnect(self) -> dict:
        with self.lock:
            try:
                record = store.load(self.root)
            except DomainError:
                record = None                  # an unreadable record cannot be revoked; it is still removed below
            self.listener.stop()
            if record is not None:
                try:
                    self.client_factory(record["user_token"]).revoke()
                except Exception:  # noqa: BLE001 - best effort; the record is removed whatever Slack answers
                    LOG.info("Slack did not confirm the revocation of the user token")
            store.delete(self.root)
            LOG.info("Slack disconnected")
            return self._status()


class RuntimeHost:
    """What connecting needs from the running installation."""

    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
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

    def send_ready(self, agent_id) -> bool:
        """Whether a proposed message can be sent after approval: the worker exists and the grant is not a deny."""
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            return False
        with self.runtime.database.read() as uow:
            try:
                authority.require_worker(authority.worker_id(PROGRAM, uow), None, uow)
                _, overrides = self._profile(uow, agent_id)
            except DomainError:
                return False
        return overrides.get(OPERATION) in {"signoff", "allow"}


# -- the tool ---------------------------------------------------------------------------------------------------------------

TOOL_ARGUMENTS = schema({
    "action": {"enum": ["status", "start", "connect", "disconnect"]},
    "app_token": {"type": "string", "description": "connect only: the app-level token (xapp-)"},
    "user_token": {"type": "string", "description": "connect only: the User OAuth Token (xoxp-)"}}, ("action",))
TOOL_DESCRIPTION = (
    "Ordubashy only. Connect the owner's Slack when asked: read the skill agentic-management/set-up-slack through the agentic "
    "helper first. Actions: status; start (returns the Slack app manifest and what to bring back); connect (app_token and "
    "user_token); disconnect. This sends nothing.")


class SetupTool:
    """``slack_setup`` for the configured Global Ordubashy in person. No Signoff: nothing is sent to anyone. The work runs
    in ``external`` (outside any transaction); ``apply`` hands the outcome back."""

    def __init__(self, application, setup):
        self.app, self.setup = application, setup
        self.outcomes, self.guard = {}, threading.Lock()

    def register(self, registry):
        registry.register(OperationDescriptor(TOOL, TOOL_ARGUMENTS, effect_kind="records", supports_signoff=False,
            scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context", description=TOOL_DESCRIPTION,
            prepare=self.prepare, external=self.external, apply=self.apply))
        return self

    def caller(self, ctx, uow) -> str:
        """The configured coordinator in person, at Global; resolved from the installation record, never from a caller
        field. It works before any record exists."""
        from dataclasses import replace
        from qorqut.management.identity import configured_ordubashy
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        coordinator = configured_ordubashy(uow)
        if (ctx.principal_kind != "agent" or ctx.delegation_assignment_id is not None or ctx.project_id is not None
                or not coordinator or ctx.principal_id != coordinator):
            raise DomainError("forbidden", "Slack is set up by the owner's Ordubashy")
        return ctx.principal_id

    @staticmethod
    def check(args) -> None:
        keys = {"app_token", "user_token"} & set(args)
        if args["action"] == "connect":
            if keys != {"app_token", "user_token"}:
                raise DomainError("validation_error", "connect needs app_token and user_token")
            Setup.check_keys(args["app_token"], args["user_token"])
        elif keys:
            raise DomainError("validation_error", "Only connect takes app_token and user_token")

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self.check(args)
        return PlanBuilder(ctx, TOOL, args, "Slack setup").build()

    def external(self, ctx, plan):
        with self.app.database.read() as uow:
            agent_id = self.caller(ctx, uow)
        args = plan.arguments
        action = args["action"]
        if action == "start":
            outcome = self.setup.begin()
        else:
            view = (self.setup.connect(agent_id, args["app_token"], args["user_token"]) if action == "connect"
                    else self.setup.disconnect() if action == "disconnect" else self.setup.status())
            outcome = {key: view[key] for key in ("state", "workspace", "user", "connected_at", "reason", "listener", "sending_through_approval")
                       if key in view}
            outcome["explanation"] = view["note"]
            if action == "connect":
                outcome["next"] = CONNECTED_NEXT
        with self.guard:
            self.outcomes[plan.payload_hash] = outcome
            while len(self.outcomes) > 64:
                self.outcomes.pop(next(iter(self.outcomes)))

    def apply(self, ctx, plan, uow):
        self.caller(ctx, uow)
        with self.guard:
            if plan.payload_hash not in self.outcomes:
                raise DomainError("operation_failed", "Slack setup did not run. Try again.", retryable=True)
            outcome = self.outcomes.pop(plan.payload_hash)
        return plain(outcome)


def policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """The tool exists for Ordubashy only; for Ordubashy the ordinary policy decides (allowed, unless the owner denies it in
    the agent's settings). The handler still proves the configured coordinator in person."""
    from qorqut_operations.contracts import PolicyDecision
    return None if role_id == "ordubashy" else PolicyDecision("deny", "slack_setup_ordubashy_only")
