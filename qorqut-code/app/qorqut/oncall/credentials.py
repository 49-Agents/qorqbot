"""The On-call session's bearer credential: issue for one session, revoke.

It is an ordinary row in ``credentials``, shaped like an Expert session's (``expert_agents/credentials.py``): the installation
owner's principal, ``metadata_json`` with its own purpose and the session it belongs to. Only the hash is stored.
``transport/auth.oncall_session`` is the one reader, for ``/mcp/oncall`` alone. Stop and a service start revoke it; nothing
keeps an On-call credential across sessions, and nothing resolves it anywhere else.
"""

from __future__ import annotations

import hashlib
import json
import secrets

from qorqut.expert_agents.credentials import _installation_owner
from qorqut_operations.contracts import DomainError, new_id, utc_now

PURPOSE = "oncall_session"
METADATA_VERSION = 1


def credential_binding(metadata_json):
    """The session a stored credential belongs to, or None for every other credential row."""
    metadata = metadata_json if isinstance(metadata_json, dict) else None
    if metadata is None:
        try:
            metadata = json.loads(metadata_json or "{}")
        except (ValueError, TypeError):
            return None
    if (not isinstance(metadata, dict) or metadata.get("purpose") != PURPOSE
            or metadata.get("version") != METADATA_VERSION
            or not isinstance(metadata.get("session_id"), str) or not metadata["session_id"]):
        return None
    return metadata


def issue(database, session_id):
    """A new bearer for ``session_id``, returned once, revoking every earlier On-call one: only one session is ever active."""
    from qorqut_operations.application.engine import Application

    if not isinstance(session_id, str) or not session_id or len(session_id) > 200:
        raise DomainError("validation_error", "A session id is required")
    token = secrets.token_urlsafe(48)
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        owner_id = _installation_owner(uow)
        _revoke_rows(uow)
        uow.repository("credentials").insert({
            "id": new_id(), "principal_id": owner_id,
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "metadata_json": {"purpose": PURPOSE, "version": METADATA_VERSION, "session_id": session_id}})
    return token


def revoke(database):
    """Revoke every unrevoked On-call bearer; nothing else changes. With none to revoke nothing is written, so a service
    start of an installation that never used On-call writes nothing for it."""
    from qorqut_operations.application.engine import Application

    with database.read() as uow:
        if not _live(uow):
            return
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        _revoke_rows(uow)


def _revoke_rows(uow):
    for row in _live(uow):
        uow.repository("credentials").update(row["id"], {"revoked_at": utc_now()}, expected_revision=row["revision"])


def _live(uow):
    return [row for row in uow.connection.execute(
        "SELECT id, metadata_json, revision FROM credentials WHERE revoked_at IS NULL").fetchall()
        if credential_binding(row["metadata_json"]) is not None]
