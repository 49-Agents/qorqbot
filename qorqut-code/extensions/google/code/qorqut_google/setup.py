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
* ``disconnect`` removes the account from the engine, revokes the key at Google (best effort), forgets the record, takes
  ``manage_gmail`` back from the bound Ordubashy's profile and sets the program's worker inactive.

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
# use with the same key. Every active global worker gets the Gmail one alike, so none depends on a separate grant; the
# calendar stays Ordubashy's, and a worker asks him for a calendar change. An explicit "deny" the owner put on a tool in the
# agent's settings is never touched.
GRANTS = ("manage_gmail", "manage_calendar")
WORKER_GRANTS = ("manage_gmail",)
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
    def connection(self) -> dict | None:
        """The public connection record plus ``account_id``, or None while Google is not connected (also when the saved
        file cannot be used: the tools then say not connected, and ``status`` says needs attention)."""
        try:
            record = store.load(self.folder)
        except DomainError:
            return None
        return store.public(record) if record is not None else None

    def accounts(self) -> tuple:
        """The Gmail account for the email engine: asked after every engine start."""
        try:
            record = store.load(self.folder)
        except DomainError:
            return ()
        if record is None:
            return ()
        return ({"kind": "gmail", "account_id": store.account_id(record["email"]), "address": record["email"],
                 "client_id": record["client_id"], "client_secret": record["client_secret"],
                 "refresh_token": record["refresh_token"]},)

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
        """What the Connections card shows, from the files of the private folder alone: it asks nobody (not the engine, not
        Google) and writes nothing. ``ready`` with a valid saved key or the Calendar-only marker, ``needs_attention`` when
        a file cannot be used, ``setting_up`` while an approval or an unexpired connect is there, otherwise ``not_set_up``.
        The engine's own word for the account is ``status``'s, the tool's."""
        with self.lock:
            try:
                record = store.load(self.folder)
                marker = record is None and store.load_calendar_only(self.folder)
            except DomainError:
                return SetupStatus("needs_attention", text.NOTES["needs_attention"])
            if record is not None:
                return SetupStatus("ready", text.CONNECTED_NOTE)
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
        """``{state, note, email?, connected_at?, problem?}``; state is one of ``not_set_up``, ``approved``,
        ``waiting_for_google``, ``connected``, ``needs_attention``."""
        with self.lock:
            return self._status()

    def _view(self, state, record=None) -> dict:
        view = {"state": state, "note": text.NOTES[state]}
        if record is not None:
            view.update(email=record["email"], connected_at=record["connected_at"])
        if self.failure and state in {"approved", "waiting_for_google", "needs_attention"}:
            view["problem"] = self.failure
        return view

    def _status(self) -> dict:
        try:
            record = store.load(self.folder)
        except DomainError:
            return self._view("needs_attention")
        if record is not None:
            return self._view("needs_attention" if self._engine_state(record) == "reconnect_required" else "connected", record)
        if self._live_pending() is not None:
            return self._view("waiting_for_google")
        return self._view("approved" if self._approval() is not None else "not_set_up")

    def _engine_state(self, record):
        """The engine's own word for the account (``ready``, ``reconnect_required``, ``unreachable``); None when the engine
        cannot say (not running): a connection is then simply connected."""
        try:
            wanted = store.account_id(record["email"])
            return next((item.get("state") for item in self.engine().accounts() if item.get("account_id") == wanted), None)
        except Exception:  # noqa: BLE001 - status never fails because the engine does
            return None

    def next_step(self, view) -> str | None:
        """What Ordubashy does next, while set-up is open."""
        return {"approved": text.INSTRUCTIONS, "waiting_for_google": text.WAITING,
                "needs_attention": text.NEEDS_ATTENTION}.get(view["state"])

    # -- the approval ------------------------------------------------------------------------------------------------------------
    def require_startable(self):
        """Raise unless a new approval makes sense: nothing connected and no unused approval."""
        with self.lock:
            try:
                connected = store.load(self.folder) is not None
            except DomainError:
                connected = True
            if connected:
                raise DomainError("invalid_transition", text.ALREADY_CONNECTED)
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
            try:
                connected = store.load(self.folder) is not None
            except DomainError:
                connected = True
            if connected:
                raise DomainError("invalid_transition", text.ALREADY_CONNECTED)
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
                if store.load(self.folder) is not None:
                    raise DomainError("invalid_transition", text.ALREADY_CONNECTED)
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
        note, account = text.CONNECTED_NOTE, store.account_id(record["email"])
        try:
            self.engine().put_account({"kind": "gmail", "account_id": account, "address": record["email"],
                                       "client_id": record["client_id"], "client_secret": record["client_secret"],
                                       "refresh_token": record["refresh_token"]})
        except DomainError as problem:
            LOG.info("The Google account was not handed to the mail engine yet (%s)", problem.code)
            note += text.ENGINE_LATER
        agent_id = record["agent_id"]
        self._steps(("The Google program worker was not registered yet", lambda: self.host.register_worker(reactivate=True)),
                    *self._grants(agent_id))
        self._refreshed()          # ready now: its tools reach the agents that hold the grant
        try:
            self.host.restart(agent_id, text.CONNECTED_NOTICE, "google-connected:" + account)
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
            record = store.load(self.folder)
        except Exception:  # noqa: BLE001
            return
        if record is not None and record["agent_id"] == agent_id:
            self._steps(("The Google program worker was not registered yet", lambda: self.host.register_worker()),
                        *self._grants(agent_id))

    def _holders(self, agent_id) -> tuple:
        """The agents Gmail access is given to and taken back from: the bound Ordubashy and every active global worker. A
        host that cannot name the workers (or fails to) leaves Ordubashy alone, as before."""
        try:
            workers = tuple(self.host.global_workers())
        except Exception:  # noqa: BLE001 - the grant to Ordubashy never waits on the list of workers
            workers = ()
        return tuple(dict.fromkeys((agent_id, *workers)))

    def _grants(self, agent_id) -> tuple:
        """One grant step for each holder (Ordubashy's ``GRANTS``, a worker's ``WORKER_GRANTS``), so a grant that fails stops
        no other and the next ``status`` makes it again."""
        return tuple(("The Google access grant was not made yet",
                      lambda holder=holder: self.host.grant(holder, GRANTS if holder == agent_id else WORKER_GRANTS))
                     for holder in self._holders(agent_id))

    # -- disconnect ----------------------------------------------------------------------------------------------------------------
    def disconnect(self, *, refresh=True) -> dict:
        """Remove the connection and everything of a set-up that is open. ``refresh=False`` is for the card, whose own call
        writes the status this returns."""
        with self.lock:
            self._end_listener()
            try:
                record = store.load(self.folder)
            except DomainError:
                # A saved file that cannot be used is what the card offers Disconnect for: it is removed, and there is no key
                # to revoke or account to ask the engine about.
                record = None
                store.forget(self.folder)
            if record is not None:
                try:
                    self.engine().delete_account(store.account_id(record["email"]))
                except DomainError as problem:
                    if problem.code != "operation_unavailable":     # the engine is not running: it holds nothing to remove
                        raise DomainError("operation_failed", "The mail engine did not remove the account. Try again.") from None
                with oauth.http_client(self.transport) as client:
                    oauth.revoke(client, record["refresh_token"])
                store.forget(self.folder)
            store.clear_pending(self.folder)
            store.clear_approval(self.folder)
            store.clear_calendar_only(self.folder)
            self.failure = None
            if record is not None:
                # Gmail access goes with the connection: the capability on the Ordubashy it was bound to and on every active
                # global worker (the Calendar one is core and may have been given apart) and the program's worker.
                self._steps(*(("The Google access was not taken back", lambda holder=holder: self.host.revoke(holder, (GRANTS[0],)))
                              for holder in self._holders(record["agent_id"])),
                            ("The Google program worker was not set inactive", lambda: self.host.retire_worker()))
            view = self._status()
        if refresh:
            self._refreshed()
        return view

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

    def global_workers(self) -> tuple:
        """The ids of the active global workers, in a stable order."""
        from qorqut.agents.worker_access import is_worker
        with self.runtime.database.read() as uow:
            ids = [row[0] for row in uow.connection.execute("SELECT agent_id FROM agent_profiles ORDER BY agent_id")]
            return tuple(agent_id for agent_id in ids if is_worker(uow.connection, agent_id))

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
        """The owner's grant of ``capabilities`` on the profile of ``agent_id``: ``agents_update`` of the profile's scope,
        made as the installation owner. Capabilities already there are left as they are; whether anything was written."""
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        extension = frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        allowed = GLOBAL_CAPABILITIES | extension
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "The agent's profile was not found")
        held = [name for name in json.loads(row["profile_json"]).get("scope", {}).get("global_capabilities", ()) if name in allowed]
        missing = [name for name in capabilities if name in allowed and name not in held]
        if not missing:
            return False
        revision = row["revision"]
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"),
            "agents_update", {"agent_id": agent_id, "changes": {"scope": {"kind": "ecosystem",
                                                                          "global_capabilities": sorted({*held, *missing})}}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"google-setup-grant-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", "The Google access grant was not saved")
        return True

    def revoke(self, agent_id, capabilities) -> bool:
        """The owner's taking back of ``capabilities`` from the profile of ``agent_id``: ``agents_update`` of the profile's
        scope, made as the installation owner. Capabilities the profile does not hold are ignored; whether anything was
        written."""
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        extension = frozenset(getattr(self.runtime.registry, "extension_global_capabilities", ()))
        allowed = GLOBAL_CAPABILITIES | extension
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "The agent's profile was not found")
        held = [name for name in json.loads(row["profile_json"]).get("scope", {}).get("global_capabilities", ()) if name in allowed]
        kept = [name for name in held if name not in capabilities]
        if len(kept) == len(held):
            return False
        revision = row["revision"]
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=allowed, source="dashboard"),
            "agents_update", {"agent_id": agent_id, "changes": {"scope": {"kind": "ecosystem", "global_capabilities": sorted(kept)}}},
            InvocationOptions(expected_revision=revision, idempotency_key=f"google-setup-revoke-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", "The Google access was not taken back")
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
        if (ctx.principal_kind != "agent" or ctx.delegation_assignment_id is not None or ctx.project_id is not None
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
        builder.previews.append(StructuredPreview(resource, tuple(FieldChange(path, None, value) for path, value in text.CARD_FIELDS)))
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
            self.setup.disconnect()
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
