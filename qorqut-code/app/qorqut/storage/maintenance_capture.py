"""The nightly job is itself a writer, so it only leaves a request in its receipt; the thread here stops them and captures."""
import logging
import re
import threading

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.executor import application_claim

from . import backup_notices

LOGGER = logging.getLogger(__name__)
PROGRAM = "maintenance.nightly"
_ACTIVE = ("requested", "capturing")
_TEXTS = {"job_id", "kind", "installation", "definition_digest", "principal_id"}
_TIMES = {"requested_at", "deadline_at"}  # epoch seconds
# Refusals from before anything was stopped: the request waits for another try. Every other failure is final.
_RETRIED = ("agent_sessions_open", "session_inventory_unavailable", "sessions_opening")
_RETRY_SECONDS = 60  # between two tries, and what the last one leaves at least before the deadline


class _Run:
    def __init__(self):
        self.stop, self.wake, self.thread = threading.Event(), threading.Event(), None


def _capture_of(state):
    """``{}`` when the receipt has none that can be read."""
    capture = (state or {}).get("capture")
    return capture if isinstance(capture, dict) and isinstance(capture.get("request"), dict) else {}


class MaintenanceCaptureService:
    def __init__(self, maintenance, runtime, *, interval=2.0, quiesce_timeout=30):
        if (type(interval) not in (int, float) or interval <= 0 or type(quiesce_timeout) is not int
                or not 1 <= quiesce_timeout <= 600):
            raise ValueError("The capture service needs a positive poll interval and a bounded quiescence timeout")
        self.maintenance, self.runtime, self.interval, self.quiesce_timeout = maintenance, runtime, interval, quiesce_timeout
        self.last_error = None
        self._run, self._lock, self._busy = None, threading.Lock(), threading.Event()
        # Generations whose end may have no row yet, and captures that neither a receipt nor a row could take.
        self._untold, self._unwritten, self._earlier_read = set(), {}, False
        # The cards and the pause that are in the log already, and whether there may be new ones.
        self._logged, self._logged_pause, self._look = (), None, True

    @property
    def running(self):
        run = self._run
        return bool(run and run.thread and run.thread.is_alive() and not run.stop.is_set())

    def start(self):
        with self._lock:
            run = self._run
            if run and run.thread and run.thread.is_alive():
                if run.stop.is_set():
                    raise DomainError("busy", "The previous maintenance capture is still stopping", retryable=True)
                return self
            self._run = run = _Run()
            run.thread = threading.Thread(target=self._work, args=(run,), name="maintenance-capture", daemon=True)
            run.thread.start()
        return self

    def stop(self, timeout=10):
        """Quiescence calls this from the service's own thread during a capture, which must then go on."""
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
        if self._run is not None:
            self._run.wake.set()

    def _work(self, run):
        while not run.stop.is_set():
            progressed = False
            try:
                progressed = self.poll_once(run)
                self.last_error = None
            except Exception as error:
                self.last_error = type(error).__name__
            self.log_notices(progressed)
            if not progressed:
                run.wake.wait(self.interval)
                run.wake.clear()

    def log_notices(self, progressed=False):
        pause = getattr(self.runtime.recovery_quiescer, "paused", None)
        if not (self._look or progressed or pause != self._logged_pause):
            return
        try:
            self._look = False
            texts = tuple(notice["text"] for notice in backup_notices.view(self.runtime)["notices"])
        except Exception as error:
            self._look, self.last_error = True, type(error).__name__
            return
        if pause is None and self._logged_pause is not None:
            LOGGER.warning("Changes are open again.")
        for text in texts:
            if text not in self._logged:
                LOGGER.warning("Backup: %s", text)
        self._logged, self._logged_pause = texts, pause

    def _receipts(self):
        for path in sorted(self.maintenance.receipt_directory().iterdir())[:10000]:
            if (re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.json", path.name) and not path.is_symlink()
                    and path.is_file()):
                yield path.stem

    def _pending(self):
        found = []
        for generation in self._receipts():
            try:
                capture = _capture_of(self.maintenance.read_receipt(generation))
            except (OSError, ValueError, DomainError):
                continue
            if capture.get("state") in _ACTIVE:
                found.append((capture["request"].get("requested_at", 0), generation))
        return [generation for _, generation in sorted(found)]

    def poll_once(self, run=None):
        """Whether a request was settled; at most one is."""
        run = run or self._run or _Run()
        self._tell()
        for generation in self._pending():
            if run.stop.is_set():
                return False
            try:
                with application_claim(self.maintenance.locks, generation):
                    if self._settle(generation, run):
                        return True
            except Exception as error:
                # The job itself holds the claim for a moment: that is no error. No request holds up the others.
                if not isinstance(error, DomainError) or error.code != "busy":
                    self.last_error = type(error).__name__
        return False

    def tell(self, generation, request, error=None):
        """From the job, which ended ``request`` itself or could not write its receipt (``error``)."""
        if error is not None:
            self._unwritten[generation] = self._without_receipt({"request": request}, error)
        self._untold.add(generation)
        self.wake()

    def held(self):
        """``{generation: capture}`` of ended backups for which the disk takes no receipt or row."""
        return dict(self._unwritten)

    def _without_receipt(self, capture, error):
        return {**capture, "state": "failed", "ended_at": self.maintenance.wall_clock(), "error": DomainError(
            backup_notices.NO_RECEIPT, "The receipt of the backup could not be written",
            details={"exception": type(error).__name__}).to_dict()}

    def _tell(self):
        """Write the rows of backups that ended before their copy; what fails is tried again at every poll."""
        if not self._earlier_read:
            self._untold.update(self._receipts())
            self._earlier_read = True
        for generation in sorted(self._untold):
            capture = {}
            try:
                capture = self._unwritten.get(generation) or _capture_of(self.maintenance.read_receipt(generation))
                if capture.get("state") == "failed":
                    with self.runtime.application.writer_admission.writer():
                        backup_notices.remember_refused(
                            self.maintenance.database, self.maintenance.backups.destination / generation, generation, capture)
            except DomainError as error:
                full = error.code == "storage_error" or backup_notices.refusal(self.runtime)["reason"] == "unwritable"
                if full and capture and type(capture["request"].get("requested_at")) in (int, float):
                    self._look = self._look or generation not in self._unwritten
                    self._unwritten[generation] = capture
                    continue
                if error.code in ("maintenance", "busy", "storage_error"):
                    return
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.last_error = type(error).__name__
            self._untold.discard(generation)
            self._unwritten.pop(generation, None)
            self._look = True

    def _check_request(self, state, request, generation):
        if (not isinstance(request, dict) or set(request) != {"schema_version", "arguments", *_TEXTS, *_TIMES}
                or request["schema_version"] != 1 or not all(isinstance(request[key], str) for key in _TEXTS)
                or not all(type(request[key]) in (int, float) for key in _TIMES)):
            raise DomainError("invalid_plan", "The capture request is not a current bounded request")
        background = self.runtime.background
        if background is None:
            raise DomainError("operation_unavailable", "The background service is not attached")
        if state["configuration"] != self.maintenance.configuration():
            raise configuration_changed()
        if (request["job_id"], request["kind"], request["arguments"]) != (generation, PROGRAM, {}):
            raise DomainError("invalid_plan", "The capture request does not name this nightly job")
        self.maintenance.check_place()
        if self.maintenance.wall_clock() >= request["deadline_at"]:
            raise capture_timeout()
        with background.database.read() as uow:
            job = uow.repository("jobs", project_id=None).get(generation)
            if job is None:
                raise DomainError("not_found", "The nightly job is gone")
            if job["state"] == "cancel_requested":
                raise DomainError("cancelled", "Owner stopped this routine")
            digest = background.programs.require(PROGRAM).definition["digest"]
            if (job["kind"] != PROGRAM or job["project_id"] is not None or job["arguments_json"] != {}
                    or job["state"] not in ("queued", "running")):
                raise DomainError("policy_denied", "The nightly job is not eligible for capture")
            if (not job["definition_ref_json"].get("digest") == digest == request["definition_digest"]
                    or job["principal_id"] != request["principal_id"]
                    or background.authority.installation(uow) != request["installation"]):
                raise DomainError("policy_denied", "Registered program definition or worker changed since the request")
            background.authority.require_worker(job["principal_id"], job["project_id"], uow)

    def _settle(self, generation, run):
        maintenance, state = self.maintenance, self.maintenance.read_receipt(generation)
        capture = _capture_of(state)
        if capture.get("state") not in _ACTIVE:
            return False
        request, now = capture["request"], maintenance.wall_clock

        def save(progress, **values):
            """A receipt that cannot be written stops no writer: the owner is told at once and it is tried again."""
            before = dict(capture)
            capture.update(values, state=progress)
            if progress == "failed":
                capture["ended_at"] = now()
            try:
                maintenance.write_receipt(generation, state)
            except OSError as error:
                if progress == "failed":
                    self._unwritten[generation] = capture
                elif progress == "capturing":
                    self._unwritten[generation] = self._without_receipt(before, error)
                self._untold.add(generation)
                raise
            if progress == "failed":
                self._untold.add(generation)

        def fail(error):
            save("failed", error=error if isinstance(error, dict) else error.to_dict())
            return True

        def last_refusal(refusal):
            return {**refusal, "message": "The backup was tried until its time limit. Last reason: " + refusal["message"]}

        if (maintenance.backups.destination / generation).exists():  # sealed before the receipt could say so
            try:
                metadata = maintenance.backups.verify(generation)
            except DomainError as error:
                return fail(error)
            with self.runtime.application.writer_admission.writer():
                maintenance.backups.remember_sealed(generation, metadata)
            save("complete", result=capture_result(metadata))
            return True
        refusal = capture.get("refusal")  # of the last try
        if refusal and now() > request["deadline_at"] - _RETRY_SECONDS:
            return fail(last_refusal(refusal))
        try:
            self._check_request(state, request, generation)
        except DomainError as error:
            return fail(error)
        if refusal and now() < capture["retry_at"]:
            return False
        tried = capture.get("attempts", 0)
        save("capturing", attempts=tried + 1)

        def check():
            if run.stop.is_set():
                raise DomainError("service_stopping", "The maintenance capture service is stopping")
            self._check_request(state, request, generation)

        metadata = left = None
        try:
            remaining = max(1, int(request["deadline_at"] - now()))
            # Only the first try waits for sessions that are being opened, so that a later one holds up none.
            with self.runtime.recovery_quiescence(timeout=min(self.quiesce_timeout, remaining), look_first=tried > 0,
                                                  closed_by="nightly", backup_id=generation) as barrier:
                self._busy.set()
                try:
                    check()
                    metadata = maintenance.backups.create(generation, barrier=barrier, check=check, timeout=min(60, remaining))
                finally:
                    self._busy.clear()
        except Exception as error:
            left = error
        if metadata is None:
            if not isinstance(left, DomainError):
                return fail(DomainError("backup_incomplete", "The nightly capture failed unexpectedly",
                                        details={"exception": type(left).__name__}))
            if left.code == "service_stopping":
                save("requested")  # the next start takes it up again
                return False
            if left.code in _RETRIED:
                retry_at = now() + _RETRY_SECONDS
                if retry_at > request["deadline_at"] - _RETRY_SECONDS:
                    return fail(last_refusal(left.to_dict()))
                save("requested", refusal=left.to_dict(), retry_at=retry_at)
                return False
            return fail(left)
        result = capture_result(metadata)
        if left is not None:  # the generation is sealed and good; only the writers did not start again
            result["quiescence_exit_error"] = left.to_dict() if isinstance(left, DomainError) else {"code": "background_failed"}
        save("complete", result=result)
        if left is not None:
            raise left
        return True


def capture_result(metadata):
    return {"checksum": metadata["database"]["checksum"], "context": metadata["context"]["manifest_sha256"]}


def capture_timeout():
    return DomainError("timeout", "The nightly backup capture did not complete within its time limit")


def configuration_changed():
    return DomainError("configuration_changed",
                       "Resume this nightly job with its original configuration; new settings cannot expand its effects")
