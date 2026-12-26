from __future__ import annotations

import hashlib
import re

from qorqut_operations.contracts import DomainError

from qorqut.native_archive import CaptureError

from . import store

MAX_SESSION_BYTES = 8 * 1024 * 1024
SESSION_NAME = re.compile(r"^(codex-)?([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\.jsonl$")


def session_name(provider: str, conversation_id: str) -> str:
    return f"{'codex-' if provider == 'codex' else ''}{conversation_id}.jsonl"


def _not_found():
    return DomainError("not_found", "Registered historical session was not found")


class ArchiveTranscripts:
    def __init__(self, runtime, indexer):
        self.runtime, self.indexer = runtime, indexer

    def listing(self, agent_id: str) -> list[dict]:
        """Newest first."""
        with self.runtime.database.read() as uow:
            captures = store.agent_captures(uow.connection, agent_id)
        found = [{**row, "name": session_name(row["provider"], row["conversation_id"])} for row in captures
                 if row["receipt_id"] and row["captured_length"]]
        return sorted(found, key=lambda row: (row["updated_at"], row["conversation_id"]), reverse=True)

    def read(self, agent_id: str, name: str) -> bytes:
        if not isinstance(name, str) or not SESSION_NAME.fullmatch(name):
            raise DomainError("validation_error", "Invalid registered session filename")
        for capture in self.listing(agent_id):
            if capture["name"] == name:
                return self.content(agent_id, capture)
        raise _not_found()

    def content(self, agent_id: str, capture: dict) -> bytes:
        with self.runtime.database.read() as uow:
            profile = store.active_profile(uow.connection, agent_id, self.runtime.paths, any_status=True)
        if profile is None:
            raise _not_found()
        archive = self.indexer.archive(profile)
        try:
            receipt = archive.load_receipt(capture["receipt_id"])
            length = receipt.record_boundary
            if length > MAX_SESSION_BYTES:
                raise DomainError("payload_too_large", "Historical session exceeds the bounded transcript size")
            return archive.read_raw(receipt, offset=0, limit=length).data if length else b""
        except (CaptureError, ValueError) as error:
            raise DomainError("operation_unavailable",
                              f"Historical session archive is unavailable: {getattr(error, 'code', 'invalid')}") from None

    def identity(self, agent: dict, capture: dict) -> dict:
        agent_id, conversation = agent["agent_id"], capture["conversation_id"]
        return {"session_id": conversation, "source_id": f"native-archive/{agent_id}/{capture['provider']}/{conversation}",
                "agent_id": agent_id, "agent_kind": agent["profile_json"].get("role", {}).get("id", "")}

    def source(self, agent: dict, capture: dict, content: bytes) -> dict:
        return {**self.identity(agent, capture), "content": content.decode("utf-8"),
                "transcript_hash": hashlib.sha256(content).hexdigest()}
