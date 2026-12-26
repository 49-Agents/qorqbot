import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.headerregistry import Address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_MESSAGE_BYTES = 25 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_HTTP_BYTES = 30 * 1024 * 1024
LINE_BREAKS = re.compile("[\r\n\0]")


def digest_of(data):
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def compact(value, **options):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), **options)


def address(value):
    if not isinstance(value, str) or not value.isascii() or LINE_BREAKS.search(value):
        raise ValueError("An ASCII email address is required")
    value = value.strip()
    try:
        parsed = Address(addr_spec=value)
        complete = parsed.username and parsed.domain and parsed.addr_spec == value and len(value) <= 254
    except Exception:
        complete = False
    if not complete:
        raise ValueError("Use a complete address without a display name")
    return value.lower()


def optional_address(value):
    return None if value is None else address(value)


def addresses(values):
    return list(dict.fromkeys(map(address, values)))


def header(value):
    if LINE_BREAKS.search(value):
        raise ValueError("Header values cannot contain line breaks")
    return value


def utc(label):
    def convert(value):
        if value is None:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError(label + " requires a timezone")
        return parsed.astimezone(timezone.utc).isoformat()
    return convert


def names(size, label):
    def check(values):
        if not all(re.fullmatch(rf"[A-Za-z0-9_-]{{1,{size}}}", value) for value in values):
            raise ValueError("Invalid " + label)
        return list(dict.fromkeys(values))
    return check


def page(params, maximum, default):
    limit, position = int(params.get("limit", default)), int(params.get("position", 0))
    if not 1 <= limit <= maximum or position < 0:
        raise ValueError("Invalid page")
    return limit, position


def omitted(default=None):
    """A field that dumps leave out while it holds its default, so that older digests stay valid."""
    return Field(default=default, exclude_if=lambda value: value == default)


Email = Annotated[str, AfterValidator(address)]
Name60, Name80, Name100, Name120 = (Annotated[str, Field(pattern=rf"^[A-Za-z0-9_-]{{1,{size}}}$")]
    for size in (60, 80, 100, 120))


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Attachment(Strict):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="application/octet-stream", max_length=150)
    data_base64: str = Field(max_length=28 * 1024 * 1024)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("filename")
    @classmethod
    def plain_name(cls, value):
        if header(value) in {".", ".."} or "/" in value or "\\" in value:
            raise ValueError("Attachment name must not be a path")
        return value

    @field_validator("content_type")
    @classmethod
    def media_type(cls, value):
        if not re.fullmatch(r"[\w!#$&^.+-]+/[\w!#$&^.+-]+", value, re.ASCII):
            raise ValueError("Invalid attachment content type")
        return value.lower()

    def content(self):
        return base64.b64decode(self.data_base64, validate=True)

    @model_validator(mode="after")
    def matching_bytes(self):
        data = self.content()
        if len(data) > MAX_ATTACHMENT_BYTES or digest_of(data) != self.sha256:
            raise ValueError("Attachment size or digest does not match")
        return self


class StopKey(Strict):
    contact_key: str = Field(min_length=1, max_length=320)
    project_id: Name120


class Outgoing(Strict):
    request_id: Name120
    project_id: Name120
    mailbox: Name100
    from_address: Email
    from_name: str = Field(default="", max_length=160)
    sender_ref: Name100 | None = None
    transport: Literal["fastmail", "outlook_web"] | None = omitted()
    reply_to: str | None = None
    expires_at: str | None = None
    category: Literal["conversational", "cold_outreach"] | None = omitted()
    workflow_owner: Name60 | None = omitted()
    stop_key: StopKey | None = omitted()
    to: list[str] = Field(min_length=1, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    bcc: list[str] = Field(default_factory=list, max_length=50)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(min_length=1, max_length=50_000)
    reply_message_id: str | None = Field(default=None, min_length=1, max_length=1000)
    forward_message_id: Annotated[str, Field(min_length=1, max_length=1000)] | None = omitted()
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)

    single_lines = field_validator("from_name", "subject")(header)
    reply_address = field_validator("reply_to")(optional_address)
    expiry = field_validator("expires_at")(utc("Expiry"))
    recipients = field_validator("to", "cc", "bcc")(addresses)

    @model_validator(mode="after")
    def bounded(self):
        if self.reply_message_id and self.forward_message_id:
            raise ValueError("An email cannot be both a reply and a forward")
        if sum(len(item.content()) for item in self.attachments) > MAX_ATTACHMENT_BYTES:
            raise ValueError("Attachments exceed the combined size limit")
        if len(self.envelope_recipients()) > 50:
            raise ValueError("At most 50 total recipients are allowed")
        if self.effective_category() != "cold_outreach":
            if self.stop_key or self.workflow_owner:
                raise ValueError("workflow_owner and stop_key require category cold_outreach")
        elif not self.stop_key or not self.workflow_owner:
            raise ValueError("cold_outreach requires workflow_owner and stop_key")
        elif self.stop_key.project_id != self.project_id:
            raise ValueError("stop_key.project_id must match project_id")
        return self

    def envelope_recipients(self):
        return list(dict.fromkeys(self.to + self.cc + self.bcc))

    def effective_category(self):
        return self.category or "conversational"

    def digest(self):
        # Fields added later count only when set: saved requests keep their digest.
        late = {"sender_ref", "transport", "reply_to", "expires_at", "category", "workflow_owner", "stop_key"}
        data = {key: value for key, value in self.model_dump().items() if value is not None or key not in late}
        return digest_of(compact(data))


class Mailbox(Strict):
    ref: Name100
    folder_id: str = Field(min_length=1, max_length=255)
    address: str | None = None
    project_id: Name120
    aliases: list[str] = Field(default_factory=list, max_length=100)
    purpose: Literal["project_mail", "outreach_archive"] = omitted("project_mail")
    sender_ref: Name100 | None = omitted()

    mailbox_address = field_validator("address")(optional_address)
    alias_addresses = field_validator("aliases")(addresses)

    @model_validator(mode="after")
    def purpose_shape(self):
        if self.archive_only:
            if self.address is not None or self.aliases or self.sender_ref is None:
                raise ValueError("An archive mailbox has no address or aliases and one bound shared sender")
        elif self.address is None or self.sender_ref is not None:
            raise ValueError("A project mailbox requires an address and no bound sender")
        return self

    @property
    def archive_only(self):
        return self.purpose == "outreach_archive"

    def owned_addresses(self):
        return set() if self.address is None else {self.address, *self.aliases}

    def accepts_sender(self, value):
        return value in self.owned_addresses()


class SharedSender(Strict):
    ref: Name100
    address: Email
    from_name: str = Field(default="", max_length=160)
    account_ref: Name100
    transport: Literal["fastmail", "outlook_web"] = "fastmail"
    project_scope: Literal["selected", "all"] = "selected"
    allowed_project_ids: list[str] = Field(default_factory=list, max_length=100)
    default_for_outreach: bool = False
    writing_instructions: str = Field(default="", max_length=10_000)
    required_footer: str = Field(default="", max_length=2000)
    enabled: bool = False
    rolling_limit: int = Field(default=250, ge=1, le=10000)

    single_lines = field_validator("from_name", "required_footer")(header)

    @model_validator(mode="after")
    def valid_scope(self):
        if self.project_scope == "selected" and not self.allowed_project_ids:
            raise ValueError("Selected shared senders require allowed project IDs")
        if self.default_for_outreach and self.project_scope != "all":
            raise ValueError("The outreach default must have all-project scope")
        return self

    def permits_project(self, project_id):
        return self.project_scope == "all" or project_id in self.allowed_project_ids


class IntegrationClient(Strict):
    client_id: Name60
    secret: str = Field(min_length=32, max_length=200)
    workflow_owner: Name60
    allowed_mailboxes: list[str] = Field(default_factory=list, max_length=100)
    project_ids: list[str] = Field(default_factory=list, max_length=200)
    handoff_destinations: list[str] = Field(default_factory=list, max_length=100)
    managed_routes: bool = omitted(False)

    mailbox_refs = field_validator("allowed_mailboxes")(names(100, "mailbox reference"))
    project_id_values = field_validator("project_ids")(names(120, "project ID"))
    handoff_destination_values = field_validator("handoff_destinations")(names(60, "handoff destination owner"))

    @field_validator("secret")
    @classmethod
    def ascii_secret(cls, value):
        if not value.isascii():
            raise ValueError("Integration secret must be ASCII")
        return value

    @model_validator(mode="after")
    def some_scope(self):
        if not self.allowed_mailboxes and not self.managed_routes:
            raise ValueError("An integration client needs static mailboxes or managed routes")
        return self


class IntentCorrelation(Strict):
    workflow_owner: Name60 | None = None
    account_id: str | None = Field(default=None, max_length=200)
    project_id: Name120 | None = None
    campaign_id: str | None = Field(default=None, max_length=200)
    enrollment_id: str | None = Field(default=None, max_length=200)
    step_index: int | None = Field(default=None, ge=0, le=1_000_000)
    manifest_digest: str | None = Field(default=None, max_length=200)
    stop_key: StopKey


class IntentSubmission(Strict):
    intent_id: Name80
    message: dict
    correlation: IntentCorrelation
    category: Literal["cold_outreach"]
    expires_at: str

    expiry = field_validator("expires_at")(utc("Envelope expiry"))


class HandoffRequest(Strict):
    idempotency_key: Name120
    workflow_owner: Name60 | None = None


class HistoryConfig(Strict):
    database: str = Field(min_length=1)
    public_key_file: str = Field(min_length=1)
    start_cursor: str = Field(min_length=1, max_length=2000)
    capture_scope: Literal["scoped", "account"] = "scoped"
    private_folder_ids: list[str] = Field(default_factory=list, max_length=100)


class OutlookWebConfig(Strict):
    cdp_url: str = Field(min_length=1, max_length=2000)
    address: Email
    account_ref: Name100
    start_at: str
    timeout_seconds: int = Field(default=60, ge=1, le=120)

    explicit_cutover = field_validator("start_at")(utc("Outlook collection cutover"))

    @field_validator("cdp_url")
    @classmethod
    def local_browser(cls, value):
        parsed = urlsplit(value)
        try:
            local = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            local = False
        if (not local or parsed.scheme not in {"http", "ws"} or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("Outlook browser endpoint must be local HTTP or WebSocket")
        parsed.port  # Raises ValueError for a malformed port.
        return value


class HistoryEvent(Strict):
    event_id: str = Field(pattern=r"^[A-Za-z0-9_.:/-]{1,200}$")
    kind: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,79}$")
    content: dict


def check_unique(mailboxes):
    owned = [value for box in mailboxes for value in box.owned_addresses()]
    for values in ([box.ref for box in mailboxes], [box.folder_id for box in mailboxes], owned):
        if len(set(values)) < len(values):
            raise ValueError("Mailbox references, folders, and addresses must be unique")


@dataclass(frozen=True)
class FastmailAccountSettings:
    api_token: str = field(repr=False)
    account_id: str = ""  # Empty: the primary mail account of the login.
    timeout: int = 30


@dataclass(frozen=True)
class Settings:
    database: Path
    read_token: str
    send_token: str
    api_token: str
    mailboxes: tuple[Mailbox, ...]
    account_id: str = ""
    sync_seconds: int = 120
    timeout: int = 30
    shared_senders: tuple[SharedSender, ...] = ()
    history: HistoryConfig | None = None
    outlook_web: OutlookWebConfig | None = None
    admin_token: str = ""
    integrations: tuple[IntegrationClient, ...] = ()
    outlook_health_file: Path | None = None
    arrival_seconds: int = 600

    @property
    def fastmail_configured(self):
        return bool(self.api_token)

    def __post_init__(self):
        admin = self.admin_token
        if admin and (len(admin) < 32 or not admin.isascii() or admin in {self.read_token, self.send_token}):
            raise ValueError("Use a distinct private mailbox administration token of at least 32 characters")
        check_unique(self.mailboxes)
        self._check_senders()
        if self.outlook_web and self.history is None:
            raise ValueError("Outlook browser collection requires private email history")
        if self.history and {box.folder_id for box in self.mailboxes} & set(self.history.private_folder_ids):
            raise ValueError("Private history folders cannot be project mailboxes")
        projects = {box.ref: box.project_id for box in self.mailboxes}
        clients, secrets = set(), {self.read_token, self.send_token, admin}
        for client in self.integrations:
            if client.client_id in clients:
                raise ValueError("Integration client IDs must be unique")
            if client.secret in secrets:
                raise ValueError("Integration client secrets must be distinct from every other credential")
            if not projects.keys() >= set(client.allowed_mailboxes):
                raise ValueError("Integration client mailboxes must be registered")
            if not client.managed_routes and not {projects[ref] for ref in client.allowed_mailboxes} >= set(client.project_ids):
                raise ValueError("Integration client project IDs must match its allowed mailboxes")
            clients.add(client.client_id)
            secrets.add(client.secret)

    def _check_senders(self):
        projects = {box.project_id for box in self.mailboxes}
        browser = self.outlook_web and (self.outlook_web.address, self.outlook_web.account_ref)
        known, limits = set(), {}
        for sender in self.shared_senders:
            if known & {sender.ref, sender.address}:
                raise ValueError("Shared sender refs and addresses must be unique")
            known |= {sender.ref, sender.address}
            if sender.project_scope == "selected" and not projects >= set(sender.allowed_project_ids):
                raise ValueError("Shared sender project must have a registered mailbox")
            if limits.setdefault(sender.account_ref, sender.rolling_limit) != sender.rolling_limit:
                raise ValueError("Shared account aliases must use the same rolling limit")
            if sender.enabled and sender.transport == "outlook_web" and browser != (sender.address, sender.account_ref):
                raise ValueError("Enabled Outlook sender requires matching browser configuration")
        if sum(sender.default_for_outreach for sender in self.shared_senders) > 1:
            raise ValueError("At most one shared sender can be the outreach default")
        if self.history is None and any(sender.enabled for sender in self.shared_senders):
            raise ValueError("Enabled shared senders require private email history")

    @classmethod
    def from_env(cls):
        env = os.environ.get

        def required(name):
            if not env(name):
                raise ValueError(f"Missing {name}")
            return env(name)

        def load(name, parse, default=None):
            return parse(Path(env(name)).read_text()) if env(name) else default

        def rows(name, model):
            return load(name, lambda text: tuple(map(model.model_validate, json.loads(text))), ())

        read, send = required("EMAIL_READ_TOKEN"), required("EMAIL_SEND_TOKEN")
        if min(len(read), len(send)) < 32 or read == send or not (read + send).isascii():
            raise ValueError("Use distinct read and send tokens of at least 32 characters")
        boxes = load("EMAIL_MAILBOXES_FILE", json.loads, [])
        if not isinstance(boxes, list):
            raise ValueError("EMAIL_MAILBOXES_FILE must contain an array")
        boxes = tuple(map(Mailbox.model_validate, boxes))
        check_unique(boxes)
        return cls(database=Path(required("EMAIL_DATABASE")).expanduser().resolve(), read_token=read, send_token=send,
            api_token=env("FASTMAIL_API_TOKEN", ""), mailboxes=boxes, admin_token=env("EMAIL_ADMIN_TOKEN", ""),
            account_id=env("FASTMAIL_ACCOUNT_ID", ""), sync_seconds=max(30, int(env("EMAIL_SYNC_SECONDS", "120"))),
            arrival_seconds=max(60, int(env("EMAIL_ARRIVAL_SECONDS", "600"))),
            shared_senders=rows("EMAIL_SHARED_SENDERS_FILE", SharedSender),
            history=load("EMAIL_HISTORY_FILE", HistoryConfig.model_validate_json),
            outlook_web=load("EMAIL_OUTLOOK_WEB_FILE", OutlookWebConfig.model_validate_json),
            outlook_health_file=Path(env("EMAIL_OUTLOOK_HEALTH_FILE")) if env("EMAIL_OUTLOOK_HEALTH_FILE") else None,
            integrations=rows("EMAIL_INTEGRATIONS_FILE", IntegrationClient))

    def mailbox(self, ref):
        for box in self.mailboxes:
            if box.ref == ref:
                return box
        raise ValueError("Mailbox is not registered")

    def integration_client(self, secret):
        # Every client is compared: the time taken must not tell which one matched.
        matches = [client for client in self.integrations if hmac.compare_digest(secret.encode(), client.secret.encode())]
        return matches[0] if matches else None

    def sender(self, mailbox, message):
        """The shared sender the message uses, or None for the mailbox's own address; ValueError when not permitted."""
        if mailbox.project_id != message.project_id:
            raise ValueError("Project is outside the registered mailbox")
        if message.reply_to is not None and message.reply_to != mailbox.address:
            raise ValueError("Reply-To must be the registered project address")
        shared = next((item for item in self.shared_senders if item.address == message.from_address), None)
        if mailbox.archive_only and message.sender_ref != mailbox.sender_ref:
            raise ValueError("An archive mailbox sends only through its bound shared sender")
        if message.sender_ref is None:
            if not mailbox.accepts_sender(message.from_address):
                raise ValueError("Sender is outside the registered mailbox")
        elif shared is None or shared.ref != message.sender_ref:
            raise ValueError("Shared sender does not match From")
        transport = message.transport or "fastmail"
        if shared is None:
            if transport != "fastmail":
                raise ValueError("Project mailbox sending requires Fastmail")
            return None
        if not shared.enabled or not shared.permits_project(mailbox.project_id):
            raise ValueError("Shared sender is unavailable for this project")
        if not message.expires_at:
            raise ValueError("Shared sending requires an approval execution deadline")
        if transport != shared.transport:
            raise ValueError("Approved transport no longer matches the shared sender")
        lines = [line for line in message.body.splitlines() if line.strip()]
        if shared.required_footer and lines[-1:] != [shared.required_footer]:
            raise ValueError("Approved message must end with the exact required footer")
        return shared
