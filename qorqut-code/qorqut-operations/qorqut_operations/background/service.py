from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread, current_thread
import time
from uuid import UUID, uuid5

from qorqut_operations.contracts import DomainError, canonical_hash, new_id, plain, utc_now
from qorqut_operations.storage.executor import application_claim
from qorqut_operations.storage.locks import LockPaths
from qorqut_operations.storage.repositories import decode_row
from .programs import ProgramPending, ProgramResult

ENDED = ("succeeded", "cancelled", "failed")
OPEN_STATES = "state IN ('queued','running','applying','waiting_signoff','cancel_requested')"


def _current(uow, job):
    return uow.repository("jobs", project_id=job["project_id"]).get(job["id"], required=True)


def _update(uow, job, **changes):
    return uow.repository("jobs", project_id=job["project_id"]).update(job["id"], changes, expected_revision=job["revision"])


def _result(job):
    return job["result_json"] or {}


def _working_state(job):
    """What an unfinished job goes back to: once its outputs are frozen they are only applied, never computed again."""
    return "applying" if "outputs" in _result(job) else "queued"


def _cancelled(message="Owner stopped this routine"):
    return DomainError("cancelled", message)


@dataclass
class JobControl:
    service: object
    job: dict
    deadline: float  # of time.monotonic()

    @property
    def project_id(self):
        return self.job["project_id"]

    def _now(self):
        with self.service.database.read() as uow:
            return _current(uow, self.job)

    def check(self, *, deadline=True):
        """Raises when the program has to stop; a program calls it between its steps."""
        if self.service._stop.is_set():
            raise DomainError("service_stopping", "Background service is stopping")
        if deadline and time.monotonic() >= self.deadline:
            raise DomainError("timeout", "Registered program exceeded its time limit")
        if self._now()["state"] == "cancel_requested":
            raise _cancelled()

    def context(self, uow):
        return self.service.context_for(self.job, uow)

    def remaining_seconds(self):
        return max(0.001, self.deadline - time.monotonic())

    def record_usage(self, model, usage, cost):
        with self.service.database.transaction() as uow:
            row = _current(uow, self.job)
            calls = _result(row).get("calls", [])
            if len(calls) >= 1000:
                raise DomainError("budget_exceeded", "Job model-call limit reached")
            call = {"model": model, "usage": plain(usage), "usd": cost, "at": utc_now()}
            _update(uow, row, result_json={**_result(row), "calls": [*calls, call]})

    def spent_usd(self):
        return sum(call["usd"] for call in _result(self._now()).get("calls", []))

    def checkpoint(self, name, value, *, uow=None):
        """Saves once and for good that an external effect is about to be sent, or its receipt, so ``recover`` can tell."""
        if name not in ("dispatch_intent", "external_receipt"):
            raise DomainError("invalid_result", "Unknown external job checkpoint")
        if uow is None:
            with self.service.database.transaction() as uow:
                return self.checkpoint(name, value, uow=uow)
        uow.require_write()
        row = _current(uow, self.job)
        result = _result(row)
        if name == "dispatch_intent" and row["state"] == "cancel_requested":
            raise _cancelled("Owner stopped this routine before dispatch")
        if name in result and canonical_hash(result[name]) != canonical_hash(value):
            raise DomainError("invalid_plan", "External checkpoint is already frozen")
        _update(uow, row, result_json={**result, name: value})

    def saved(self, name):
        return _result(self._now()).get(name)


class BackgroundService:
    """Runs queued jobs, one at a time in each queue across all processes, and then invokes the outputs of their programs.

    ``queues`` maps further queue names to the program kinds they run; every other kind runs in ``general``. ``clock`` gives
    aware UTC times and ``interval`` is the idle poll in seconds."""

    def __init__(self, application, programs, authority, *, locks: LockPaths, clock=None, interval=5, queues=None):
        if not isinstance(locks, LockPaths):
            raise TypeError("The background service needs explicit LockPaths for its serial execution claim")
        self.app, self.database, self.programs, self.authority = application, application.database, programs, authority
        self.locks, self.interval, self.clock = locks, interval, clock or (lambda: datetime.now(timezone.utc))
        self._routing = {}
        for name, kinds in (queues or {}).items():
            if not isinstance(name, str) or not name.isascii() or not name.isidentifier() or name == "general":
                raise ValueError("Background queues need unique identifier names other than general")
            if isinstance(kinds, str):
                raise ValueError("Queue kinds must be a collection of program names")
            for kind in kinds:
                if not isinstance(kind, str) or not kind or kind in self._routing:
                    raise ValueError("Every program kind belongs to exactly one background queue")
                self._routing[kind] = name
        self.queues = ("general", *(queues or {}))
        self._stop, self._lifecycle_lock = Event(), Lock()
        self._busy, self._wakes = ({name: make() for name in self.queues} for make in (Lock, Event))
        self._threads = {}
        self.last_error, self.instance_id = None, new_id()

    def _after(self, seconds=0):
        return (self.clock() + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

    def context_for(self, row, uow):
        return self.app.policy.context_for(
            row["principal_id"], project_id=row["project_id"], review_project_id=row["project_id"],
            initiated_by_principal_id=row["initiated_by_principal_id"], job_id=row["id"], uow=uow)

    def _queue_of(self, job):
        return self._routing.get(job["kind"], "general")

    @staticmethod
    def _find(uow, job_id):
        return decode_row(uow.connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def _due(self, uow, queue=None):
        """The next job to run (in ``queue``): first what a person started by hand."""
        condition, kinds = "", []
        if queue is not None:
            general = queue == "general"
            kinds = [kind for kind, name in self._routing.items() if general or name == queue]
            condition = f"AND kind {'NOT ' if general else ''}IN ({','.join('?' * len(kinds))}) "
        return decode_row(uow.connection.execute(
            f"SELECT * FROM jobs WHERE {OPEN_STATES} AND (next_retry_at IS NULL OR next_retry_at<=?) {condition}ORDER BY "
            "CASE WHEN next_retry_at IS NULL AND json_extract(definition_ref_json,'$.trigger')='manual' THEN 0 ELSE 1 END, "
            "COALESCE(next_retry_at,created_at),created_at,rowid LIMIT 1", (self._after(), *kinds)).fetchone())

    def _finish(self, uow, row, state, error):
        row = _update(uow, row, state=state, error_json=error, claimed_by=None, lease_until=None)
        result = _result(row)
        if run_id := row["definition_ref_json"].get("routine_run_id"):
            runs, slots = uow.repository("routine_runs", project_id=row["project_id"]), uow.repository("routine_slots")
            run, calls = runs.get(run_id, required=True), result.get("calls", [])
            runs.update(run_id, {
                "state": state, "finished_at": utc_now(),
                "result_json": {**run["result_json"], "job_id": row["id"], "data": result.get("data", {}), "error": error},
                "cost_json": {"usd": round(sum(call["usd"] for call in calls), 8), "calls": calls}}, expected_revision=run["revision"])
            key = {"namespace": run["namespace"], "routine_id": run["routine_id"], "target_namespace": row["project_id"] or "global"}
            slot = slots.get(key)
            if slot and slot["state_json"].get("job_id") == row["id"]:
                slots.update(key, {"state_json": {**slot["state_json"], "done": True}}, expected_revision=slot["revision"])
        finish_job = getattr(getattr(self.app, "signoffs", None), "finish_job", None)
        if callable(finish_job):
            finish_job(row, uow)

    def end(self, job_id, error):
        """Ends a job with ``error`` unless it has ended. For use while the service is stopped."""
        with self.database.transaction() as uow:
            row = self._find(uow, job_id)
            if row and row["state"] not in ENDED:
                self._finish(uow, row, "cancelled" if error.code == "cancelled" else "failed", error.to_dict())

    def _freeze(self, job, result):
        """Fixes the outputs before the first is invoked, so that a later attempt invokes the same."""
        if not isinstance(result, ProgramResult):
            raise DomainError("invalid_result", "Registered program must return a typed result")
        outputs, declared = plain(result.outputs), self.programs.require(job["kind"]).outputs
        if len(outputs) > 100:
            raise DomainError("result_too_large", "A job may produce at most 100 bounded mutations")
        for output in outputs:
            if (set(output) - {"operation", "arguments", "options"} or output.get("operation") not in declared
                    or not isinstance(output.get("arguments"), dict)):
                raise DomainError("invalid_result", "Program returned an undeclared output operation")
            if set(output.get("options", {})) - {"expected_revision"}:
                raise DomainError("invalid_result", "Job outputs cannot replace invocation identity or routing")
            self.app.registry.bind_arguments(self.app.registry.get(output["operation"]).name, output["arguments"])
        digest = canonical_hash(outputs)
        with self.database.transaction() as uow:
            row = _current(uow, job)
            if row["state"] == "cancel_requested":
                raise _cancelled()
            if "outputs" not in _result(row):
                return _update(uow, row, state="applying",
                               result_json={**_result(row), **result.to_dict(), "outputs_hash": digest, "applied": {}})
            if _result(row)["outputs_hash"] != digest:
                raise DomainError("invalid_plan", "Job output was already frozen")
            return row

    def _apply_outputs(self, job, control):
        """Whether every output is applied; False while one waits for the owner."""
        for index, output in enumerate(job["result_json"]["outputs"]):
            control.check(deadline=False)
            with self.database.read() as uow:
                row = _current(uow, job)
                earlier = (row["result_json"].get("applied") or {}).get(str(index))
                context = None if earlier else self.context_for(row, uow)
                signoff = (uow.repository("signoffs", project_id=job["project_id"]).get(earlier["signoff"]["id"], required=True)
                           if earlier and earlier["status"] == "signoff_required" else None)
            waits = signoff is not None and signoff["state"] in ("pending", "approved")
            if signoff and not waits and signoff["state"] != "applied":
                raise DomainError("signoff_not_applied", "A job output was rejected, conflicted or failed")
            if not earlier:
                result = self.app.invoke(context, output["operation"], output["arguments"], {
                    **output.get("options", {}), "idempotency_key": str(uuid5(UUID(job["id"]), f"output:{index}"))})
                if result.status == "error":
                    raise DomainError(result.error["code"], result.error["message"], retryable=result.error.get("retryable", False))
                waits = result.status == "signoff_required"
                if not waits and result.status not in ("ok", "accepted"):
                    raise DomainError("invalid_result", "Unexpected result from a declared job output")
                with self.database.transaction() as uow:
                    row = _current(uow, job)
                    values = row["result_json"]
                    values["applied"][str(index)] = result.to_dict()
                    _update(uow, row, state="waiting_signoff" if waits else "applying", result_json=values)
            if waits:
                self._defer(job, 5, "waiting_signoff")
                return False
        with self.database.transaction() as uow:
            row = _current(uow, job)
            error = row["result_json"].get("completion_error")
            self._finish(uow, row, "failed" if error else "succeeded", error)
        return True

    def _defer(self, job, seconds, state):
        with self.database.transaction() as uow:
            row = _current(uow, job)
            if row["state"] == "cancel_requested":
                # The owner stopped it while it ran: the next pass ends it instead of running it again.
                _update(uow, row, claimed_by=None, lease_until=None, next_retry_at=None)
                return
            _update(uow, row, state=state, claimed_by=None, lease_until=None,
                    next_retry_at=self._after(max(1, min(seconds, 3600))))

    def _quarantine(self, uow, job, error):
        """Looks at the job again in an hour. Its state and checkpoints stay: what it sent out may have happened."""
        _update(uow, job, error_json=error.to_dict(), claimed_by=None, lease_until=None, next_retry_at=self._after(3600))
        return {"job_id": job["id"], "state": "held", "error": error.to_dict()}

    def run_one(self, job_id=None, *, queue=None):
        if queue is not None and queue not in self.queues:
            raise ValueError("Unknown background queue")
        admission = self.app.writer_admission
        try:
            with nullcontext() if admission is None else admission.writer():
                return self._run_in_queue(job_id, queue)
        except DomainError as exc:
            if exc.code != "maintenance":
                raise
            return None

    def _run_in_queue(self, job_id, queue):
        if queue is None:
            with self.database.read() as uow:
                job = self._find(uow, job_id) if job_id else self._due(uow)
            if not job:
                return None
            queue = self._queue_of(job)
        if not self._busy[queue].acquire(blocking=False):
            return None
        try:
            # The observation names the units inside for the change feed; an output's own operation replaces it for a while.
            with self.database.observe("jobs_run"):
                with self.database.read() as uow:
                    installation = UUID(self.authority.installation(uow))
                name = "background-serial-execution" + ("" if queue == "general" else f":{queue}")
                # Held until the outcome is recorded, so no other process takes the job for one that was left behind.
                with application_claim(self.locks, str(uuid5(installation, name))):
                    return self._run_claimed(job_id, queue)
        except DomainError as exc:
            if exc.code != "busy":
                raise
            return None
        finally:
            self._busy[queue].release()

    def _run_claimed(self, job_id, queue):
        job = None
        try:
            if self._stop.is_set():
                return None
            if not job_id:
                # Most polls find nothing, and those open no write unit.
                with self.database.read() as uow:
                    self.app.ensure_writes_open(uow)
                    if not self._due(uow, queue):
                        return None
            with self.database.transaction() as uow:
                self.app.ensure_writes_open(uow)
                job = self._find(uow, job_id) if job_id else self._due(uow, queue)
                if not job or job["state"] in ENDED or self._queue_of(job) != queue:
                    return None
                try:
                    self.app.authority.guard_job(uow)
                except DomainError as exc:
                    if exc.code != "authority_held":
                        raise
                    # Before any check below that could end a job whose effect is uncertain.
                    return self._quarantine(uow, job, exc)
                program = self.programs.require(job["kind"])
                self.authority.require_worker(job["principal_id"], job["project_id"], uow)
                definition, frozen = job["definition_ref_json"], _working_state(job) == "applying"
                if definition.get("digest") != program.definition["digest"]:
                    raise DomainError("policy_denied", "Registered program definition changed before dispatch")
                if job["state"] == "cancel_requested":
                    raise _cancelled()
                timeout = min(7200, definition.get("run_timeout_seconds", program.timeout_seconds))
                job = _update(uow, job, state="applying" if frozen else "running", claimed_by=self.instance_id,
                              lease_until=self._after(timeout + 30), attempts=job["attempts"] + (not frozen))
                if run_id := definition.get("routine_run_id"):
                    runs = uow.repository("routine_runs", project_id=job["project_id"])
                    run = runs.get(run_id, required=True)
                    if run["state"] == "queued":
                        runs.update(run_id, {"state": "running", "started_at": utc_now()}, expected_revision=run["revision"])
            control = JobControl(self, job, time.monotonic() + timeout)
            if not frozen:
                control.check()
                compute = program.recover if program.external and job["attempts"] > 1 else program.run
                result = compute(control, plain(job["arguments_json"]))
                if isinstance(result, ProgramPending):
                    self._defer(job, result.retry_after, "queued")
                    return {"job_id": job["id"], "state": "queued"}
                job = self._freeze(job, result)
            state = "waiting_signoff"
            if self._apply_outputs(job, control):
                state = "failed" if job["result_json"].get("completion_error") else "succeeded"
            return {"job_id": job["id"], "state": state}
        except DomainError as exc:
            return self._stopped(job, job_id, exc)
        except Exception:
            if job:
                self.end(job["id"], DomainError("background_failed", "Registered background program failed"))
            raise

    def _stopped(self, job, job_id, error):
        """Records a refusal that met a job, or that came before one was chosen (``job`` is None)."""
        if job and error.code == "authority_held":
            with self.database.transaction() as uow:
                row = _current(uow, job)
                return {"job_id": row["id"], "state": row["state"]} if row["state"] in ENDED else self._quarantine(uow, row, error)
        if error.code == "busy":
            if job:
                self._defer(job, 5, _working_state(job))
            return None
        if job and error.code == "service_stopping":
            with self.database.read() as uow:
                state = _working_state(_current(uow, job))
            self._defer(job, 1, state)
            return {"job_id": job["id"], "state": "paused_for_restart"}
        if job:
            self.end(job["id"], error)
        self.last_error = error.code
        return {"job_id": job["id"] if job else job_id, "error": error.to_dict()}

    def tick(self):
        return self.run_one()

    def routine_status(self, context):
        """The unfinished runs of the routines that ``context`` may see."""
        allowed, scope, values = sorted(context.allowed_project_ids), "r.namespace=?", [context.project_id]
        if "manage_global_routines" in context.global_capabilities:
            scope += f" OR (r.namespace='global' AND (r.project_id IS NULL OR r.project_id IN ({','.join('?' * len(allowed)) or 'NULL'})))"
            values += allowed
        with self.database.read() as uow:
            found = uow.connection.execute(
                "SELECT j.*,r.namespace AS run_namespace,r.routine_id AS run_routine,r.started_at AS run_started FROM jobs j "
                "JOIN routine_runs r ON r.id=json_extract(j.definition_ref_json,'$.routine_run_id') AND r.project_id IS j.project_id "
                f"WHERE j.{OPEN_STATES} AND ({scope}) ORDER BY j.created_at,j.id LIMIT 2001", values).fetchall()
        if len(found) > 2000:
            raise DomainError("result_too_large", "Too many pending routine executions")
        jobs = []
        for job in map(decode_row, found):
            namespace, routine, started = (job.pop(name) for name in ("run_namespace", "run_routine", "run_started"))
            elapsed = self.clock() - datetime.fromisoformat(started.replace("Z", "+00:00"))
            # Jobs of an earlier version do not name their scope and routine.
            job["definition_ref_json"] |= {"scope": "global" if namespace == "global" else "project", "routine_id": routine}
            jobs.append({**job, "routine": routine, "key": f"{namespace}/{routine}", "seconds": max(0, int(elapsed.total_seconds()))})
        return {"current": next((job for job in jobs if job["state"] != "queued"), None),
                "queued": [job for job in jobs if job["state"] == "queued"], "error": None, "invalid": []}

    def status(self, project_id=None):
        with self.database.read() as uow:
            recent = uow.repository("jobs", project_id=project_id).list(limit=20, order_by=("created_at", "id"), descending=True)
            running = [decode_row(row) for row in uow.connection.execute(
                "SELECT * FROM jobs WHERE project_id IS ? AND state IN ('running','applying') ORDER BY created_at,rowid", (project_id,))]
            queued = [dict(row) for row in uow.connection.execute(
                "SELECT kind,count(*) AS jobs FROM jobs WHERE project_id IS ? AND state='queued' GROUP BY kind", (project_id,))]
        queues = {name: {"running": [job["id"] for job in running if self._queue_of(job) == name],
                         "queued": sum(row["jobs"] for row in queued if self._queue_of(row) == name)} for name in self.queues}
        return {"current": running[0] if running else None, "running": running, "queues": queues,
                "queued": sum(row["jobs"] for row in queued), "recent": recent, "error": self.last_error, "invalid": []}

    def kick(self):
        for wake in self._wakes.values():
            wake.set()

    def is_running(self):
        return any(thread.is_alive() for thread in self._threads.values())

    def is_worker_thread(self):
        return current_thread() in self._threads.values()

    def start(self):
        with self._lifecycle_lock:
            if self._stop.is_set() and self.is_running():
                raise TimeoutError("Background workers are still stopping")
            self._stop.clear()
            for queue in self.queues:
                if queue not in self._threads or not self._threads[queue].is_alive():
                    self._threads[queue] = thread = Thread(target=self._work, args=(queue,), name="background-" + queue, daemon=True)
                    thread.start()

    def _work(self, queue):
        wake = self._wakes[queue]
        while not self._stop.is_set():
            wake.clear()
            if self._stop.is_set():  # set, with its wake, just before the clear
                break
            try:
                result = self.run_one(queue=queue)
            except Exception as exc:
                self.last_error, result = type(exc).__name__, None
            wake.wait(0.05 if result and result.get("state") == "succeeded" else self.interval)

    def stop(self, timeout=190):
        if self.is_worker_thread():
            raise RuntimeError("A background worker cannot drain itself")
        deadline = time.monotonic() + timeout
        with self._lifecycle_lock:
            self._stop.set()
            self.kick()
            for thread in self._threads.values():
                if thread.ident is not None:  # else it never started
                    thread.join(max(0, deadline - time.monotonic()))
            if self.is_running():
                raise TimeoutError("Background program did not finish its bounded cancellation")
            self._threads.clear()
