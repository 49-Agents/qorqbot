"""The coordinator that captures a nightly job's generation under the installation's actual recovery barrier.

``NightlyMaintenance.run`` is a background job: while it runs, the background writer is not quiescent, so it
cannot hold the recovery barrier. It records a bounded capture request in its private maintenance receipt and
yields. This service is a separate writer-free thread of the host runtime: it finds such requests, validates
each against the persisted job, registered program, worker authority and the exact saved configuration, holds
the job's application claim, enters ``runtime.recovery_quiescence()`` from its own thread and calls
``BackupStore.create`` with the yielded proof for the same job and generation. The verified result, or the
exact failure, is saved in the same receipt; the job's next background invocation verifies the sealed generation
and continues. The capture never reuses a ``JobControl`` of the background service (its stop flag is exactly
what the quiescence drain sets), keeps the request's single deadline, and is never repeated for a generation
that is already sealed. A window refused before it stopped anything (``RETRIED_CODES``) leaves the request waiting in
its receipt until the next try; nothing is held in between. Constructing the service starts nothing.
"""

from __future__ import annotations

import logging
import re
import threading

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.executor import application_claim

from . import backup_notices

LOGGER = logging.getLogger(__name__)

PROGRAM = "maintenance.nightly"
ACTIVE = ("requested", "capturing")
ELIGIBLE_JOB_STATES = ("queued", "running")
RECEIPT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json")
MAX_RECEIPTS = 10000
REQUEST_KEYS = frozenset({"schema_version", "job_id", "kind", "installation", "definition_digest", "principal_id",
                          "arguments", "requested_at", "deadline_at"})
# Refusals made before the barrier stopped any service: the same request is tried again. Every other failure is final.
RETRIED_CODES = ("agent_sessions_open", "session_inventory_unavailable", "sessions_opening")
RETRY_SECONDS = 60  # between two tries, and the least time the last one leaves before the request's deadline


class _Run:
    """One start of the service: its own stop and wake signals, never reused by a later start."""

    def __init__(self):
        self.stop, self.wake, self.thread = threading.Event(), threading.Event(), None


class MaintenanceCaptureService:
    def __init__(self, maintenance, runtime, *, interval=2.0, quiesce_timeout=30):
        if type(interval) not in (int, float) or interval <= 0 or type(quiesce_timeout) is not int or not 1 <= quiesce_timeout <= 600:
            raise ValueError("The capture service needs a positive poll interval and a bounded quiescence timeout")
        self.maintenance, self.runtime = maintenance, runtime
        self.interval, self.quiesce_timeout = interval, quiesce_timeout
        self.last_error = None
        self._run, self._lock = None, threading.Lock()
        self._busy = threading.Event()
        # The generations whose end may not be in ``backup_runs`` yet, and what a receipt should say that could not be written.
        # The receipts of earlier runs are looked through once, at the first poll.
        self._untold, self._unwritten, self._earlier_read = set(), {}, False
        # What the owner is told about backups is in the log as well: the texts that are there, and whether to look again.
        self._logged, self._logged_pause, self._look = (), None, True

    # -- lifecycle -----------------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        run = self._run
        return bool(run and run.thread and run.thread.is_alive() and not run.stop.is_set())

    def start(self):
        """Start the coordinator thread; a stopped service starts afresh with new signals."""
        with self._lock:
            run = self._run
            if run and run.thread and run.thread.is_alive():
                if not run.stop.is_set():
                    return self
                raise DomainError("busy", "The previous maintenance capture is still stopping", retryable=True)
            run = _Run()
            run.thread = threading.Thread(target=self._work, args=(run,), name="maintenance-capture", daemon=True)
            self._run = run
            run.thread.start()
        return self

    def stop(self, timeout=10):
        """Ask the coordinator to stop and wait up to ``timeout``; reports whether it did and whether it is mid-capture.

        Called from the coordinator's own thread (a quiescence drain runs there while a capture is in flight)
        it cannot join itself and must not abort the capture it is performing: it reports the capture in flight.
        """
        with self._lock:
            run = self._run
        if run is None or run.thread is None or not run.thread.is_alive():
            return {"stopped": True, "in_flight": False}
        if run.thread is threading.current_thread():
            return {"stopped": False, "in_flight": True}
        run.stop.set()
        run.wake.set()
        run.thread.join(timeout)
        alive = run.thread.is_alive()
        return {"stopped": not alive, "in_flight": alive and self._busy.is_set()}

    def wake(self):
        run = self._run
        if run is not None:
            run.wake.set()

    def _work(self, run):
        while not run.stop.is_set():
            try:
                progressed = self.poll_once(run)
                self.last_error = None
            except Exception as exc:
                self.last_error, progressed = type(exc).__name__, False
            self.log_notices(progressed)
            if not progressed:
                run.wake.wait(self.interval)
                run.wake.clear()

    def log_notices(self, progressed=False):
        """Write the text of each card for the owner (``backup_notices``) to the log once, when it comes up; and that changes are
        open again. It looks only when there may be something new."""
        pause = getattr(self.runtime.recovery_quiescer, "paused", None)
        if not (self._look or progressed or pause != self._logged_pause):
            return
        self._look = False
        try:
            notices = backup_notices.view(self.runtime)["notices"]
        except Exception as error:  # noqa: BLE001 - the card itself still says it
            self._look, self.last_error = True, type(error).__name__
            return
        if self._logged_pause is not None and pause is None:
            LOGGER.warning("Changes are open again.")
        texts = tuple(notice["text"] for notice in notices)
        for text in texts:
            if text not in self._logged:
                LOGGER.warning("Backup: %s", text)
        self._logged, self._logged_pause = texts, pause

    # -- requests ------------------------------------------------------------------------------------------
    def _receipts(self):
        for index, path in enumerate(sorted(self.maintenance.receipt_directory().iterdir())):
            if index >= MAX_RECEIPTS:
                break
            if RECEIPT.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                yield path

    def _pending(self):
        found = []
        for path in self._receipts():
            try:
                state = self.maintenance.read_receipt(path.stem)
            except (OSError, ValueError, DomainError):
                continue
            capture = (state or {}).get("capture")
            if isinstance(capture, dict) and capture.get("state") in ACTIVE and isinstance(capture.get("request"), dict):
                found.append((capture["request"].get("requested_at", 0), path.stem))
        return [generation for _, generation in sorted(found)]

    def poll_once(self, run=None) -> bool:
        """Capture at most one requested generation; ``True`` when a request was resolved (sealed or failed)."""
        run = run or self._run or _Run()
        self._tell()
        for generation in self._pending():
            if run.stop.is_set():
                return False
            try:
                if self._capture(generation, run):
                    return True
            except Exception as exc:
                self.last_error = type(exc).__name__  # one unreadable request never blocks the others
        return False

    def tell(self, generation, request, error=None):
        """The job itself ended this request (a time limit), or could not write its receipt (``error``)."""
        if error is not None:
            self._unwritten[generation] = {"state": "failed", "request": request, "ended_at": self.maintenance.wall_clock(),
                                           "error": self._no_receipt(error)}
        self._untold.add(generation)
        self.wake()

    def held(self):
        """``{generation: capture}`` of the ended backups that only this process knows of, or that have no row yet although the
        disk is the reason: the owner is told of them from here until the row can be written."""
        return dict(self._unwritten)

    @staticmethod
    def _no_receipt(error):
        return DomainError(backup_notices.NO_RECEIPT, "The receipt of the backup could not be written",
                           details={"exception": type(error).__name__}).to_dict()

    def _tell(self):
        """Put the end of a backup that never reached its copy where the owner is told of it (``backup_notices``). While writes
        are refused, after a service did not stop for example, the receipt alone holds it: a file that outlives the process. So
        it is tried again at every poll, and at the next start. While the disk takes no row, this process holds it (``held``)."""
        if not self._earlier_read:
            self._untold.update(path.stem for path in self._receipts())
            self._earlier_read = True
        for generation in sorted(tuple(self._untold)):
            capture = None
            try:
                capture = self._unwritten.get(generation) or (self.maintenance.read_receipt(generation) or {}).get("capture")
                if isinstance(capture, dict) and capture.get("state") == "failed" and isinstance(capture.get("request"), dict):
                    with self.runtime.application.writer_admission.writer():
                        backup_notices.remember_refused(self.maintenance.database, self.maintenance.backups.destination / generation,
                                                        generation, capture)
            except DomainError as error:
                unwritable = error.code == "storage_error" or backup_notices.refusal(self.runtime)["reason"] == "unwritable"
                if unwritable and capture is not None and type(capture["request"].get("requested_at")) in (int, float):
                    self._look = self._look or generation not in self._unwritten
                    self._unwritten[generation] = capture
                    continue
                if error.code in ("maintenance", "busy", "storage_error"):
                    return
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.last_error = type(error).__name__      # one unreadable receipt says nothing and holds nothing up
            self._untold.discard(generation)
            self._unwritten.pop(generation, None)
            self._look = True

    # -- one capture ---------------------------------------------------------------------------------------
    def _check_request(self, state, request, generation):
        """Raise unless the persisted request still names an eligible job under the exact saved configuration."""
        if (not isinstance(request, dict) or set(request) != REQUEST_KEYS or request["schema_version"] != 1
                or any(not isinstance(request[key], str) for key in ("job_id", "kind", "installation", "definition_digest", "principal_id"))
                or any(type(request[key]) not in (int, float) for key in ("requested_at", "deadline_at"))):
            raise DomainError("invalid_plan", "The capture request is not a current bounded request")
        background = self.runtime.background
        if background is None:
            raise DomainError("operation_unavailable", "The background service is not attached")
        if state["configuration"] != self.maintenance.configuration():
            raise DomainError("configuration_changed", "Resume this nightly job with its original configuration; new settings cannot expand its effects")
        if request.get("job_id") != generation or request.get("kind") != PROGRAM or request.get("arguments") != {}:
            raise DomainError("invalid_plan", "The capture request does not name this nightly job")
        self.maintenance.check_place()
        if self.maintenance.wall_clock() >= request["deadline_at"]:
            raise DomainError("timeout", "The nightly backup capture did not complete within its time limit")
        with background.database.read() as uow:
            row = uow.repository("jobs", project_id=None).get(generation)
            if row is None:
                raise DomainError("not_found", "The nightly job is gone")
            if row["state"] == "cancel_requested":
                raise DomainError("cancelled", "Owner stopped this routine")
            program = background.programs.require(PROGRAM)
            if (row["kind"] != PROGRAM or row["project_id"] is not None or row["arguments_json"] != {}
                    or row["state"] not in ELIGIBLE_JOB_STATES):
                raise DomainError("policy_denied", "The nightly job is not eligible for capture")
            if not (row["definition_ref_json"].get("digest") == program.definition["digest"] == request["definition_digest"]
                    and row["principal_id"] == request["principal_id"]
                    and background.authority.installation(uow) == request["installation"]):
                raise DomainError("policy_denied", "Registered program definition or worker changed since the request")
            background.authority.require_worker(row["principal_id"], row["project_id"], uow)

    def _check(self, run, state, request, generation):
        """The per-capture ``check`` for ``BackupStore.create``: stop, deadline, cancellation and eligibility."""
        def check():
            if run.stop.is_set():
                raise DomainError("service_stopping", "The maintenance capture service is stopping")
            self._check_request(state, request, generation)
        return check

    def _capture(self, generation, run) -> bool:
        try:
            with application_claim(self.maintenance.locks, generation):
                return self._claimed(generation, run)
        except DomainError as error:
            if error.code == "busy":
                return False  # the job's own invocation holds the claim; look again shortly
            raise

    def _claimed(self, generation, run) -> bool:
        state = self.maintenance.read_receipt(generation)
        capture = (state or {}).get("capture")
        if not isinstance(capture, dict) or capture.get("state") not in ACTIVE:
            return False
        request = capture["request"]

        def save(**values):
            """The receipt is written before a window begins, so a backup whose receipt cannot be written stops nothing. It is
            tried again until its time limit, and the owner is told at once: if it ends well after all, its row says that."""
            if values["state"] == "failed":
                values["ended_at"] = self.maintenance.wall_clock()
            before = dict(capture)
            capture.update(values)
            try:
                self.maintenance.write_receipt(generation, state)
            except OSError as error:
                if capture["state"] == "failed":
                    self._unwritten[generation] = capture
                elif capture["state"] == "capturing":
                    self._unwritten[generation] = {**before, "state": "failed", "ended_at": self.maintenance.wall_clock(),
                                                   "error": self._no_receipt(error)}
                self._untold.add(generation)
                raise
            if capture["state"] == "failed":
                self._untold.add(generation)

        sealed = self.maintenance.backups.destination / generation
        if sealed.exists():
            # Sealed before the result was recorded (a restart between the two): verify, never capture again.
            try:
                metadata = self.maintenance.backups.verify(generation)
            except DomainError as error:
                save(state="failed", error=error.to_dict())
                return True
            with self.runtime.application.writer_admission.writer():
                self.maintenance.backups.remember_sealed(generation, metadata)
            save(state="complete", result=self._result(metadata))
            return True
        refusal = capture.get("refusal")  # of the previous try; the request is waiting for its next one
        if refusal and self.maintenance.wall_clock() > request["deadline_at"] - RETRY_SECONDS:
            save(state="failed", error=self._last_refusal(refusal))
            return True
        try:
            self._check_request(state, request, generation)
        except DomainError as error:
            save(state="failed", error=error.to_dict())
            return True
        if refusal and self.maintenance.wall_clock() < capture["retry_at"]:
            return False
        # Only the first try waits for sessions that are being opened. A later one looks first, also after a restart of the
        # service, so that it holds no start back while one is in flight.
        tried = capture.get("attempts", 0)
        save(state="capturing", attempts=tried + 1)
        metadata, leave = None, None
        try:
            remaining = max(1, int(request["deadline_at"] - self.maintenance.wall_clock()))
            with self.runtime.recovery_quiescence(timeout=min(self.quiesce_timeout, remaining), look_first=tried > 0,
                                                  closed_by="nightly", backup_id=generation) as barrier:
                self._busy.set()
                try:
                    check = self._check(run, state, request, generation)
                    check()
                    metadata = self.maintenance.backups.create(generation, barrier=barrier, check=check,
                                                               timeout=min(60, remaining))
                finally:
                    self._busy.clear()
        except DomainError as error:
            if metadata is None:
                if error.code == "service_stopping":
                    save(state="requested")  # not a failure: the next start captures the same generation
                    return False
                if error.code in RETRIED_CODES:
                    retry_at = self.maintenance.wall_clock() + RETRY_SECONDS
                    if retry_at <= request["deadline_at"] - RETRY_SECONDS:
                        save(state="requested", refusal=error.to_dict(), retry_at=retry_at)
                        return False
                    save(state="failed", error=self._last_refusal(error.to_dict()))
                    return True
                save(state="failed", error=error.to_dict())
                return True
            leave = error
        except Exception as error:
            if metadata is None:
                failure = DomainError("backup_incomplete", "The nightly capture failed unexpectedly",
                                      details={"exception": type(error).__name__})
                save(state="failed", error=failure.to_dict())
                return True
            leave = error
        result = self._result(metadata)
        if leave is not None:
            # The generation is sealed and verified; only leaving the quiescence failed. Keep both facts visible.
            result["quiescence_exit_error"] = leave.to_dict() if isinstance(leave, DomainError) else {"code": "background_failed"}
        save(state="complete", result=result)
        if leave is not None:
            raise leave
        return True

    @staticmethod
    def _last_refusal(refusal):
        return {**refusal, "message": "The backup was tried until its time limit. Last reason: " + refusal["message"]}

    @staticmethod
    def _result(metadata):
        return {"checksum": metadata["database"]["checksum"], "context": metadata["context"]["manifest_sha256"]}
