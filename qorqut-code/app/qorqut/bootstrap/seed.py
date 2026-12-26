from __future__ import annotations

from qorqut.catalog.packages import content_hash
from qorqut_agentic.behavior.sources import seed_bytes
from qorqut_operations.contracts import DomainError, new_id
from qorqut_operations.document_history.files import seed_document
from qorqut_operations.storage.files import FileApplier
from qorqut_operations.storage.receipts import ApplyReceipts

from .preparation import _write_file

INSTRUCTIONS = "files/instructions"  # under operations/
# (bootstrap key, path under INSTRUCTIONS and under the packaged instructions)
INSTRUCTION_SEEDS = (("foundation", "agent-foundation.md"), ("ecosystem-agent", "operating/ecosystem-agent.md"),
                     ("ecosystem", "ecosystem.md"))


def instruction_seed(relative: str) -> bytes:
    return seed_bytes("host", "app/qorqut/bootstrap/instructions/" + relative)


def register_context_sources(database, paths):
    """Register the shared instructions once; a registered document is never rewritten or recreated from the seed."""
    result = []
    for key, relative in INSTRUCTION_SEEDS:
        name = f"{INSTRUCTIONS}/{relative}"
        path = paths.operations / name
        with database.transaction() as uow:
            repository = uow.repository("documents", project_id=None)
            existing = repository.list(filters={"namespace": "global", "path": name}, limit=1)
            if not path.exists():
                if existing:
                    raise DomainError("document_conflict", "Registered context file is missing and requires explicit "
                                      "reconciliation before seeding")
                _write_file(path, instruction_seed(relative))
            body = path.read_bytes()
            digest = content_hash(body)
            if existing:
                row = existing[0]
                if (row["content_hash"].removeprefix("sha256:") != digest.removeprefix("sha256:")
                        or row["metadata_json"].get("bootstrap_key") != key):
                    raise DomainError("document_conflict",
                                      "Registered context requires explicit reconciliation before seeding")
            else:
                row = repository.insert({"id": new_id(), "namespace": "global", "path": name,
                                         "kind": "shared_instruction", "content_hash": digest,
                                         "metadata_json": {"bootstrap_key": key, "authored": True}})
                seed_document(uow.connection, row, body, author="system:register_context_sources",
                              operation="register_context_sources")
            result.append(row)
    return result


def apply_initial_plan(database, ctx, plan, operations, file_resolver, locks):
    """Trusted one-time seed application through the durable file protocol."""
    with database.transaction() as uow:
        receipt = ApplyReceipts(uow).create(plan)
    FileApplier(database, file_resolver, locks=locks).apply(receipt["id"])
    with database.transaction() as uow:
        result = operations.apply(ctx, plan, uow)
        ApplyReceipts(uow).finish(receipt["id"], result)
    return result
