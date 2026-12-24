"""The public receipt ID of a write whose result is proof, and what it resolves to.

Only an operation whose catalog entry says ``proof`` gets one: such an operation changes the thing it is about, so its saved
receipt shows that the change was made. The ID is kind ``receipt`` of the public ID registry (``public_ids``), registered in
the transaction that saves the receipt. Its target is the canonical JSON array of the four idempotency key fields for a
direct write, and the ``apply_receipts`` ID for a file change or an applied Signoff (there the Signoff ID).

A write that started a background job (``data.job_id``) is complete only once that job succeeded; until then
``resolve_receipt_id`` says so and no output shows the ID. The registry is passed in: it alone says what is proof."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from qorqut_operations.contracts import canonical_bytes
from . import public_ids

KIND = "receipt"
# The longest target the public ID registry stores (``public_ids.target``).
TARGET_CHARACTERS = 300
COMPLETE = ("applied", "succeeded")


@dataclass(frozen=True)
class ResolvedReceipt:
    """One proof receipt. ``project_id`` is ``None`` for Global. ``state`` is ``applied`` for a write that started no job,
    the job's state for one that did (``unknown`` when nothing records it any more), and the application's own state for a
    file application that is not ``applied``. ``complete`` is true only for ``applied`` and ``succeeded``. ``data`` is what the
    write answered, and ``signoff_id`` the Signoff it was applied through, if any."""

    operation_name: str
    principal_id: str
    project_id: str | None
    saved_at: str
    complete: bool
    state: str
    data: object = None
    signoff_id: str | None = None


def direct_target(principal_id, namespace, operation_name, idempotency_key) -> str:
    """The registry target of a direct write's receipt: the canonical JSON array of the four idempotency key fields. An
    array too long for the registry states the key as ``{"sha256": hex}`` instead, an object a key string never is."""
    def array(key):
        return canonical_bytes([principal_id, namespace, operation_name, key]).decode("utf-8")

    target = array(idempotency_key)
    return target if len(target) <= TARGET_CHARACTERS else array({"sha256": _digest(idempotency_key)})


def _digest(key) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def is_proof(registry, operation_name) -> bool:
    return registry.known(operation_name) and registry.metadata(operation_name).proof


def register_receipt_id(connection, registry, operation_name, result, target) -> None:
    """Name the receipt just saved, in its transaction: only for a proof operation that answered ``ok``."""
    if result.status == "ok" and is_proof(registry, operation_name):
        public_ids.public_id(connection, KIND, target)


def shown_receipt_id(connection, registry, target) -> str | None:
    """The receipt ID an output shows for ``target``: none until the change, and any job it started, is complete."""
    row = connection.execute("SELECT id FROM public_ids WHERE kind=? AND target=?", (KIND, target)).fetchone()
    if row is None:
        return None
    found = _receipt(connection, registry, target)
    return row[0] if found is not None and found.complete else None


def resolve_receipt_id(connection, registry, receipt_id) -> ResolvedReceipt | None:
    """What the public receipt ID ``receipt_id`` stands for, or ``None``: not a receipt ID, its receipt is gone, or its
    operation is not proof. Reads only."""
    if not public_ids.is_public(receipt_id):
        return None
    row = connection.execute("SELECT target FROM public_ids WHERE id=? COLLATE NOCASE AND kind=?",
                             (receipt_id, KIND)).fetchone()
    return None if row is None else _receipt(connection, registry, row[0])


def _receipt(connection, registry, target) -> ResolvedReceipt | None:
    signoff_id = None
    if target.startswith("["):
        principal_id, namespace, operation_name, key = json.loads(target)
        row = _direct_row(connection, principal_id, namespace, operation_name, key)
        if row is None:
            return None
        state, result, saved_at = "applied", row["result_json"], row["created_at"]
    else:
        row = connection.execute(
            "SELECT principal_id, target_namespace, operation_name, state, result_json, updated_at, signoff_id "
            "FROM apply_receipts WHERE id=?", (target,)).fetchone()
        if row is None:
            return None
        principal_id, namespace, operation_name = row["principal_id"], row["target_namespace"], row["operation_name"]
        state, result, saved_at, signoff_id = row["state"], row["result_json"], row["updated_at"], row["signoff_id"]
    if not is_proof(registry, operation_name):
        return None
    state = _outcome_state(connection, state, result, signoff_id)
    project_id = namespace.removeprefix("project:") if namespace.startswith("project:") else None
    return ResolvedReceipt(operation_name, principal_id, project_id, saved_at, state in COMPLETE, state,
                           json.loads(result).get("data") if result else None, signoff_id)


def signoff_complete(connection, signoff_id) -> bool:
    """Whether the Signoff is applied and any background job it started succeeded, whatever its operation is."""
    row = connection.execute("SELECT state, apply_result_json FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
    return row is not None and _outcome_state(connection, row["state"], row["apply_result_json"], signoff_id) in COMPLETE


def _outcome_state(connection, state, result, signoff_id) -> str:
    """The saved state, or the job's once an applied write started one."""
    data = json.loads(result).get("data") if result else None
    job_id = data.get("job_id") if isinstance(data, dict) else None
    return _job_state(connection, job_id, signoff_id) if state == "applied" and job_id is not None else state


def _direct_row(connection, principal_id, namespace, operation_name, key):
    """The saved receipt the key fields of a direct target name; ``key`` is the key or, in the short form, its digest."""
    select = ("SELECT idempotency_key, result_json, created_at FROM idempotency_receipts "
              "WHERE principal_id=? AND target_namespace=? AND operation_name=?")
    if isinstance(key, str):
        return connection.execute(select + " AND idempotency_key=?",
                                  (principal_id, namespace, operation_name, key)).fetchone()
    rows = connection.execute(select, (principal_id, namespace, operation_name))
    return next((row for row in rows if _digest(row["idempotency_key"]) == key["sha256"]), None)


def _job_state(connection, job_id, signoff_id) -> str:
    row = connection.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is not None:
        return row["state"]
    if signoff_id is None:
        return "unknown"
    # The job's record is gone; the Signoff keeps the outcome it was told.
    row = connection.execute("SELECT execution_json FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
    execution = json.loads(row["execution_json"]) if row is not None else {}
    if execution.get("job_id") != job_id:
        return "unknown"
    return {"completed": "succeeded", "canceled": "cancelled"}.get(execution.get("state"), execution.get("state", "unknown"))


__all__ = ["KIND", "ResolvedReceipt", "direct_target", "is_proof", "register_receipt_id", "resolve_receipt_id",
           "shown_receipt_id", "signoff_complete"]
