from ._message_shape import attachment_view
from .fastmail import ProviderError
from .models import page

ATTACHMENT_PAGE_BYTES = 5 * 1024 * 1024
PROJECT_MAX_RESULTS = 100
DRAFTS_MAX_RESULTS = 50
MAX_OWNED_IDS = 500
FILTERS = {"q", "from", "to", "subject", "has_keyword", "before", "after"}


def parse_owned_ids(value):
    ids = [item for item in (value or "").split(",") if item]
    if len(ids) > MAX_OWNED_IDS or any(len(item) > 255 for item in ids):
        raise ValueError("Invalid owned message ids")
    return list(dict.fromkeys(ids))


class ProjectMailService:
    """Reads limited to the mailbox's folder. owned_ids are message ids the trusted caller attributes to the project:
    they open a message in a shared folder, never one in the folder of another project or in a private one."""

    def __init__(self, settings, provider):
        self.settings, self.provider = settings, provider

    def _foreign_folders(self, mailbox):
        private = self.settings.history.private_folder_ids if self.settings.history else ()
        return {box.folder_id for box in self.settings.mailboxes if box.ref != mailbox.ref}.union(private)

    def _owned(self, mailbox, raw, owned_ids):
        if self.provider.owner(raw) == mailbox:
            return True
        folders = raw.get("mailboxIds") or {}
        return raw.get("id") in owned_ids and not any(map(folders.get, self._foreign_folders(mailbox)))

    def _scoped_metadata(self, mailbox, identity, owned_ids=()):
        outside = ProviderError("message_outside_project", status=404)
        if not isinstance(identity, str) or not identity:
            raise outside
        try:
            raw = self.provider.account_raw(identity, metadata=True)
        except ProviderError as exc:
            # The same answer as for a foreign message: it does not tell whether the id exists.
            raise (outside if exc.status == 404 else exc)
        if not self._owned(mailbox, raw, owned_ids):
            raise outside
        return raw

    def _list(self, mailbox, params, query, maximum, default):
        limit, position = page(params, maximum, default)
        owned_ids = set(parse_owned_ids(params.get("owned_ids", "")))
        folder = params.get("folder_id") or mailbox.folder_id
        if folder in self._foreign_folders(mailbox):
            raise ProviderError("folder_outside_project", status=404)
        if folder != mailbox.folder_id and not owned_ids:
            raise ValueError("Shared folder views require owned message ids")
        result = self.provider.account_search({**query, "in_mailbox": folder}, limit=limit, position=position)
        ids = [value for value in result.get("ids", []) if isinstance(value, str)]
        listed = self.provider.get_raw(ids, metadata=True).get("list", []) if ids else []
        visible = {item.get("id") for item in listed if isinstance(item, dict) and self._owned(mailbox, item, owned_ids)}
        # The total of a shared folder would count foreign mail.
        return owned_ids, [identity for identity in ids if identity in visible], {"position": result["position"],
            "has_more": result["position"] + len(ids) < result["total"],
            "total": result["total"] if folder == mailbox.folder_id else None,
            "query_state": result.get("query_state"), "folder_id": folder}

    def search(self, mailbox, params):
        if set(params) - FILTERS - {"limit", "position", "folder_id", "owned_ids"}:
            raise ValueError("Unsupported search parameter")
        query = {key: value for key, value in params.items() if key in FILTERS and value not in {None, ""}}
        _, visible, place = self._list(mailbox, params, query, PROJECT_MAX_RESULTS, 50)
        return {"ids": visible, **place}

    def drafts(self, mailbox, params):
        if set(params) - {"limit", "position", "folder_id", "owned_ids"}:
            raise ValueError("Unsupported draft listing parameter")
        query = {"in_mailbox": None, "has_keyword": "$draft"}  # _list fills in the folder.
        owned_ids, visible, place = self._list(mailbox, params, query, DRAFTS_MAX_RESULTS, 20)
        bodies = self.provider.get_raw(visible).get("list", []) if visible else []
        # Checked again: a message can move between the two reads.
        return {"drafts": [self.provider.normalize(item) for item in bodies
            if isinstance(item, dict) and self._owned(mailbox, item, owned_ids)], **place}

    def attachments(self, mailbox, identity, owned_ids=()):
        raw = self._scoped_metadata(mailbox, identity, owned_ids)
        return [attachment_view(part) for part in raw.get("attachments") or []]

    def attachment(self, mailbox, identity, attachment_id, owned_ids=()):
        if not any(item["id"] == attachment_id for item in self.attachments(mailbox, identity, owned_ids)):
            raise ProviderError("attachment_outside_project", status=404)
        return self.provider.download_blob(attachment_id)
