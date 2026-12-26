import hashlib
import secrets

from qorqut_operations.contracts import DomainError, new_id, utc_now

from .common import invalid, parsed, words

MARK = {"purpose": "expert_session", "version": 1}


def credential_binding(metadata_json):
    """The trusted ``metadata_json`` of an expert session's credential; None for every other credential row."""
    found = metadata_json if isinstance(metadata_json, dict) else parsed(metadata_json)
    ours = MARK.items() <= found.items() and words(found.get("session_id")) and words(found.get("class_id"))
    return found if ours else None


def issue(database, session_id, class_id):
    """Replaces the session's earlier bearer; the token is returned once and only its hash is stored."""
    if not all(words(value) and len(value) <= 200 for value in (session_id, class_id)):
        raise invalid("A session id and a class id are required")
    token = secrets.token_urlsafe(48)
    with database.transaction() as uow:
        owner = _revoke(uow, session_id)
        uow.repository("credentials").insert({
            "id": new_id(), "principal_id": owner, "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "metadata_json": {**MARK, "session_id": session_id, "class_id": class_id}})
    return token


def _installation_owner(uow):
    installation = uow.repository("installation").get("service")
    owner_id = installation and installation["owner_principal_id"]
    owner = uow.repository("principals").get(owner_id) if owner_id else None
    if owner is None or owner["kind"] != "human" or not owner["active"]:
        raise DomainError("unauthenticated", "An active installation owner must be registered")
    return owner_id


def _revoke(uow, session_id):
    from qorqut_operations.application.engine import Application

    Application.ensure_writes_open(uow)
    owner = _installation_owner(uow)
    rows = uow.connection.execute(
        "SELECT id, metadata_json, revision FROM credentials WHERE principal_id=? AND revoked_at IS NULL", (owner,))
    for row in rows.fetchall():
        if (credential_binding(row["metadata_json"]) or {}).get("session_id") == session_id:
            uow.repository("credentials").update(row["id"], {"revoked_at": utc_now()}, expected_revision=row["revision"])
    return owner
