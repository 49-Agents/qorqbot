import json
import re
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from .fastmail import ProviderError
from .models import MAX_ATTACHMENT_BYTES, Attachment, Email, Name120, Strict, addresses, digest_of, header, page
from .store import Store

ACCOUNT_ID = r"^[A-Za-z0-9_-]{1,255}$"
MAX_BODY_BYTES = 128 * 1024
ACTIONS = ("message_update", "message_delete", "folder_create", "folder_update", "folder_delete", "create_draft",
    "update_draft", "send")
Text255 = Annotated[str, Field(min_length=1, max_length=255)]


class AccountAction(Strict):
    request_id: Name120
    account_id: str = Field(pattern=ACCOUNT_ID)
    action: Literal["message_update", "message_delete", "folder_create", "folder_update", "folder_delete",
        "create_draft", "update_draft", "send", "vacation_set", "masked_email_set"]
    message_id: Text255 | None = None
    folder_id: Text255 | None = None
    destination_folder_id: Text255 | None = None
    move_to_folder_id: Text255 | None = None
    parent_id: Text255 | None = None
    name: Text255 | None = None
    seen: bool | None = None
    flagged: bool | None = None
    answered: bool | None = None
    add_keywords: list[str] = Field(default_factory=list, max_length=20)
    remove_keywords: list[str] = Field(default_factory=list, max_length=20)
    trash: bool | None = None
    restore: bool | None = None
    from_address: Email | None = None
    from_name: str = Field(default="", max_length=160)
    to: list[str] = Field(default_factory=list, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    bcc: list[str] = Field(default_factory=list, max_length=50)
    subject: str | None = Field(default=None, min_length=1, max_length=998)
    body: str | None = Field(default=None, max_length=50_000)
    reply_message_id: Text255 | None = None
    forward_message_id: Text255 | None = None
    identity_id: Text255 | None = None
    expected_state: Text255 | None = None
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    vacation: dict | None = None
    masked_email: dict | None = None

    unique_recipients = field_validator("to", "cc", "bcc")(addresses)
    single_lines = field_validator("from_name", "subject", "name")(lambda value: value if value is None else header(value))

    @field_validator("add_keywords", "remove_keywords")
    @classmethod
    def keywords(cls, values):
        if not all(re.fullmatch(r"[^\r\n/\0]{1,100}", value) for value in values):
            raise ValueError("Invalid keyword")
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def valid_shape(self):
        kind = self.action
        composed = self.from_address and self.to and self.subject and self.body is not None
        changes = self.add_keywords or self.remove_keywords or self.move_to_folder_id or any(
            value is not None for value in (self.trash, self.restore, self.seen, self.flagged, self.answered))
        for refused, message in (
                (kind == "message_update" and not (self.message_id and changes), "message_update requires a message change"),
                (kind == "message_delete" and not self.message_id, "message_delete requires message_id"),
                (kind == "folder_create" and not self.name, "folder_create requires name"),
                (kind == "folder_update" and not (self.folder_id and self.name), "folder_update requires folder_id and name"),
                (kind == "folder_delete" and not self.folder_id, "folder_delete requires folder_id"),
                (kind == "update_draft" and not (self.message_id and self.expected_state),
                    "Draft updates require message_id and expected_state"),
                (kind in {"create_draft", "update_draft"} and not composed,
                    "Draft action requires sender, recipient, subject and body"),
                (kind == "send" and not (composed and self.identity_id), "send requires full compose fields and identity_id"),
                (self.reply_message_id and self.forward_message_id, "An action cannot be both a reply and a forward"),
                (kind == "vacation_set" and self.vacation is None, "vacation_set requires vacation"),
                (kind == "masked_email_set" and self.masked_email is None, "masked_email_set requires masked_email"),
                (kind in {"message_update", "message_delete", "folder_update", "folder_delete"} and not self.expected_state,
                    "Existing resource changes require expected_state"),
                (set(self.add_keywords) & set(self.remove_keywords), "A keyword cannot be both added and removed"),
                (self.trash and self.restore, "Cannot trash and restore in one update"),
                (len((self.body or "").encode()) > MAX_BODY_BYTES, "Message body is too large"),
                (len(self.to + self.cc + self.bcc) > 50, "At most 50 recipients are allowed"),
                (sum(len(item.content()) for item in self.attachments) > MAX_ATTACHMENT_BYTES,
                    "Attachments exceed the combined size limit")):
            if refused:
                raise ValueError(message)
        return self


class AccountMailService:
    def __init__(self, settings, store, provider, *, account_key=None, protected=None):
        """account_key is the id this account is known by, or a callable that reads it without a provider call; without
        one the provider's own id stands in. protected() names the folders that may not be renamed or deleted."""
        self.settings, self.store, self.provider = settings, store, provider
        self.account_key, self.protected = account_key, protected

    def _own_id(self):
        return self.account_key() if callable(self.account_key) else self.account_key

    def _identity(self):
        return self._own_id() or self.provider.account_id

    def _owns(self, row):
        try:
            owner = json.loads(row["payload"]).get("account_id")
        except (TypeError, ValueError, AttributeError):
            owner = None
        return not isinstance(owner, str) or self._own_id() in {None, owner}

    def _protected(self):
        if self.protected is not None:
            return set(self.protected())
        private = self.settings.history.private_folder_ids if self.settings.history else ()
        return {box.folder_id for box in self.settings.mailboxes}.union(private)

    def receipt(self, request_id):
        """None for an operation of another account. A pending send is looked up at the provider, never submitted again."""
        row = self.store.account_operation(request_id)
        if row is None or not self._owns(row):
            return None
        prior, pending = json.loads(row["result"]), {"prepared", "uncertain"}
        lookup = getattr(self.provider, "account_submission", None)
        if row["action"] == "send" and row["state"] in pending and prior.get("draft_id") and lookup:
            try:
                action = AccountAction.model_validate_json(row["payload"])
            except ValueError:
                action = None
            submission = None
            if action and action.account_id == self._identity():
                try:
                    submission = lookup(prior["draft_id"], action=action)
                except ProviderError:
                    pass  # Neither a failed lookup nor a different envelope proves anything about delivery.
            if submission:
                row = self.store.save_account_operation_if_state(request_id, pending, "completed",
                    result={**prior, "submission": submission})
        return Store.account_receipt(row)

    def metadata(self):
        session = self.provider.session()
        catalog = self.folders()
        identities = self.provider.account_identities()
        optional = [action for action, available in (("vacation_set", "vacation_available"),
            ("masked_email_set", "masked_email_available")) if getattr(self.provider, available, bool)()]
        account = session.get("accounts", {}).get(session["accountId"], {})
        return {"account_id": self._own_id() or session["accountId"], "capabilities": sorted(session.get("capabilities", {})),
            "account_capabilities": sorted(account.get("accountCapabilities", {})), "folders": catalog["folders"],
            "folder_state": catalog.get("state"), "identities": identities, "actions": [*ACTIONS, *optional]}

    def folders(self):
        catalog = getattr(self.provider, "account_folder_catalog", None)
        return catalog() if catalog else {"state": None, "folders": self.provider.account_folders()}

    def search(self, params):
        if set(params) - {"q", "from", "to", "correspondent", "subject", "in_mailbox", "has_keyword", "before", "after",
                "limit", "position"}:
            raise ValueError("Unsupported search parameter")
        limit, position = page(params, 100, 50)
        query = {key: value for key, value in params.items() if key not in {"limit", "position"} and value not in {None, ""}}
        return self.provider.account_search(query, limit=limit, position=position)

    def message(self, identity, *, body=True):
        return self.provider.account_message(identity, body=body)

    def attachment(self, identity, attachment_id):
        return self.provider.account_attachment(identity, attachment_id)

    def apply(self, action: AccountAction, *, request_digest=None):
        """Runs an action once per request id; a repeat only reads what became of the first."""
        if action.account_id != self._identity():
            raise ProviderError("account_identity_mismatch", status=409)
        payload = action.model_dump_json(exclude_none=True)
        digest = request_digest or digest_of(payload)
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ProviderError("invalid_account_request_digest", status=400)
        conflict = ProviderError("account_request_conflict", status=409)
        try:
            row, created = self.store.begin_account_operation(action.request_id, digest, action.action, payload)
        except ValueError as exc:
            raise conflict from exc
        if not created:
            if not self._owns(row):
                raise conflict
            return Store.account_receipt(row) if row["state"] != "prepared" else self.receipt(action.request_id)
        try:
            result = self._dispatch(action)
            state = "failed" if isinstance(result, dict) and result.get("partial") else "completed"
        except ProviderError as exc:
            state = "uncertain" if exc.uncertain else "failed"
            result = {**json.loads(self.store.account_operation(action.request_id)["result"]), "error": exc.code,
                **({"provider_status": exc.status} if exc.status else {}),
                **({"provider_error": exc.detail} if exc.detail else {})}
        except (ValueError, KeyError) as exc:
            state, result = "failed", {"error": str(exc)[:120] or "invalid_account_action"}
        return Store.account_receipt(self.store.save_account_operation(action.request_id, state, result=result))

    def _dispatch(self, action):
        provider, pinned = self.provider, {"expected_state": action.expected_state}
        match action.action:
            case "message_update":
                return provider.account_update_message(action.message_id, action, **pinned)
            case "message_delete":
                return provider.account_delete_message(action.message_id, **pinned)
            case "folder_create":
                return provider.account_create_folder(action.name, **({"parent_id": action.parent_id} if action.parent_id else {}))
            case "folder_update":
                return provider.account_rename_folder(action.folder_id, action.name, **pinned, protected=self._protected())
            case "folder_delete":
                return provider.account_delete_folder(action.folder_id, **pinned, protected=self._protected())
            case "create_draft":
                return provider.account_create_draft(action)
            case "update_draft":
                return provider.account_update_draft(action)
            case "vacation_set":
                return provider.account_set_vacation(action.vacation)
            case "masked_email_set":
                return provider.account_set_masked_email(action.masked_email)
            case "send":
                return self._send(action)

    def _send(self, action):
        if self.provider.account_find_draft(action.request_id):
            raise ProviderError("account_draft_request_collision", status=409)
        draft = self.provider.account_create_draft(action)
        draft_id = draft["id"] if "id" in draft else draft.get("draft", {}).get("id")
        if not draft_id:
            raise ProviderError("account_draft_id_missing", uncertain=True)
        # Saved before the submission, so that a crash after it can be resolved by a lookup.
        self.store.save_account_operation(action.request_id, "prepared", result={"draft_id": draft_id})
        return {"draft_id": draft_id, "submission": self.provider.account_send(draft_id, action.identity_id, action=action)}
