"""Applies what was approved, once, and finishes or gives up what a crash left half done. Only the service itself calls this."""

from contextlib import nullcontext
import logging
from threading import Thread
from time import monotonic

from qorqut_operations.application.engine import ApprovalBinding
from qorqut_operations.contracts import DomainError
from qorqut_operations.errors import require
from qorqut_operations.records.receipt_ids import register_receipt_id
from qorqut_operations.storage.executor import LASTING, application_claim
from qorqut_operations.storage.receipts import ApplyReceipts, stays_inside, stored_plan
from qorqut_operations.storage.repositories import decode_row
from .task_wakes import isolated

LOGGER = logging.getLogger("qorqut_operations.signoffs.service")
# Refusals that say that the records, the rules or the authority changed.
CONFLICTS = frozenset({
    "revision_conflict", "forbidden", "policy_denied", "inactive_agent", "invalid_principal", "context_refresh_required",
    "plugin_unavailable", "operation_unavailable", "profile_conflict", "document_conflict", "artifact_conflict", "authority_held",
    "authority_conflict", "owner_authority_required"})
RETRYABLE = {"busy", "file_apply_failed", "operation_failed", "storage_error", "maintenance"}
NO_EXECUTOR = "Managed file executor is not installed"
UNCERTAIN = "partial_or_uncertain"
# Seconds.
FILE_RECOVERY_INTERVAL, OUTDATED_INTERVAL, NOTIFICATION_INTERVAL = 5.0, 60.0, 15
BATCH = 50


def file_changes(plan):
    return [change for change in plan.changes if change.kind == "file"]


class ApprovedWork:
    """The worker of ``SignoffService``, which this is a part of."""

    @staticmethod
    def _stored(signoff_id, uow):
        return decode_row(uow.connection.execute("SELECT * FROM signoffs WHERE id=?", (signoff_id,)).fetchone())

    def _admitted(self):
        admission = self.app.writer_admission
        return nullcontext() if admission is None else admission.writer()

    def end_approved(self, signoff_id, error):
        """Ends an approval that was not applied, while the service is stopped."""
        self._record_failure(signoff_id, error)

    def _record_failure(self, signoff_id, error, phase=None):
        """``phase`` is ``delivering`` during the delivery to the outside and ``delivered`` after it."""
        with self.database.read() as uow:
            row = self._stored(signoff_id, uow)
        if not row or row["state"] != "approved":
            return
        try:
            plan = stored_plan(row)
        except DomainError:
            with self.database.transaction(operation="signoffs_apply.record_failure") as uow:
                row = self._stored(signoff_id, uow)
                if row["state"] == "approved":
                    self._update(row, {"state": "failed", "error_json": {
                        "code": "invalid_plan", "message": "Stored prepared content failed verification", "retryable": False,
                        "effect_status": UNCERTAIN}}, uow)
            return
        files = file_changes(plan)
        untouched = known = not files
        if files and self.file_applier:
            try:
                states = [self.file_applier.effect_state(signoff_id, change) for change in files]
                untouched, known = (all(state) for state in zip(*states))
            except (OSError, DomainError):
                pass
            if untouched:
                self.file_applier.release_unchanged(signoff_id, error)
        if phase == "delivered":
            message = "Delivery was accepted, but recording the final receipt failed"
            error = DomainError(error.code, f"{message}: {error.message}" if error.message else message, retryable=error.retryable,
                                field_errors=error.field_errors, current_revision=error.current_revision, details=error.details)
            untouched = False
        conflict = error.code in CONFLICTS
        details = {**error.to_dict(), "effect_status": "none" if untouched else UNCERTAIN, "retryable": known and not conflict and (
            error.code in RETRYABLE or phase == "delivering" and bool(error.retryable))}
        with self.database.transaction(operation="signoffs_apply.record_failure") as uow:
            row, receipts = self._stored(signoff_id, uow), ApplyReceipts(uow)
            if row["state"] != "approved":
                return
            if files:
                receipts.fail(signoff_id, error)
            else:
                receipts.release_unapplied(signoff_id, error, verified_before={})
            if self._effect_may_exist(plan, error, uow):
                details["effect_status"] = UNCERTAIN
            self._update(row, {"state": "conflicted" if conflict and untouched else "failed", "error_json": details}, uow)

    def _effect_may_exist(self, plan, error, uow):
        """Has the operation keep what the rollback must not lose. A failure of that does not touch the record of this one."""
        try:
            keep = self.app.registry.get(plan.operation_name).apply_failed
        except DomainError:
            keep = None
        if keep is None:
            return False
        try:
            with isolated(uow, "apply_failed"):
                return keep(self._proposer_context(plan, uow), plan, error, uow) is True
        except Exception as exc:
            self.last_worker_error = type(exc).__name__
            return False

    def run_one(self, signoff_id):
        """The applied card, or None: also when it stays approved because writes are closed or another process applies it."""
        try:
            with self._admitted(), self._run_lock, application_claim(self.locks, signoff_id):
                return self._run_claimed(signoff_id)
        except DomainError as exc:
            if exc.code not in ("maintenance", "busy"):
                raise
            return None

    def _run_claimed(self, signoff_id):
        phase = None
        try:
            with self.database.transaction(operation="signoffs_apply.run_claimed") as uow:
                row = self._stored(signoff_id, uow)
                if row is None or row["state"] != "approved":
                    return None
                context, plan = self._validate(row, uow, approved=True)
                descriptor, files = self.app.registry.get(plan.operation_name), file_changes(plan)
                require(not files or self.file_applier is not None, NO_EXECUTOR, "operation_unavailable")
                ApplyReceipts(uow).claim_resources(signoff_id)
            if files:
                self.file_applier.apply(signoff_id)
            if descriptor.deliver is not None:
                phase = "delivering"
                descriptor.deliver(context, plan)
                phase = "delivered"
            with self.database.transaction(operation="signoffs_apply.run_claimed") as uow:
                row = self._stored(signoff_id, uow)
                if row["state"] != "approved":
                    return None
                result = self.app.apply_prepared(context, plan, uow, approval=ApprovalBinding(signoff_id, plan.payload_hash),
                                                 receipt_id=signoff_id)
                ApplyReceipts(uow).finish(signoff_id, result.to_dict())
                register_receipt_id(uow.connection, self.app.registry, plan.operation_name, result, signoff_id)
                row = self._update(row, {"state": "applied", "applied_at": self.clock(), "apply_result_json": result.to_dict(),
                                         "error_json": None}, uow)
                return self._dto(row, uow, ctx=context)
        except Exception as exc:
            if not isinstance(exc, DomainError):
                self.last_worker_error = type(exc).__name__
                exc = DomainError("operation_failed", "Prepared application failed")
            self._record_failure(signoff_id, exc, phase)
        return None

    def run_pending(self, *, limit=BATCH):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Application batch must contain 1-100 proposals")
        with self.database.read() as uow:
            waiting = uow.connection.execute(
                "SELECT id FROM signoffs WHERE state='approved' ORDER BY updated_sequence, id LIMIT ?", (limit,)).fetchall()
        for signoff_id, in waiting:
            if self._stop.is_set():
                break
            self.run_one(signoff_id)
        return len(waiting)

    def recover_at_start(self):
        """Once, before the worker starts: a failed change that is written in part goes back to the worker, or is given up when nothing
        can finish it. One that may reach outside of this installation stays as it is."""
        if self.file_applier is None:
            return
        with self.database.read() as uow:
            unfinished = uow.connection.execute(
                "SELECT r.id FROM apply_receipts r JOIN signoffs s ON s.id=r.signoff_id WHERE r.id IN (SELECT apply_id FROM resource_claims) "
                "AND r.state IN ('failed','conflicted') AND s.state IN ('failed','conflicted') AND s.category='internal_change' "
                "ORDER BY r.created_at,r.id").fetchall()
        for signoff_id, in unfinished:
            try:
                with application_claim(self.locks, signoff_id):
                    self._take_up(signoff_id)
            except Exception as exc:  # it keeps its claims, and stops neither the start nor the others
                LOGGER.warning("The half-done change of Signoff %s stays for the next start: %r", signoff_id, exc)

    def _take_up(self, signoff_id):
        with self.database.read() as uow:
            row, receipt = self._stored(signoff_id, uow), ApplyReceipts(uow).get(signoff_id)
        plan = stored_plan(receipt)
        if not stays_inside(plan):
            return
        states = [self.file_applier.effect_state(signoff_id, change) for change in file_changes(plan)]
        if all(untouched for untouched, _ in states):
            failure = receipt["error_json"] or {}
            self.file_applier.release_unchanged(signoff_id, DomainError(
                failure.get("code", "operation_failed"), failure.get("message", "Prepared application failed")))
            return
        reason = "a file holds other content"
        if all(known for _, known in states):
            try:
                return self._approve_again(row, plan)
            except DomainError as exc:
                if exc.code not in LASTING:
                    raise
                reason = exc.code
        with self.database.transaction(operation="signoffs_apply.give_up") as uow:
            ApplyReceipts(uow).give_up(signoff_id)
            self._update(row, {"error_json": {**(row["error_json"] or {}), "retryable": False}}, uow)
        LOGGER.warning("The half-done change of Signoff %s is given up, and its files stay as they are: %s", signoff_id, reason)

    def _approve_again(self, row, plan):
        """As the owner's own retry, for exactly what the owner approved."""
        approved = row["state"] == "failed" and (row["decision_json"] or {}).get("kind") == "approve" and not row["superseded_by_id"]
        require(approved and row["payload_hash"] == plan.payload_hash and row["legacy_evidence_json"] is None,
                "The proposal was replaced or decided again", "revision_conflict")
        with self.database.transaction(operation="signoffs_apply.take_up") as uow:
            self._validate_retry(row, plan, uow)
            self._update(row, {"state": "approved", "error_json": None}, uow)
        LOGGER.info("The half-done change of Signoff %s is taken up again", row["id"])

    def _validate_retry(self, row, plan, uow):
        """A failed card is not approved any more, and the files of its plan may be written already."""
        self.app.validate_prepared(self._proposer_context(plan, uow), plan, uow, receipt_id=row["id"], allow_unverified_files=True,
                                   require_approval=False)

    def _recover_pending_files(self, *, limit=BATCH):
        executor = self.app.file_executor
        if executor is None:
            return 0
        with self._admitted():
            return len(executor.recover_pending(self.app, limit=limit))

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._next_file_recovery_tick = 0
        # Not at once: what a card needs may still be loading.
        self._next_outdated_tick = monotonic() + OUTDATED_INTERVAL
        self._thread = Thread(target=self._work, name="operations-signoffs", daemon=True)
        self._thread.start()

    def _work(self):
        while not self._stop.is_set():
            count = 0
            try:
                count = self.run_pending()
                # A failing step is due again only after its interval, but the notifications are at once.
                if monotonic() >= self._next_file_recovery_tick:
                    self._next_file_recovery_tick = monotonic() + FILE_RECOVERY_INTERVAL
                    self._recover_pending_files()
                if monotonic() >= self._next_outdated_tick:
                    self._next_outdated_tick = monotonic() + OUTDATED_INTERVAL
                    self.void_outdated()
                if monotonic() >= self._next_notification_tick:
                    self.notifications.tick()
                    self._next_notification_tick = monotonic() + NOTIFICATION_INTERVAL
                self.last_worker_error = None
            except Exception as exc:
                count, self.last_worker_error = 0, type(exc).__name__
            self._wake.wait(0.05 if count >= BATCH else 0.5)
            self._wake.clear()

    def stop(self, *, timeout=5):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                raise TimeoutError("Signoff worker did not finish its current application")
            self._thread = None
