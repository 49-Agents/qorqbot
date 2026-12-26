"""Set-up and background work of contract extensions; a typed value is never logged, returned or noted."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import json
import logging
import threading
import time
from urllib.parse import urlsplit

from qorqut_operations.contracts import DomainError

from .extension_private import PrivateFolder
from .extensions import ServiceDeclaration, SetupStart, SetupStatus
from .service import stopping

LOGGER = logging.getLogger(__name__)

SETUP_FILE = "setup.json"
CHECK_FAILED = "The values were not accepted. Check them and type them again."
# Fits a damaged file and one saved before an update changed the set-up fields.
SET_UP_AGAIN = "The saved set-up does not fit this extension any more. Set it up again."
SIGN_IN_SECONDS = 15 * 60
SIGN_IN_EXPIRED = "This sign-in has expired. Start it again."
SIGN_IN_CODE = "That is not a sign-in code."
NO_SIGN_IN = "This extension has no sign-in."
SIGN_IN_FAILED = "The sign-in could not be started. Try again."
KEY_REFUSED = "extension_key_refused"  # new values refused while ready: the old key and status stay
HANDLER_FAILED = "Set-up stopped with an error. Try again."
NOT_LOADED = "The extension's code is not loaded, so it cannot be set up."
PNG = b"\x89PNG\r\n\x1a\n"


def _web_address(url):
    parts = urlsplit(url or "")
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _ask_adapter(action, call, *args):
    try:
        return call(*args)
    except DomainError:
        raise
    except Exception as problem:
        LOGGER.warning("extension_sign_in_failed action=%s error=%s", action, type(problem).__name__)
        raise DomainError("operation_unavailable", SIGN_IN_FAILED) from None


class KeySetup:
    """`check(values)` returns None or raises DomainError with the note; `sign_in` has start(url) -> (open_url, pending), finish(code, pending, url) -> values."""

    def __init__(self, folder, fields, check, *, sign_in=None,
                 clock=time.monotonic):
        def require(condition, message):
            if not condition:
                raise DomainError("invalid_installation", message)

        require(isinstance(folder, PrivateFolder), "A key set-up keeps its values in the extension's private folder")
        ids = tuple(getattr(field, "id", None) for field in fields)
        require(ids and all(isinstance(name, str) and name for name in ids) and len(set(ids)) == len(ids),
                "A key set-up needs the manifest's setup fields, each with its own id")
        require(callable(check), "A key set-up needs a check of the typed values")
        require(sign_in is None or all(callable(getattr(sign_in, name, None)) for name in ("start", "finish")),
                "A sign-in adapter needs a start and a finish")
        self.folder, self.fields, self.check, self.sign_in, self.clock = folder, ids, check, sign_in, clock
        self._open = None
        self._open_lock = threading.Lock()

    def values(self):
        data = self.folder.read(SETUP_FILE)
        if data is None:
            return None
        try:
            saved = json.loads(data)
        except ValueError:
            saved = None
        if (not isinstance(saved, dict) or set(saved) != set(self.fields)
                or not all(isinstance(value, str) for value in saved.values())):
            raise DomainError("operation_unavailable", SET_UP_AGAIN)
        return saved

    def status(self):
        try:
            saved = self.values()
        except DomainError:
            return SetupStatus("needs_attention", SET_UP_AGAIN)
        return SetupStatus("not_set_up" if saved is None else "ready")

    def start(self, request):
        return self.status()

    def accept(self, values):
        if not isinstance(values, Mapping) or any(name not in self.fields for name in values):
            raise DomainError("validation_error", "Only these values are accepted: " + ", ".join(self.fields))
        missing = [name for name in self.fields if not (isinstance(values.get(name), str) and values[name])]
        if missing:
            raise DomainError("validation_error", "These values are missing: " + ", ".join(missing))
        typed = {name: values[name] for name in self.fields}
        try:
            note = None if self.check(dict(typed)) is None else CHECK_FAILED
        except DomainError as problem:
            note = str(problem.message or "")
            # A check may quote a key the caller never saw (a sign-in's), so screen it here too.
            if not note or any(value in note for value in typed.values()):
                note = CHECK_FAILED
        except Exception:
            note = CHECK_FAILED
        if note is not None:
            return SetupStatus("needs_attention", note)
        self.folder.write(SETUP_FILE, json.dumps(typed, sort_keys=True).encode())
        return self._close_sign_in()

    def sign_in_start(self, return_url):
        if self.sign_in is None:
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        answer = _ask_adapter("start", self.sign_in.start, return_url)
        if not (isinstance(answer, tuple) and len(answer) == 2 and isinstance(answer[0], str) and answer[0]):
            raise DomainError("operation_unavailable", SIGN_IN_FAILED)
        open_url, pending = answer
        with self._open_lock:
            self._open = {"pending": pending, "return_url": return_url, "started_at": self.clock()}
        return replace(self.status(), open_url=open_url)

    def sign_in_finish(self, code, return_url):
        if self.sign_in is None:
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        with self._open_lock:
            taken, self._open = self._open, None
        if not (isinstance(code, str) and 8 <= len(code) <= 2048 and not any(char.isspace() for char in code)):
            raise DomainError("validation_error", SIGN_IN_CODE)
        if taken is None or taken["return_url"] != return_url or self.clock() - taken["started_at"] > SIGN_IN_SECONDS:
            raise DomainError(KEY_REFUSED, SIGN_IN_EXPIRED)
        return self.accept(_ask_adapter("finish", self.sign_in.finish, code, taken["pending"], return_url))

    def image(self):
        return None

    def _close_sign_in(self):
        with self._open_lock:
            self._open = None
        return self.status()

    def cancel(self):
        return self._close_sign_in()

    def disconnect(self):
        self.folder.remove(SETUP_FILE)
        return self._close_sign_in()


def can_set_up(entry):
    return (entry.manifest is not None and not entry.refused_findings
            and entry.status not in ("unsupported", "not_installed"))


def _unless_refused(ready, outcome):
    if ready and isinstance(outcome, SetupStatus) and outcome.state == "needs_attention":
        raise DomainError(KEY_REFUSED, outcome.note or CHECK_FAILED)  # raising leaves the status as it was
    return outcome


class ExtensionSetups:
    """`handler(ext_id)` gives its setup_handler(), or None."""

    def __init__(self, registry, handler):
        self.registry, self._handler = registry, handler
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, ext_id):
        with self._guard:
            return self._locks.setdefault(ext_id, threading.Lock())

    def _usable(self, ext_id):
        entry = self.registry.get(ext_id)
        if not can_set_up(entry):
            raise DomainError("invalid_transition", f"The extension {ext_id!r} cannot be set up: {entry.note}")
        return entry

    def _loaded(self, ext_id):
        handler = self._handler(ext_id)
        if handler is None:
            raise DomainError("operation_unavailable", NOT_LOADED)
        return handler

    def _run(self, ext_id, action, call, *, starting=False, screen=lambda text: text):
        entry = self._usable(ext_id)
        if entry.manifest.setup_kind == "none":
            return entry
        handler = self._loaded(ext_id)
        with self._lock(ext_id):
            try:
                outcome = call(handler)
            except DomainError as problem:
                message = str(problem.message or "")
                if screen(message) == message:
                    raise
                raise DomainError(problem.code, screen(message)) from None
            except Exception as problem:
                LOGGER.warning("extension_setup_failed extension=%s action=%s error=%s", ext_id, action,
                               type(problem).__name__)
                outcome = None
            if not isinstance(outcome, SetupStatus):
                outcome = SetupStatus("needs_attention", HANDLER_FAILED)
            state = "setting_up" if starting and outcome.state == "not_set_up" else outcome.state
            with self.registry.database.transaction() as uow:
                self.registry.set_status(ext_id, state, screen(outcome.note) or None, uow=uow)
        return self.registry.get(ext_id)

    def status(self, ext_id, *, connection=None):
        return self.registry.get(ext_id, connection=connection)

    def kept(self, ext_id):
        return self._run(ext_id, "kept", lambda handler: handler.status())

    def kept_new(self):
        for ext_id in self.registry.recorded_now():
            try:
                self.kept(ext_id)
            except DomainError:
                pass

    def start(self, ext_id, request):
        if not isinstance(request, SetupStart):
            raise DomainError("validation_error", "A set-up start says who asked for it.")
        return self._run(ext_id, "start", lambda handler: handler.start(request), starting=True)

    def accept(self, ext_id, values, *, keep_ready=False):
        """`keep_ready`: a ready extension refuses bad values and stays as it was."""
        typed = [value for value in (values.values() if isinstance(values, Mapping) else ())
                 if isinstance(value, str) and value]

        def screen(text):
            return CHECK_FAILED if text and any(value in text for value in typed) else text

        ready = keep_ready and self._usable(ext_id).status == "ready"
        return self._run(ext_id, "accept", lambda handler: _unless_refused(ready, handler.accept(values)),
                         screen=screen)

    def _signing_in(self, ext_id, method):
        entry = self._usable(ext_id)
        if not entry.manifest.setup_sign_in:
            raise DomainError("invalid_transition", f"The extension {ext_id!r} has no sign-in.")
        if not callable(getattr(self._loaded(ext_id), method, None)):
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        return entry

    def sign_in_start(self, ext_id, return_url):
        """(entry, open_url)."""
        self._signing_in(ext_id, "sign_in_start")
        opened = []

        def call(handler):
            outcome = handler.sign_in_start(return_url)
            if isinstance(outcome, SetupStatus):
                if not _web_address(outcome.open_url):
                    raise DomainError("operation_unavailable", SIGN_IN_FAILED)
                opened.append(outcome.open_url)
            return outcome

        entry = self._run(ext_id, "sign_in_start", call, starting=True)
        return entry, opened[0] if opened else None

    def sign_in_finish(self, ext_id, code, return_url):
        ready = self._signing_in(ext_id, "sign_in_finish").status == "ready"

        def screen(text):
            return SIGN_IN_FAILED if isinstance(code, str) and code and code in text else text

        return self._run(ext_id, "sign_in_finish",
                         lambda handler: _unless_refused(ready, handler.sign_in_finish(code, return_url)), screen=screen)

    def cancel(self, ext_id):
        return self._run(ext_id, "cancel", lambda handler: handler.cancel())

    def refresh(self, ext_id):
        if self._usable(ext_id).manifest.setup_kind != "pairing":
            raise DomainError("invalid_transition", f"The extension {ext_id!r} has no pairing to refresh.")
        return self._run(ext_id, "refresh", lambda handler: handler.status())

    def disconnect(self, ext_id):
        return self._run(ext_id, "disconnect", lambda handler: handler.disconnect())

    def _peek(self, ext_id, handler, action, method):
        with self._lock(ext_id):
            try:
                return getattr(handler, method)()
            except Exception as problem:
                LOGGER.warning("extension_setup_failed extension=%s action=%s error=%s", ext_id, action,
                               type(problem).__name__)
                return None

    def link(self, ext_id):
        handler = self._handler(ext_id) if self._usable(ext_id).manifest.setup_kind == "pairing" else None
        if handler is None:
            return None
        link = getattr(self._peek(ext_id, handler, "link", "status"), "link", None)
        if not isinstance(link, str) or not link or any(char.isspace() for char in link):
            return None
        return link if _web_address(link) else None

    def image(self, ext_id):
        handler = self._handler(ext_id) if self._usable(ext_id).manifest.setup_kind != "none" else None
        if handler is None:
            return None
        image = self._peek(ext_id, handler, "image", "image")
        if isinstance(image, bytes) and image.startswith(PNG):
            return image
        if image is not None:
            LOGGER.warning("extension_setup_failed extension=%s action=image error=not_png", ext_id)
        return None


def _in_background(work):
    threading.Thread(target=work, name="extension-gate", daemon=True).start()


class GatedService:
    """running() is the lifetime's view, not the inner service's, so recovery resumes a gated-off one."""

    def __init__(self, ext_id, declaration, registry, *, changes=None, schedule=_in_background):
        self.ext_id, self.inner, self.registry, self._schedule = ext_id, declaration, registry, schedule
        self._inner_stop = declaration.stop or stopping.void(lambda service, timeout: service.stop(timeout=timeout))
        self._lock = threading.RLock()
        self._started = False
        self._running = False  # inner service started and not proven stopped since
        registry.subscribe(self.changed)
        if changes is not None:
            changes.add_listener(self.feed)

    def declaration(self):
        inner = self.inner
        return ServiceDeclaration(inner.name, self, inner.start_before, inner.stop_before,
                                  start=lambda service: service.start(), stop=self._stop,
                                  running=lambda service: service.running(), timeout=inner.timeout)

    def start(self):
        with self._lock:
            self._started = True
        self.reconcile()

    def _halt(self, name, timeout):
        proof = self._inner_stop(name, self.inner.service, timeout)
        self._running = getattr(proof, "state", None) != "drained"  # anything else still runs
        return proof

    def _stop(self, name, service, timeout):
        with self._lock:
            self._started = False
            return self._halt(name, timeout) if self._running else stopping.drained(name)

    def running(self):
        with self._lock:
            return self._started

    def changed(self, changes):
        if any(change.extension == self.ext_id for change in changes):
            self._schedule(self.reconcile)

    def feed(self, event):
        # A retired or re-roled agent writes nothing to the registry.
        if "agent_profiles" in (event.get("tables") or ()):
            self._schedule(self.reconcile)

    def reconcile(self):
        with self._lock:
            if not self._started:
                return
            inner = self.inner
            try:
                wanted = self.registry.active(self.ext_id)
                if wanted and self._running and inner.running and not inner.running(inner.service):
                    self._running = False
                if wanted and not self._running:
                    (inner.start or (lambda service: service.start()))(inner.service)
                    self._running = True
                elif not wanted and self._running:
                    self._halt(inner.name, inner.timeout)
            except Exception as problem:
                LOGGER.warning("extension_service_failed extension=%s service=%s error=%s", self.ext_id, inner.name,
                               type(problem).__name__)
