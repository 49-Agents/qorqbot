"""Set-up and background work of contract extensions (EXTENSION-CONTRACT.md sections 3, 6 and 10).

``ExtensionSetups`` is the one place a set-up is run: the owner's card and Ordubashy's tool both go through it. It calls
the extension's ``SetupHandler`` only when somebody acts on that extension, and writes the outcome as the extension's
status through the registry (``ExtensionRegistry.set_status``). Nothing calls a handler at start or to show a list: the
list shows the status the registry holds. ``GatedService`` keeps an extension's background service running only while
the extension is ``ready`` and in effect for at least one agent.

``KeySetup`` is the ready-made ``SetupHandler`` for set-up kind ``key``: the owner types the values the manifest lists in
``setup.fields`` on the Connections card, or Ordubashy hands them in with ``extensions_setup`` and the action ``give``,
and they go straight to the extension's private folder as ``setup.json``. A typed value is never logged, never returned
and never put into a note or an error.

With ``setup.sign_in`` in the manifest the owner may also sign in to the outside service on the card instead of typing a
key. The extension gives ``KeySetup`` a sign-in adapter with ``start(return_url) -> (open_url, pending)`` and
``finish(code, pending, return_url) -> values``; ``KeySetup`` keeps the one sign-in that is open, in memory only, and
``ExtensionSetups.sign_in_start`` and ``sign_in_finish`` run it. What the adapter returns as ``values`` is checked and saved
exactly like typed values.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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
# True both for a damaged file and for one saved before an update added or dropped a set-up field.
SET_UP_AGAIN = "The saved set-up does not fit this extension any more. Set it up again."
# A sign-in is finished within this long or started again. The window is taken from OpenRouter's behaviour, whose own code
# lasts ten minutes.
SIGN_IN_SECONDS = 15 * 60
SIGN_IN_EXPIRED = "This sign-in has expired. Start it again."
SIGN_IN_CODE = "That is not a sign-in code."
NO_SIGN_IN = "This extension has no sign-in."
SIGN_IN_FAILED = "The sign-in could not be started. Try again."
# The code of a refusal of typed or signed-in values on an extension that was ready: its key and its status stay as they were.
KEY_REFUSED = "extension_key_refused"


class KeySetup:
    """Set-up kind ``key``. ``fields`` are the manifest's ``setup.fields`` (each with an ``id``). ``check(values)`` is the
    extension's own test of the typed values before they are kept; it may ask its service. It accepts by returning None
    and refuses by raising ``DomainError``; anything else it returns is a refusal too. The message of that
    ``DomainError`` is shown to the owner and to Ordubashy as the note, so it must be a fixed sentence that never contains
    any part of a value. (``ExtensionSetups.accept`` replaces a note that contains a whole typed value with a fixed one; a
    partial quote cannot be caught.)

    The status is ``not_set_up`` while nothing is saved, ``ready`` while ``setup.json`` reads as exactly the current
    fields, and ``needs_attention`` otherwise (a file that is damaged or not private, or one saved before an update of the
    extension changed its fields).

    ``sign_in`` is the extension's optional sign-in adapter (see the module text). ``KeySetup`` keeps ONE sign-in that is
    open: ``{pending, return_url, started_at}`` in process memory, never written anywhere. ``sign_in_finish`` takes and
    clears it before any check, so every finish attempt consumes it; it refuses when there is none, when the return
    address differs or when the start is older than ``SIGN_IN_SECONDS``. A pasted key that is accepted, a disconnect and a
    cancel clear it too, so a late callback can never replace a key that was set another way. ``clock`` is the time source
    (seconds, rising)."""

    def __init__(self, folder: PrivateFolder, fields, check: Callable[[Mapping[str, str]], None], *, sign_in=None,
                 clock: Callable[[], float] = time.monotonic):
        if not isinstance(folder, PrivateFolder):
            raise DomainError("invalid_installation", "A key set-up keeps its values in the extension's private folder")
        ids = tuple(getattr(field, "id", None) for field in fields)
        if not ids or not all(isinstance(name, str) and name for name in ids) or len(set(ids)) != len(ids):
            raise DomainError("invalid_installation", "A key set-up needs the manifest's setup fields, each with its own id")
        if not callable(check):
            raise DomainError("invalid_installation", "A key set-up needs a check of the typed values")
        if sign_in is not None and not (callable(getattr(sign_in, "start", None)) and callable(getattr(sign_in, "finish", None))):
            raise DomainError("invalid_installation", "A sign-in adapter needs a start and a finish")
        self.folder, self.fields, self.check, self.sign_in, self.clock = folder, ids, check, sign_in, clock
        self._open = None
        self._open_lock = threading.Lock()

    def status(self) -> SetupStatus:
        try:
            saved = self.values()
        except DomainError:
            return SetupStatus("needs_attention", SET_UP_AGAIN)
        return SetupStatus("not_set_up" if saved is None else "ready")

    def start(self, request) -> SetupStatus:
        # The values are typed on the card or given by Ordubashy; Qorqbot holds "setting up" meanwhile.
        return self.status()

    def accept(self, values: Mapping[str, str]) -> SetupStatus:
        """Keep the typed values when ``check`` accepts them. A refused check keeps what was saved before and gives
        ``needs_attention`` with the check's fixed message."""
        if not isinstance(values, Mapping) or any(name not in self.fields for name in values):
            raise DomainError("validation_error", "Only these values are accepted: " + ", ".join(self.fields))
        missing = [name for name in self.fields if not (isinstance(values.get(name), str) and values[name])]
        if missing:
            raise DomainError("validation_error", "These values are missing: " + ", ".join(missing))
        typed = {name: values[name] for name in self.fields}
        try:
            answer = self.check(dict(typed))
        except DomainError as problem:
            note = str(problem.message or "")
            # A sentence that holds a whole value (a key from a sign-in is not known to the caller) is replaced.
            return SetupStatus("needs_attention", CHECK_FAILED if any(value in note for value in typed.values()) else note or CHECK_FAILED)
        except Exception:
            return SetupStatus("needs_attention", CHECK_FAILED)
        if answer is not None:
            return SetupStatus("needs_attention", CHECK_FAILED)
        self.folder.write(SETUP_FILE, json.dumps(typed, sort_keys=True).encode())
        self._close_sign_in()
        return self.status()

    def _close_sign_in(self):
        with self._open_lock:
            self._open = None

    def sign_in_start(self, return_url: str) -> SetupStatus:
        """Start a sign-in and answer the status with ``open_url``, where the owner's browser goes next. Whatever sign-in
        was open is replaced. The address is for the owner's browser only: it is not kept."""
        if self.sign_in is None:
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        try:
            answer = self.sign_in.start(return_url)
        except DomainError:
            raise
        except Exception as problem:  # noqa: BLE001 - the adapter's own fault: only its kind is said, and the status stays
            LOGGER.warning("extension_sign_in_failed action=start error=%s", type(problem).__name__)
            raise DomainError("operation_unavailable", SIGN_IN_FAILED) from None
        if not (isinstance(answer, tuple) and len(answer) == 2 and isinstance(answer[0], str) and answer[0]):
            raise DomainError("operation_unavailable", SIGN_IN_FAILED)
        open_url, pending = answer
        with self._open_lock:
            self._open = {"pending": pending, "return_url": return_url, "started_at": self.clock()}
        return replace(self.status(), open_url=open_url)

    def sign_in_finish(self, code, return_url: str) -> SetupStatus:
        """Finish the open sign-in with the ``code`` the service added to the dashboard address. The open sign-in is taken
        first, so a refused finish cannot be tried again. The values the adapter brings go through ``check`` and are
        saved exactly as typed values are (``accept``)."""
        if self.sign_in is None:
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        with self._open_lock:
            taken, self._open = self._open, None
        if not (isinstance(code, str) and 8 <= len(code) <= 2048 and not any(char.isspace() for char in code)):
            raise DomainError("validation_error", SIGN_IN_CODE)
        if taken is None or taken["return_url"] != return_url or self.clock() - taken["started_at"] > SIGN_IN_SECONDS:
            raise DomainError(KEY_REFUSED, SIGN_IN_EXPIRED)
        try:
            values = self.sign_in.finish(code, taken["pending"], return_url)
        except DomainError:
            raise
        except Exception as problem:  # noqa: BLE001 - the adapter's own fault: only its kind is said, and the status stays
            LOGGER.warning("extension_sign_in_failed action=finish error=%s", type(problem).__name__)
            raise DomainError("operation_unavailable", SIGN_IN_FAILED) from None
        return self.accept(values)

    def image(self) -> bytes | None:
        return None

    def cancel(self) -> SetupStatus:
        self._close_sign_in()
        return self.status()

    def disconnect(self) -> SetupStatus:
        self.folder.remove(SETUP_FILE)
        self._close_sign_in()
        return self.status()

    def values(self) -> dict | None:
        """The saved values, for the extension's own work only; None when nothing is saved. Saved values that cannot be
        read as exactly the current fields are refused with a fixed message."""
        data = self.folder.read(SETUP_FILE)
        if data is None:
            return None
        try:
            saved = json.loads(data)
        except ValueError:
            raise DomainError("operation_unavailable", SET_UP_AGAIN) from None
        if not isinstance(saved, dict) or set(saved) != set(self.fields) or not all(isinstance(v, str) for v in saved.values()):
            raise DomainError("operation_unavailable", SET_UP_AGAIN)
        return saved


# -- running a set-up -------------------------------------------------------------------------------------------------
HANDLER_FAILED = "Set-up stopped with an error. Try again."
NOT_LOADED = "The extension's code is not loaded, so it cannot be set up."
PNG = b"\x89PNG\r\n\x1a\n"     # the pairing image is a PNG: its first eight bytes


def can_set_up(entry) -> bool:
    """Whether set-up can work for an ``InstalledExtension``: its manifest was read, neither its folder nor its code was
    refused, and it can run here. Set-up cannot cure any of these, so the card offers no set-up step without it."""
    return (entry.manifest is not None and not entry.refused_findings
            and entry.status not in ("unsupported", "not_installed"))


class ExtensionSetups:
    """Runs the set-up of the installed extensions. ``registry`` is the ``ExtensionRegistry``; ``handler(ext_id)`` gives
    the loaded extension's ``setup_handler()``, or None when its code is not loaded.

    Each action takes the extension's own lock, calls its handler and writes what the handler reports as the status, in
    one transaction of the registry's store. A start that the handler answers with ``not_set_up`` (a key still has to be
    given, or the owner has to sign in) is written as ``setting_up``. A ``DomainError`` from a handler is a refusal: it is
    raised again and the status is left as it was. ``accept`` holds the typed values, so it is the one place that screens
    them: a note or a refusal message that contains a whole typed value is replaced by a fixed sentence. Any other error
    writes ``needs_attention`` with a fixed note; only the kind of error is logged. For set-up kind ``none`` there is
    nothing to do and every action answers the status as it is. Every action answers the extension as the registry now
    lists it (``InstalledExtension``).

    New values that the extension refuses from the owner's card (``accept`` with ``keep_ready``, or the key a sign-in
    brings) or from Global Settings change nothing when the extension was ``ready`` before: its saved values and its status
    stay, and the refusal is raised with the check's note. An extension that was not ready gets ``needs_attention`` with
    that note, as always, and so does any hand-in of Ordubashy's (``give``).

    ``sign_in_start`` and ``sign_in_finish`` run the sign-in of an extension whose manifest has ``setup.sign_in``. The
    address ``sign_in_start`` answers is for the owner's browser: it is returned to the caller and never stored."""

    def __init__(self, registry, handler: Callable[[str], object]):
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

    def status(self, ext_id, *, connection=None):
        """The extension as the registry lists it. No handler is asked."""
        return self.registry.get(ext_id, connection=connection)

    def kept(self, ext_id):
        """After an install that found the extension's private folder kept from an earlier removal: write the status its
        set-up reports now, so a kept key that still fits the fields is ``ready`` again. A newly recorded extension whose
        private folder already holds a set-up is the same case (``kept_new``)."""
        return self._run(ext_id, "kept", lambda handler: handler.status())

    def kept_new(self):
        """After a start recorded extensions for the first time: the status each new set-up reports now, as ``kept`` does
        after an install that found its private folder kept. Only the private folder is read; nothing contacts the
        extension's service. One whose set-up cannot work here keeps the status the start wrote."""
        for ext_id in self.registry.recorded_now():
            try:
                self.kept(ext_id)
            except DomainError:
                pass  # no code loaded, refused or unsupported here: the status stays as the start found it

    def _run(self, ext_id, action, call, *, starting=False, screen=lambda text: text):
        return self._perform(ext_id, action, call, starting=starting, screen=screen)[0]

    def _perform(self, ext_id, action, call, *, starting=False, screen=lambda text: text):
        """``_run``, answering the entry and what the handler reported (None for a set-up kind that has nothing to do)."""
        entry = self._usable(ext_id)
        if entry.manifest.setup_kind == "none":
            return entry, None
        handler = self._handler(ext_id)
        if handler is None:
            raise DomainError("operation_unavailable", NOT_LOADED)
        with self._lock(ext_id):
            try:
                outcome = call(handler)
            except DomainError as problem:
                message = str(problem.message or "")
                if screen(message) == message:
                    raise
                raise DomainError(problem.code, screen(message)) from None
            except Exception as problem:  # noqa: BLE001 - a broken handler is the extension's note, never its text
                LOGGER.warning("extension_setup_failed extension=%s action=%s error=%s", ext_id, action,
                               type(problem).__name__)
                outcome = None
            if not isinstance(outcome, SetupStatus):
                outcome = SetupStatus("needs_attention", HANDLER_FAILED)
            state = "setting_up" if starting and outcome.state == "not_set_up" else outcome.state
            with self.registry.database.transaction() as uow:
                self.registry.set_status(ext_id, state, screen(outcome.note) or None, uow=uow)
        return self.registry.get(ext_id), outcome

    def start(self, ext_id, request: SetupStart):
        if not isinstance(request, SetupStart):
            raise DomainError("validation_error", "A set-up start says who asked for it.")
        return self._run(ext_id, "start", lambda handler: handler.start(request), starting=True)

    def accept(self, ext_id, values: Mapping[str, str], *, keep_ready=False):
        """The typed values, from the owner's card or Ordubashy's ``give``; they reach the handler only and are never
        logged or answered. With ``keep_ready`` (the owner's card and the key from Global Settings), values the extension
        refuses leave a ``ready`` extension as it was: they are refused with ``KEY_REFUSED`` and the check's note."""
        typed = [value for value in (values.values() if isinstance(values, Mapping) else ())
                 if isinstance(value, str) and value]

        def screen(text):
            return CHECK_FAILED if text and any(value in text for value in typed) else text
        ready = keep_ready and self._usable(ext_id).status == "ready"
        return self._run(ext_id, "accept", lambda handler: self._unless_refused(ready, handler.accept(values)), screen=screen)

    @staticmethod
    def _unless_refused(ready, outcome):
        """What ``accept`` or a sign-in's finish reported, or the refusal to raise when the extension was ``ready`` and
        refused the new values: raising leaves the status as it was."""
        if ready and isinstance(outcome, SetupStatus) and outcome.state == "needs_attention":
            raise DomainError(KEY_REFUSED, outcome.note or CHECK_FAILED)
        return outcome

    def _signing_in(self, ext_id, method):
        """The extension whose set-up has a sign-in, or the refusal. Nothing is asked of a handler that has none."""
        entry = self._usable(ext_id)
        if not entry.manifest.setup_sign_in:
            raise DomainError("invalid_transition", f"The extension {ext_id!r} has no sign-in.")
        handler = self._handler(ext_id)
        if handler is None:
            raise DomainError("operation_unavailable", NOT_LOADED)
        if not callable(getattr(handler, method, None)):
            raise DomainError("operation_unavailable", NO_SIGN_IN)
        return entry

    def sign_in_start(self, ext_id, return_url: str):
        """Start the owner's sign-in, as ``start`` does. Answers ``(entry, open_url)``: the entry as the registry now lists
        it and the address the owner's browser opens, which is not stored anywhere."""
        self._signing_in(ext_id, "sign_in_start")

        def call(handler):
            outcome = handler.sign_in_start(return_url)
            if isinstance(outcome, SetupStatus) and (urlsplit(outcome.open_url or "").scheme not in ("http", "https")
                                                     or not urlsplit(outcome.open_url).netloc):
                raise DomainError("operation_unavailable", SIGN_IN_FAILED)
            return outcome
        entry, outcome = self._perform(ext_id, "sign_in_start", call, starting=True)
        return entry, outcome.open_url if isinstance(outcome, SetupStatus) else None

    def sign_in_finish(self, ext_id, code, return_url: str):
        """Finish the owner's sign-in with the code from the dashboard address. The code is one-time and never answered or
        logged. Like ``accept``, a key the extension refuses leaves a ``ready`` extension as it was."""
        entry = self._signing_in(ext_id, "sign_in_finish")
        ready = entry.status == "ready"

        def screen(text):
            return SIGN_IN_FAILED if isinstance(code, str) and code and code in text else text
        return self._run(ext_id, "sign_in_finish",
                         lambda handler: self._unless_refused(ready, handler.sign_in_finish(code, return_url)), screen=screen)

    def cancel(self, ext_id):
        return self._run(ext_id, "cancel", lambda handler: handler.cancel())

    def refresh(self, ext_id):
        """The pairing card's check: what the handler's ``status()`` says now, stored as any action's outcome is. A pairing
        goes on outside every request (the owner scans, the code runs out), so nothing else would store its end. Only for
        set-up kind ``pairing``: another kind's status comes from what it saved, and a check could end a set-up under way."""
        entry = self._usable(ext_id)
        if entry.manifest.setup_kind != "pairing":
            raise DomainError("invalid_transition", f"The extension {ext_id!r} has no pairing to refresh.")
        return self._run(ext_id, "refresh", lambda handler: handler.status())

    def disconnect(self, ext_id):
        return self._run(ext_id, "disconnect", lambda handler: handler.disconnect())

    def link(self, ext_id) -> str | None:
        """The pairing link of set-up kind ``pairing``, for the owner's card only: it is served in the answer to the card's
        ``refresh`` and stored nowhere (never in the status, its note, a log line or a tool result). None for another
        set-up kind, for a handler that has none, and for anything that is not an HTTP(S) address."""
        entry = self._usable(ext_id)
        if entry.manifest.setup_kind != "pairing":
            return None
        handler = self._handler(ext_id)
        if handler is None:
            return None
        with self._lock(ext_id):
            try:
                outcome = handler.status()
            except Exception as problem:  # noqa: BLE001 - the card shows its status without the link
                LOGGER.warning("extension_setup_failed extension=%s action=link error=%s", ext_id, type(problem).__name__)
                return None
        link = getattr(outcome, "link", None)
        if not isinstance(link, str) or not link or any(char.isspace() for char in link):
            return None
        parts = urlsplit(link)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        return link

    def image(self, ext_id) -> bytes | None:
        """The pairing code image for the owner's route: a PNG, or None for anything else. The status is not changed."""
        entry = self._usable(ext_id)
        handler = None if entry.manifest.setup_kind == "none" else self._handler(ext_id)
        if handler is None:
            return None
        with self._lock(ext_id):
            try:
                image = handler.image()
            except Exception as problem:  # noqa: BLE001 - no image is shown, the card keeps its status
                LOGGER.warning("extension_setup_failed extension=%s action=image error=%s", ext_id, type(problem).__name__)
                return None
        if not (isinstance(image, bytes) and image.startswith(PNG)):
            if image is not None:
                LOGGER.warning("extension_setup_failed extension=%s action=image error=not_png", ext_id)
            return None
        return image


# -- background work --------------------------------------------------------------------------------------------------
def _in_background(work):
    threading.Thread(target=work, name="extension-gate", daemon=True).start()


class GatedService:
    """One ``ServiceDeclaration`` of a contract extension, run only while the extension is ``ready`` and in effect for
    at least one agent (``ExtensionRegistry.active``, rule 9).

    ``declaration()`` is what joins the service lifetime in place of the extension's own: the lifetime starts and stops
    this object, and the recovery barrier drains and resumes it, as it would the extension's service. While the lifetime
    has it started, every registry change of the extension (``ExtensionRegistry.subscribe``) checks again whether the
    inner service should run, and starts or stops it. Stopping for the barrier or the lifetime stops the inner service
    through the extension's own stop adapter, so its proof is the extension's. ``changes`` is the process's change feed:
    a commit that writes agent profiles (an agent retired, or its role changed) checks again too, since it writes nothing
    to the registry. ``schedule`` runs a check off the committing thread (a thread of its own unless a test gives
    another).

    ``running()`` says whether the lifetime has this step started, not whether the inner service runs: the barrier
    resumes only what it found running, and a gated off service must come back after it. An inner start that fails is
    logged and not running; the next change tries again."""

    def __init__(self, ext_id, declaration: ServiceDeclaration, registry, *, changes=None, schedule=_in_background):
        self.ext_id, self.inner, self.registry, self._schedule = ext_id, declaration, registry, schedule
        self._inner_stop = declaration.stop or stopping.void(lambda service, timeout: service.stop(timeout=timeout))
        self._lock = threading.RLock()
        self._started = False       # the lifetime has this step started
        self._running = False       # the inner service was started and not proven stopped since
        registry.subscribe(self.changed)
        if changes is not None:
            changes.add_listener(self.feed)

    def declaration(self) -> ServiceDeclaration:
        inner = self.inner
        return ServiceDeclaration(inner.name, self, inner.start_before, inner.stop_before,
                                  start=lambda service: service.start(), stop=self._stop,
                                  running=lambda service: service.running(), timeout=inner.timeout)

    def start(self):
        with self._lock:
            self._started = True
        self.reconcile()

    def _stop(self, name, service, timeout):
        with self._lock:
            self._started = False
            if not self._running:
                return stopping.drained(name)
            proof = self._inner_stop(name, self.inner.service, timeout)
            self._running = getattr(proof, "state", None) != "drained"
            return proof

    def running(self) -> bool:
        with self._lock:
            return self._started

    def changed(self, changes):
        """The registry's subscriber, on the committing thread: only schedules a check."""
        if any(change.extension == self.ext_id for change in changes):
            self._schedule(self.reconcile)

    def feed(self, event):
        """The change feed's listener, on the committing thread: only schedules a check."""
        if "agent_profiles" in (event.get("tables") or ()):
            self._schedule(self.reconcile)

    def reconcile(self):
        with self._lock:
            if not self._started:
                return
            try:
                self._reconcile()
            except Exception as problem:  # noqa: BLE001 - the next change or the next start checks again
                LOGGER.warning("extension_service_failed extension=%s service=%s error=%s", self.ext_id, self.inner.name,
                               type(problem).__name__)

    def _reconcile(self):
        wanted = self.registry.active(self.ext_id)
        if wanted and self._running and self.inner.running and not self.inner.running(self.inner.service):
            # The inner service ended by itself: this check starts it again.
            self._running = False
        if wanted and not self._running:
            (self.inner.start or (lambda service: service.start()))(self.inner.service)
            self._running = True
        elif not wanted and self._running:
            proof = self._inner_stop(self.inner.name, self.inner.service, self.inner.timeout)
            # Only a drained proof is a stop; anything else still runs and the next check stops it again.
            self._running = getattr(proof, "state", None) != "drained"
