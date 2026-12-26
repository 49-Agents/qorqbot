from __future__ import annotations

from uuid import UUID, uuid5

from qorqut_operations.contracts import ChangeSet, DomainError, OperationResult, canonical_hash, new_id, plain

from .directory_layout import ACTION as DIRECTORY_ACTION

APPLICATION_NAMESPACE = UUID("6a4d4a51-8fcb-4e49-82f1-e82d788db632")
FINISHED_WITH_JOB = frozenset({"context.file"})  # files an uploaded text and sends nothing out


def file_application_id(principal_id, namespace, operation, key):
    return str(uuid5(APPLICATION_NAMESPACE, canonical_hash(IdempotencyReceipts.key(principal_id, namespace, operation, key))))


def stored_plan(receipt) -> ChangeSet:
    return ChangeSet.from_bytes(receipt["change_set"], expected_hash=receipt["payload_hash"])


def stays_inside(plan: ChangeSet):
    """Whether a start may finish the plan: it starts nothing that may send something out. A record in ``jobs`` starts a program,
    and only one new job of ``FINISHED_WITH_JOB`` is known not to."""
    outside = [change for change in plan.changes
               if change.kind == "job" or change.kind == "record" and change.resource.resource_type == "jobs"]
    return not outside or len(outside) == 1 and (outside[0].kind, outside[0].action) == ("record", "insert") and (
        outside[0].values.get("kind") in FINISHED_WITH_JOB)


class IdempotencyReceipts:
    def __init__(self, uow):
        self.uow, self.repo = uow, uow.repository("idempotency_receipts")

    @staticmethod
    def key(principal_id, namespace, operation, key):
        return {"principal_id": principal_id, "target_namespace": namespace, "operation_name": operation, "idempotency_key": key}

    def lookup(self, principal_id, namespace, operation, key, input_hash):
        saved = self.repo.get(self.key(principal_id, namespace, operation, key))
        if saved is None:
            return None
        if saved["input_hash"] != input_hash:
            raise DomainError("idempotency_conflict", "Idempotency key was already used for different input")
        return OperationResult.from_dict(saved["result_json"])

    def save(self, principal_id, namespace, operation, key, input_hash, result):
        """The earlier saved result of this key, else ``result``."""
        earlier = self.lookup(principal_id, namespace, operation, key, input_hash)
        if earlier is None:
            self.repo.insert({**self.key(principal_id, namespace, operation, key),
                              "input_hash": input_hash, "result_json": result.to_dict()})
        return earlier or result


class ApplyReceipts:
    """prepared, applying, then applied, failed or conflicted; a failed change keeps its claims until released or given up."""

    def __init__(self, uow):
        self.uow, self.repo = uow, uow.repository("apply_receipts")
        self.assembly = uow.database.assembly

    def get(self, receipt_id):
        return self.repo.get(receipt_id, required=True)

    def _update(self, row, **changes):
        return self.repo.update(row["id"], changes, expected_revision=row["revision"])

    def _tell(self, event, resource):
        lifecycle = self.assembly.lifecycles.get(resource.resource_type)
        if lifecycle is not None:
            getattr(lifecycle, event)(self.uow, resource)

    def _drop_claims(self, row, plan, event):
        for change in plan.changes:
            self._tell(event, change.resource)
        self.uow.connection.execute("DELETE FROM resource_claims WHERE apply_id = ?", (row["id"],))

    def create(self, plan: ChangeSet, *, receipt_id=None, signoff_id=None):
        receipt_id = receipt_id or new_id()
        existing = self.repo.get(receipt_id)
        if existing is None:
            return self.repo.insert({
                "id": receipt_id, "principal_id": plan.principal_id, "target_namespace": plan.target_namespace,
                "operation_name": plan.operation_name, "payload_hash": plan.payload_hash, "change_set": plan.canonical,
                "signoff_id": signoff_id, "state": "prepared", "progress_json": {}})
        if (existing["payload_hash"], existing["signoff_id"]) != (plan.payload_hash, signoff_id):
            raise DomainError("idempotency_conflict", "Application receipt is bound to another prepared change")
        return existing

    @staticmethod
    def resource_key(plan, resource):
        namespace = f"project:{resource.project_id}" if resource.project_id else resource.namespace or plan.target_namespace
        return {"target_namespace": namespace, "resource_type": resource.resource_type, "resource_id": resource.resource_id}

    @staticmethod
    def progress_key(resource):
        return canonical_hash(resource)

    def claim_resources(self, receipt_id):
        self.uow.require_write()
        row = self.get(receipt_id)
        plan, claims = stored_plan(row), self.uow.repository("resource_claims")
        if row["state"] == "applied":
            return row
        for change in plan.changes:
            key = self.resource_key(plan, change.resource)
            claim = claims.get(key)
            if claim is None:
                claims.insert({**key, "apply_id": receipt_id})
            elif claim["apply_id"] != receipt_id:
                raise DomainError("busy", "Resource has an unfinished application", retryable=True)
            self._tell("applying", change.resource)
        return row if row["state"] == "applying" else self._update(row, state="applying", error_json=None)

    def record_progress(self, receipt_id, key, value):
        row = self.get(receipt_id)
        return self._update(row, progress_json={**row["progress_json"], key: plain(value)})

    def fail(self, receipt_id, error: DomainError):
        row, conflicted = self.get(receipt_id), error.code == "revision_conflict"
        if conflicted:
            for change in stored_plan(row).changes:
                self._tell("conflicted", change.resource)
        return self._update(row, state="conflicted" if conflicted else "failed", error_json=error.to_dict())

    def finish(self, receipt_id, result):
        """Call in the transaction that writes the records."""
        row = self.get(receipt_id)
        if row["state"] == "applied":
            return row
        plan = stored_plan(row)
        for change in plan.changes:
            if change.kind != "file":
                continue
            progress = row["progress_json"].get(self.progress_key(change.resource), {})
            if not progress.get("verified") or progress.get("after_hash") != change.values["after_hash"]:
                raise DomainError("apply_incomplete", "Cannot finalize unverified file effects")
            if change.action == DIRECTORY_ACTION and not (progress.get("phase") == "published" and progress.get("identity")):
                raise DomainError("apply_incomplete", "Cannot finalize a directory without its recorded identity proof")
        self.assembly.receipt_history.capture_receipt(self.uow, row, plan)
        row = self._update(row, state="applied", result_json=plain(result), error_json=None)
        self._drop_claims(row, plan, "applied")
        return row

    def release_unapplied(self, receipt_id, error: DomainError, *, verified_before):
        """``verified_before`` proves that nothing was applied: the hash found now of every file, by progress key."""
        row = self.get(receipt_id)
        if row["state"] == "applied":
            raise DomainError("apply_incomplete", "Applied effects cannot be abandoned")
        plan = stored_plan(row)
        if verified_before != {self.progress_key(change.resource): change.values["before_hash"]
                               for change in plan.changes if change.kind == "file"}:
            raise DomainError("apply_incomplete", "Every file must be verified unchanged before releasing claims")
        row = self.fail(receipt_id, error)
        self._drop_claims(row, plan, "released")
        return self.get(receipt_id)

    def give_up(self, receipt_id):
        """Ends a half-done change for good; its files stay as they are and may differ from their records."""
        row = self.get(receipt_id)
        if row["state"] not in ("failed", "conflicted"):
            raise DomainError("apply_incomplete", "Only a failed change can be given up")
        plan, error = stored_plan(row), row["error_json"] or {}
        details = {**(error.get("details") or {}), "outcome": "not done"}
        row = self._update(row, error_json={**error, "retryable": False, "details": details})
        self._drop_claims(row, plan, "released")
        return row
