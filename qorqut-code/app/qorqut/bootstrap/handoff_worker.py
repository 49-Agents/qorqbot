from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import socket
import threading
import time

from qorqut_operations.contracts import DomainError
from qorqut_system import locks as _locks
from qorqut.release_worker.lifetime import atomic_json
from . import handoff, recovery
from .binding import binding_record
from .client import (BOOTSTRAP_TIMEOUT, REQUEST_TIMEOUT, BootstrapClient, load_registration, path_has_symlink,
                     receipt_path, write_json_private)
from .codex_session import owner_alive

PERMANENT = {"forbidden", "invalid_principal", "inactive_agent", "invalid_credential", "missing_credential",
             "missing_registration", "invalid_registration", "registration_conflict", "inbox_session_superseded",
             "inbox_generation_stale", "inbox_selection_required"}
LOGGER = logging.getLogger(__name__)


def _registration(item):
    return load_registration(Path(item["registration_path"]))


def _hosted_here(item):
    return item.get("host", socket.gethostname()) == socket.gethostname()


def _prompt_body(native):
    return {**{key: native[key] for key in ("registration_id", "session_id", "runtime")}, "event": "prompt"}


class HandoffWork:
    """One ``tick`` runs every due pass; ``SLOW`` and ``MAINTENANCE`` are their periods in seconds."""
    SLOW = 2
    MAINTENANCE = 300

    def __init__(self, config, *, alive=owner_alive):
        self.config, self.alive = config, alive
        self.root = Path(config["root"])
        self.recoveries, self.retry_at, self.followups, self.followup_retry = {}, {}, {}, {}
        self.context_check_at = self.followup_at = self.reference_check_at = 0
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.reference_future = self.sweep_future = None
        self.sweep = handoff.ContextSweep(self.root, alive)
        self.sweep_at = 0  # the first pass clears the backlog at start
        self.slot_seen = {}
        self.recent_slots = {}  # slots published here, watched for an hour even before a binding names them

    def recover(self, item):
        registration = _registration(item)
        requested = item.get("request_id")

        def matches():
            try:
                native = handoff.observation(registration)
                return all(native.get(name) == item[name] for name in handoff.IDENTITY)
            except (OSError, ValueError, KeyError):
                return False

        def require(message="Native selection changed during background repair"):
            if not matches():
                raise DomainError("inbox_generation_stale", message)

        require("Pending repair no longer matches its native hook observation")
        client = BootstrapClient(registration, timeout=BOOTSTRAP_TIMEOUT)
        try:
            response = client.post("/api/agent/bootstrap", item.get("bootstrap_body") or {
                "registration_id": item["registration_id"], "session_id": item["session_id"],
                "event": item["event"], "runtime": item["runtime"], "last_effective_config_id": None})
            if response.get("ready") is not True:
                error = response.get("error") or {}
                raise DomainError(error.get("code", "reprepare_required"),
                                  error.get("message", "Configuration is unavailable"),
                                  retryable=error.get("retryable") is True)
        except DomainError as error:
            if requested and matches():
                warm = bool((item.get("bootstrap_body") or {}).get("last_effective_config_id"))
                transient = error.code in ("bootstrap_unavailable", "busy")
                if not warm or not transient:
                    recovery.record(registration, item["session_id"], item["runtime"], error.code,
                                    owner=item["owner"], details=error.details)
                if error.code in PERMANENT or not error.retryable and not transient:
                    handoff.publish(self.root, registration, item, error={
                        "code": error.code, "message": error.message, "retryable": error.retryable})
                    return True
            raise
        require()
        if response.get("inbox_generation") is not None:
            require()
            binding = binding_record(item["registration_id"], item, response, item["registration_path"])
            write_json_private(Path(registration["workspace"]) / ".qorqut/session-binding.json", binding)
            atomic_json(self.root / "state/agent-supervisor" / f"{item['registration_id']}.json", binding)
        elif not requested:
            raise DomainError(response.get("inbox_binding_error", "bootstrap_unavailable"),
                              "Binding recovery is unavailable")
        if requested:  # after the binding writes: the next hook consumes this and uses the MCP binding at once
            handoff.publish(self.root, registration, item, response=response)
        return True

    def followup(self, item):
        """True when the follow-up is settled."""
        registration = _registration(item)
        if not handoff.same(handoff.observation(registration), item) or not self.alive(item["owner"]):
            return True
        client = BootstrapClient(registration, timeout=REQUEST_TIMEOUT)
        try:
            result = client.post(item["route"], item["body"])
        except DomainError as error:
            if error.code in PERMANENT | {"stale_delivery"}:
                return True
            raise
        return result.get("state") != "deferred"  # a wake not yet typed is retried

    def _wake(self, path):
        """Queue the one recovery wake of a slot; its notification ID survives restarts."""
        status = path.stat()
        signature = status.st_mtime_ns, status.st_size
        if self.slot_seen.get(path) == signature:
            return
        item = handoff.read(path)
        response = item.get("response") or {}
        if (item.get("consumed") or item.get("wake_queued") or item.get("wake_skipped")
                or not response.get("inbox_available")):
            self.slot_seen[path] = signature
            return
        registration = _registration(item)
        episode = recovery.read(registration, item["session_id"])
        # Only a session that was shown a failure waits for news. Not marked as seen: a hook may still show one.
        if (not episode or not episode.get("told") or episode.get("code") in recovery.DENIALS
                or episode.get("owner") not in (None, item["owner"])):
            return

        def mark(flag):
            with recovery.locked(registration, item["session_id"]):
                current = handoff.read(path)
                if current.get("request_id") == item["request_id"]:
                    write_json_private(path, {**current, flag: True})

        # The session already holds this setup (unless compaction or clear emptied it): no wake turn.
        held = False
        try:
            delivery = receipt_path(registration, item["session_id"])
            receipt = {} if path_has_symlink(delivery) else json.loads(delivery.read_text())
            held = (item.get("event") not in (None, "compact", "clear")
                    and receipt.get("registration_id") == item["registration_id"]
                    and receipt.get("session_id") == item["session_id"]
                    and bool(response.get("effective_config_id"))
                    and receipt.get("effective_config_id") == response["effective_config_id"])
        except (OSError, ValueError, AttributeError):
            pass
        if held:
            return mark("wake_skipped")
        handoff.queue(registration, item, "/api/agent/inbox/recovery", {
            "registration_id": item["registration_id"], "consumer_id": item["session_id"],
            "notification_id": episode["failure_id"], "runtime": item["runtime"], "owner": item["owner"],
            "binding_generation": response.get("inbox_generation", 0)})
        mark("wake_queued")

    def _deliver(self, path, now):
        item = handoff.read(path)
        future = self.followups.get(path)
        if future is None:
            if now >= self.followup_retry.get(path, (0, 0))[0]:
                future = self.pool.submit(self.followup, item)
                future.request_id = item["request_id"]
                self.followups[path] = future
        elif future.done():
            try:
                done = future.result()
            except Exception:
                done = False
            if done and item.get("request_id") == future.request_id:
                registration = _registration(item)
                with recovery.locked(registration, item["session_id"]):
                    if handoff.read(path).get("request_id") == future.request_id:
                        path.unlink(missing_ok=True)
                self.followup_retry.pop(path, None)
            else:
                failures = self.followup_retry.get(path, (0, 0))[1] + 1
                self.followup_retry[path] = (now + min(30, 2 ** min(failures, 5)), failures)
            del self.followups[path]

    def reconcile_followups(self):
        now = time.monotonic()
        self.recent_slots = {path: until for path, until in self.recent_slots.items() if until > now}
        slots = list(dict.fromkeys([*handoff.current_slots(self.root), *self.recent_slots]))
        self.slot_seen = {path: seen for path, seen in self.slot_seen.items() if path in slots}
        for path in slots:
            try:
                self._wake(path)
            except (OSError, ValueError, KeyError, DomainError):
                continue
        now = time.monotonic()
        for path, future in list(self.followups.items()):
            if not path.exists() and future.done():
                del self.followups[path]
                self.followup_retry.pop(path, None)
        for path in self.root.joinpath("state/agent-followups").glob("*.json"):
            try:
                self._deliver(path, now)
            except (OSError, ValueError, KeyError):
                continue

    def seed_context_recovery(self):
        """Continue a failed hook even when the helper was replaced while it was idle."""
        for path in self.root.joinpath("state/agent-supervisor").glob("*.json"):
            try:
                binding = handoff.read(path)
                if not _hosted_here(binding):
                    continue
                if binding["desired_state"] != "running" or not self.alive(binding["owner"]):
                    continue
                registration_path = Path(binding["registration_path"])
                registration = load_registration(registration_path)
                episode = recovery.read(registration, binding["session_id"])
                if not episode or episode["code"] in recovery.DENIALS:
                    continue
                native = handoff.observation(registration)
                if handoff.same(native, binding) and episode.get("owner") in (None, native["owner"]):
                    handoff.offer(self.root, registration_path, registration, native, _prompt_body(native))
            except (OSError, ValueError, KeyError, DomainError):
                continue

    def sweep_context(self):
        if (self.sweep_future is None or self.sweep_future.done()) and time.monotonic() >= self.sweep_at:
            self.sweep_future = self.pool.submit(self.sweep.run)
            self.sweep_at = time.monotonic() + self.MAINTENANCE

    def _forget(self, path):
        del self.recoveries[path]
        self.retry_at.pop(path, None)

    def _repair(self, path):
        item = json.loads(path.read_text())
        if not _hosted_here(item):
            return
        if not self.alive(item["owner"]):
            handoff.discard_pending(path, item)
            return
        if not item.get("request_id"):
            registration_path = Path(item["registration_path"])
            registration = load_registration(registration_path)
            if handoff.same(handoff.observation(registration), item):
                handoff.offer(self.root, registration_path, registration, item,
                              {**_prompt_body(item), "last_effective_config_id": None})
                item = handoff.read(path)
        future = self.recoveries.get(path)
        if future is None:
            # A crash between publishing and reaping must not fetch again or reset the notification state.
            requested = item.get("request_id")
            if requested and handoff.read(handoff.result_path(self.root, item)).get("request_id") == requested:
                handoff.discard_pending(path, item)
            elif time.monotonic() >= self.retry_at.get(path, (0, 0))[0]:
                self.recoveries[path] = self.pool.submit(self.recover, item)
                self.recoveries[path].request_id = requested
        elif future.done():
            if item.get("request_id") != getattr(future, "request_id", None):
                self._forget(path)  # a later hook queued a new request in this slot
                return
            try:
                future.result()
                handoff.discard_pending(path, item)
                self.retry_at.pop(path, None)
                self.recent_slots[handoff.result_path(self.root, item)] = time.monotonic() + 3600
            except Exception as error:
                if isinstance(error, DomainError) and error.code in PERMANENT:
                    atomic_json(self.root / "state/agent-recovery-denied" / path.name, {**item, "denial": error.code})
                    handoff.discard_pending(path, item)
                    self._forget(path)
                    return
                failures = self.retry_at.get(path, (0, 0))[1] + 1
                self.retry_at[path] = (time.monotonic() + (1, 2, 5, 10, 30)[min(failures - 1, 4)], failures)
            del self.recoveries[path]

    def tick(self):
        self.sweep_context()
        if time.monotonic() >= self.context_check_at:
            self.seed_context_recovery()
            self.context_check_at = time.monotonic() + self.SLOW
        # On the pool, so a slow probe cannot stall supervision.
        if (self.reference_future is None or self.reference_future.done()) and time.monotonic() >= self.reference_check_at:
            from qorqut.release_worker.reference_targets import reconcile
            self.reference_future = self.pool.submit(reconcile, self.config, retire_exited=True)
            self.reference_check_at = time.monotonic() + self.MAINTENANCE
        for path, future in list(self.recoveries.items()):
            if not path.exists() and future.done():
                self._forget(path)
        for path in sorted(self.root.joinpath("state/agent-recovery").glob("*.json"))[:1000]:
            try:
                self._repair(path)
            except (OSError, ValueError, KeyError, DomainError):
                continue
        if time.monotonic() >= self.followup_at:
            self.reconcile_followups()
            self.followup_at = time.monotonic() + self.SLOW


class AgentWorker:
    """``start`` takes the host lock before returning when it is free, else the thread retries every ``retry`` seconds."""
    INTERVAL = .25
    RETRY = 5.0

    def __init__(self, config, *, alive=owner_alive, work=None, interval=None, retry=None):
        self.config = config
        self.root = Path(config["root"])
        self.work = work if work is not None else HandoffWork(config, alive=alive)
        self.interval = self.INTERVAL if interval is None else interval
        self.retry = self.RETRY if retry is None else retry
        self.stop_event = threading.Event()
        self.thread = self.lock = self._logged_at = None
        self.failures = 0
        self._guard = threading.Lock()

    @property
    def lock_path(self):
        return handoff.host_lock(self.root)

    @property
    def holding(self):
        return self.lock is not None

    def _acquire(self):
        with self._guard:
            if self.lock is not None:
                return True
            handle = None
            try:
                path = self.lock_path
                path.parent.mkdir(parents=True, exist_ok=True)
                handle = _locks.open_lock(path.parent, path.name)
                handle.acquire(wait=False)
            except (OSError, ValueError):
                if handle is not None:
                    handle.close()
                return False
            self.lock = handle
            return True

    def _release(self):
        with self._guard:
            handle, self.lock = self.lock, None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def start(self):
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self._acquire()
            self.thread = threading.Thread(target=self._loop, name="qorqut-agent-worker", daemon=True)
            self.thread.start()
        return self

    def stop(self, timeout=10):
        """Raise ``TimeoutError`` when the thread does not end in time."""
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout)
            if self.thread.is_alive():
                raise TimeoutError("The agent worker is still running")
            self.thread = None
        self._release()

    def _report(self, error):
        self.failures += 1
        now = time.monotonic()
        if self._logged_at is None or now - self._logged_at >= 60:
            self._logged_at = now
            LOGGER.warning("The agent worker pass failed (%d so far): %s", self.failures, type(error).__name__,
                           exc_info=error)

    def _loop(self):
        try:
            while not self.stop_event.is_set():
                if not self._acquire():
                    self.stop_event.wait(self.retry)
                    continue
                try:
                    self.work.tick()
                except Exception as error:
                    self._report(error)
                self.stop_event.wait(self.interval)
        finally:
            try:
                self.work.pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            self._release()
