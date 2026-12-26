from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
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

from qorqut.private_files import fsync_directory, require_private_directory
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import PlanBuilder, schema
from qorqut_operations.contracts import DomainError, plain
from .api import HttpBotApi
from .config import AGENT_CHATS, CHAT_NAMES, TOKEN, VERSION, parse_config, read_token
from .normalize import normalize_update
from .store import iso

LOG = logging.getLogger(__name__)
TOKEN_FILE = "bot.token"
CONFIG_FILE = "config.json"
SETUP_TOOL = "telegram_setup"
CODE_SECONDS = 15 * 60
POLL_TIMEOUT_SECONDS = 20
RETRY_SECONDS = 1.0
HELD_LIMIT, HELD_SECONDS = 8, 60.0
OUTCOME_LIMIT = 64

NOT_ORDUBASHY = "Telegram is set up by the owner's Ordubashy"
NOT_READY = "Ordubashy isn't ready yet, so Telegram can't be linked now"
NOT_SET_UP = "Telegram isn't set up yet."
TOKEN_SAVED = "The bot token is saved. Start the pairing to link your Telegram."
PAIRING = "Open the link on the device that has Telegram, and press Start there."
EXPIRED = "The pairing code expired. Start again."
READY = "Telegram is linked. Signoffs and urgent notices come to the same chat."
TOKEN_REFUSED = ("Telegram no longer accepts the bot's token, so nothing comes in or goes out. Disconnect it here and set it up "
                 "again with a new token.")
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


def _later(seconds, function):
    timer = threading.Timer(seconds, function)
    timer.daemon = True
    timer.start()


def _view(state, note, link=None):
    return {"state": state, "note": note, "link": link}


class Setup:
    """The linking, and the one service that runs the bridge. Construction and ``status`` contact nothing and start nothing.

    ``folder`` is the extension's private folder: ``path``, ``read`` (None for a missing file), ``write`` and ``exists``."""

    def __init__(self, folder, bridge, host, *, client_factory=HttpBotApi, clock=time.time):
        self.folder, self.bridge, self.host = folder, bridge, host
        self.client_factory, self.clock = client_factory, clock
        self.lock, self.stopping = threading.RLock(), threading.Event()
        self.pairing = None  # the open one, in memory only: it holds the code and the token
        self.notice = None  # the sentence that the last pairing or disconnection left for ``not_set_up``
        self._checked = None  # (token, bot id, username) that ``getMe`` last confirmed

    @property
    def config_path(self) -> Path:
        return self.folder.path / CONFIG_FILE

    @property
    def token_path(self) -> Path:
        return self.folder.path / TOKEN_FILE

    def _saved_config(self):
        """``(config, problem)``, both None when there is no file."""
        try:
            raw = self.folder.read(CONFIG_FILE)
        except DomainError:
            return None, DAMAGED
        if raw is None:
            return None, None
        try:
            return parse_config(json.loads(raw.decode("utf-8")), source=str(self.config_path), require_complete=True), None
        except ValueError:
            return None, "The Telegram configuration is not valid JSON."
        except DomainError as exc:
            return None, exc.message

    def _read_token(self):
        raw = self.folder.read(TOKEN_FILE)
        return None if raw is None else raw.decode("utf-8", "replace").strip()

    def _saved_token(self):
        """``(token, whether the file is damaged)``."""
        try:
            text = self._read_token()
        except DomainError:
            return None, True
        return (text, False) if text is None or TOKEN.fullmatch(text) else (None, True)

    def status(self) -> dict:
        with self.lock:
            return self._status()

    def _open(self):
        return self.pairing is not None and self.clock() < self.pairing["expires_at"]

    def _status(self):
        if self.pairing is not None and not self._open():
            self.pairing, self.notice = None, EXPIRED
        config, problem = self._saved_config()
        if config is not None and not config.enabled:
            problem = NOT_ENABLED
        elif config is not None:
            try:
                read_token(config)
            except DomainError as exc:
                problem = exc.message
        token, damaged = (None, False) if config or problem else self._saved_token()
        if problem or damaged:
            return _view("needs_attention", problem or DAMAGED)
        if config and self.bridge.token_refused:
            return _view("ready", TOKEN_REFUSED)  # still ready: the poller goes on, and notices a token that works again
        if config:
            return _view("ready", READY if config.shared_chat is not None else READY_OWN_CHATS)
        if self.pairing:
            return _view("pairing", PAIRING, self.pairing["link"])
        return _view("not_set_up", self.notice or (TOKEN_SAVED if token else NOT_SET_UP))

    def begin(self) -> dict:
        """An open pairing keeps its code and a finished set-up stays. Files that cannot be used are put aside first."""
        with self.lock:
            config, problem = self._saved_config()
            if self._open() or config is not None:
                return self._status()
            if problem is not None:
                self._put_away("damaged-", CONFIG_FILE)
            if self._saved_token()[1]:
                self._put_away("damaged-", TOKEN_FILE)
            return self._pair()

    def accept(self, values) -> dict:
        token = values["bot_token"] if isinstance(values, Mapping) and set(values) == {"bot_token"} else None
        if not isinstance(token, str) or not token.strip():
            raise DomainError("validation_error", NO_VALUES)
        token = token.strip()
        with self.lock:
            if self._saved_config()[0] is not None:
                raise DomainError("invalid_transition", ALREADY_SET_UP)
            self._check_token(token)
            self.folder.write(TOKEN_FILE, token.encode())
            if self._read_token() != token:
                raise DomainError("operation_unavailable", NOT_SAVED)
            self.notice = None
            return self._pair()

    def cancel(self) -> dict:
        with self.lock:
            self._end_pairing()
            return self._status()

    @contextmanager
    def _halted(self, timeout):
        self.stopping.set()
        try:
            with self.lock:
                self._end_pairing()
            self.bridge.stop(timeout)
            yield
        finally:
            self.stopping.clear()

    def disconnect(self, timeout=5) -> dict:
        """Moves the private files aside; nothing is deleted."""
        with self._halted(timeout), self.lock:
            self._put_away("disconnected-", CONFIG_FILE, TOKEN_FILE)
            self._checked, self.notice = None, DISCONNECTED
            return self._status()

    def image(self):
        """None: this pairing hands out a link."""
        return None

    def start(self):
        self.stopping.clear()
        self.bridge.start()

    def stop(self, timeout=5):
        with self._halted(timeout):
            pass

    def _check_token(self, token):
        """Asks Telegram whose token it is. A refusal carries no text of the client, which could name the token."""
        match, me = TOKEN.fullmatch(token), None
        if match:
            try:
                me = self.client_factory(token).get_me()
            except Exception:
                pass
        if not isinstance(me, dict) or me.get("is_bot") is not True or me.get("id") != int(match[1]):
            raise DomainError("validation_error", BAD_TOKEN)
        username = me.get("username")
        if not isinstance(username, str) or not username:
            raise DomainError("validation_error", NO_USERNAME)
        self._checked = token, int(match[1]), username

    def _pair(self):
        """Everything the configuration needs is read before a code is shown."""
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
        if self._checked is None or self._checked[0] != token:
            self._check_token(token)
        _, bot_id, username = self._checked
        self._end_pairing()
        code = secrets.token_urlsafe(16)
        self.pairing = pair = {
            "code": code, "link": f"https://t.me/{username}?start={code}", "expires_at": self.clock() + CODE_SECONDS, "token": token,
            "bot_id": bot_id, "installation": installation, "agent": agent, "origin": origin, "stop": threading.Event()}
        self.notice = None
        threading.Thread(target=self._poll, args=(pair,), name="telegram-pairing", daemon=True).start()
        return self._status()

    def _end_pairing(self):
        if self.pairing is not None:
            self.pairing["stop"].set()
        self.pairing = None

    def _fail_pairing(self, pair, note):
        with self.lock:
            if self.pairing is pair:
                self._end_pairing()
                self.notice = note

    def _poll(self, pair):
        """Long polls with an offset of their own, until the owner pressed Start, the code ran out or the pairing was stopped."""
        try:
            client = self.client_factory(pair["token"])
        except Exception:
            LOG.info("Telegram pairing has no client")
            self._fail_pairing(pair, EXPIRED)
            return
        offset = 0
        while not self.stopping.is_set() and not pair["stop"].is_set():
            if self.clock() >= pair["expires_at"]:
                self._fail_pairing(pair, EXPIRED)
                return
            try:
                updates = client.get_updates(offset, POLL_TIMEOUT_SECONDS, allowed_updates=("message",))
            except Exception:
                LOG.info("Telegram pairing could not poll; it is retried")
                if self.stopping.wait(RETRY_SECONDS):
                    return
                continue
            if self.clock() >= pair["expires_at"] or pair["stop"].is_set():
                continue  # the batch is left unread for the next pairing
            for item in filter(None, map(normalize_update, updates if isinstance(updates, list) else [])):
                offset = max(offset, item["update_id"] + 1)
                if self._claim(pair, item):
                    return

    def _claim(self, pair, item):
        """Whether this message ended the pairing: a person sent the live code in their own private chat."""
        owner = item.get("actor_id")
        if (item.get("kind") != "message" or item.get("chat_type") != "private" or type(owner) is not int or owner <= 0
                or item.get("chat_id") != owner or any(item.get(key) for key in ("from_is_bot", "anonymous", "service"))
                or (item.get("text") or "").strip() != "/start " + pair["code"]):
            return False
        with self.lock:
            if self.pairing is not pair or not self._open():
                return False
            try:
                self._write_config(pair, owner)
                self.notice = None
            except DomainError as exc:
                LOG.info("Telegram pairing could not be finished (%s)", exc.code)
                self.notice = LINK_FAILED
            self._end_pairing()
            return True

    def _write_config(self, pair, owner):
        """The owner's private chat carries all three names."""
        chats = {name: {"chat_id": owner, "type": "private", **({"agent_id": pair["agent"]} if name in AGENT_CHATS else {})}
                 for name in CHAT_NAMES}
        data = {"version": VERSION, "enabled": True, "bot_token_file": str(self.token_path), "owner_telegram_user_id": owner,
                "expected_bot_id": pair["bot_id"], "expected_installation_id": pair["installation"]["installation_id"],
                "expected_owner_principal_id": pair["installation"]["owner_principal_id"], "dashboard_origin": pair["origin"],
                "activation_at": iso(datetime.fromtimestamp(self.clock(), timezone.utc)), "chats": chats,
                "program_gateway": {"enabled": False, "socket_path": None, "producers": []}}
        parse_config(data, require_complete=True)
        self.folder.write(CONFIG_FILE, (json.dumps(data, indent=2) + "\n").encode())
        saved, _ = self._saved_config()
        if saved is None or not saved.enabled:
            raise DomainError("operation_unavailable", LINK_FAILED)

    def _put_away(self, prefix, *names):
        """Into a new folder of the private folder, by renames, so that every file keeps its mode."""
        names = [name for name in names if self.folder.exists(name)]
        if not names:
            return
        folder, stamp, number = self.folder.path, prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), 1
        target = folder / stamp
        while os.path.lexists(target):
            number += 1
            target = folder / f"{stamp}-{number}"
        require_private_directory(target, create=True)
        for name in names:
            os.rename(folder / name, target / name)
        fsync_directory(target)
        fsync_directory(folder)


def _ordubashy(uow):
    from qorqut.management.identity import configured_ordubashy
    return configured_ordubashy(uow)


class RuntimeHost:
    def __init__(self, runtime):
        self.runtime = runtime

    def installation(self):
        with self.runtime.database.read() as uow:
            row = uow.repository("installation").get("service") or {}
        found = {key: row.get(key) for key in ("installation_id", "owner_principal_id")}
        if not all(found.values()):
            raise DomainError("operation_unavailable", NO_INSTALLATION)
        return found

    def coordinator(self):
        with self.runtime.database.read() as uow:
            return _ordubashy(uow)

    def dashboard_origin(self):
        return next(iter(getattr(self.runtime, "service_origins", None) or ()), None)


def refresh_card(runtime):
    """Have the card show the status anew, on a thread of its own: the caller is the poller, which a set-up may be stopping."""
    def refresh():
        try:
            runtime.extension_setups.kept("telegram")
        except Exception as problem:  # noqa: BLE001 - the card is then brought up to date by the next change
            LOG.warning("The Telegram card could not be brought up to date (%s)", type(problem).__name__)
    _later(0, refresh)


def tool_view(view: dict) -> dict:
    shown = {"state": "setting_up" if view["state"] == "pairing" else view["state"], "note": view["note"]}
    if view.get("link"):
        shown["link"] = view["link"]
    return shown


def _setup_status(view):
    from qorqut.extensions import SetupStatus
    return SetupStatus(**tool_view(view))


class Handler:
    def __init__(self, setup: Setup):
        self.setup = setup

    def status(self):
        return _setup_status(self.setup.status())

    def start(self, request):
        if request.by == "ordubashy" and request.agent_id != self.setup.host.coordinator():
            raise DomainError("forbidden", NOT_ORDUBASHY)
        return _setup_status(self.setup.begin())

    def accept(self, values):
        return _setup_status(self.setup.accept(values))

    def image(self):
        return None

    def cancel(self):
        return _setup_status(self.setup.cancel())

    def disconnect(self):
        return _setup_status(self.setup.disconnect())


def _trim(entries, limit):
    while len(entries) > limit:
        entries.pop(next(iter(entries)))


class SetUpTool:
    """``telegram_setup``. The token never reaches a plan, a receipt, a log line or a result: ``hold`` replaces it by a reference."""

    def __init__(self, application, setup: Setup, *, clock=time.monotonic, later=None):
        self.app, self.setup = application, setup
        self.clock, self.later = clock, later or _later
        self.guard = threading.Lock()
        self.held = {}  # reference -> (token, when it was held)
        self.outcomes = {}  # plan hash -> what ``external`` did, for ``apply``
        self._key = secrets.token_bytes(32)

    def register(self, registry):
        registry.register(OperationDescriptor(
            SETUP_TOOL, SETUP_ARGUMENTS, description=SETUP_DESCRIPTION, effect_kind="records", supports_signoff=False,
            scope_kinds=frozenset({"global"}), exposure=frozenset({"mcp"}), global_capability="read_global_context",
            resolve_namespace=lambda ctx, args: "global", normalize_arguments=self.hold, prepare=self.prepare, external=self.external,
            apply=self.apply))
        return self

    def caller(self, ctx, uow) -> str:
        """The configured Ordubashy's id, or a refusal."""
        ctx = self.app.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        coordinator = _ordubashy(uow)
        if ctx.principal_kind != "agent" or not coordinator or ctx.principal_id != coordinator:
            raise DomainError("forbidden", NOT_ORDUBASHY)
        return ctx.principal_id

    def hold(self, arguments):
        """Runs before the engine hashes the arguments. One token always gets one reference, so a repeated call with the same
        idempotency key is answered the same."""
        token = arguments.get("bot_token")
        if not isinstance(token, str):
            return arguments
        reference = "held:" + hmac.new(self._key, token.encode(), hashlib.sha256).hexdigest()[:32]
        with self.guard:
            now = self.clock()
            self._forget_old(now)
            self.held.pop(reference, None)
            self.held[reference] = token, now
            _trim(self.held, HELD_LIMIT)
        self.later(HELD_SECONDS, lambda: self._forget(reference, now))
        return {**arguments, "bot_token": reference}

    def _forget_old(self, now):
        self.held = {key: entry for key, entry in self.held.items() if now - entry[1] <= HELD_SECONDS}

    def _forget(self, reference, at):
        """Leaves a token alone that was handed in again since."""
        with self.guard:
            if reference in self.held and self.held[reference][1] == at:
                del self.held[reference]

    def _take(self, reference):
        with self.guard:
            self._forget_old(self.clock())
            token, _ = self.held.pop(reference, (None, None))
        if token is None:
            raise DomainError("operation_failed", NOT_KEPT, retryable=True)
        return token

    def prepare(self, ctx, args, options, uow):
        self.caller(ctx, uow)
        if set(args) not in ({"bot_token"}, {"action"}):
            raise DomainError("validation_error", "Give the bot token alone, or the action status or cancel.")
        if "bot_token" in args and (not isinstance(args["bot_token"], str) or not args["bot_token"]):
            raise DomainError("validation_error", NO_VALUES)
        return PlanBuilder(ctx, SETUP_TOOL, plain(args), "Telegram set-up").build()

    def external(self, ctx, plan):
        with self.app.database.read() as uow:
            self.caller(ctx, uow)
        action = plan.arguments.get("action")
        if action is None:
            view = self.setup.accept({"bot_token": self._take(plan.arguments.get("bot_token"))})
        else:
            view = self.setup.cancel() if action == "cancel" else self.setup.status()
        with self.guard:
            self.outcomes[plan.payload_hash] = tool_view(view)
            _trim(self.outcomes, OUTCOME_LIMIT)

    def apply(self, ctx, plan, uow):
        with self.guard:
            shown = self.outcomes.pop(plan.payload_hash, None)
        if shown is None:
            raise DomainError("operation_failed", "The Telegram set-up was not changed. Try again.", retryable=True)
        return plain(shown)
