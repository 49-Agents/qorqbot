"""Expert-session credentials: one revocable bearer per session, on the installation owner's principal.

The row is the existing ``credentials`` record, marked by its trusted ``metadata_json`` with the session and
class it belongs to. Nothing is written to a Project and no schema changes: a bearer is resolved to the
installation owner, and the session binding is read from the credential alone.
"""

import hashlib
import json
import secrets

from qorqut_operations.contracts import DomainError, new_id, utc_now

PURPOSE = "expert_session"
METADATA_VERSION = 1


def credential_binding(metadata_json):
    """Return the trusted session/class binding, or None for every other credential row."""
    metadata = metadata_json if isinstance(metadata_json, dict) else None
    if metadata is None:
        try:
            metadata = json.loads(metadata_json or "{}")
        except (ValueError, TypeError):
            return None
    if (not isinstance(metadata, dict) or metadata.get("purpose") != PURPOSE
            or metadata.get("version") != METADATA_VERSION
            or not isinstance(metadata.get("session_id"), str) or not metadata["session_id"]
            or not isinstance(metadata.get("class_id"), str) or not metadata["class_id"]):
        return None
    return metadata


def issue(database, session_id, class_id):
    """Issue one new bearer for a session and revoke the session's earlier one; the token is returned once."""
    from qorqut_operations.application.engine import Application

    _require_identifiers(session_id, class_id)
    token = secrets.token_urlsafe(48)
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        owner_id = _installation_owner(uow)
        _revoke_rows(uow, owner_id, session_id)
        uow.repository("credentials").insert({
            "id": new_id(), "principal_id": owner_id,
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "metadata_json": {"purpose": PURPOSE, "version": METADATA_VERSION,
                              "session_id": session_id, "class_id": class_id}})
    return token


def revoke(database, session_id):
    """Revoke every unrevoked bearer of one session; nothing else changes."""
    from qorqut_operations.application.engine import Application

    if not isinstance(session_id, str) or not session_id:
        raise DomainError("validation_error", "A session id is required")
    with database.transaction() as uow:
        Application.ensure_writes_open(uow)
        _revoke_rows(uow, _installation_owner(uow), session_id)


def _require_identifiers(session_id, class_id):
    for value in (session_id, class_id):
        if not isinstance(value, str) or not value or len(value) > 200:
            raise DomainError("validation_error", "A session id and a class id are required")


def _installation_owner(uow):
    installation = uow.repository("installation").get("service")
    owner_id = installation["owner_principal_id"] if installation else None
    owner = uow.repository("principals").get(owner_id) if owner_id else None
    if owner is None or owner["kind"] != "human" or not owner["active"]:
        raise DomainError("unauthenticated", "An active installation owner must be registered")
    return owner_id


def _revoke_rows(uow, owner_id, session_id):
    for row in uow.connection.execute(
            "SELECT id, metadata_json, revision FROM credentials WHERE principal_id=? AND revoked_at IS NULL",
            (owner_id,)).fetchall():
        binding = credential_binding(row["metadata_json"])
        if binding is not None and binding["session_id"] == session_id:
            uow.repository("credentials").update(row["id"], {"revoked_at": utc_now()},
                                                 expected_revision=row["revision"])