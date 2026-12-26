from contextlib import nullcontext
import logging

from qorqut_operations.contracts import DomainError, InvocationOptions, OperationResult, is_canonical_uuid, plain
from qorqut_operations.records.receipt_ids import register_receipt_id

from .locks import LockPaths, held_lock
from .queue_indexes import RECOVER_AT_START, RECOVER_PENDING
from .receipts import ApplyReceipts, IdempotencyReceipts, file_application_id, stored_plan

LOGGER = logging.getLogger(__name__)
# Refusals that a later try meets again.
LASTING = frozenset({"approval_required", "authority_conflict", "document_conflict", "forbidden", "inactive_agent", "invalid_plan",
                     "invalid_principal", "not_found", "policy_denied", "profile_conflict", "revision_conflict"})


def application_claim(locks: LockPaths, application_id):
    if not isinstance(locks, LockPaths):
        raise TypeError("Application claims need explicit LockPaths")
    if not is_canonical_uuid(application_id):
        raise DomainError("validation_error", "Application claim requires a stable UUID")
    return held_lock(locks.application / f"{application_id}.lock",
                     DomainError("busy", "Prepared application is already running", retryable=True))


class PreparedFileExecutor:
    """``context_loader(plan, uow)`` gives the context of a resumed plan; without one the application's policy does."""

    def __init__(self, database, file_applier, *, context_loader=None, writer_admission=None):
        self.database, self.file_applier = database, file_applier
        self.context_loader, self.writer_admission = context_loader, writer_admission

    @staticmethod
    def _bound_plan(row, input_hash):
        if row["signoff_id"] is not None or row["progress_json"].get("invocation", {}).get("input_hash") != input_hash:
            raise DomainError("idempotency_conflict", "Application key is bound to different input")
        return stored_plan(row)

    def pending(self, context, descriptor, options, input_hash, uow, *, namespace=None):
        if namespace is None:
            raise DomainError("invalid_plan", "Pending file lookup requires the server-resolved namespace")
        receipt_id = file_application_id(context.principal_id, namespace, descriptor.name, options.idempotency_key)
        row = uow.repository("apply_receipts").get(receipt_id)
        return row and self._bound_plan(row, input_hash)

    def execute(self, app, context, descriptor, plan, options, input_hash):
        key = context.principal_id, plan.target_namespace, descriptor.name, options.idempotency_key
        receipt_id = file_application_id(*key)
        admission = nullcontext() if self.writer_admission is None else self.writer_admission.writer()
        with (self.database.observe(plan.operation_name, context.request_id, job_id=context.job_id, receipt_id=receipt_id),
              admission, application_claim(self.file_applier.locks, receipt_id)):
            try:
                return self._execute(app, context, descriptor, plan, options, input_hash, key, receipt_id)
            except DomainError as exc:
                self._failed(receipt_id, exc)
                raise
            except Exception as exc:
                error = DomainError("operation_failed", "Prepared file application failed", retryable=True)
                self._failed(receipt_id, error)
                raise error from exc

    def _execute(self, app, context, descriptor, plan, options, input_hash, key, receipt_id):
        with self.database.transaction() as uow:
            earlier = IdempotencyReceipts(uow).lookup(*key, input_hash)
            if earlier is not None:
                return earlier
            receipts = ApplyReceipts(uow)
            row = receipts.repo.get(receipt_id)
            if row is None:
                app.validate_prepared(context, plan, uow, require_approval=False)
                if any(decision["mode"] != "allow" for decision in plan.policy_binding.get("operations", {}).values()):
                    raise DomainError("approval_required", "This change requires its owner's exact approval")
                receipts.create(plan, receipt_id=receipt_id)
                row = receipts.record_progress(receipt_id, "invocation", {
                    "input_hash": input_hash, "idempotency_key": options.idempotency_key, "options": plain(options)})
            else:
                plan = self._bound_plan(row, input_hash)
            if row["state"] == "applied":
                return OperationResult.from_dict(row["result_json"])
            context, descriptor = app.validate_prepared(context, plan, uow, receipt_id=receipt_id, allow_unverified_files=True)
            receipts.claim_resources(receipt_id)
        self.file_applier.apply(receipt_id)
        with self.database.transaction() as uow:
            result = app.apply_prepared(context, plan, uow, receipt_id=receipt_id)
            IdempotencyReceipts(uow).save(context.principal_id, plan.target_namespace, descriptor.name, options.idempotency_key,
                                          input_hash, result)
            ApplyReceipts(uow).finish(receipt_id, result.to_dict())
            register_receipt_id(uow.connection, app.registry, descriptor.name, result, receipt_id)
        return result

    def _failed(self, receipt_id, error):
        """A change that did nothing yet loses its claims; any other keeps them for a later try."""
        with self.database.read() as uow:
            row = uow.repository("apply_receipts").get(receipt_id)
        if row is None or row["state"] == "applied":
            return
        try:
            self.file_applier.release_unchanged(receipt_id, error)
        except (DomainError, OSError):
            with self.database.transaction() as uow:
                ApplyReceipts(uow).fail(receipt_id, error)

    def _ids(self, query, *parameters):
        with self.database.read() as uow:
            return [row[0] for row in uow.connection.execute(query, parameters)]

    def recover_pending(self, app, *, limit=50):
        if type(limit) is not int or not 0 < limit <= 100:
            raise ValueError("Recovery batch must contain 1-100 applications")
        return [self._recover(app, receipt_id) for receipt_id in self._ids(RECOVER_PENDING, limit)]

    def recover_at_start(self, app):
        """Also tries each change once more that failed for good while half written, and gives up what can never be finished.
        None of them stops the start or the others."""
        results = []
        for receipt_id in self._ids(RECOVER_PENDING, -1) + self._ids(RECOVER_AT_START):
            try:
                result = self._recover(app, receipt_id)
                results.append(result)
                if result.status == "error":
                    self._give_up(receipt_id, result.error["code"])
            except Exception as exc:
                LOGGER.warning("The unfinished change %s stays for the next start: %r", receipt_id, exc)
        return results

    def _give_up(self, receipt_id, code):
        """Only when the refusal is ``LASTING`` or a file holds neither its old nor its new content."""
        with application_claim(self.file_applier.locks, receipt_id):
            with self.database.read() as uow:
                row = ApplyReceipts(uow).get(receipt_id)
                held = uow.connection.execute("SELECT 1 FROM resource_claims WHERE apply_id=? LIMIT 1", (receipt_id,)).fetchone()
            if held is None or row["state"] not in ("failed", "conflicted"):
                return
            known = all(self.file_applier.effect_state(receipt_id, change)[1] for change in stored_plan(row).changes
                        if change.kind == "file")
            if known and code not in LASTING:
                return
            with self.database.transaction() as uow:
                ApplyReceipts(uow).give_up(receipt_id)
        LOGGER.warning("The half-done change %s (%s) is given up, and its files stay as they are: %s", receipt_id,
                       row["operation_name"], code if known else "a file holds other content")

    def _recover(self, app, receipt_id):
        try:
            return self.resume(app, receipt_id)
        except DomainError as exc:
            try:
                with application_claim(self.file_applier.locks, receipt_id):
                    self._failed(receipt_id, exc)
            except DomainError as refusal:
                if refusal.code != "busy":
                    raise
            return OperationResult.failure(exc)

    def resume(self, app, receipt_id):
        """Runs as the original principal of the change; the caller of this checks its own right to resume it."""
        with self.database.read() as uow:
            row = ApplyReceipts(uow).get(receipt_id)
            invocation = row["progress_json"]["invocation"]
            plan = self._bound_plan(row, invocation["input_hash"])
            if self.context_loader:
                context = self.context_loader(plan, uow)
            else:
                kind, _, project_id = plan.target_namespace.partition(":")
                context = app.policy.context_for(
                    plan.principal_id, project_id=project_id if kind == "project" and project_id else None,
                    review_project_id=plan.review_project_id, initiated_by_principal_id=plan.initiated_by_principal_id,
                    job_id=plan.policy_binding.get("job_id"), uow=uow)
            descriptor = app.registry.get(plan.operation_name)
            options = InvocationOptions.from_mapping(invocation["options"])
        return self.execute(app, context, descriptor, plan, options, invocation["input_hash"])
