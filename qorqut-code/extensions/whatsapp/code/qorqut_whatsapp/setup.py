from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from qorqut.extensions import SetupStart, SetupStatus
from qorqut.private_files import fsync_directory, require_private_directory, write_private_file
from qorqut_operations.contracts import DomainError

from . import binding
from .client import ManagedWhatsApp, read_secret
from .receiver import open_log, tail

LOG = logging.getLogger(__name__)

STATES = ("unsupported", "not_set_up", "linking", "finishing", "connected", "failed")
NOTES = {
    "unsupported": "WhatsApp can't be linked on this computer yet.",
    "not_set_up": "WhatsApp isn't linked yet.",
    "linking": "Scan the code with your phone: in WhatsApp, open Settings, then Linked devices, then Link a device.",
    "finishing": "The phone is linked. Qorqbot is finishing the setup by itself.",
    "connected": "WhatsApp is linked. Ordubashy can read your chats, and a message is sent only after you approve it.",
    "read_only": "WhatsApp is linked for reading. Sending through your approval isn't set up yet.",
    "expired": "The linking code expired. Start again.",
    "pair_failed": "Linking didn't finish. Try again.",
    "finish_failed": "The phone is linked, but Qorqbot couldn't finish the setup. Try again.",
    "unlinked": ("WhatsApp removed this link, for example because WhatsApp moved to a new phone. Link the phone again: "
                 "until then no chat is read and nothing is sent."),
    "stopped": "The WhatsApp program on this computer keeps stopping. Try again.",
    "damaged": "The WhatsApp setup file on this computer is damaged.",
    "disconnected": "Also remove this linked device on your phone: Settings, Linked devices.",
}
NOT_ORDUBASHY = "WhatsApp is set up by the owner's Ordubashy"
NOT_READY = "Ordubashy isn't ready yet, so WhatsApp can't be linked now"
NO_VALUES = "WhatsApp is linked by scanning the code on its card, not by typing values."
LINKED_NOTICE = ("<qorqut-whatsapp-notice>\nThe owner's WhatsApp is now linked: whatsapp_read is available to you. Tell the owner "
                 "in one line that WhatsApp is connected and that any message you propose with whatsapp_send is sent only "
                 "after they approve it. This notice needs no other reply.\n</qorqut-whatsapp-notice>")
OPERATION = "whatsapp_send"
# The helper's own last words (native/*.go).
UNLINKED = b"WhatsApp unlinked this device"
OTHER_ACCOUNT = b"belongs to another WhatsApp account"
CODE_EXPIRED = b"pairing ended (timeout)"


class Stopping(Exception):
    pass


def _reason(problem) -> str:
    return getattr(problem, "code", type(problem).__name__)


def _view(state, note=None, *, qr=False, send_ready=False) -> dict:
    note = note or state
    return {"state": state, "note": NOTES[note], "reason": note, "qr": qr, "send_ready": send_ready}


class Setup:
    FINISH_ATTEMPTS = 8
    RETRY_SECONDS = 15.0
    ACCOUNT_SECONDS = 60.0
    RECEIVER_ATTEMPTS = 5
    STEADY_SECONDS = 600.0  # ends further apart than this do not add up

    def __init__(self, paths, receiver, host, *, popen=subprocess.Popen, client_factory=ManagedWhatsApp):
        self.paths, self.receiver, self.host = paths, receiver, host
        self.popen, self.client_factory = popen, client_factory
        self.lock = threading.RLock()
        self.pairing = self.pair_log = self.finisher = None
        self.cancelled, self.failure, self.notice = False, None, None
        self.stopping = threading.Event()
        self.ends = []  # monotonic times the helper ended by itself
        receiver.ended = self._receiver_ended

    @property
    def root(self) -> Path:
        return self.paths.instance_root

    def start(self):
        self.stopping.clear()
        try:
            with self.lock:
                self.receiver.start()
                if binding.setup_marker_path(self.root).is_file() and binding.linked(self.root):
                    self._kick()
                lost = self._status()["reason"] == "unlinked"
        except binding.HelperUnusable as problem:
            self._unusable(problem)
            return
        if lost:  # off this thread, which may hold the host's locks
            threading.Thread(target=self.host.refresh, name="whatsapp-status", daemon=True).start()

    def _unusable(self, problem):
        """Not under the lock: the host's gate stops this service over the note."""
        LOG.warning("WhatsApp was not started: its helper could not be renewed (%s)", problem.reason)
        self.host.attention(problem.message)

    def _halt(self, timeout):
        self.stopping.set()
        with self.lock:
            self._end_pairing(timeout)
            finisher = self.finisher
        if finisher is not None:
            finisher.join(timeout)
        return finisher

    def stop(self, timeout=5):
        finisher = None
        try:
            finisher = self._halt(timeout)
            with self.lock:
                self.receiver.stop(timeout)
            if finisher is not None and finisher.is_alive():
                raise TimeoutError("The WhatsApp set-up did not stop")
        finally:
            if finisher is None or not finisher.is_alive():
                self.stopping.clear()

    def disconnect(self, timeout=5) -> dict:
        try:
            self._halt(timeout)
            with self.lock:
                self.receiver.stop(timeout)
                self._put_away()
                self.failure, self.notice = None, "disconnected"
                return self._status()
        finally:
            self.stopping.clear()

    def _receiver_ended(self, process, said):
        try:
            self._after_end(process, said)
        except binding.HelperUnusable as problem:
            self._unusable(problem)

    def _after_end(self, process, said):
        with self.lock:
            if self.receiver.process is not process or self.stopping.is_set():
                return
            if OTHER_ACCOUNT in said:
                self._drop_index()
                self.receiver.start()
                return
            unlinked = UNLINKED in said
            now = time.monotonic()
            self.ends = [at for at in self.ends if now - at < self.STEADY_SECONDS] + [now]
            if unlinked:
                LOG.warning("WhatsApp dropped the linked phone; it has to be linked again")
                self.ends = []
                binding.setup_marker_path(self.root).unlink(missing_ok=True)
                binding.replace_private(self.root, binding.unlinked_marker_path(self.root).name, b"")
            elif len(self.ends) >= self.RECEIVER_ATTEMPTS:
                LOG.warning("The WhatsApp helper keeps stopping")
                self.failure = "stopped"
        if unlinked or self.failure == "stopped":
            self.host.refresh()
        elif not self.stopping.wait(self.RETRY_SECONDS):
            with self.lock:
                if self.receiver.process is process and not self.stopping.is_set():
                    LOG.info("The WhatsApp helper stopped; it is started again")
                    self.receiver.start()

    def running(self) -> bool:
        return self.receiver.running() or self._pairing_alive() or self._finishing()

    def _pairing_alive(self) -> bool:
        return self.pairing is not None and self.pairing.poll() is None

    def _finishing(self) -> bool:
        return self.finisher is not None and self.finisher.is_alive()

    def status(self) -> dict:
        with self.lock:
            return self._status()

    def _status(self) -> dict:
        root = self.root
        try:
            value = binding.load_binding(root)
        except DomainError:
            return _view("failed", "damaged")
        if self._pairing_alive():
            return _view("linking", qr=(binding.data_path(root) / "pair.png").is_file())
        if value is None or not binding.linked(root):
            if self.failure:
                return _view("failed", self.failure)
            # A version 2 binding means a phone was linked once.
            if value is not None and (value["version"] == 2 or binding.unlinked_marker_path(root).is_file()):
                return _view("failed", "unlinked")
            if value is None and binding.helper(root) is None:
                return _view("unsupported")
            return _view("not_set_up", self.notice)
        if binding.setup_marker_path(root).is_file():
            if self.failure:
                return _view("failed", self.failure)
            self._kick()  # resumes what a restart interrupted
            return _view("finishing")
        if self.failure == "stopped":
            return _view("failed", "stopped")
        ready = value["version"] == 2 and self.host.send_ready(value["agent_id"])
        return _view("connected", None if ready else "read_only", send_ready=ready)

    def begin(self, agent_id: str) -> dict:
        from .__main__ import install_reader, renew_helper
        with self.lock:
            if self.stopping.is_set():
                raise DomainError("operation_unavailable", "Qorqbot is stopping. Try again in a moment.", retryable=True)
            root = self.root
            value = binding.load_binding(root)
            if self._pairing_alive():
                return self._status()
            if value is not None and binding.linked(root):
                if value["agent_id"] != agent_id:
                    raise DomainError("forbidden", "WhatsApp is linked for another Ordubashy")
                renew_helper(root, value)       # refuses with the owner's sentence while no helper can be started
                if value["version"] == 2 and not binding.setup_marker_path(root).is_file():
                    if self.failure == "stopped":
                        self.failure, self.ends = None, []
                else:
                    self.failure = None
                    self._mark(agent_id)
                    self._kick()
                return self._status()
            if binding.helper(root) is None and (value is None or not Path(value["binary"]).is_file()):
                return _view("unsupported")
            self.failure = self.notice = None
            self.receiver.stop()  # the helper's lock admits one process
            if value is not None:
                dead = value["version"] == 2 or binding.unlinked_marker_path(root).is_file()
                if dead:
                    self._drop_session()
                if dead or value["agent_id"] != agent_id or not Path(value["binary"]).is_file():
                    binding.root_binding(root).unlink(missing_ok=True)
                    value = None
            if value is None:
                try:
                    value = install_reader(root, agent_id)
                except ValueError as problem:
                    raise DomainError("operation_unavailable", str(problem)) from None
            value = renew_helper(root, value)
            folder = Path(value["socket"]).parent
            if not all(binding.socket_fits(folder / name) for name in ("read.sock", "send.sock")):
                raise DomainError("invalid_configuration", "This installation path is too long for WhatsApp; use a shorter Qorqbot folder path")
            self._mark(agent_id)
            self._pair(value)
            return self._status()

    def cancel(self) -> dict:
        with self.lock:
            self._end_pairing(5)
            self.failure = None
            if not binding.linked(self.root):
                self._forget()
            return self._status()

    def qr(self) -> bytes | None:
        with self.lock:
            if not self._pairing_alive():
                return None
            path = binding.data_path(self.root) / "pair.png"
            try:
                return None if path.is_symlink() else path.read_bytes()
            except OSError:
                return None

    def _pair(self, value):
        from .__main__ import pair_command
        args, data, environment = pair_command(self.root, value)
        log = data / "pair.log"  # private: it names the code image
        log.unlink(missing_ok=True)
        self.pair_log = open_log(log)
        try:
            process = self.popen(args, stdin=subprocess.DEVNULL, stdout=self.pair_log, stderr=self.pair_log, cwd=data,
                                 env=environment, start_new_session=True)
        except BaseException:
            self._close_pairing()
            raise
        self.pairing, self.cancelled = process, False
        threading.Thread(target=self._watch, args=(process,), name="whatsapp-pairing", daemon=True).start()

    def _watch(self, process):
        code = process.wait()
        with self.lock:
            if process is not self.pairing:
                return
            self._close_pairing()
            if self.cancelled or self.stopping.is_set():
                return
            said = tail(binding.data_path(self.root) / "pair.log")
            if OTHER_ACCOUNT in said and binding.linked(self.root):
                self._drop_index()
            elif code != 0 or not binding.linked(self.root):
                self.failure = "expired" if CODE_EXPIRED in said else "pair_failed"
                LOG.info("WhatsApp linking ended without a linked phone")
                self._forget()
                return
            LOG.info("WhatsApp is linked; finishing the setup")
            self._kick()

    def _end_pairing(self, timeout):
        process = self.pairing
        if process is None:
            return
        self.cancelled = True
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=timeout)
        self._close_pairing()

    def _close_pairing(self):
        self.pairing = None
        if self.pair_log is not None:
            self.pair_log.close()
            self.pair_log = None

    def _put_away(self):
        root = self.root
        found = (binding.data_path(root), binding.root_binding(root), binding.send_secret_path(root),
                 binding.setup_marker_path(root), binding.unlinked_marker_path(root))
        self._move([path for path in found if os.path.lexists(path)], "disconnected-")

    def _drop_session(self):
        self._move(binding.data_path(self.root).glob("session.sqlite3*"), "unlinked-")
        binding.unlinked_marker_path(self.root).unlink(missing_ok=True)

    def _drop_index(self):
        LOG.info("Another WhatsApp account was linked; the earlier account's messages are put away")
        self._move(binding.data_path(self.root).glob("messages.sqlite3*"), "other-account-")

    def _move(self, paths, prefix):
        paths = list(paths)
        if not paths:
            return
        base = binding.private_path(self.root) / (prefix + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        target, number = base, 1
        while os.path.lexists(target):
            number += 1
            target = base.with_name(f"{base.name}-{number}")
        require_private_directory(target, create=True)
        for path in paths:
            os.rename(path, target / path.name)
        fsync_directory(target)
        fsync_directory(paths[0].parent)

    def _mark(self, agent_id):
        binding.replace_private(self.root, binding.setup_marker_path(self.root).name,
                                (json.dumps({"version": 1, "agent_id": agent_id}) + "\n").encode())

    def _forget(self):
        try:
            value = binding.load_binding(self.root)
        except DomainError:
            value = None
        if value is not None and not binding.linked(self.root):
            binding.root_binding(self.root).unlink(missing_ok=True)
        binding.setup_marker_path(self.root).unlink(missing_ok=True)

    def _kick(self):
        if self.stopping.is_set() or self._finishing():
            return
        self.finisher = threading.Thread(target=self._finish_loop, name="whatsapp-setup", daemon=True)
        self.finisher.start()

    def _finish_loop(self):
        for _ in range(self.FINISH_ATTEMPTS):
            if self.stopping.is_set():
                return
            try:
                self.finish()
                return
            except Stopping:
                return
            except Exception as problem:  # every step is idempotent; log the code only, never data
                LOG.info("A WhatsApp setup step did not finish (%s); it is retried", _reason(problem))
            if self.stopping.wait(self.RETRY_SECONDS):
                return
        with self.lock:
            self.failure = "finish_failed"

    def _check(self):
        if self.stopping.is_set():
            raise Stopping()

    def finish(self):
        root = self.root
        marker = binding.setup_marker_path(root)
        value = binding.load_binding(root)
        if value is None or not marker.is_file() or not binding.linked(root):
            return
        agent_id = value["agent_id"]
        secret = binding.send_secret_path(root)
        if os.path.lexists(secret):
            read_secret(secret)  # an unusable one is refused, never replaced
        else:
            write_private_file(binding.make_private(root), secret.name, secrets.token_hex(32).encode())
        with self.lock:
            self._check()
            if not (self.receiver.running() and self.receiver.managed):
                self.receiver.stop()
                self.receiver.start()
            value = binding.load_binding(root)      # the start may have renewed the helper in it
        send = value.get("managed_send") or binding.pending_send(value, root)
        if send is None:
            raise DomainError("operation_unavailable", "The WhatsApp send transport is not ready")
        reference = self._account(send)
        if value["version"] == 1 or value["managed_send"]["account_ref"] != reference:
            # The owner's scan is the deliberate rebind to another account.
            updated = {**value, "version": 2, "managed_send": {
                "socket": send["socket"], "secret_file": send["secret_file"], "account_ref": reference}}
            binding.validate_binding(updated, root)
            binding.replace_private(root, binding.root_binding(root).name, binding.json_file(updated))
        self._check()
        self.host.register_worker()
        self.host.grant(agent_id)
        self._check()
        try:
            self.host.restart(agent_id, LINKED_NOTICE, "whatsapp-linked:" + reference)
        except Exception as problem:  # the session gets WhatsApp whenever it next opens
            LOG.info("Ordubashy's session was not restarted after WhatsApp was linked (%s)", _reason(problem))
        marker.unlink(missing_ok=True)
        LOG.info("WhatsApp setup finished")

    def _account(self, send) -> str:
        client = self.client_factory({"socket": send["socket"], "secret_file": send["secret_file"], "account_ref": None})
        waited = 0.0
        while True:
            self._check()
            try:
                return client.account()["account_ref"]
            except DomainError:
                if waited >= self.ACCOUNT_SECONDS or not self.receiver.running():
                    raise
            if self.stopping.wait(1.0):
                raise Stopping()
            waited += 1.0


class RuntimeHost:
    """What finishing needs from the installation; iMessage subclasses it for its own send operation."""
    operation, prefix, label = OPERATION, "whatsapp", "WhatsApp"

    def __init__(self, runtime):
        self.runtime = runtime

    def coordinator(self):
        from qorqut.management.identity import configured_ordubashy
        with self.runtime.database.read() as uow:
            return configured_ordubashy(uow)

    def _authority(self):
        authority = getattr(self.runtime.programs, "authority", None)
        if authority is None:
            raise DomainError("operation_unavailable", "Background programs are not installed")
        return authority

    def register_worker(self):
        authority = self._authority()
        with self.runtime.database.transaction() as uow:
            authority.register_workers(uow)

    @staticmethod
    def _profile(uow, agent_id):
        """(revision, tool policy overrides)."""
        row = uow.connection.execute("SELECT revision, profile_json FROM agent_profiles WHERE agent_id=?",
                                     (agent_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "Ordubashy's profile was not found")
        return row["revision"], json.loads(row["profile_json"]).get("tool_policy", {}).get("overrides", {})

    def grant(self, agent_id) -> bool:
        from qorqut.agents.models import GLOBAL_CAPABILITIES
        from qorqut.management.identity import installation_owner
        from qorqut_operations.contracts import InvocationContext, InvocationOptions, Principal
        with self.runtime.database.read() as uow:
            owner = installation_owner(uow)
            revision, overrides = self._profile(uow, agent_id)
        if self.operation in overrides:
            return overrides[self.operation] != "deny"
        result = self.runtime.application.invoke(
            InvocationContext(Principal(owner, "human"), global_capabilities=GLOBAL_CAPABILITIES, source="dashboard"),
            "permissions_set", {"agent_id": agent_id, "overrides": {**overrides, self.operation: "signoff"}},
            InvocationOptions(expected_revision=revision,
                              idempotency_key=f"{self.prefix}-setup-grant-{agent_id}-{revision}"))
        if result.status != "ok":
            raise DomainError("operation_unavailable", f"The {self.label} send grant was not saved")
        return True

    def attention(self, note):
        """The host's gate then stops the service; the owner's Try again makes it ready again."""
        registry = getattr(self.runtime, "extension_registry", None)
        if registry is not None:
            with self.runtime.database.transaction() as uow:
                registry.set_status(binding.EXTENSION_ID, "needs_attention", note, uow=uow)

    def refresh(self):
        setups = getattr(self.runtime, "extension_setups", None)
        if setups is not None:
            setups.kept(binding.EXTENSION_ID)

    def send_ready(self, agent_id) -> bool:
        from .operations import PROGRAM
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

    def restart(self, agent_id, text, key):
        from qorqut.native_chat import store
        opener = getattr(getattr(self.runtime, "native_chat", None), "opener", None)
        if opener is None:
            return False
        with self.runtime.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths)
        if profile is None:
            return False
        opener.restart(profile, text, key)
        return True


class Handler:
    def __init__(self, setup: Setup):
        self.setup = setup

    @staticmethod
    def _status(view: dict) -> SetupStatus:
        """A linked phone is ready even while finishing; an expired code is back to not set up."""
        state, reason = view["state"], view["reason"]
        if state == "linking":
            return SetupStatus("setting_up", view["note"], image=bool(view["qr"]))
        if state in ("finishing", "connected"):
            return SetupStatus("ready", NOTES["connected" if state == "finishing" else reason])
        if state == "not_set_up" or (state == "failed" and reason == "expired"):
            return SetupStatus("not_set_up", view["note"])
        return SetupStatus("needs_attention", view["note"])

    def status(self) -> SetupStatus:
        return self._status(self.setup.status())

    def start(self, request: SetupStart) -> SetupStatus:
        coordinator = self.setup.host.coordinator()
        if request.by == "ordubashy" and request.agent_id != coordinator:
            raise DomainError("forbidden", NOT_ORDUBASHY)
        if coordinator is None:
            raise DomainError("operation_unavailable", NOT_READY)
        view = self.setup.begin(coordinator)
        if view["state"] == "unsupported":
            raise DomainError("operation_unavailable", NOTES["unsupported"])
        return self._status(view)

    def accept(self, values) -> SetupStatus:
        raise DomainError("validation_error", NO_VALUES)

    def image(self) -> bytes | None:
        return self.setup.qr()

    def cancel(self) -> SetupStatus:
        return self._status(self.setup.cancel())

    def disconnect(self) -> SetupStatus:
        return self._status(self.setup.disconnect())
