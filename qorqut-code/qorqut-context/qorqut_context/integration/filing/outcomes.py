from __future__ import annotations

import json
from uuid import UUID, uuid5

from qorqut_operations.contracts import canonical_hash, utc_now
from qorqut_operations.storage.repositories import decode_row

from ..queue.queue import TERMINAL_STATES, decode, insert, require
from . import envelope
from .sources import require_driver

RECEIPT_NAMESPACE = UUID("5c5c1f4e-6d0b-4a53-9c7a-2f0f3a1e9b10")
CONFLICT = "completion_conflict"


def find_filing(uow, column, value):
    return uow.connection.execute(
        "SELECT f.*, v.source_kind, v.source_id, v.source_revision, v.operation, v.source_path, v.source_digest FROM "
        f"context_filings f JOIN context_source_versions v ON v.id = f.source_version_id WHERE f.{column}=?",
        (value,)).fetchone()


def find_receipt(uow, column, value):
    return decode_row(uow.connection.execute(f"SELECT * FROM context_completions WHERE {column}=?", (value,)).fetchone())


def dumps(value):
    """The byte form of the JSON that completions store, which is not the queue's canonical one."""
    return json.dumps(value, sort_keys=True)


def discard_reason(saved, fallback):
    saved = saved or {}
    return str(saved.get("reason") or (saved.get("request_evidence") or {}).get("reason") or saved.get(fallback)
               or "discarded")


class FilingOutcomes:
    def record(self, uow, input_row) -> dict | None:
        uow.require_write()
        state, event_id = input_row["state"], input_row["context_event_id"]
        require(state in TERMINAL_STATES, "Only a final Context input has a terminal outcome", "invalid_transition")
        bound = find_filing(uow, "input_id", input_row["id"])
        if bound is None:
            return None
        payload, saved = json.loads(input_row["payload_json"]), decode(input_row["result_json"])
        require((payload.get("path"), input_row["operation"], input_row["project_id"])
                == (bound["source_path"], bound["operation"], bound["project_id"]),
                "The input no longer matches its accepted source version", CONFLICT)
        require(bound["operation"] == "remove"
                or envelope.fingerprint(payload.get("content") or "") == bound["source_digest"],
                "The input's frozen source differs from its accepted source version", CONFLICT)
        commit = reason = None
        if state == "published":
            commit = isinstance(saved, dict) and saved.get("published_commit")
            require(commit and event_id, "A published input needs its verified event and commit", CONFLICT)
        else:
            require(isinstance(saved, dict), "A discarded input needs its recorded discard reason", CONFLICT)
            reason = saved
        facts = {"filing_id": bound["id"], "job_id": bound["job_id"], "input_id": input_row["id"],
                 "source_version_id": bound["source_version_id"], "outcome": state, "context_event_id": event_id,
                 "published_commit": commit}
        digest = canonical_hash({**facts, "source_digest": bound["source_digest"], "reason": reason})
        existing = find_receipt(uow, "filing_id", bound["id"])
        if existing is None:
            insert(uow, "context_completions", id=str(uuid5(RECEIPT_NAMESPACE, "context-completion:" + bound["id"])),
                   project_id=bound["project_id"], **facts, outcome_digest=digest,
                   reason_json=None if reason is None else dumps(reason), created_at=utc_now())
            return find_receipt(uow, "filing_id", bound["id"])
        require(existing["outcome_digest"] == digest, "A different terminal outcome was already recorded for this filing",
                CONFLICT)
        return existing


def record_missing(uow, *, driver_id: str) -> list[dict]:
    require_driver(uow, driver_id)
    return [FilingOutcomes().record(uow, row) for row in uow.connection.execute(
        "SELECT i.* FROM context_inputs i JOIN context_filings f ON f.input_id = i.id "
        "LEFT JOIN context_completions c ON c.input_id = i.id "
        "WHERE i.state IN ('published','discarded') AND c.id IS NULL ORDER BY i.sequence").fetchall()]
