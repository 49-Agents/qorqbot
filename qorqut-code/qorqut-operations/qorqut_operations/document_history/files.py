from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json

from qorqut_operations.contracts import DomainError, plain, utc_now
from .text import EXTERNAL_AUTHOR, append_event, latest, namespace, save_text

# Their bytes are no text, or an original that never changes.
UNTRACKED_KINDS = frozenset({"asset", "data_upload", "email_message"})

# Notes a person writes in the dashboard, which saves the open page about a second after each pause in typing. The file takes
# every save. The history takes the first save of a stretch of writing, and the text that stretch ended with when the next change
# is recorded; the saves in between add no version, so a page does not gain one for every pause.
WRITTEN_KINDS = frozenset({"global_note", "project_note", "journal", "project_owned_note"})
WRITING_STRETCH = timedelta(minutes=10)
# One save that takes away more characters than this records the text before it at once, whatever the stretch.
WRITING_LOSS = 200


def registered_text(plan, row, before_hash):
    """Whether the note's text before this plan is the text the service itself had registered, not one changed outside it."""
    if row["kind"] not in WRITTEN_KINDS or not before_hash:
        return False
    for item in plain(plan.preview).get("changes", ()):
        resource = item.get("resource", {})
        if item.get("kind") == "structured" and (resource.get("resource_type"), resource.get("resource_id")) == ("documents", row["id"]):
            held = next((field["before"] for field in item["fields"] if field["path"] == "content_hash"), None)
            return bool(held) and held.removeprefix("sha256:") == before_hash.removeprefix("sha256:")
    return False


def continues_writing(plan, newest, before, text):
    """Whether this save belongs to the stretch of writing the newest version began: the same person's edit, within
    ``WRITING_STRETCH`` of that version, that loses no passage. ``before`` is the registered text before it, or None."""
    return (plan.operation_name == "notes_update" and plan.proposer_agent_id is None and newest is not None
            and before is not None and newest.author_id == plan.principal_id and len(before) - len(text) <= WRITING_LOSS
            and datetime.now(timezone.utc) - datetime.fromisoformat(newest.created_at) < WRITING_STRETCH)


def _holds(data, digest):
    return hashlib.sha256(data).hexdigest() == digest.removeprefix("sha256:")


def file_effects(plan):
    """By document id: the ``(bytes, hash before)`` that the plan writes, and the hash before of what it deletes."""
    writes, deleted = {}, {}
    for change in plan.changes:
        if (change.kind, change.resource.resource_type) == ("file", "managed_document_files"):
            document_id, content = json.loads(change.resource.resource_id)["document_id"], change.values.get("content_b64")
            if change.action == "delete":
                deleted[document_id] = change.values["before_hash"]
            elif content is not None:
                writes[document_id] = base64.b64decode(content, validate=True), change.values["before_hash"]
    return writes, deleted


def _text_before(previews, document_id, digest):
    """The earlier text as the preview of the plan has it, if that is exactly what the hash proves."""
    for item in previews if digest else ():
        named = item["resource"]
        if ((item.get("kind"), named["resource_type"], named["resource_id"]) == ("text", "documents", document_id)
                and _holds(item["before"].encode(), digest)):
            return item["before"]
    return None


class DocumentReceiptHistory:
    """``byte_capture`` maps a document kind to ``callback(connection, row, text, receipt_id)``, which records that kind itself and
    returns the version."""

    def __init__(self, *, byte_capture):
        self.byte_capture = dict(byte_capture)
        if not all(isinstance(kind, str) and callable(capture) for kind, capture in self.byte_capture.items()):
            raise TypeError("A byte-capture callback is registered per document kind and must be callable")

    def capture_receipt(self, uow, receipt, plan):
        connection, (writes, deleted), pending = uow.connection, file_effects(plan), getattr(uow, "history_events", {})
        previews = plain(plan.preview).get("changes", ()) if writes else ()
        for document_id, (data, before_hash) in writes.items():
            event = pending.pop(document_id, None)
            row = connection.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if row is None or row["kind"] in UNTRACKED_KINDS:
                continue
            if not _holds(data, row["content_hash"]):
                raise DomainError("apply_incomplete", "Committed document does not match its verified file effect")
            try:
                text = data.decode()
            except UnicodeDecodeError:
                continue
            if capture := self.byte_capture.get(row["kind"]):
                version = capture(connection, row, text, receipt["id"])
            else:
                place = connection, namespace(row["project_id"]), document_id
                before_hash = before_hash or deleted.get(document_id)
                before, newest = _text_before(previews, document_id, before_hash), latest(*place)
                registered = registered_text(plan, row, before_hash)
                if registered and continues_writing(plan, newest, before, text):
                    version = newest
                else:
                    reason = f"{plan.operation_name}; documents revision {row['revision']}; receipt {receipt['id']}"
                    if before is None and before_hash and newest is None:
                        reason += "; earlier content was not recorded, history starts here"
                    # Text the history has not seen: the end of the newest version's stretch of writing, or a change made outside.
                    drift = ((newest.author_id, "The text this stretch of writing ended with") if registered and newest is not None
                             else (EXTERNAL_AUTHOR, "Observed external content accepted by the next edit; author unknown"))
                    version = save_text(*place, text, plan.principal_id, reason, before=before, drift_author=drift[0],
                                        drift_reason=drift[1])
            if event is not None:
                event["data"] |= {"history_version": version.version, "receipt_id": receipt["id"], "signoff_id": receipt["signoff_id"]}
                append_event(connection, **event)
        # The rest are documents of which only the record changed.
        while pending:
            append_event(connection, **pending.pop(next(iter(pending))))


def seed_document(connection, row, data, *, author, operation):
    """Version 1 and the creation event of a document that was not made through the document store."""
    if row["kind"] in UNTRACKED_KINDS:
        return None
    if not _holds(data, row["content_hash"]):
        raise DomainError("document_conflict", "Seeded document bytes do not match the registered hash")
    version = save_text(connection, namespace(row["project_id"]), row["id"], data.decode(), author,
                        f"{operation}; documents revision {row['revision']}; created")
    if event := document_event(None, row, actor_id=author, operation=operation):
        event["data"]["history_version"] = version.version
        append_event(connection, **event)
    return version


def document_event(before, after, *, actor_id, operation, plan=None):
    """The arguments of ``append_event`` for a change of a ``documents`` row, or None when there is nothing to tell."""
    row = after or before
    if row["kind"] in UNTRACKED_KINDS or not row.get("project_id") or before and after and before["revision"] == after["revision"]:
        return None
    if before is None:
        verb = "created"
    elif after is None:
        verb = "deleted"
    elif bool(before.get("archived")) != bool(after.get("archived")):
        verb = "archived" if after.get("archived") else "unarchived"
    else:
        verb = "updated" if before["path"] == after["path"] else "moved"
    data = {"document_id": row["id"], "document_kind": row["kind"], "revision": row["revision"], "operation": operation}
    if before is not None and after is not None:
        data["content_changed"] = before["content_hash"] != after["content_hash"]
    if plan is not None:
        data |= {"initiated_by_principal_id": plan.initiated_by_principal_id, "proposer_agent_id": plan.proposer_agent_id}
    return {"project_id": row["project_id"], "event_id": f"document:{row['id']}:r{row['revision']}:{verb}", "kind": f"document.{verb}",
            "actor_id": actor_id, "summary": f"Document {verb}", "subject_type": "document", "subject_id": row["id"],
            "occurred_at": row["updated_at"] if after else utc_now(), "data": data}
