from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import random
import re
import threading
import time

from qorqut.agents.global_scope import active_global
from qorqut.private_files import require_private_directory
from qorqut_operations.contracts import DomainError
from . import poller, store
from .api import HttpBotApi, TelegramApiError
from .config import AGENT_CHATS, TelegramConfig, load_config, read_token
from .inbound import Inbound
from .inbound_media import InboundMedia
from .media_payloads import MediaPayloads
from .outbox import Cleanup, Dispatcher
from .spool import SUFFIX, SecretSpool
from .store import FAIL_CLOSED, MISMATCH_CODES

LOGGER = logging.getLogger(__name__)
STATE_DIR_ENV = "QORQUT_TELEGRAM_STATE_DIR"
DEFAULT_STOP_TIMEOUT = 35
VERIFY_RETRY_SECONDS = (5, 15, 30, 60)
POLL_TIMEOUT_SECONDS = 20


def default_state_dir(environ):
    if environ.get(STATE_DIR_ENV):
        return Path(environ[STATE_DIR_ENV])
    return Path(environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "qorqut" / "telegram"


def require_unversioned(directory, *roots):
    directory = Path(directory).resolve()
    inside = (directory, *directory.parents)
    if any(root is not None and Path(root).resolve() in inside for root in roots):
        raise DomainError("invalid_configuration", "The Telegram state directory must be outside the operations root and workspace")
    if any((folder / ".git").is_file() or (folder / ".git" / "HEAD").exists() for folder in inside):
        raise DomainError("invalid_configuration", "The Telegram state directory must be outside every versioned tree")


class PollerLock:
    def __init__(self, directory, installation_id, bot_id):
        key = hashlib.sha256(f"{installation_id}:{bot_id}".encode()).hexdigest()[:16]
        self.path = Path(directory) / f"poller-{key}.lock"
        self._fd = None

    def acquire(self):
        if self._fd is not None:
            return
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise DomainError("lock_held", "Another Telegram poller holds this installation's lock", retryable=True) from None
        self._fd = fd

    def release(self):
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


class TelegramBridge:
    """Construction is inert; the threads of ``start`` do all token reads, network calls and recovery."""

    def __init__(self, runtime, *, config_path=None, environ=None, api_factory=None, clock=None, sleep=None, rng=None,
                 state_dir=None, authority_check=None, poll_timeout=POLL_TIMEOUT_SECONDS, tick=1.0):
        # These two modules import this one.
        from .owner_input import OwnerInputs
        from .signoffs import SignoffBridge
        self.runtime, self.config_path, self.state_dir_override = runtime, config_path, state_dir
        self.environ = os.environ if environ is None else environ
        self.api_factory = api_factory or (lambda config, token: HttpBotApi(token))
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep, self.rng = sleep or time.sleep, rng or random.Random()
        self.authority_check, self.poll_timeout, self.tick = authority_check, poll_timeout, tick
        self.config = TelegramConfig()
        self.api = self.spool = self.lock = self.gateway = None
        self._stop, self._wake, self._ready = threading.Event(), threading.Event(), threading.Event()
        self._lifecycle = threading.RLock()
        self._threads, self._health = {}, {}
        self._config_signature = self._spool_swept = self._media_swept = None
        self._verify_attempts = 0
        self._recovered = self._media_recovered = False
        # By outbox source kind: admission before a send, follow-up in the transaction of its receipt, and the loader of its file.
        self.admit_hooks, self.sent_hooks, self.media_loaders = {}, {}, {}
        self.timings = {"backoff_base": 5.0, "backoff_cap": 900.0, "max_attempts": 12, "sweep_interval": 900.0,
                        "cleanup_attempts": 8, "spool_sweep_interval": 60.0, "media_sweep_interval": 300.0}
        self.media = MediaPayloads(self)
        # Telegram's own word on the saved token (None before its first answer), and who is told when it changes.
        self.token_refused, self.token_changed = None, lambda: None
        self.steps = []
        self.signoff_bridge = SignoffBridge(self)
        self.dispatcher, self.cleanup = Dispatcher(self), Cleanup(self)
        self.inbound, self.inbound_media = Inbound(self), InboundMedia(self)
        self.owner_inputs = OwnerInputs(self)
        self.steps += [self.dispatcher.run, self.cleanup.run, self.owner_inputs.run]

    @property
    def database(self):
        return self.runtime.database

    @property
    def application(self):
        return self.runtime.application

    def now(self):
        return store.iso(self.clock())

    def wall_state_dir(self):
        return Path(self.state_dir_override) if self.state_dir_override else default_state_dir(self.environ)

    def _admission(self):
        admission = getattr(self.application, "writer_admission", None)
        return nullcontext() if admission is None else admission.writer()

    @contextmanager
    def write(self, operation):
        """Never hold it across I/O."""
        with self._admission(), self.database.transaction(operation="telegram." + operation) as uow:
            self.application.ensure_writes_open(uow)
            yield uow

    @contextmanager
    def read(self):
        with self.database.read() as uow:
            yield uow

    def has_work(self, probe):
        """A look before a write unit is opened, refused exactly when that unit would be."""
        with self._admission(), self.read() as uow:
            self.application.ensure_writes_open(uow)
            return bool(probe(uow))

    def backoff(self, attempts):
        """Seconds with jitter; ``attempts`` counts from 1."""
        ceiling = min(self.timings["backoff_cap"], self.timings["backoff_base"] * 2 ** max(0, attempts - 1))
        return ceiling * (0.5 + self.rng.random() * 0.5)

    def degrade(self, component, reason):
        if self._health.get(component) != reason:
            LOGGER.warning("Telegram bridge %s degraded: %s", component, reason)
        self._health[component] = reason

    def recover_component(self, component):
        self._health.pop(component, None)

    def token_answer(self, *, refused):
        if refused != self.token_refused:
            self.token_refused = refused
            self.token_changed()

    def health(self):
        return dict(self._health)

    def _selected_path(self):
        """The extension's own private file. The environment never names it."""
        return self.config_path

    def _signature(self, path):
        try:
            info = os.stat(path)
        except (OSError, TypeError):
            return None
        return info.st_ino, info.st_mtime_ns, info.st_size

    def _config_moved(self):
        """Also ends readiness when the file changed."""
        path = self._selected_path()
        moved = bool(path) and self._signature(path) != self._config_signature
        if moved:
            self._ready.clear()
        return moved

    def load_config(self):
        path = self._selected_path()
        self.config = load_config(path)
        self._config_signature = self._signature(path)
        return self.config

    def current_config(self):
        """Refused unless the bridge is ready and its binding verifies now."""
        self._config_moved()
        if not self._ready.is_set() or not self.config.enabled:
            raise DomainError("operation_unavailable", "The Telegram bridge is not ready", retryable=True)
        self._check_ready()
        return self.config

    def _check_ready(self, **closing):
        try:
            with self.read() as uow:
                self.check_binding(uow)
        except DomainError as exc:
            if exc.code in FAIL_CLOSED:
                self.fail_closed(exc, **closing)
            raise

    def check_binding(self, uow):
        """The identity that stored receipts, intents and inputs freeze; a mismatch is refused and never adopted."""
        config = self.config
        if not config.enabled:
            raise DomainError("operation_unavailable", "The Telegram bridge is not enabled")
        installation = uow.repository("installation").get("service")
        if not installation:
            raise DomainError("binding_invalid", "The installation record is missing")
        state = store.get_state(uow)
        pinned = state or {"installation_id": config.installation_id, "owner_principal_id": config.owner_principal_id,
                           "config_generation": 1}
        here, owner = installation["installation_id"], installation["owner_principal_id"]
        if not here == config.installation_id == pinned["installation_id"]:
            raise DomainError("installation_binding_mismatch", "This is not the installation the Telegram bridge is bound to")
        if not owner == config.owner_principal_id == pinned["owner_principal_id"]:
            raise DomainError("owner_binding_mismatch", "The installation owner is not the owner the Telegram bridge is bound to")
        if not store.active_principal(uow, owner):
            raise DomainError("binding_invalid", "The bound installation owner is missing or inactive")
        fingerprint = config.binding_fingerprint()
        if state and state["binding_fingerprint"] != fingerprint:
            raise DomainError("binding_changed", "The Telegram binding configuration changed; the bridge is verifying it", retryable=True)
        return {"generation": pinned["config_generation"], "fingerprint": fingerprint, "owner": owner, "installation": here}

    def verify_frozen(self, uow, frozen):
        current = self.check_binding(uow)
        if frozen != current:
            raise DomainError("binding_changed", "The Telegram binding or owner changed after this was accepted")
        return current

    @staticmethod
    def _component(code):
        if code in (*MISMATCH_CODES, "binding_changed"):
            return "binding"
        if code in ("binding_invalid", "lock_held", "invalid_configuration", "binding_conflict"):
            return "startup"
        return "service" if code in store.HELD else "verification"

    def fail_closed(self, exc, *, stop_gateway=False):
        self._ready.clear()
        self.degrade(self._component(exc.code), exc.code)
        if stop_gateway and self.gateway is not None and self.gateway.running:
            try:
                self.gateway.stop()
            except TimeoutError:
                LOGGER.warning("telegram_gateway_still_ending")

    def start(self):
        with self._lifecycle:
            if any(thread.is_alive() for thread in self._threads.values()):
                return
            self._stop.clear()
            self._threads = {}
            self._media_swept, self._media_recovered = None, False
            try:
                self.load_config()
                self.recover_component("config")
            except DomainError as exc:
                self.config = TelegramConfig()
                self.degrade("config", exc.message)
            # Local upkeep comes before anything that can fail, and goes on while Telegram is off.
            self.sweep_spool(startup=True)
            self.sweep_media()
            if self.config.enabled:
                self._recovered, self._verify_attempts = False, 0
                self._ready.clear()
                self._spawn(control=self._control_loop, poller=self._poll_loop)
                return
            if self._spool_open():
                self._spawn(spool=lambda: self._watch("spool", self.sweep_spool, self._spool_open))
            if self._media_open():
                self._spawn(media=lambda: self._watch("media", self.sweep_media, self._media_open))

    def _spawn(self, **targets):
        for name, target in targets.items():
            self._threads[name] = thread = threading.Thread(target=target, name="telegram-" + name, daemon=True)
            thread.start()

    def _watch(self, name, sweep, is_open):
        """Upkeep while no control loop runs, for as long as something is left to expire."""
        while not self._stop.wait(self.timings[name + "_sweep_interval"]):
            try:
                sweep()
                if not is_open():
                    return
            except Exception:
                LOGGER.exception("Telegram %s watch failed", name)

    def _spool_open(self):
        return self.spool is not None and any(self.spool.directory.glob("*" + SUFFIX))

    def _media_open(self):
        """A storage problem counts as open, so that it stays watched and visible."""
        try:
            with self.read() as uow:
                return store.first(uow, "SELECT 1 FROM telegram_file_payloads WHERE state!='deleted' LIMIT 1") is not None
        except Exception:
            return True

    def stop(self, timeout=DEFAULT_STOP_TIMEOUT):
        with self._lifecycle:
            self._stop.set()
            self._wake.set()
            abort = getattr(self.api, "abort_polling", None)
            if abort:
                abort()
            end = time.monotonic() + timeout
            for thread in self._threads.values():
                thread.join(max(0.0, end - time.monotonic()))
            alive = [name for name, thread in self._threads.items() if thread.is_alive()]
            if alive:
                raise TimeoutError("Telegram worker did not stop: " + ", ".join(alive))
            self._threads = {}
            self._ready.clear()
            if self.gateway is not None:
                self.gateway.stop()
            if self.lock is not None:
                self.lock.release()
                self.lock = None
            self._wake.clear()

    def wake(self):
        self._wake.set()

    @staticmethod
    def check_agent_chat(uow, chat):
        profile, role = active_global(uow.connection, chat.agent_id), AGENT_CHATS[chat.name]
        if profile is None or profile["role"]["id"] != role:
            raise DomainError("binding_invalid", f"The {chat.name} chat has no active Global {role} agent")

    def verify_local(self, uow, config):
        installation = uow.repository("installation").get("service")
        if not installation or not store.active_principal(uow, installation["owner_principal_id"]):
            raise DomainError("binding_invalid", "The installation owner is missing or inactive")
        for chat in config.chats:
            if chat.name in AGENT_CHATS:
                self.check_agent_chat(uow, chat)
        return installation

    def verify_remote(self, api, config):
        """Telegram offers no read of one topic, so a topic id is not proven."""
        def require(proven, message):
            if not proven:
                raise DomainError("verification_failed", message[0].upper() + message[1:])

        def record(answer):
            return answer if isinstance(answer, dict) else {}
        me = record(api.get_me())
        require(me.get("id") == config.bot_id and me.get("is_bot") is True, "The token does not belong to the expected bot")
        if record(api.get_webhook_info()).get("url"):
            raise DomainError("webhook_present", "A webhook is installed for this bot; remove it explicitly before polling")
        for chat_id in config.group_ids():
            bindings = config.chats_in(chat_id)
            kind, topics = bindings[0].chat_type, any(chat.message_thread_id is not None for chat in bindings)
            where = "the forum group of " + ", ".join(chat.name for chat in bindings) if topics else f"the {bindings[0].name} chat"
            info = record(api.get_chat(chat_id))
            # The username of a private chat is the owner's own handle; that of any other chat makes it public.
            public = kind != "private" and (info.get("username") or info.get("active_usernames"))
            require((info.get("id"), info.get("type")) == (chat_id, kind) and not public, f"{where} is missing, the wrong type or public")
            require(not topics or info.get("is_forum") is True, f"{where} does not have topics enabled (it is not a forum)")
            if kind == "private":
                continue
            bot = record(api.get_chat_member(chat_id, config.bot_id))
            action = "post messages" if kind == "channel" else "delete messages"
            require(bot.get("status") == "creator" or bot.get("status") == "administrator"
                    and bot.get("can_" + action.replace(" ", "_")) is True, f"The bot lacks administrator rights to {action} in {where}")
            owner = record(api.get_chat_member(chat_id, config.owner_telegram_user_id))
            require(owner.get("status") in ("creator", "administrator", "member"), f"The owner is not a member of {where}")

    def _ensure_ready(self):
        if self.authority_check is not None:
            try:
                self.authority_check()
            except DomainError as exc:
                self.degrade("service", exc.code)
                return False
            self.recover_component("service")
        if self._config_moved():
            try:
                self.load_config()
            except DomainError as exc:
                self.degrade("config", exc.message)
                return False
            self.recover_component("config")
            self._verify_attempts = 0
        if not self.config.enabled:
            self.degrade("config", "disabled")
            return False
        if self._ready.is_set():
            try:
                self._check_ready(stop_gateway=True)
            except DomainError as exc:
                if exc.code not in FAIL_CLOSED:
                    raise
                return False
            return True
        try:
            self._verify()
            return True
        except TelegramApiError as exc:
            self.degrade("verification", "api_" + exc.kind)
        except DomainError as exc:
            if exc.code in MISMATCH_CODES:
                self.fail_closed(exc, stop_gateway=True)
            else:
                self.degrade(self._component(exc.code), exc.code)
        self._verify_attempts += 1
        return False

    def _verify(self):
        config = self.config
        with self.write("readiness") as uow:
            installation = self.verify_local(uow, config)
            store.ensure_state(uow, config, installation, now=self.now())
        self.recover_component("binding")
        token = read_token(config)
        directory = require_private_directory(self.wall_state_dir(), create=True)
        require_unversioned(directory, getattr(self.runtime, "root", None), getattr(self.runtime, "workspace", None))
        self.spool = (self.spool or SecretSpool(directory / "spool")).ensure()
        self.lock = self.lock or PollerLock(directory, installation["installation_id"], config.bot_id)
        self.lock.acquire()
        api = self.api_factory(config, token)
        self.verify_remote(api, config)
        self.api = api
        self.recover()
        self._ready.set()
        for component in ("startup", "verification"):
            self.recover_component(component)
        self._verify_attempts = 0

    def _ensure_gateway(self):
        config, gateway = self.config, self.gateway
        running = gateway is not None and gateway.running
        try:
            if config.enabled and config.gateway.enabled:
                if running and gateway.path == config.gateway.socket_path:
                    return
                from .gateway import Gateway
                if gateway is not None:
                    gateway.stop()
                self.gateway = Gateway(self)
                self.gateway.start(config)
            elif running:
                gateway.stop()
            else:
                return
            self.recover_component("gateway")
        except (DomainError, OSError) as exc:
            self.degrade("gateway", getattr(exc, "code", "socket_error"))

    def recover(self):
        """An attempted send or input may have arrived, so it becomes uncertain; a deletion is repeated."""
        now = self.now()
        with self.write("recover") as uow:
            for table, state, changes in (
                    ("telegram_outbox", "dispatching", "state='uncertain', error_code='interrupted', "
                     "error_message='The service stopped after the send was attempted'"),
                    ("telegram_owner_inputs", "submitting", "state='uncertain', error_code='interrupted'"),
                    ("telegram_cleanup_jobs", "deleting", "state='queued'")):
                uow.connection.execute(f"UPDATE {table} SET {changes}, revision=revision+1, updated_at=? WHERE state='{state}'", (now,))
            referenced = self._spool_referenced(uow)
        if self.spool is not None:
            # A later recovery of the same run can overlap a batch that is not committed yet.
            self.spool.sweep(referenced, now, orphan_grace=60.0 if self._recovered else 0.0)
        self._recovered = True

    @staticmethod
    def _spool_referenced(uow):
        inputs = store.query(uow, "SELECT spool_id FROM telegram_owner_inputs WHERE state IN ('queued','submitting')")
        updates = store.query(uow, "SELECT normalized_json FROM telegram_updates WHERE state='received' AND normalized_json LIKE '%spool_id%'")
        return {row["spool_id"] for row in (*inputs, *(json.loads(row["normalized_json"]) for row in updates)) if row.get("spool_id")}

    def sweep_spool(self, *, startup=False):
        try:
            if self.spool is None:
                directory = self.wall_state_dir() / "spool"
                if not directory.is_dir():
                    return 0
                self.spool = SecretSpool(directory)
            referenced = None
            try:
                with self.read() as uow:
                    referenced = self._spool_referenced(uow)
            except Exception:
                LOGGER.warning("Telegram spool sweep could not read the queue; only expired files were erased")
            return self.spool.sweep(referenced, self.now(), orphan_grace=0.0 if startup else 60.0)
        except OSError:
            LOGGER.warning("Telegram spool sweep failed")
            return 0

    def sweep_media(self):
        self._media_swept = self.clock()
        try:
            if not self._media_recovered:
                self.media.recover()
                self._media_recovered = True
            self.media.sweep()
        except Exception as exc:
            code = exc.code if isinstance(exc, DomainError) else "storage_error" if isinstance(exc, OSError) else "internal_error"
            self.degrade("media", code)
            LOGGER.warning("Telegram media upkeep failed (%s)", type(exc).__name__)
        else:
            self.recover_component("media")

    def _housekeeping(self):
        now = self.clock()

        def due(last, name):
            return last is None or (now - last).total_seconds() >= self.timings[name + "_sweep_interval"]
        if due(self._spool_swept, "spool"):
            self._spool_swept = now
            self.sweep_spool()
        if due(self._media_swept, "media"):
            self.sweep_media()

    def cycle(self):
        """Returns the seconds to wait."""
        self._housekeeping()
        if not self._ensure_ready():
            return VERIFY_RETRY_SECONDS[min(self._verify_attempts, len(VERIFY_RETRY_SECONDS) - 1)] if self.config.enabled else 30
        self._ensure_gateway()
        worked, failure = False, None
        for index, step in enumerate(self.steps):
            if index and self._stop.is_set():
                break
            try:
                worked = bool(step()) or worked
            except DomainError as exc:
                if exc.code in FAIL_CLOSED:
                    self.fail_closed(exc, stop_gateway=True)
                    return 5
                failure = failure or exc.code
            except TelegramApiError as exc:
                failure = failure or "api_" + exc.kind
        if failure is not None:
            self.degrade("worker", failure)
            return 5
        self.recover_component("worker")
        return 0.1 if worked else self.tick

    def _guarded(self, component, label, step):
        try:
            return step()
        except Exception:
            LOGGER.exception("Telegram %s cycle failed", label)
            self.degrade(component, "internal_error")
            return 5.0

    def _control_loop(self):
        delay = 0.0
        while not self._stop.is_set():
            if delay and self._wake.wait(delay):
                self._wake.clear()
            if self._stop.is_set():
                return
            delay = self._guarded("worker", "control", self.cycle)

    def _poll_loop(self):
        while not self._stop.is_set():
            if self._ready.wait(0.5):
                delay = self._guarded("poller", "poll", self.poll_once)
                if delay and self._stop.wait(delay):
                    return

    def poll_once(self):
        return poller.poll_once(self)

    def status(self):
        config = self.config
        try:
            media = self.media.status()
        except Exception as exc:
            media = {"error_code": exc.code if isinstance(exc, DomainError) else "internal_error"}
        result = {"enabled": bool(config.enabled), "state": self._state_label(config), "health": self.health(),
                  "configuration": config.redacted(), "media": media}
        if not config.enabled:
            return result
        with self.read() as uow:
            state = store.get_state(uow)
            if state:
                result |= {key: state[key] for key in ("last_poll_at", "last_update_received_at", "activation_at", "config_generation")}
                result |= {"outage": state["outage_json"], "last_error": state["last_error_json"]}
            try:
                self.check_binding(uow)
                label = "matched"
            except DomainError as exc:
                label = exc.code
            result["binding"] = {"state": label, "generation": state and state["config_generation"],
                                 "effective_at": state and state["binding_effective_at"]}
            result |= store.status_counts(uow)
            result["cleanup_failures"] = [self._manual_cleanup(row, config) for row in result["cleanup_failures"]]
            result["signoffs"] = self.signoff_bridge.status_counts(uow)
        return result

    @staticmethod
    def _manual_cleanup(row, config):
        name, chat_id, topic, provider_id = row["chat_name"], row["chat_id"], row["message_thread_id"], row["telegram_message_id"]
        private = re.fullmatch("-100([0-9]{5,})", str(chat_id))
        link = None
        if private and provider_id is not None:
            link = "/".join(str(item) for item in ("https://t.me/c", private[1], topic, provider_id) if item is not None)
        place = f"the {name.replace('_', ' ')} {'chat' if topic is None else 'topic'}"
        return {"message_id": row["message_id"], "error_code": row["error_code"], "reason": row["reason"], "chat": name,
                "message_thread_id": topic, "telegram_message_id": provider_id, "link": link,
                "still_configured": config.destination(chat_id, topic, name) is not None,
                "instructions": f"Delete this message by hand in {place}" + (f" (open {link})." if link else ".")}

    def _state_label(self, config):
        if not config.enabled:
            return "disabled"
        if self._ready.is_set() and not self._health:
            return "running"
        if self._threads:
            return "degraded" if self._health else "starting"
        return "stopped"
