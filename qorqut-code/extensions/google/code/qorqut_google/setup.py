from dataclasses import replace
from datetime import datetime, timezone
import hmac
import json
import logging
import secrets
import threading
import time

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, FieldChange, PolicyDecision, PreviewResource, StructuredPreview, plain

from qorqut.extensions import SetupStatus

from . import oauth, store, text
from .listener import LIFETIME, Listener

LOG = logging.getLogger(__name__)

# Given to the bound Ordubashy only, never to a session; only the first is taken back again.
GRANTS = ("manage_gmail", "manage_calendar")
ACTIONS = ("status", "connect", "finish", "disconnect")
MAX_FIELD = 2048


def _attempt(what, step):
    """Best effort: a failure is logged by its code only, never with data."""
    try:
        step()
    except Exception as problem:
        LOG.info("%s (%s)", what, getattr(problem, "code", type(problem).__name__))


def _in_background(work):
    # The caller may still hold the store.
    threading.Thread(target=work, name="google-refresh", daemon=True).start()


def _now(clock):
    return datetime.fromtimestamp(clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _configured_ordubashy(uow):
    from qorqut.management.identity import configured_ordubashy
    return configured_ordubashy(uow)


def _state_matches(query, pending):
    return hmac.compare_digest(str(query.get("state", "")).encode(), pending["state"].encode())


class Setup:
    """The set-up lifecycle; everything but a waiting listener and the last failure is in the private ``folder``."""

    def __init__(self, folder, host, *, engine, transport=None, clock=time.time, listen=Listener, refresh=None,
                 later=_in_background):
        self.folder, self.host, self.engine = folder, host, engine
        self.transport, self.clock, self.listen = transport, clock, listen
        self.refresh, self.later = refresh, later
        self.lock = threading.RLock()
        self.busy = threading.Lock()
        self.listener, self.failure = None, None
        self.stopping = threading.Event()

    def stop(self, timeout=5):
        self.stopping.set()
        with self.lock:
            self._end_listener()

    def _end_listener(self):
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()

    def connections(self) -> tuple:
        return tuple(store.public(record) for record in self._records())

    def connection(self) -> dict | None:
        return next(iter(self.connections()), None)

    def _records(self):
        try:
            return store.load_all(self.folder)
        except DomainError:
            return []

    def accounts(self) -> tuple:
        return tuple(self._engine_account(record) for record in self._records())

    @staticmethod
    def _engine_account(record):
        return {"kind": "gmail", "account_id": store.account_id(record["email"]), "address": record["email"],
                **{key: record[key] for key in ("client_id", "client_secret", "refresh_token")}}

    def _quietly(self, call):
        try:
            call(self.folder)
        except DomainError:
            pass

    def _saved(self, load, clear):
        try:
            return load(self.folder)
        except DomainError:
            self._quietly(clear)
            return None

    def _live_pending(self):
        pending = self._saved(store.load_pending, store.clear_pending)
        if pending is not None and pending["expires_at"] <= self.clock():
            self._quietly(store.clear_pending)
            return None
        return pending

    def _approval(self):
        return self._saved(store.load_approval, store.clear_approval)

    def _refreshed(self):
        if self.refresh is not None:
            _attempt("The Google status was not refreshed", self.refresh)

    def file_status(self) -> SetupStatus:
        """For the Connections card: from the files and the engine's word alone; asks Google nothing, writes nothing."""
        with self.lock:
            try:
                records = store.load_all(self.folder)
                marker = not records and store.load_calendar_only(self.folder)
            except DomainError:
                return SetupStatus("needs_attention", text.NOTES["needs_attention"])
            if records:
                refused = [record["email"] for record in self._refused(records)]
                return SetupStatus("ready", text.refused_note(refused) if refused
                                   else text.connected_note([record["email"] for record in records]))
            if marker:
                return SetupStatus("ready", text.CALENDAR_ONLY_NOTE)
            try:
                pending, approval = store.load_pending(self.folder), store.load_approval(self.folder)
            except DomainError:
                pending = approval = None
            if pending is not None and pending["expires_at"] > self.clock():
                return SetupStatus("setting_up", text.NOTES["waiting_for_google"])
            if approval is not None:
                return SetupStatus("setting_up", text.NOTES["approved"])
            return SetupStatus("not_set_up")

    def status(self) -> dict:
        with self.lock:
            return self._status()

    def _view(self, state, records=()):
        view = {"state": state, "note": text.NOTES[state]}
        if state in {"connected", "needs_attention"} and records:
            view.update(email=records[0]["email"], connected_at=records[0]["connected_at"])
        if len(records) > 1 or records and "email" not in view:
            view["accounts"] = [{"email": record["email"], "account_id": store.account_id(record["email"]),
                                 "connected_at": record["connected_at"]} for record in records]
        if self.failure and state in {"approved", "waiting_for_google", "needs_attention"}:
            view["problem"] = self.failure
        return view

    def _status(self):
        try:
            records = store.load_all(self.folder)
        except DomainError:
            return self._view("needs_attention")
        if self._live_pending() is not None:
            return self._view("waiting_for_google", records)
        if self._approval() is not None:
            return self._view("approved", records)
        if not records:
            return self._view("not_set_up")
        refused = self._refused(records)
        view = self._view("needs_attention" if refused else "connected", records)
        if refused and len(records) > 1:
            view["reconnect"] = [record["email"] for record in refused]
        return view

    def _refused(self, records):
        try:
            states = {item.get("account_id"): item.get("state") for item in self.engine().accounts()}
        except Exception:  # status never fails because the engine does
            return []
        return [record for record in records if states.get(store.account_id(record["email"])) == "reconnect_required"]

    def next_step(self, view) -> str | None:
        return {"approved": text.INSTRUCTIONS, "waiting_for_google": text.WAITING,
                "needs_attention": text.NEEDS_ATTENTION}.get(view["state"])

    def _require_usable(self):
        try:
            store.load_all(self.folder)
        except DomainError:
            raise DomainError("invalid_transition", text.DAMAGED) from None

    def require_startable(self):
        with self.lock:
            self._require_usable()
            if self._approval() is not None:
                raise DomainError("invalid_transition", text.ALREADY_APPROVED)

    def approve(self, agent_id, plan_hash):
        with self.lock:
            self.require_startable()
            store.save_approval(self.folder, {"approved_at": _now(self.clock), "agent_id": agent_id, "plan": plan_hash})
            self.failure = None
        if self.refresh is not None:
            self.later(self._refreshed)  # this runs inside the Signoff's transaction

    def connect(self, agent_id, client_id, client_secret) -> dict:
        given = (client_id, client_secret)
        if not all(isinstance(value, str) and value.strip() and len(value) <= MAX_FIELD for value in given):
            raise DomainError("validation_error", "Give the client id and the client secret of the Desktop client")
        client_id, client_secret = (value.strip() for value in given)
        with self.lock:
            if self.stopping.is_set():
                raise DomainError("operation_unavailable", "Qorqbot is stopping. Try again in a moment.", retryable=True)
            self._require_usable()
            approval = self._approval()
            if approval is None or approval["agent_id"] != agent_id:
                raise DomainError("forbidden", text.NOT_APPROVED)
            verifier, state = oauth.new_verifier(), secrets.token_urlsafe(32)
            listener = self.listen(self.handle_return)
            try:
                store.save_pending(self.folder, {
                    "client_id": client_id, "client_secret": client_secret, "verifier": verifier, "state": state,
                    "port": listener.port, "expires_at": self.clock() + LIFETIME, "agent_id": agent_id})
            except BaseException:
                listener.close()
                raise
            self._end_listener()
            self.listener, self.failure = listener, None
            answer = {"state": "waiting_for_google",
                      "consent_url": oauth.consent_url(client_id, listener.port, state, verifier),
                      "expires_in_minutes": LIFETIME // 60, "next": text.WAITING}
        self._refreshed()
        return answer

    def handle_return(self, query) -> str:
        with self.lock:
            pending = self._live_pending()
            if pending is None or not _state_matches(query, pending):
                return "refused"
        try:
            self._come_back(pending, query)
        except Exception as problem:  # anything else gets the fixed sentence: its reason may hold a value
            self._failed(problem if isinstance(problem, DomainError) else DomainError("operation_failed", oauth.UNKNOWN))
            return "failed"
        return "ok"

    def finish(self, agent_id, address) -> dict:
        with self.lock:
            pending = self._live_pending()
            if pending is None:
                raise DomainError("invalid_transition", text.NOTHING_WAITING)
            if pending["agent_id"] != agent_id:
                raise DomainError("forbidden", text.ONLY_ORDUBASHY)
        query = oauth.parse_return(address, pending["port"])
        if not _state_matches(query, pending):
            raise DomainError("validation_error", oauth.WRONG_STATE)
        try:
            return self._come_back(pending, query)
        except DomainError as problem:
            self._failed(problem)
            raise

    def _come_back(self, pending, query):
        if "code" not in query or "error" in query:
            raise DomainError("operation_failed", oauth.REFUSALS["access_denied"])
        return self._complete(pending, query["code"])

    def _failed(self, problem):
        # A retryable failure keeps the pending connect for finish; otherwise the one-time code is used up.
        with self.lock:
            self.failure = problem.message
            if not getattr(problem, "retryable", False):
                self._quietly(store.clear_pending)
        LOG.info("The Google set-up did not finish (%s)", problem.code)
        self._refreshed()

    def _complete(self, pending, code):
        if not self.busy.acquire(blocking=False):
            raise DomainError("invalid_transition", "Google is already being connected. Check status in a moment.",
                              retryable=True)
        try:
            app = {key: pending[key] for key in ("client_id", "client_secret")}
            with oauth.http_client(self.transport) as client:
                got = oauth.exchange(client, **app, code=code, verifier=pending["verifier"], port=pending["port"])
                address = oauth.profile_address(client, got["access_token"])
            record = {"email": address, **app, "refresh_token": got["refresh_token"], "scopes": got["scopes"],
                      "agent_id": pending["agent_id"], "connected_at": _now(self.clock)}
            with self.lock:
                self._require_usable()
                store.save(self.folder, record)  # saved first, then used
                for clear in (store.clear_approval, store.clear_pending, store.clear_calendar_only):
                    self._quietly(clear)
                self.failure = None
                self._end_listener()
            return self._after_save(record)
        finally:
            self.busy.release()

    def _after_save(self, record):
        # Every step from here is idempotent and best effort: the next status or engine start repeats it.
        note, account = text.CONNECTED_NOTE, self._engine_account(record)
        try:
            self.engine().put_account(account)
        except DomainError as problem:
            LOG.info("The Google account was not handed to the mail engine yet (%s)", problem.code)
            note += text.ENGINE_LATER
        agent_id = record["agent_id"]
        self._enable(agent_id, lambda: self.host.register_worker(reactivate=True))
        self._refreshed()
        _attempt("Ordubashy's session was not restarted after Google was connected",
                 lambda: self.host.restart(agent_id, text.CONNECTED_NOTICE, "google-connected:" + account["account_id"]))
        LOG.info("The Google set-up finished")
        return {"state": "connected", "email": record["email"], "connected_at": record["connected_at"], "note": note}

    def _enable(self, agent_id, register):
        _attempt("The Google program worker was not registered yet", register)
        _attempt("The Google access grant was not made yet", lambda: self.host.grant(agent_id, GRANTS))

    def repair(self, agent_id):
        try:
            records = store.load_all(self.folder)
        except Exception:
            return
        if any(record["agent_id"] == agent_id for record in records):
            self._enable(agent_id, lambda: self.host.register_worker())  # a worker the owner disabled stays disabled

    def disconnect(self, email=None, *, refresh=True) -> dict:
        """Remove one account, or all and any open set-up; ``refresh=False`` is for the card, which writes the status itself."""
        with self.lock:
            try:
                records = store.load_all(self.folder)
            except DomainError:
                # Disconnect is how a damaged file is removed; there is no key to revoke then.
                records = []
                store.forget(self.folder)
            leaving = records if email is None else [
                record for record in records if store.account_id(record["email"]) == store.account_id(email)]
            if email is not None and not leaving:
                raise DomainError("not_found", text.NOT_THAT_ACCOUNT)
            for record in leaving:
                self._disconnect(record)
            view = self._status() if len(leaving) < len(records) else self._disconnected(leaving)
        if refresh:
            self._refreshed()
        return view

    def _disconnect(self, record):
        try:
            self.engine().delete_account(store.account_id(record["email"]))
        except DomainError as problem:
            if problem.code != "operation_unavailable":  # an engine that is not running holds nothing
                raise DomainError("operation_failed", "The mail engine did not remove the account. Try again.") from None
        with oauth.http_client(self.transport) as client:
            oauth.revoke(client, record["refresh_token"])
        store.forget(self.folder, record["email"])

    def _disconnected(self, records):
        self._end_listener()
        store.clear_pending(self.folder)
        store.clear_approval(self.folder)
        store.clear_calendar_only(self.folder)
        self.failure = None
        if records:
            for agent_id in sorted({record["agent_id"] for record in records}):
                _attempt("The Google access was not taken back", lambda: self.host.revoke(agent_id, (GRANTS[0],)))
            _attempt("The Google program worker was not set inactive", lambda: self.host.retire_worker())
        return self._status()

    def cancel(self, *, refresh=True) -> dict:
        with self.lock:
            self._end_listener()
            self._quietly(store.clear_pending)
            self._quietly(store.clear_approval)
            self.failure = None
            view = self._status()
        if refresh:
            self._refreshed()
        return view


class GoogleSetup:
    def __init__(self, setup):
        self.setup = setup

    def status(self) -> SetupStatus:
        return self.setup.file_status()

    def start(self, request) -> SetupStatus:
        return self.status()

    def accept(self, values) -> SetupStatus:
        return self.status()

    def image(self):
        return None

    def cancel(self) -> SetupStatus:
        self.setup.cancel(refresh=False)
        return self.status()

    def disconnect(self) -> SetupStatus:
        self.setup.disconnect(refresh=False)
        return self.status()


class RuntimeHost:
    def __init__(self, runtime, gmail=None):
        self.runtime, self.gmail = runtime, gmail

    def coordinator(self):
        with self.runtime.database.read() as uow:
            return _configured_ordubashy(uow)

    def register_worker(self, reactivate=False):
        if self.gmail is not None:
            self.gmail.register_worker(reactivate=reactivate)

    def retire_worker(self):
        if self.gmail is not None:
            self.gmail.retire_worker()

    def grant(self, agent_id, capabilities) -> bool:
        return self._change_capabilities(agent_id, lambda held, allowed: held | (allowed & set(capabilities)), "grant",
                                         "The Google access grant was not saved")

    def revoke(self, agent_id, capabilities) -> bool:
        return self._change_capabilities(agent_id, lambda held, allowed: held - set(capabilities), "revoke",
                                         "The Google access was not taken back")

    def _change_capabilities(self, agent_id, change, action, refused):
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        allowed = GLOBAL_CAPABILITIES | frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?",
                                         (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "The agent's profile was not found")
        held = allowed & set(json.loads(row["profile_json"]).get("scope", {}).get("global_capabilities", ()))
        wanted = change(held, allowed)
        if wanted == held:
            return False
        revision = row["revision"]
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"), "agents_update",
            {"agent_id": agent_id, "changes": {"scope": {"kind": "ecosystem", "global_capabilities": sorted(wanted)}}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"google-setup-{action}-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", refused)
        return True

    def restart(self, agent_id, notice, key):
        # Reopens the managed session so that it gets the new tools.
        from qorqut.native_chat import store as chat_store
        opener = getattr(getattr(self.runtime, "native_chat", None), "opener", None)
        if opener is None:
            return False
        with self.runtime.database.read() as uow:
            profile = chat_store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if profile is None:
            return False
        opener.restart(profile, notice, key)
        return True


def _string(description):
    return {"type": "string", "description": description}


# No limits in the schema: a validation message would quote the value, which may be a secret.
SETUP_ARGUMENTS = schema({"action": {"enum": list(ACTIONS), "description": "status, connect, finish or disconnect"},
    "client_id": _string("connect: the Desktop client's id"), "client_secret": _string("connect: the Desktop client's secret"),
    "address": _string("finish: the full address the browser ended on"),
    "email": _string("disconnect: the account to remove, when several are connected"),}, ("action",))
START_ARGUMENTS = schema({}, ())


class _Caller:
    """Only the configured Ordubashy in person at Global, resolved from the installation record; no grant widens this."""

    def __init__(self, application):
        self.app = application

    def caller(self, ctx, uow) -> str:
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        coordinator = _configured_ordubashy(uow)
        if (ctx.principal_kind != "agent" or ctx.project_id is not None or not coordinator or ctx.principal_id != coordinator):
            raise DomainError("forbidden", text.ONLY_ORDUBASHY)
        return ctx.principal_id

    def _register(self, registry, name, arguments, **options):
        registry.register(OperationDescriptor(
            name, arguments, effect_kind="records", scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}),
            resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context", prepare=self.prepare,
            apply=self.apply, **options))
        return self


class StartTool(_Caller):
    def __init__(self, application, setup):
        super().__init__(application)
        self.setup = setup

    def register(self, registry):
        return self._register(registry, text.START_TOOL, START_ARGUMENTS, supports_signoff=True,
                              signoff_category="internal_change", description=text.START_DESCRIPTION,
                              validate_targets=self.validate_targets)

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self.setup.require_startable()
        builder = PlanBuilder(ctx, text.START_TOOL, plain(args), text.CARD_TITLE, namespace="global",
                              affected_scope={"kind": "global"})
        resource = PreviewResource("google_setup", "google", text.CARD_RESOURCE)
        builder.resources.append(resource)
        fields = (*text.card_accounts(self.setup.connections()), *text.CARD_FIELDS)
        builder.previews.append(StructuredPreview(resource, tuple(FieldChange(path, None, value) for path, value in fields)))
        builder.effects.append(text.CARD_EFFECT)
        return builder.build()

    def validate_targets(self, ctx, plan, uow):
        self.caller(ctx, uow)
        self.setup.require_startable()

    def apply(self, ctx, plan, uow):
        agent_id = self.caller(ctx, uow)
        self.setup.approve(agent_id, plan.payload_hash)
        return plain({"state": "approved", "next": text.INSTRUCTIONS})


class SetupTool(_Caller):
    """The work runs in ``external``, outside any transaction, and ``apply`` returns its outcome. Arguments (secrets) stay
    in the in-memory plan."""

    def __init__(self, application, setup):
        super().__init__(application)
        self.setup = setup
        self.outcomes, self.guard = {}, threading.Lock()

    def register(self, registry):
        return self._register(registry, text.SETUP_TOOL, SETUP_ARGUMENTS, supports_signoff=False,
                              description=text.SETUP_DESCRIPTION, external=self.external)

    @staticmethod
    def _check(args):
        wanted = {"status": set(), "disconnect": set(), "connect": {"client_id", "client_secret"}, "finish": {"address"}}
        action = args["action"]
        given = set(args) - ({"action", "email"} if action == "disconnect" else {"action"})
        if given != wanted[action]:
            names = ", ".join(sorted(wanted[action])) or "no other argument"
            raise DomainError("validation_error", "google_setup " + action + " takes " + names)

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self._check(args)
        return PlanBuilder(ctx, text.SETUP_TOOL, args, "Google setup").build()

    def external(self, ctx, plan):
        with self.app.database.read() as uow:
            agent_id = self.caller(ctx, uow)
        args, action = plan.arguments, plan.arguments["action"]
        if action == "connect":
            outcome = self.setup.connect(agent_id, args["client_id"], args["client_secret"])
        elif action == "finish":
            outcome = self.setup.finish(agent_id, args["address"])
        elif action == "disconnect":
            email = args.get("email")
            if email is None and len(self.setup.connections()) > 1:
                raise DomainError("validation_error", text.WHICH_ACCOUNT)
            self.setup.disconnect(email)
            outcome = self.setup.status()
        else:
            self.setup.repair(agent_id)
            self.setup._refreshed()
            outcome = self.setup.status()
            if step := self.setup.next_step(outcome):
                outcome = {**outcome, "next": step}
        with self.guard:
            self.outcomes[plan.payload_hash] = outcome
            while len(self.outcomes) > 64:
                self.outcomes.pop(next(iter(self.outcomes)))

    def apply(self, ctx, plan, uow):
        self.caller(ctx, uow)
        with self.guard:
            if plan.payload_hash not in self.outcomes:
                raise DomainError("operation_failed", "Google setup did not run. Try again.", retryable=True)
            outcome = self.outcomes.pop(plan.payload_hash)
        return plain(outcome)


def start_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # Always held for the owner; a "deny" in the agent's settings still wins.
    denied = role_id != "ordubashy" or scope != "global" or overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied else "signoff", "google_setup_owner_approval")


def setup_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    # None leaves Ordubashy to the ordinary policy.
    return None if role_id == "ordubashy" else PolicyDecision("deny", "google_setup_ordubashy_only")
