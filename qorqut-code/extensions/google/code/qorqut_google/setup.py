"""Setting up the owner's Google from a conversation: the lifecycle, the two tools and what finishing needs from the host.

Nothing here runs until the owner asks Ordubashy to connect Google. ``Setup`` is the lifecycle, with every file in the
extension's private folder (``store.py``) and only a waiting listener and the last failure held in memory:

* ``google_setup_start`` is the ONE Signoff of the whole set-up: the owner approves a card, and ``apply`` records the
  approval (``approval.json``) and answers with the instructions Ordubashy follows (``text.INSTRUCTIONS``).
* ``google_setup connect`` needs that approval. It opens a one-shot loopback listener, stores the pending connect (the app id
  and secret, the PKCE verifier, the ``state``, the port, the expiry) and returns Google's consent address.
* The listener, or ``google_setup finish`` with the address the browser ended on, checks the ``state``, exchanges the code,
  checks both scopes were granted, reads the address from the Gmail profile, SAVES the connection, uses up the approval,
  hands the account to the email engine, grants the bound Ordubashy the Gmail and Calendar capabilities and restarts his
  session with a one-line notice. A failure before the save saves nothing; the code, the secret and the key never appear in a
  result, an error, a note or a log line.
* Another account is added the same way, with its own approval, while the connected ones go on working. Connecting an account
  that is already connected replaces its key.
* ``disconnect`` removes one account, or all of them, from the engine, revokes the key at Google (best effort) and forgets the
  record. With the last one it takes ``manage_gmail`` back from the bound Ordubashy's profile and sets the program's worker
  inactive.

The owner's Settings card is drawn by Qorqbot from the manifest (set-up kind ``sign-in``): ``GoogleSetup``, the contract's set-up
handler, reports the status from the files of the private folder alone and ends a set-up or a connection when the owner asks. It has
no connect button; Ordubashy connects. After a change of the files ``refresh`` has Qorqbot read the status again, so the extension is
``ready`` (and the mail account and the calendar provider count) as soon as the key is saved.
"""

from __future__ import annotations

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

# What finishing gives the bound Ordubashy: the Gmail tools' own capability and the Calendar capability the calendar tools
# use with the same key. Sessions are never granted automatically: they get the toolkit through the switches written at
# their start. An explicit "deny" the owner put on a tool in the agent's settings is never touched.
GRANTS = ("manage_gmail", "manage_calendar")
ACTIONS = ("status", "connect", "finish", "disconnect")
MAX_FIELD = 2048


def _now(clock=time.time) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _in_background(work):
    """Run ``work`` on a thread of its own: it needs the store, which the call that asks for it may still hold."""
    threading.Thread(target=work, name="google-refresh", daemon=True).start()


def _plain_text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= MAX_FIELD else None


class Setup:
    def __init__(self, folder, host, *, engine, transport=None, clock=time.time, listen=Listener, refresh=None, later=_in_background):
        """``folder``: the extension's ``PrivateFolder``; ``host``: what finishing needs from the installation
        (``RuntimeHost``); ``engine``: a callable giving the engine client (``put_account``, ``delete_account``,
        ``accounts``); ``transport``: an ``httpx`` transport for Google's endpoints (tests); ``refresh``: a callable that has
        Qorqbot read the status of the files again (nothing without one), which ``later`` runs apart from a call that may
        still hold the store (the approval is recorded inside the Signoff's own transaction)."""
        self.folder, self.host, self.engine = folder, host, engine
        self.transport, self.clock, self.listen = transport, clock, listen
        self.refresh, self.later = refresh, later
        self.lock = threading.RLock()
        self.busy = threading.Lock()
        self.listener, self.failure = None, None
        self.stopping = threading.Event()

    # -- service lifecycle ---------------------------------------------------------------------------------------------------
    def stop(self, timeout=5):
        """Close a waiting listener (the process ending does it too: the thread is a daemon)."""
        self.stopping.set()
        with self.lock:
            self._end_listener()

    def _end_listener(self):
        listener, self.listener = self.listener, None
        if listener is not None:
            listener.close()

    # -- what is saved ---------------------------------------------------------------------------------------------------------
    def connections(self) -> tuple:
        """The public record of every connected account plus its ``account_id``; none while Google is not connected (also when
        a saved file cannot be used: the tools then say not connected, and ``status`` says needs attention)."""
        return tuple(store.public(record) for record in self._records())

    def connection(self) -> dict | None:
        """The first connected account's public record, or None."""
        return next(iter(self.connections()), None)

    def _records(self) -> list:
        try:
            return store.load_all(self.folder)
        except DomainError:
            return []

    def accounts(self) -> tuple:
        """The Gmail accounts for the email engine: asked after every engine start."""
        return tuple(self._engine_account(record) for record in self._records())

    @staticmethod
    def _engine_account(record) -> dict:
        return {"kind": "gmail", "account_id": store.account_id(record["email"]), "address": record["email"],
                "client_id": record["client_id"], "client_secret": record["client_secret"],
                "refresh_token": record["refresh_token"]}

    def _live_pending(self):
        """The pending connect that has not expired, or None; an expired or unusable one is removed."""
        try:
            pending = store.load_pending(self.folder)
        except DomainError:
            pending = None
            self._quietly(store.clear_pending)
        if pending is not None and pending["expires_at"] <= self.clock():
            self._quietly(store.clear_pending)
            return None
        return pending

    def _approval(self):
        try:
            return store.load_approval(self.folder)
        except DomainError:
            self._quietly(store.clear_approval)
            return None

    def _quietly(self, call):
        try:
            call(self.folder)
        except DomainError:
            pass

    def _refreshed(self):
        """Have Qorqbot read the status of the files again. It never fails the call that changed them."""
        if self.refresh is None:
            return
        try:
            self.refresh()
        except Exception as problem:  # noqa: BLE001 - the next status check or start reads it again
            LOG.info("The Google status was not refreshed (%s)", getattr(problem, "code", type(problem).__name__))

    def file_status(self) -> SetupStatus:
        """What the Connections card shows. The state comes from the files of the private folder alone: ``ready`` with a valid
        saved key or the Calendar-only marker, ``needs_attention`` when a file cannot be used, ``setting_up`` while an approval
        or an unexpired connect is there, otherwise ``not_set_up``. An account whose access Google refuses, by the engine's
        word, is named in the note only: the other accounts, and the tools that say what is wrong, go on. Google is not asked
        and nothing is written."""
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
            return SetupStatus("not_set_up")          # no note: the card shows the first paragraph of the guide

    # -- the state -----------------------------------------------------------------------------------------------------------------
    def status(self) -> dict:
        """``{state, note, email?, connected_at?, accounts?, problem?}``; state is one of ``not_set_up``, ``approved``,
        ``waiting_for_google``, ``connected``, ``needs_attention``. An open set-up is the state also while accounts are
        connected; ``accounts`` then names them, as it does when several are connected."""
        with self.lock:
            return self._status()

    def _view(self, state, records=()) -> dict:
        view = {"state": state, "note": text.NOTES[state]}
        if state in {"connected", "needs_attention"} and records:
            view.update(email=records[0]["email"], connected_at=records[0]["connected_at"])
        if len(records) > 1 or records and "email" not in view:
            view["accounts"] = [{"email": record["email"], "account_id": store.account_id(record["email"]),
                                 "connected_at": record["connected_at"]} for record in records]
        if self.failure and state in {"approved", "waiting_for_google", "needs_attention"}:
            view["problem"] = self.failure
        return view

    def _status(self) -> dict:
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

    def _refused(self, records) -> list:
        """The accounts whose saved access Google no longer accepts, by the engine's own word; none when the engine cannot say
        (not running): a connection is then simply connected."""
        try:
            states = {item.get("account_id"): item.get("state") for item in self.engine().accounts()}
        except Exception:  # noqa: BLE001 - status never fails because the engine does
            return []
        return [record for record in records if states.get(store.account_id(record["email"])) == "reconnect_required"]

    def next_step(self, view) -> str | None:
        """What Ordubashy does next, while set-up is open."""
        return {"approved": text.INSTRUCTIONS, "waiting_for_google": text.WAITING,
                "needs_attention": text.NEEDS_ATTENTION}.get(view["state"])

    # -- the approval ------------------------------------------------------------------------------------------------------------
    def _require_usable(self):
        """Raise while a saved connection cannot be read: nothing is added to a damaged file."""
        try:
            store.load_all(self.folder)
        except DomainError:
            raise DomainError("invalid_transition", text.DAMAGED) from None

    def require_startable(self):
        """Raise unless a new approval makes sense: the saved files can be used and there is no unused approval."""
        with self.lock:
            self._require_usable()
            if self._approval() is not None:
                raise DomainError("invalid_transition", text.ALREADY_APPROVED)

    def approve(self, agent_id, plan_hash):
        """Record the owner's approval of the set-up (from the Signoff's ``apply``)."""
        with self.lock:
            self.require_startable()
            store.save_approval(self.folder, {"approved_at": _now(self.clock), "agent_id": agent_id, "plan": plan_hash})
            self.failure = None
        # Recorded inside the Signoff's own transaction: the status is read again once that has finished.
        if self.refresh is not None:
            self.later(self._refreshed)

    # -- connect -------------------------------------------------------------------------------------------------------------------
    def connect(self, agent_id, client_id, client_secret) -> dict:
        client_id, client_secret = _plain_text(client_id), _plain_text(client_secret)
        if client_id is None or client_secret is None:
            raise DomainError("validation_error", "Give the client id and the client secret of the Desktop client")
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
            answer = {"state": "waiting_for_google", "consent_url": oauth.consent_url(client_id, listener.port, state, verifier),
                      "expires_in_minutes": LIFETIME // 60, "next": text.WAITING}
        self._refreshed()
        return answer

    # -- coming back from Google ---------------------------------------------------------------------------------------------------
    def handle_return(self, query) -> str:
        """The listener's call: ``"ok"``, ``"failed"`` or ``"refused"`` (no waiting connect, or a ``state`` that is not its)."""
        with self.lock:
            pending = self._live_pending()
            if pending is None or not hmac.compare_digest(str(query.get("state", "")).encode(), pending["state"].encode()):
                return "refused"
        try:
            self._come_back(pending, query)
        except DomainError as problem:
            self._failed(problem)
            return "failed"
        except Exception:  # noqa: BLE001 - only the fixed sentence is kept; never the reason, which may hold a value
            self._failed(DomainError("operation_failed", oauth.UNKNOWN))
            return "failed"
        return "ok"

    def finish(self, agent_id, address) -> dict:
        """The fallback when the browser could not reach the listener: ``address`` is the full address it ended on."""
        with self.lock:
            pending = self._live_pending()
            if pending is None:
                raise DomainError("invalid_transition", text.NOTHING_WAITING)
            if pending["agent_id"] != agent_id:
                raise DomainError("forbidden", text.ONLY_ORDUBASHY)
        query = oauth.parse_return(address, pending["port"])
        if not hmac.compare_digest(str(query.get("state", "")).encode(), pending["state"].encode()):
            raise DomainError("validation_error", oauth.WRONG_STATE)
        try:
            return self._come_back(pending, query)
        except DomainError as problem:
            self._failed(problem)
            raise

    def _come_back(self, pending, query) -> dict:
        if "code" not in query or "error" in query:
            raise DomainError("operation_failed", oauth.REFUSALS["access_denied"])
        return self._complete(pending, query["code"])

    def _failed(self, problem):
        """A retryable failure (Google unreachable) keeps the pending connect, so ``finish`` can try again; every other one
        ends it, because the one-time code is used up."""
        with self.lock:
            self.failure = problem.message
            if not getattr(problem, "retryable", False):
                self._quietly(store.clear_pending)
        LOG.info("The Google set-up did not finish (%s)", problem.code)
        self._refreshed()

    def _complete(self, pending, code) -> dict:
        if not self.busy.acquire(blocking=False):
            raise DomainError("invalid_transition", "Google is already being connected. Check status in a moment.", retryable=True)
        try:
            with oauth.http_client(self.transport) as client:
                got = oauth.exchange(client, client_id=pending["client_id"], client_secret=pending["client_secret"], code=code,
                                     verifier=pending["verifier"], port=pending["port"])
                address = oauth.profile_address(client, got["access_token"])
            record = {"email": address, "client_id": pending["client_id"], "client_secret": pending["client_secret"],
                      "refresh_token": got["refresh_token"], "scopes": got["scopes"], "agent_id": pending["agent_id"],
                      "connected_at": _now(self.clock)}
            with self.lock:
                self._require_usable()
                store.save(self.folder, record)       # nothing was saved before this line; the key is saved first, then used
                self._quietly(store.clear_approval)
                self._quietly(store.clear_pending)
                self._quietly(store.clear_calendar_only)          # a real key makes the Calendar-only marker unnecessary
                self.failure = None
                self._end_listener()
            return self._after_save(record)
        finally:
            self.busy.release()

    def _after_save(self, record) -> dict:
        """Every step after the key is saved is idempotent and best effort: a failed one is named in the answer and retried by
        the next ``status`` (the grant) or the next engine start (the account hand-over)."""
        note, account = text.CONNECTED_NOTE, self._engine_account(record)
        try:
            self.engine().put_account(account)
        except DomainError as problem:
            LOG.info("The Google account was not handed to the mail engine yet (%s)", problem.code)
            note += text.ENGINE_LATER
        agent_id = record["agent_id"]
        self._steps(("The Google program worker was not registered yet", lambda: self.host.register_worker(reactivate=True)),
                    self._grant_step(agent_id))
        self._refreshed()          # ready now: its tools reach the agents that hold the grant
        try:
            self.host.restart(agent_id, text.CONNECTED_NOTICE, "google-connected:" + account["account_id"])
        except Exception as problem:  # noqa: BLE001 - the session picks Gmail up whenever it next opens
            LOG.info("Ordubashy's session was not restarted after Google was connected (%s)",
                     getattr(problem, "code", type(problem).__name__))
        LOG.info("The Google set-up finished")
        return {"state": "connected", "email": record["email"], "connected_at": record["connected_at"], "note": note}

    def _steps(self, *steps):
        """Run each step on its own: a step that fails is named by its code only and never stops the others, which are retried
        by the next ``status`` (the worker and the grant) or the next engine start (the account hand-over)."""
        for what, step in steps:
            try:
                step()
            except Exception as problem:  # noqa: BLE001 - the reason's code only, never data
                LOG.info("%s (%s)", what, getattr(problem, "code", type(problem).__name__))

    def repair(self, agent_id):
        """Run by ``status`` for the bound Ordubashy: register the program worker and give the capabilities again if a failed
        step left them out. A worker the owner set inactive stays inactive. Quiet."""
        try:
            records = store.load_all(self.folder)
        except Exception:  # noqa: BLE001
            return
        if any(record["agent_id"] == agent_id for record in records):
            self._steps(("The Google program worker was not registered yet", lambda: self.host.register_worker()),
                        self._grant_step(agent_id))

    def _grant_step(self, agent_id) -> tuple:
        """Gmail access goes to the bound Ordubashy only. A session gets the Google toolkit through the switches written
        when it starts, never through an automatic grant. A grant that fails is made again by the next ``status``."""
        return "The Google access grant was not made yet", lambda: self.host.grant(agent_id, GRANTS)

    # -- disconnect ----------------------------------------------------------------------------------------------------------------
    def disconnect(self, email=None, *, refresh=True) -> dict:
        """Remove the connection of ``email``, or without it every connection and everything of a set-up that is open.
        ``refresh=False`` is for the card, whose own call writes the status this returns."""
        with self.lock:
            try:
                records = store.load_all(self.folder)
            except DomainError:
                # A saved file that cannot be used is what the card offers Disconnect for: it is removed, and there is no key
                # to revoke or account to ask the engine about.
                records = []
                store.forget(self.folder)
            leaving = records if email is None else [record for record in records
                                                     if store.account_id(record["email"]) == store.account_id(email)]
            if email is not None and not leaving:
                raise DomainError("not_found", text.NOT_THAT_ACCOUNT)
            for record in leaving:
                self._disconnect(record)
            if len(leaving) < len(records):
                view = self._status()       # other accounts go on, and so does a set-up that is open
            else:
                view = self._disconnected(leaving)
        if refresh:
            self._refreshed()
        return view

    def _disconnect(self, record):
        try:
            self.engine().delete_account(store.account_id(record["email"]))
        except DomainError as problem:
            if problem.code != "operation_unavailable":     # the engine is not running: it holds nothing to remove
                raise DomainError("operation_failed", "The mail engine did not remove the account. Try again.") from None
        with oauth.http_client(self.transport) as client:
            oauth.revoke(client, record["refresh_token"])
        store.forget(self.folder, record["email"])

    def _disconnected(self, records) -> dict:
        """No account is left: an open set-up ends too, and what the connections gave is taken back."""
        self._end_listener()
        store.clear_pending(self.folder)
        store.clear_approval(self.folder)
        store.clear_calendar_only(self.folder)
        self.failure = None
        if records:
            # Gmail access goes with the last connection: the capability on the Ordubashy it was bound to (the Calendar one is core and may have been given apart) and the program's worker.
            self._steps(*(("The Google access was not taken back", lambda agent=agent: self.host.revoke(agent, (GRANTS[0],)))
                          for agent in sorted({record["agent_id"] for record in records})),
                        ("The Google program worker was not set inactive", lambda: self.host.retire_worker()))
        return self._status()

    def cancel(self, *, refresh=True) -> dict:
        """End a set-up that is open (an approval, a connect that waits) and leave a saved connection as it is."""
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
    """The contract's set-up handler for set-up kind ``sign-in``. The sign-in itself is Ordubashy's (``google_setup``), so the
    card's start, accept and image do nothing but give the status again; cancel ends an open set-up and disconnect ends the
    connection. The status comes from the files of the private folder alone."""

    def __init__(self, setup):
        self.setup = setup

    def status(self) -> SetupStatus:
        return self.setup.file_status()

    def start(self, request) -> SetupStatus:
        return self.setup.file_status()

    def accept(self, values) -> SetupStatus:
        return self.setup.file_status()

    def image(self):
        return None

    def cancel(self) -> SetupStatus:
        self.setup.cancel(refresh=False)
        return self.setup.file_status()

    def disconnect(self) -> SetupStatus:
        self.setup.disconnect(refresh=False)
        return self.setup.file_status()


class RuntimeHost:
    """What finishing needs from the running installation, by the same means as the documented manual steps."""

    def __init__(self, runtime, gmail=None):
        self.runtime, self.gmail = runtime, gmail

    def coordinator(self):
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def register_worker(self, reactivate=False):
        """The maintenance step the Gmail tools' durable program needs (missing system workers are created; with ``reactivate``
        the program's own worker that a disconnect set inactive is made active again)."""
        if self.gmail is not None:
            self.gmail.register_worker(reactivate=reactivate)

    def retire_worker(self):
        """Set the program's worker inactive (a disconnect)."""
        if self.gmail is not None:
            self.gmail.retire_worker()

    def grant(self, agent_id, capabilities) -> bool:
        """Give the profile of ``agent_id`` the ``capabilities`` it does not hold yet; whether anything was written."""
        return self._change_capabilities(agent_id, lambda held, allowed: held | (allowed & set(capabilities)), "grant",
                                         "The Google access grant was not saved")

    def revoke(self, agent_id, capabilities) -> bool:
        """Take back the ``capabilities`` the profile of ``agent_id`` holds; whether anything was written."""
        return self._change_capabilities(agent_id, lambda held, allowed: held - set(capabilities), "revoke",
                                         "The Google access was not taken back")

    def _change_capabilities(self, agent_id, change, action, refused) -> bool:
        """``agents_update`` of the profile's scope, made as the installation owner, when ``change`` gives other capabilities
        than the profile holds."""
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        allowed = GLOBAL_CAPABILITIES | frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "The agent's profile was not found")
        held = allowed & set(json.loads(row["profile_json"]).get("scope", {}).get("global_capabilities", ()))
        wanted = change(held, allowed)
        if wanted == held:
            return False
        revision = row["revision"]
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"),
            "agents_update", {"agent_id": agent_id, "changes": {"scope": {"kind": "ecosystem", "global_capabilities": sorted(wanted)}}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"google-setup-{action}-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", refused)
        return True

    def restart(self, agent_id, notice, key):
        """Ordubashy's managed session closed and opened again (``SessionOpener.restart``), so its preparation adds the new
        tools; ``notice`` is its first message. An agent that is off, or an installation in terminals, is left alone."""
        from qorqut.native_chat import store as chat_store
        chat = getattr(self.runtime, "native_chat", None)
        opener = getattr(chat, "opener", None)
        if opener is None:
            return False
        with self.runtime.database.read() as uow:
            profile = chat_store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if profile is None:
            return False
        opener.restart(profile, notice, key)
        return True


# -- the tools --------------------------------------------------------------------------------------------------------------------

SETUP_ARGUMENTS = schema({
    "action": {"enum": list(ACTIONS), "description": "status, connect, finish or disconnect"},
    # No limits in the schema: a validation message would quote the value, and these may be secrets. Setup checks sizes with
    # fixed messages.
    "client_id": {"type": "string", "description": "connect: the Desktop client's id"},
    "client_secret": {"type": "string", "description": "connect: the Desktop client's secret"},
    "address": {"type": "string", "description": "finish: the full address the browser ended on"},
    "email": {"type": "string", "description": "disconnect: the account to remove, when several are connected"},
}, ("action",))
START_ARGUMENTS = schema({}, ())


class _Caller:
    """Who may use the tools: the configured coordinator in person, at Global; resolved from the installation record, never
    from a caller field. A role grant or a policy override cannot widen this."""

    def __init__(self, application):
        self.app = application

    def caller(self, ctx, uow) -> str:
        from dataclasses import replace
        from qorqut.management.identity import configured_ordubashy
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        coordinator = configured_ordubashy(uow)
        if (ctx.principal_kind != "agent" or ctx.project_id is not None
                or not coordinator or ctx.principal_id != coordinator):
            raise DomainError("forbidden", text.ONLY_ORDUBASHY)
        return ctx.principal_id


class StartTool(_Caller):
    """``google_setup_start``: the ONE Signoff of the set-up. The card carries no argument from the agent."""

    def __init__(self, application, setup):
        super().__init__(application)
        self.setup = setup

    def register(self, registry):
        registry.register(OperationDescriptor(text.START_TOOL, START_ARGUMENTS, effect_kind="records", supports_signoff=True,
            signoff_category="internal_change", scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}),
            resolve_namespace=lambda ctx, args: "global", global_capability="read_global_context",
            description=text.START_DESCRIPTION, prepare=self.prepare, apply=self.apply, validate_targets=self.validate_targets))
        return self

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self.setup.require_startable()
        builder = PlanBuilder(ctx, text.START_TOOL, plain(args), text.CARD_TITLE, namespace="global",
                              affected_scope={"kind": "global"})
        resource = PreviewResource("google_setup", "google", text.CARD_RESOURCE)
        builder.resources.append(resource)
        builder.previews.append(StructuredPreview(resource, tuple(
            FieldChange(path, None, value) for path, value in (*text.card_accounts(self.setup.connections()), *text.CARD_FIELDS))))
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
    """``google_setup`` for the configured Global Ordubashy in person. No Signoff: the one approval was given up front. The
    work runs in ``external`` (outside any transaction); ``apply`` hands the outcome back. The typed arguments stay only in
    the in-memory plan: the operation record keeps their hash and the result, which holds none of them."""

    def __init__(self, application, setup):
        super().__init__(application)
        self.setup = setup
        self.outcomes, self.guard = {}, threading.Lock()

    def register(self, registry):
        registry.register(OperationDescriptor(text.SETUP_TOOL, SETUP_ARGUMENTS, effect_kind="records", supports_signoff=False,
            scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context", description=text.SETUP_DESCRIPTION,
            prepare=self.prepare, external=self.external, apply=self.apply))
        return self

    @staticmethod
    def _check(args):
        """The arguments each action takes, and no others; fixed messages that never repeat a value."""
        wanted = {"status": set(), "disconnect": set(), "connect": {"client_id", "client_secret"}, "finish": {"address"}}
        action = args["action"]
        given = set(args) - {"action"}
        if action == "disconnect":
            given.discard("email")
        if given != wanted[action]:
            raise DomainError("validation_error", "google_setup " + action + " takes " + (
                ", ".join(sorted(wanted[action])) if wanted[action] else "no other argument"))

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
            self.setup._refreshed()          # the card and the gates read the files again; the engine's word is for this answer
            outcome = self.setup.status()
            step = self.setup.next_step(outcome)
            if step:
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
    """``google_setup_start`` is always held for the owner's approval and exists for Ordubashy alone; an owner "deny" on it
    in the agent's settings still wins. The handler proves the configured coordinator in person."""
    denied = role_id != "ordubashy" or scope != "global" or overrides.get(name, defaults.get(name)) == "deny"
    return PolicyDecision("deny" if denied else "signoff", "google_setup_owner_approval")


def setup_policy(name, defaults, overrides, registry, *, role_id, scope, resolve):
    """Before any override: the tool exists for Ordubashy only; for Ordubashy the ordinary policy decides (allowed, unless the
    owner denies it in the agent's settings)."""
    return None if role_id == "ordubashy" else PolicyDecision("deny", "google_setup_ordubashy_only")
