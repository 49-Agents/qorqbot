"""Public ids for the receipts of ``proof`` operations. The target of such an id is the JSON array of the four fields of the
idempotency key, or for a file change or an applied Signoff the id in ``apply_receipts``."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from qorqut_operations.contracts import canonical_bytes
from . import public_ids

KIND = "receipt"
TARGET_CHARACTERS = 300  # what the registry stores at most
COMPLETE = ("applied", "succeeded")


@dataclass(frozen=True)
class ResolvedReceipt:
    operation_name: str
    principal_id: str
    project_id: str | None  # None: Global
    saved_at: str
    complete: bool
    state: str  # of the job once the write started one, and "unknown" when nothing tells it any more
    data: object = None
    signoff_id: str | None = None


def _digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def direct_target(principal_id, namespace, operation_name, idempotency_key) -> str:
    fields = [principal_id, namespace, operation_name]
    target = canonical_bytes([*fields, idempotency_key]).decode()
    if len(target) > TARGET_CHARACTERS:
        target = canonical_bytes([*fields, {"sha256": _digest(idempotency_key)}]).decode()
    return target


def is_proof(registry, operation_name) -> bool:
    return registry.known(operation_name) and registry.metadata(operation_name).proof


def register_receipt_id(connection, registry, operation_name, result, target) -> None:
    """Belongs in the transaction that saves the receipt."""
    if result.status == "ok" and is_proof(registry, operation_name):
        public_ids.public_id(connection, KIND, target)


def shown_receipt_id(connection, registry, target) -> str | None:
    """None until the change is complete, and with it any job that it started."""
    name = public_ids.name_of(connection, KIND, target)
    found = name and _receipt(connection, registry, target)
    return name if found and found.complete else None


def resolve_receipt_id(connection, registry, receipt_id) -> ResolvedReceipt | None:
    if not public_ids.is_public(receipt_id):
        return None
    found = connection.execute("SELECT target FROM public_ids WHERE id=? COLLATE NOCASE AND kind=?", (receipt_id, KIND)).fetchone()
    return found and _receipt(connection, registry, found[0])


def signoff_complete(connection, signoff_id) -> bool:
    row = connection.execute("SELECT state, apply_result_json FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
    return row is not None and _outcome(connection, *row, signoff_id)[0] in COMPLETE


def _direct_receipt(connection, *fields, key):
    statement = ("SELECT principal_id, target_namespace, operation_name, 'applied' AS state, result_json, created_at AS saved_at, "
                 "NULL AS signoff_id, idempotency_key FROM idempotency_receipts "
                 "WHERE principal_id=? AND target_namespace=? AND operation_name=?")
    if isinstance(key, str):
        return connection.execute(statement + " AND idempotency_key=?", (*fields, key)).fetchone()
    return next((row for row in connection.execute(statement, fields) if _digest(row["idempotency_key"]) == key["sha256"]), None)


def _receipt(connection, registry, target):
    if target.startswith("["):
        *fields, key = json.loads(target)
        row = _direct_receipt(connection, *fields, key=key)
    else:
        row = connection.execute("SELECT principal_id, target_namespace, operation_name, state, result_json, updated_at AS saved_at, "
                                 "signoff_id FROM apply_receipts WHERE id=?", (target,)).fetchone()
    if row is None or not is_proof(registry, row["operation_name"]):
        return None
    state, data = _outcome(connection, row["state"], row["result_json"], row["signoff_id"])
    scope, _, project_id = row["target_namespace"].partition(":")
    return ResolvedReceipt(row["operation_name"], row["principal_id"], project_id if scope == "project" else None, row["saved_at"],
                           state in COMPLETE, state, data, row["signoff_id"])


def _outcome(connection, state, result, signoff_id):
    data = json.loads(result).get("data") if result else None
    job_id = data.get("job_id") if isinstance(data, dict) else None
    if state != "applied" or job_id is None:
        return state, data
    if job := connection.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone():
        return job[0], data
    # The record of the job is gone, but the Signoff keeps what it was told.
    row = connection.execute("SELECT execution_json FROM signoffs WHERE id=?", (signoff_id,)).fetchone()
    execution = json.loads(row[0]) if row else {}
    told = execution.get("state", "unknown") if execution.get("job_id") == job_id else "unknown"
    return {"completed": "succeeded", "canceled": "cancelled"}.get(told, told), data
