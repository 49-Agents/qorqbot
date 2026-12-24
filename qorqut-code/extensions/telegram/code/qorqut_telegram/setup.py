"""Linking the owner's Telegram from the Connections card or on Ordubashy's ask, with no terminal.

The extension ships in every installation and stays dormant until it is set up: no token, no bridge, no thread and no
request. ``Setup`` is the whole life of the linking and ``Handler`` is the extension's set-up interface
(``qorqut.extensions.SetupHandler``) over it:

* The token comes in with Ordubashy's own ``telegram_setup`` or with the owner's card (``accept``). Either way it is held
  in memory, checked with ``getMe`` through the injected client (its numeric prefix is the bot's id and it must be a bot),
  and then written to the extension's private ``bot.token``. It is never echoed, logged, returned or put into a note.
* Pairing is one one-time code (``secrets.token_urlsafe``, fifteen minutes). The card shows the link
  ``https://t.me/<bot>?start=<code>``, which the owner opens on the device that has Telegram; a small poller of the
  set-up's own (``getUpdates``, its own offset) waits for ``/start <code>`` from that exact code, in a private chat, from
  a person. On it the owner's user id and that private chat are written to ``config.json`` and the status is ``ready``.
  The link is served to the owner's card (and to Ordubashy's own tool) and never written to a log line.
* A code that runs out takes the status back to ``not_set_up`` with the sentence that says so; the token stays.
* ``disconnect`` stops the bridge and the pairing and moves the private files into ``disconnected-<UTC>/`` of the same
  folder, as WhatsApp does. Nothing is deleted, and a later set-up starts from nothing.
* ``Setup`` is also the extension's one service: the host runs ``start`` and ``stop`` only while the extension is
  ``ready`` and in effect for an agent, and they run the bridge (poller, spool, Signoff posts, cleanup, gateway).

``status`` reads the private folder alone, so ``create``, ``install``, ``status`` and the switch read no network and start
nothing.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, plain
from qorqut.private_files import fsync_directory, require_private_directory

from .api import HttpBotApi
from .config import AGENT_CHATS, CHAT_NAMES, TOKEN, VERSION, parse_config, read_token
from .normalize import normalize_update

LOG = logging.getLogger(__name__)

TOKEN_FILE = "bot.token"
CONFIG_FILE = "config.json"
SETUP_TOOL = "telegram_setup"
CODE_SECONDS = 15 * 60
POLL_TIMEOUT_SECONDS = 20
RETRY_SECONDS = 1.0
HELD_LIMIT = 8
HELD_SECONDS = 60.0

NOT_ORDUBASHY = "Telegram is set up by the owner's Ordubashy"
NOT_READY = "Ordubashy isn't ready yet, so Telegram can't be linked now"
NOT_SET_UP = "Telegram isn't set up yet."
TOKEN_SAVED = "The bot token is saved. Start the pairing to link your Telegram."
PAIRING = "Open the link on the device that has Telegram, and press Start there."
EXPIRED = "The pairing code expired. Start again."
READY = "Telegram is linked. Signoffs and urgent notices come to the same chat."
# An installation carried over with its own chats (a forum group with topics, or separate chats) keeps them.
READY_OWN_CHATS = "Telegram is linked. Signoffs and urgent notices come to the chats it was set up with."
DISCONNECTED = "Telegram is disconnected. Set it up again to link it."
DAMAGED = "The Telegram set-up files on this computer cannot be used."
NOT_ENABLED = "The Telegram set-up file on this computer is not switched on. Set it up again."
LINK_FAILED = "That press could not finish the set-up. Start again."
NO_TOKEN = "The bot token isn't saved yet. Ordubashy makes the bot with @BotFather, then hands the token in."
NO_VALUES = "Give the bot token from @BotFather, as the field bot_token."
ALREADY_SET_UP = "Telegram is already set up. Disconnect it on its card in Settings, under Connections, first."
BAD_TOKEN = "That token was not accepted by Telegram"
NO_USERNAME = ("That bot has no username, so there is no link to open. Give it one with @BotFather in Telegram, then hand "
               "the token in again.")
NO_ORIGIN = "Qorqbot has no dashboard address set, so Telegram cannot link back to it"
NO_INSTALLATION = "This installation's own record is missing, so Telegram can't be linked now"
NOT_SAVED = "The bot token could not be saved. Try again."
NOT_KEPT = "The bot token was not kept. Hand it in again."
TOOL_STATES = {"not_set_up": "not_set_up", "pairing": "setting_up", "ready": "ready", "needs_attention": "needs_attention"}
SETUP_DESCRIPTION = (
    "Ordubashy only. Set up the owner's Telegram when the owner asks. Give bot_token (the token @BotFather gave you for "
    "the bot you made for the owner) once: it is held in memory, never repeated in a result or a note, and saved in the "
    "extension's private folder. The result gives the link https://t.me/... to open on the device that has Telegram: the "
    "owner presses Start there, and Qorqbot finishes by itself. status: where the set-up stands, and that link again "
    "while the pairing is open, so you can pass it to the owner. cancel stops a pairing that has not finished. Never "
    "repeat the token in chat, notes or files.")
SETUP_ARGUMENTS = schema({
    "bot_token": {"description": "The token @BotFather gave you for the owner's bot. It is held in memory only."},
    "action": {"enum": ["status", "cancel"], "description": "status: where the set-up stands and the link while it is "
                                                           "pairing. cancel: stop a pairing that has not finished."},
})


def _now(clock=time.time) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _later(seconds, function):
    timer = threading.Timer(seconds, function)
    timer.daemon = True
    timer.start()


class Setup:
    """The linking, and the extension's one service. Construction is inert: nothing is read, created or started until
    somebody asks, and ``status`` reads the private folder only."""

    def __init__(self, folder, bridge, host, *, client_factory=HttpBotApi, clock=time.time):
        self.folder, self.bridge, self.host = folder, bridge, host
        self.client_factory, self.clock = client_factory, clock
        self.lock = threading.RLock()
        # One pairing at a time: {"code", "link", "expires_at", "token", "bot_id", "username", "installation", "agent",
        # "origin", "stop"}. In process memory only.
        self.pairing = None
        self.notice = None
        self.stopping = threading.Event()
        self._checked = None    # (token, bot id, username) of the last accepted ``getMe``; no token is printed anywhere

    # -- the private files -------------------------------------------------------------------------------------------

    @property
    def config_path(self) -> Path:
        return self.folder.path / CONFIG_FILE

    @property
    def token_path(self) -> Path:
        return self.folder.path / TOKEN_FILE

    def _saved_config(self):
        """``(TelegramConfig, None)`` for the saved configuration, ``(None, None)`` when there is none, or ``(None,
        sentence)`` when it cannot be read as the set-up writes it. The sentence names the problem and never a value."""
        try:
            raw = self.folder.read(CONFIG_FILE)
        except DomainError:
            return None, DAMAGED
        if raw is None:
            return None, None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError):
            return None, "The Telegram configuration is not valid JSON."
        try:
            return parse_config(data, source=str(self.config_path), require_complete=True), None
        except DomainError as problem:
            return None, problem.message

    def _saved_token(self):
        """``(token, False)`` for the token in the private file, ``(None, False)`` when there is none, or ``(None, True)``
        when the file cannot be read as a token. The token is returned to this module's own code only."""
        try:
            raw = self.folder.read(TOKEN_FILE)
        except DomainError:
            return None, True
        if raw is None:
            return None, False
        text = raw.decode("utf-8", "replace").strip()
        return (text, False) if TOKEN.fullmatch(text) else (None, True)

    def _write_token(self, token):
        """Save the token in the private folder (0600, through the private-file helpers) and read it back."""
        self.folder.write(TOKEN_FILE, token.encode())
        raw = self.folder.read(TOKEN_FILE)
        if raw is None or raw.decode("utf-8", "replace").strip() != token:
            raise DomainError("operation_unavailable", NOT_SAVED)

    # -- the status --------------------------------------------------------------------------------------------------

    @staticmethod
    def _view(state, note, *, link=None):
        return {"state": state, "note": note, "link": link}

    def status(self) -> dict:
        with self.lock:
            return self._status()

    def _status(self) -> dict:
        if self.pairing is not None and self.clock() >= self.pairing["expires_at"]:
            self.pairing, self.notice = None, EXPIRED
        saved, problem = self._saved_config()
        if problem is not None:
            return self._view("needs_attention", problem)
        if saved is not None:
            if saved.enabled is not True:
                return self._view("needs_attention", NOT_ENABLED)
            try:
                read_token(saved)
            except DomainError as refusal:
                return self._view("needs_attention", refusal.message)
            return self._view("ready", READY if saved.shared_chat is not None else READY_OWN_CHATS)
        token, damaged = self._saved_token()
        if damaged:
            return self._view("needs_attention", DAMAGED)
        if self.pairing is not None:
            return self._view("pairing", PAIRING, link=self.pairing["link"])
        return self._view("not_set_up", self.notice or (TOKEN_SAVED if token else NOT_SET_UP))

    # -- the owner's or Ordubashy's actions -------------------------------------------------------------------------

    def begin(self) -> dict:
        """Start pairing, or leave a set-up that is done as it is. A start while a pairing is live keeps that one code, so a
        second press of Start changes nothing the owner may already have opened. A set-up file that cannot be used is put
        aside first (``damaged-<time>/``, nothing deleted), so the card goes back to not set up and is set up again."""
        with self.lock:
            if self.pairing is not None and self.clock() < self.pairing["expires_at"]:
                return self._status()
            saved, problem = self._saved_config()
            if saved is not None:
                return self._status()
            if problem is not None:
                self._put_away("damaged-", (CONFIG_FILE,))
            token, damaged = self._saved_token()
            if damaged:
                self._put_away("damaged-", (TOKEN_FILE,))
            return self._pair()

    def accept(self, values) -> dict:
        """The bot token, from the owner's card (or Ordubashy's hand-in through this module's own tool): checked with
        ``getMe``, saved, and the pairing started. A token Telegram refuses is the fixed refusal and saves nothing."""
        if not isinstance(values, Mapping) or set(values) != {"bot_token"}:
            raise DomainError("validation_error", NO_VALUES)
        token = values["bot_token"]
        if not isinstance(token, str) or not token.strip():
            raise DomainError("validation_error", NO_VALUES)
        with self.lock:
            if self._saved_config()[0] is not None:
                raise DomainError("invalid_transition", ALREADY_SET_UP)
            token = token.strip()
            self._check_token(token)
            self._write_token(token)
            self.notice = None
            return self._pair()

    def cancel(self) -> dict:
        with self.lock:
            self._end_pairing(None)
            return self._status()

    def disconnect(self, timeout=5) -> dict:
        """Stop the bridge and the pairing and put the private files away, as WhatsApp does. Nothing is deleted."""
        self.stopping.set()
        try:
            with self.lock:
                self._end_pairing(None)
            self.bridge.stop(timeout)
            with self.lock:
                self._put_away("disconnected-")
                self._checked = None
                self.notice = DISCONNECTED
                return self._status()
        finally:
            self.stopping.clear()

    def image(self):
        """No code image: this pairing hands the owner a link instead (``SetupStatus.link``)."""
        return None

    # -- the token ----------------------------------------------------------------------------------------------------

    def _check_token(self, token):
        """The bot's id and username, from ``getMe`` through the injected client: the token's numeric prefix is the bot's
        id and it is a bot. A token Telegram refuses is the fixed refusal, and no text of it is kept."""
        match = TOKEN.fullmatch(token)
        if match is None:
            raise DomainError("validation_error", BAD_TOKEN)
        try:
            me = self.client_factory(token).get_me()
        except Exception:  # noqa: BLE001 - the client's own fault is the same plain refusal, and its text is not shown
            raise DomainError("validation_error", BAD_TOKEN) from None
        if not isinstance(me, dict) or me.get("is_bot") is not True or me.get("id") != int(match.group(1)):
            raise DomainError("validation_error", BAD_TOKEN)
        username = me.get("username")
        if not isinstance(username, str) or not username:
            raise DomainError("validation_error", NO_USERNAME)
        self._checked = (token, int(match.group(1)), username)
        return self._checked[1], self._checked[2]

    def _identity(self, token):
        """The bot's id and username for this token: from the last check of the same token, else ``getMe`` now."""
        if self._checked is not None and self._checked[0] == token:
            return self._checked[1], self._checked[2]
        return self._check_token(token)

    # -- pairing ------------------------------------------------------------------------------------------------------

    def _pair(self) -> dict:
        """One code and a poller of its own. Everything the linking will write is read here first, so a code is never
        shown that could not be finished: the installation, Ordubashy, and the dashboard's own address."""
        token, damaged = self._saved_token()
        if token is None:
            raise DomainError("invalid_transition", DAMAGED if damaged else NO_TOKEN)
        installation = self.host.installation() or {}
        if not installation.get("installation_id") or not installation.get("owner_principal_id"):
            raise DomainError("operation_unavailable", NO_INSTALLATION)
        agent = self.host.coordinator()
        if not agent:
            raise DomainError("operation_unavailable", NOT_READY)
        origin = self.host.dashboard_origin()
        if not origin:
            raise DomainError("operation_unavailable", NO_ORIGIN)
        bot_id, username = self._identity(token)
        self._end_pairing(None)     # one poller of the set-up's at a time: a code that ran out leaves its own behind
        code = secrets.token_urlsafe(16)
        pair = {"code": code, "link": f"https://t.me/{username}?start={code}", "expires_at": self.clock() + CODE_SECONDS,
                "token": token, "bot_id": bot_id, "username": username, "installation": installation, "agent": agent,
                "origin": origin, "stop": threading.Event()}
        self.pairing, self.notice = pair, None
        threading.Thread(target=self._poll, args=(pair,), name="telegram-pairing", daemon=True).start()
        return self._status()

    def _end_pairing(self, note):
        pair = self.pairing
        if pair is not None:
            pair["stop"].set()
        self.pairing = None
        if note is not None:
            self.notice = note

    def _poll(self, pair):
        """Wait for the owner's ``/start <code>``, one long poll at a time, until it comes, the code runs out or the set-up
        stops. A failed poll is retried until the code runs out."""
        try:
            client = self.client_factory(pair["token"])
        except Exception:  # noqa: BLE001 - no client, no pairing: the code runs out and the card says so
            LOG.info("Telegram pairing has no client")
            with self.lock:
                if self.pairing is pair:
                    self._end_pairing(EXPIRED)
            return
        offset, waiting = 0, 0.0
        while not self.stopping.is_set() and not pair["stop"].is_set():
            if self.clock() >= pair["expires_at"]:
                with self.lock:
                    if self.pairing is pair:
                        self._end_pairing(EXPIRED)
                return
            try:
                updates = client.get_updates(offset, POLL_TIMEOUT_SECONDS, allowed_updates=("message",))
            except Exception:  # noqa: BLE001 - a failed long poll is retried until the code runs out
                LOG.info("Telegram pairing could not poll; it is retried")
                waiting = RETRY_SECONDS
                if self.stopping.wait(waiting):
                    return
                continue
            if self.clock() >= pair["expires_at"] or pair["stop"].is_set():
                continue        # the code ran out while the poll was open: the batch is left unread for the next start
            for raw in updates if isinstance(updates, list) else []:
                item = normalize_update(raw)
                if item is None:
                    continue
                offset = max(offset, item["update_id"] + 1)
                if self._claim(pair, item):
                    return

    def _claim(self, pair, item):
        """Whether this update is the owner pressing Start with the live code. On it the private configuration is written
        and the status turns ready. A group message, a bot, another code, another chat and any other update are ignored."""
        if item.get("kind") != "message" or item.get("chat_type") != "private":
            return False
        if item.get("from_is_bot") or item.get("anonymous") or item.get("service"):
            return False
        owner, chat = item.get("actor_id"), item.get("chat_id")
        if type(owner) is not int or owner <= 0 or chat != owner:
            return False
        if (item.get("text") or "").strip() != "/start " + pair["code"]:
            return False
        with self.lock:
            if self.pairing is not pair or self.clock() >= pair["expires_at"]:
                return False
            try:
                self._write_config(pair, owner)
            except DomainError as refusal:
                LOG.info("Telegram pairing could not be finished (%s)", refusal.code)
                self._end_pairing(LINK_FAILED)
                return True
            self.pairing, self.notice = None, None
            pair["stop"].set()
            return True

    def _write_config(self, pair, owner_user_id):
        """The private ``config.json``: today's configuration format exactly, for the one private chat that carries all
        three names, written through the private-file helpers and read back."""
        chats = {}
        for name in CHAT_NAMES:
            binding = {"chat_id": owner_user_id, "type": "private"}
            if name in AGENT_CHATS:
                binding["agent_id"] = pair["agent"]
            chats[name] = binding
        data = {"version": VERSION, "enabled": True, "bot_token_file": str(self.token_path),
                "owner_telegram_user_id": owner_user_id, "expected_bot_id": pair["bot_id"],
                "expected_installation_id": pair["installation"]["installation_id"],
                "expected_owner_principal_id": pair["installation"]["owner_principal_id"],
                "dashboard_origin": pair["origin"], "activation_at": _now(self.clock), "chats": chats,
                "program_gateway": {"enabled": False, "socket_path": None, "producers": []}}
        parse_config(data, require_complete=True)     # the file must be what the bridge reads back
        self.folder.write(CONFIG_FILE, (json.dumps(data, indent=2) + "\n").encode())
        saved, problem = self._saved_config()
        if problem is not None or saved is None or saved.enabled is not True:
            raise DomainError("operation_unavailable", LINK_FAILED)

    # -- the service -------------------------------------------------------------------------------------------------

    def start(self):
        """The service's start: the host runs it only while the extension is ready and in effect for an agent."""
        self.stopping.clear()
        self.bridge.start()

    def stop(self, timeout=5):
        """End a pairing and stop the bridge. The host calls this when the extension stops being ready or in effect as
        well as at shutdown, so the set-up can start again afterwards."""
        self.stopping.set()
        try:
            with self.lock:
                self._end_pairing(None)
            self.bridge.stop(timeout)
        finally:
            self.stopping.clear()

    # -- putting the private files away ------------------------------------------------------------------------------

    def _put_away(self, prefix, names=(CONFIG_FILE, TOKEN_FILE)):
        """Move those of the private files that are there into a folder of their own inside the private folder, each by one
        rename so it keeps its mode. Nothing is deleted."""
        names = [name for name in names if self.folder.exists(name)]
        if not names:
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder = self.folder.path
        target, number = folder / (prefix + stamp), 1
        while os.path.lexists(target):
            number += 1
            target = folder / f"{prefix}{stamp}-{number}"
        require_private_directory(target, create=True)
        for name in names:
            os.rename(folder / name, target / name)
        fsync_directory(target)
        fsync_directory(folder)


class RuntimeHost:
    """What the linking reads from the running installation: its id and owner, the configured Ordubashy, and the
    dashboard's own address. Nothing is written."""

    def __init__(self, runtime):
        self.runtime = runtime

    def installation(self):
        with self.runtime.database.read() as uow:
            installation = uow.repository("installation").get("service")
        if not installation or not installation["installation_id"] or not installation["owner_principal_id"]:
            raise DomainError("operation_unavailable", NO_INSTALLATION)
        return {"installation_id": installation["installation_id"],
                "owner_principal_id": installation["owner_principal_id"]}

    def coordinator(self):
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def dashboard_origin(self):
        """The dashboard's own address: the first origin the service was assembled with (``Runtime.service_origins``)."""
        origins = getattr(self.runtime, "service_origins", ()) or ()
        return origins[0] if origins else None


class Handler:
    """The extension's set-up interface (``SetupHandler``) over ``Setup``: the card's start, values, cancel and disconnect,
    Ordubashy's start through ``extensions_setup``, and the pairing link the card reads again with ``refresh``. It reads
    its own private files only and contacts nothing until somebody starts a set-up. No note, error or link of it holds a
    token."""

    def __init__(self, setup: Setup):
        self.setup = setup

    @staticmethod
    def _status(view: dict):
        from qorqut.extensions import SetupStatus
        state, note, link = view["state"], view["note"], view.get("link")
        if state == "pairing":
            return SetupStatus("setting_up", note, link=link)
        if state == "ready":
            return SetupStatus("ready", note)
        if state == "not_set_up":
            return SetupStatus("not_set_up", note)
        return SetupStatus("needs_attention", note)

    def status(self):
        return self._status(self.setup.status())

    def start(self, request):
        """Start the pairing. Ordubashy's own start must be the configured Ordubashy's; the owner's is the card's."""
        if request.by == "ordubashy" and request.agent_id != self.setup.host.coordinator():
            raise DomainError("forbidden", NOT_ORDUBASHY)
        return self._status(self.setup.begin())

    def accept(self, values):
        return self._status(self.setup.accept(values))

    def image(self):
        return None

    def cancel(self):
        return self._status(self.setup.cancel())

    def disconnect(self):
        return self._status(self.setup.disconnect())


class SetUpTool:
    """``telegram_setup``: Ordubashy's own set-up tool, listed whatever the extension's status is. The token he hands in
    never reaches a plan, a receipt, a log line or a result: ``hold`` takes it out of the arguments before the engine
    hashes them, and keeps it in this process's memory under a reference until the set-up takes it or a minute passes."""

    def __init__(self, application, setup: Setup, *, clock=time.monotonic, later=None):
        self.app, self.setup = application, setup
        self.outcomes, self.guard = {}, threading.Lock()
        self.held, self.clock = {}, clock
        self.later = later or _later
        self._key = secrets.token_bytes(32)

    def register(self, registry):
        registry.register(OperationDescriptor(SETUP_TOOL, SETUP_ARGUMENTS, effect_kind="records", supports_signoff=False,
            scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}), resolve_namespace=lambda ctx, args: "global",
            global_capability="read_global_context", description=SETUP_DESCRIPTION, prepare=self.prepare,
            external=self.external, apply=self.apply, normalize_arguments=self.hold))
        return self

    # -- who may call ------------------------------------------------------------------------------------------------

    def caller(self, ctx, uow) -> str:
        from dataclasses import replace
        from qorqut.management.identity import configured_ordubashy
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        coordinator = configured_ordubashy(uow)
        if (ctx.principal_kind != "agent" or ctx.delegation_assignment_id is not None
                or not coordinator or ctx.principal_id != coordinator):
            raise DomainError("forbidden", NOT_ORDUBASHY)
        return ctx.principal_id

    # -- the token between the arguments and the set-up --------------------------------------------------------------

    def hold(self, arguments):
        """The registry's ``normalize_arguments``: it runs on the checked arguments, before the engine hashes them or
        builds a plan. The token is kept in this process's memory under a reference it stands in for, and forgotten a
        minute after it was held whether or not a set-up took it. The reference is the same for the same token, so a
        repeated call with the same idempotency key still answers the same."""
        token = arguments.get("bot_token")
        if not isinstance(token, str):
            return arguments
        reference = "held:" + hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()[:32]
        with self.guard:
            now = self.clock()
            self._prune(now)
            self.held.pop(reference, None)
            self.held[reference] = (token, now)
            while len(self.held) > HELD_LIMIT:
                self.held.pop(next(iter(self.held)))
        self.later(HELD_SECONDS, lambda: self._forget(reference, now))
        return {**arguments, "bot_token": reference}

    def _prune(self, now):
        for reference in [key for key, (_, at) in self.held.items() if now - at > HELD_SECONDS]:
            del self.held[reference]

    def _forget(self, reference, at):
        with self.guard:
            if self.held.get(reference, (None, None))[1] == at:
                self.held.pop(reference, None)

    def _take(self, reference):
        with self.guard:
            self._prune(self.clock())
            held = self.held.pop(reference, None) if isinstance(reference, str) else None
        return held[0] if held else None

    # -- the tool ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _check(args):
        """The arguments each call takes, and no others; fixed sentences that never repeat a value."""
        keys = set(args)
        if keys == {"bot_token"}:
            if not isinstance(args["bot_token"], str) or not args["bot_token"]:
                raise DomainError("validation_error", NO_VALUES)
            return
        if keys == {"action"}:
            return
        raise DomainError("validation_error", "Give the bot token alone, or the action status or cancel.")

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        self._check(args)
        return PlanBuilder(ctx, SETUP_TOOL, plain(args), "Telegram set-up").build()

    def external(self, ctx, plan):
        with self.app.database.read() as uow:
            self.caller(ctx, uow)
        args = plan.arguments
        if "action" in args:
            outcome = self.setup.cancel() if args["action"] == "cancel" else self.setup.status()
        else:
            token = self._take(args.get("bot_token"))
            if token is None:
                raise DomainError("operation_failed", NOT_KEPT, retryable=True)
            outcome = self.setup.accept({"bot_token": token})
        shown = tool_view(outcome)
        with self.guard:
            self.outcomes[plan.payload_hash] = shown
            while len(self.outcomes) > 64:      # an outcome whose apply never ran is not kept forever
                self.outcomes.pop(next(iter(self.outcomes)))

    def apply(self, ctx, plan, uow):
        with self.guard:
            shown = self.outcomes.pop(plan.payload_hash, None)
        if shown is None:
            raise DomainError("operation_failed", "The Telegram set-up was not changed. Try again.", retryable=True)
        return plain(shown)


def tool_view(view: dict) -> dict:
    """What Ordubashy reads of a set-up view: the state, its plain sentence and, while a pairing is open, the link to open
    on the device that has Telegram. He is the one who set the extension up, so the link is his to pass to the owner; it
    reaches nothing else."""
    shown = {"state": TOOL_STATES.get(view["state"], view["state"]), "note": view["note"]}
    if view.get("link"):
        shown["link"] = view["link"]
    return shown

