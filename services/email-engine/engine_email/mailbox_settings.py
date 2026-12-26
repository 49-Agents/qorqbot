import json
from dataclasses import replace

from pydantic import Field

from .models import Mailbox, Name120, Strict, digest_of
from .store import find


class MailboxUpdate(Strict):
    request_id: Name120
    mailbox: Mailbox
    expected_revision: int = Field(ge=0)


def with_mailboxes(settings, *boxes):
    return replace(settings, mailboxes=tuple({box.ref: box for box in (*settings.mailboxes, *boxes)}.values()))


def load_settings(settings, store):
    with store.connect() as db:
        managed = [Mailbox.model_validate_json(row[0]) for row in
            db.execute("SELECT payload FROM managed_mailboxes ORDER BY ref")]

    def binding(box):
        return box.project_id, box.folder_id, box.address, box.purpose, box.sender_ref

    configured = {box.ref: binding(box) for box in settings.mailboxes}
    if any(configured.get(box.ref, binding(box)) != binding(box) for box in managed):
        raise ValueError("Configured mailbox conflicts with its managed ownership binding")
    return with_mailboxes(settings, *managed)


def revisions(store):
    with store.connect() as db:
        return dict(db.execute("SELECT ref,revision FROM managed_mailboxes").fetchall())


def configure(service, request):
    box, store = request.mailbox, service.store
    digest = digest_of(request.model_dump_json())
    with service.send_lock, service.sync_lock:
        with store.connect() as db:
            receipt = find(db, "mailbox_setting_requests", id=request.request_id)
            revision = (find(db, "managed_mailboxes", ref=box.ref) or {"revision": 0})["revision"]
        if receipt:
            if receipt["digest"] != digest:
                raise ValueError("Mailbox request ID was already used for another change")
            service.settings = service.provider.settings = load_settings(service.settings, store)
            return json.loads(receipt["response"])
        if request.expected_revision != revision:
            raise ValueError("Mailbox revision changed; read current settings before retrying")
        if box.archive_only:
            raise ValueError("Archive-only mailboxes are created only by managed outreach routes")
        return register(service, box, revision, receipt=(request.request_id, digest))


def register(service, box, revision, *, receipt=None):
    """Checks one mailbox with the provider and binds it. The caller holds send_lock and sync_lock."""
    updated = with_mailboxes(service.settings, box)
    if sum(item.project_id == box.project_id for item in updated.mailboxes) > 50:
        raise ValueError("At most 50 mailboxes may belong to a project")
    folder = service.provider.folders().get(box.folder_id) or {}
    rights = folder.get("myRights", {})
    if folder.get("role") or not rights.get("mayReadItems") or box.archive_only and not rights.get("mayAddItems"):
        raise ValueError("Mailbox requires a readable dedicated Fastmail folder")
    if not box.archive_only:
        identities = service.provider.call("Identity/get")["list"]
        for address in (box.address, *box.aliases):
            service.provider.identity(box, address, identities=identities)
    response = {"mailbox": box.model_dump(), "revision": revision + 1, "state": "configured"}
    with service.store.write_transaction() as db:
        service.store.bind_mailboxes_in(db, updated.mailboxes)
        db.execute("INSERT OR REPLACE INTO managed_mailboxes VALUES(?,?,?)", (box.ref, box.model_dump_json(), revision + 1))
        # The next sync lists the account anew and finds the mail of this folder; cached messages stay.
        db.execute("UPDATE folders SET cursor=NULL WHERE mailbox='@account'")
        if receipt is not None:
            db.execute("INSERT INTO mailbox_setting_requests VALUES(?,?,?)", (*receipt, json.dumps(response)))
    service.settings = service.provider.settings = updated
    return response
