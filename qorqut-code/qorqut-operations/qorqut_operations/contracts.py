from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import Any, Literal, get_args
from uuid import uuid4

from .errors import DomainError

Mode = Literal["allow", "signoff", "deny"]
PrincipalKind = Literal["human", "agent", "system", "integration"]
Source = Literal["mcp", "dashboard", "worker"]
OPERATION_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
CANONICAL_UUID = re.compile("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
HASH = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
REASON_LIMIT = 500


def utc_text(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def utc_now() -> str:
    return utc_text(datetime.now(timezone.utc))


def new_id() -> str:
    return str(uuid4())


def _json(value, mapping, sequence):
    kind = type(value)
    if value is None or kind in (str, int, bool) or kind is float and math.isfinite(value):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        value = {item.name: getattr(value, item.name) for item in fields(value) if not item.name.startswith("_")}
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("JSON object keys must be strings")
        return mapping({key: _json(item, mapping, sequence) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return sequence([_json(item, mapping, sequence) for item in value])
    raise ValueError(f"Unsupported JSON value: {kind.__name__}")


def plain(value: Any) -> Any:
    return _json(value, dict, list)


def freeze(value: Any) -> Any:
    return _json(value, MappingProxyType, tuple)


def canonical_bytes(value: Any) -> bytes:
    text = json.dumps(plain(value), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return text.encode()


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def is_canonical_uuid(value) -> bool:
    return isinstance(value, str) and CANONICAL_UUID.fullmatch(value) is not None


def _check(valid, message):
    if not valid:
        raise ValueError(message)


def _check_uuid(value, name):
    _check(value is None or is_canonical_uuid(value), f"{name} must be a canonical UUID")


def _optional_revision(value):
    return value is None or type(value) is int and value > 0


def _convert(instance, convert, *names):
    for name in names:
        object.__setattr__(instance, name, convert(getattr(instance, name)))


@dataclass(frozen=True)
class ArtifactRef:
    id: str
    version: str
    digest: str
    kind: str = "role"

    def __post_init__(self):
        _check(self.id and self.version and HASH.fullmatch(self.digest),
               "Artifact references require ID, version, and SHA-256 digest")
        _check(self.kind in ("role", "plugin", "foundation", "scope"), "Unknown artifact kind")


@dataclass(frozen=True)
class Principal:
    id: str
    kind: PrincipalKind
    display_name: str = ""
    active: bool = True

    def __post_init__(self):
        _check(isinstance(self.id, str), "principal.id is required")
        _check_uuid(self.id, "principal.id")
        _check(self.kind in get_args(PrincipalKind) and type(self.active) is bool, "Invalid principal")


@dataclass(frozen=True)
class InvocationContext:
    principal: Principal
    project_id: str | None = None
    allowed_project_ids: frozenset[str] = field(default_factory=frozenset)
    global_capabilities: frozenset[str] = field(default_factory=frozenset)
    profile_revision: int | None = None
    policy_revision: int | None = None
    role_artifact_ref: ArtifactRef | None = None
    enabled_plugin_refs: tuple[ArtifactRef, ...] = ()
    source: Source = "mcp"
    request_id: str = field(default_factory=new_id)
    session_registration_id: str | None = None
    inbox_session_id: str | None = None
    inbox_generation: int | None = None
    initiated_by_principal_id: str | None = None
    review_project_id: str | None = None
    configuration_revision: str | None = None
    context_refresh_required: bool = False
    job_id: str | None = None
    # Set only by the owner-session transport, never from arguments or options.
    owner_session_project_id: str | None = None

    def __post_init__(self):
        _check(isinstance(self.principal, Principal), "Context requires an authenticated Principal")
        for name in ("project_id", "review_project_id", "initiated_by_principal_id", "job_id", "owner_session_project_id"):
            _check_uuid(getattr(self, name), name)
        _convert(self, frozenset, "allowed_project_ids", "global_capabilities")
        _convert(self, tuple, "enabled_plugin_refs")
        for project_id in self.allowed_project_ids:
            _check_uuid(project_id, "allowed_project_ids")
        _check(self.source in get_args(Source), "Unknown invocation source")
        route = self.principal.kind, self.source
        _check(self.owner_session_project_id is None or route == ("human", "mcp"),
               "Owner-session provenance requires the authenticated human MCP route")
        _check(self.job_id is None or route == ("system", "worker"),
               "Only authenticated system worker invocations may carry a registered job ID")
        for name in ("profile_revision", "policy_revision"):
            _check(_optional_revision(getattr(self, name)), f"{name} must be a positive integer")

    @property
    def principal_id(self) -> str:
        return self.principal.id

    @property
    def principal_kind(self) -> PrincipalKind:
        return self.principal.kind

    @property
    def agent_id(self) -> str | None:
        return self.principal_id if self.principal_kind == "agent" else None

    def select_project(self, project_id: str | None) -> InvocationContext:
        chosen = self.project_id if project_id is None else project_id
        if chosen is None or chosen in self.allowed_project_ids:
            return replace(self, project_id=chosen)
        raise DomainError("forbidden", "Project is outside the principal's scope")


@dataclass(frozen=True)
class InvocationOptions:
    expected_revision: int | None = None
    idempotency_key: str | None = None
    project_id: str | None = None
    review_project_id: str | None = None
    supersedes_signoff_id: str | None = None
    expected_superseded_status_revision: int | None = None
    # Shown to the owner: "" when a tool call gave no reason, None without a tool call. Not part of the input hash.
    reason: str | None = None
    # Earliest moment to send a message; given with any offset, kept in UTC.
    not_before: str | None = None
    # The Tasks the card of this call is about (``signoffs.about``): None when the call says nothing, empty for no Task.
    about_tasks: tuple[str, ...] | None = None
    # For the transport only; absent from the public option schemas.
    omit_work_briefing: bool = False

    def __post_init__(self):
        try:
            self._validate()
        except ValueError as exc:
            raise DomainError("validation_error", str(exc)) from exc

    def _validate(self):
        for name in ("expected_revision", "expected_superseded_status_revision"):
            _check(_optional_revision(getattr(self, name)), f"{name} must be a positive integer")
        if self.not_before is not None:
            try:
                moment = datetime.fromisoformat(self.not_before)
            except (TypeError, ValueError):
                moment = None
            _check(moment and moment.tzinfo, "not_before must be a time with its offset, for example 2026-12-22T09:00:00-04:00")
            _convert(self, lambda _: utc_text(moment), "not_before")
        _check(type(self.omit_work_briefing) is bool, "omit_work_briefing must be a boolean")
        about = self.about_tasks
        if about is not None:
            _check(isinstance(about, (list, tuple)) and all(isinstance(task, str) and 0 < len(task) <= 300 for task in about),
                   "about_tasks is a list of Task ids, empty for no Task")
            _convert(self, tuple, "about_tasks")
        key, reason = self.idempotency_key, self.reason
        _check(key is None or isinstance(key, str) and key.strip() and len(key) <= 200 and "\0" not in key,
               "idempotency_key must contain 1-200 characters")
        _check(reason is None or isinstance(reason, str) and len(reason) <= REASON_LIMIT and "\0" not in reason,
               f"reason must be text of at most {REASON_LIMIT} characters")
        _check(bool(self.supersedes_signoff_id) == (self.expected_superseded_status_revision is not None),
               "Signoff replacement requires its ID and current status revision")
        for name in ("project_id", "review_project_id", "supersedes_signoff_id"):
            _check_uuid(getattr(self, name), name)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None) -> InvocationOptions:
        given = dict(values or {})
        unknown = sorted(given.keys() - {item.name for item in fields(cls)})
        if unknown:
            raise DomainError("validation_error", "Unknown invocation options", field_errors=dict.fromkeys(unknown, "unknown field"))
        return cls(**given)


@dataclass(frozen=True)
class ResourceRef:
    resource_type: str
    resource_id: str
    project_id: str | None = None
    namespace: str | None = None

    def __post_init__(self):
        _check(isinstance(self.resource_type, str) and OPERATION_NAME.fullmatch(self.resource_type)
               and isinstance(self.resource_id, str) and self.resource_id, "Invalid resource reference")
        _check_uuid(self.project_id, "resource.project_id")


@dataclass(frozen=True)
class ExpectedTarget:
    resource: ResourceRef
    revision: int | None = None
    content_hash: str | None = None
    exists: bool = True

    def __post_init__(self):
        _check(isinstance(self.resource, ResourceRef), "Expected target requires a resource reference")
        _check(type(self.exists) is bool, "Expected existence must be a boolean")
        _check(_optional_revision(self.revision), "Expected revision must be positive")
        _check(self.content_hash is None or HASH.fullmatch(self.content_hash), "Expected content hash must be SHA-256")
        _check(self.exists or self.revision is self.content_hash is None,
               "An absent resource cannot have an expected revision or hash")


@dataclass(frozen=True)
class PreparedChange:
    kind: Literal["record", "file", "job"]
    resource: ResourceRef
    action: str
    values: Mapping[str, Any]
    operation_name: str | None = None

    def __post_init__(self):
        _check(isinstance(self.resource, ResourceRef), "Prepared change requires a resource reference")
        _check(self.kind in ("record", "file", "job") and self.action, "Invalid prepared change")
        _check(self.operation_name is None or OPERATION_NAME.fullmatch(self.operation_name), "Invalid effect operation name")
        _convert(self, freeze, "values")


@dataclass(frozen=True)
class PreviewResource:
    resource_type: str
    resource_id: str
    label: str


@dataclass(frozen=True)
class FieldChange:
    path: str
    before: Any
    after: Any

    def __post_init__(self):
        _convert(self, freeze, "before", "after")


@dataclass(frozen=True)
class StructuredPreview:
    resource: PreviewResource
    fields: tuple[FieldChange, ...]
    kind: Literal["structured"] = field(default="structured", init=False)

    def __post_init__(self):
        _convert(self, lambda changes: tuple(sorted(changes, key=lambda change: change.path)), "fields")


@dataclass(frozen=True)
class TextPreview:
    resource: PreviewResource
    before: str
    after: str
    diff: str
    kind: Literal["text"] = field(default="text", init=False)


@dataclass(frozen=True)
class ChangePreview:
    title: str
    rationale: str
    affected_scope: Mapping[str, Any]
    resources: tuple[PreviewResource, ...]
    changes: tuple[StructuredPreview | TextPreview, ...]
    effects: tuple[str, ...] = ()
    # {"label", "text"} and, for a past event, its instant "at".
    facts: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self):
        _convert(self, freeze, "affected_scope")
        _convert(self, tuple, "resources", "changes", "effects", "facts")


@dataclass(frozen=True)
class ChangeSet:
    operation_name: str
    operation_version: int
    principal_id: str
    target_namespace: str
    arguments: Mapping[str, Any]
    affected_scope: Mapping[str, Any]
    expected_targets: tuple[ExpectedTarget, ...]
    changes: tuple[PreparedChange, ...]
    preview: ChangePreview | Mapping[str, Any]
    policy_binding: Mapping[str, Any] = field(default_factory=dict)
    review_project_id: str | None = None
    proposer_agent_id: str | None = None
    initiated_by_principal_id: str | None = None
    review_scope: Mapping[str, Any] | None = None
    # The canonical bytes of the legacy encoding 1 leave out this field and review_scope.
    encoding_version: int = 1
    _canonical: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        _check(OPERATION_NAME.fullmatch(self.operation_name), "Invalid operation name")
        _check(isinstance(self.principal_id, str), "Prepared changes require a principal ID")
        _check(type(self.operation_version) is int and self.operation_version > 0 and self.target_namespace,
               "Invalid operation version/namespace")
        for name in ("principal_id", "review_project_id", "proposer_agent_id", "initiated_by_principal_id"):
            _check_uuid(getattr(self, name), name)
        _convert(self, freeze, "arguments", "affected_scope", "policy_binding", "preview")
        _convert(self, tuple, "expected_targets", "changes")
        _check(all(isinstance(target, ExpectedTarget) for target in self.expected_targets),
               "Expected targets must use the typed target contract")
        _check(all(isinstance(change, PreparedChange) for change in self.changes), "Changes must use the typed effect contract")
        encoded = plain(self)
        if self.encoding_version == 1:
            _check(self.review_scope is None, "Legacy plans cannot carry a review scope")
            del encoded["review_scope"], encoded["encoding_version"]
        else:
            _check(self.encoding_version == 2, "Unsupported prepared plan encoding")
            project = self.review_project_id
            _check(self.review_scope == ({"kind": "project", "project_id": project} if project else {"kind": "global"}),
                   "Prepared review scope is invalid")
            _convert(self, freeze, "review_scope")
        object.__setattr__(self, "_canonical", canonical_bytes(encoded))

    @property
    def canonical(self) -> bytes:
        return self._canonical

    @property
    def payload_hash(self) -> str:
        return hashlib.sha256(self.canonical).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self.canonical)

    @classmethod
    def from_bytes(cls, value: bytes, *, expected_hash: str | None = None) -> ChangeSet:
        try:
            stored = json.loads(value)
            for name, kind in (("expected_targets", ExpectedTarget), ("changes", PreparedChange)):
                stored[name] = [kind(**{**item, "resource": ResourceRef(**item["resource"])}) for item in stored[name]]
            plan = cls(**stored)
            _check(plan.canonical == value, "Stored plan is not canonical")
            _check(expected_hash is None or plan.payload_hash == expected_hash.removeprefix("sha256:"),
                   "Stored plan hash does not match")
        except (ValueError, KeyError, TypeError) as exc:
            raise DomainError("invalid_plan", "Stored prepared change is invalid") from exc
        return plan


@dataclass(frozen=True)
class PolicyDecision:
    mode: Mode
    provenance: str = "fallback"
    binding: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        _check(self.mode in get_args(Mode), "Invalid policy mode")
        _convert(self, freeze, "binding")


@dataclass(frozen=True)
class OperationResult:
    request_id: str
    status: Literal["ok", "signoff_required", "accepted", "error"]
    data: Any = None
    signoff: Mapping[str, Any] | None = None
    job: Mapping[str, Any] | None = None
    error: Mapping[str, Any] | None = None
    warnings: tuple[str, ...] = ()
    configuration_revision: str | None = None
    context_refresh_required: bool | None = None
    # The public id of a proof write; attached to the answer, never saved with it.
    receipt_id: str | None = None

    def __post_init__(self):
        _check(self.status in ("ok", "signoff_required", "accepted", "error"), "Invalid operation result status")
        _check((self.status == "error") == (self.error is not None), "Error status requires an error, success forbids one")
        _check(self.status != "signoff_required" or self.signoff is not None, "Signoff result requires a proposal reference")
        _convert(self, freeze, "data", "signoff", "job", "error")
        _convert(self, tuple, "warnings")

    def to_dict(self) -> dict[str, Any]:
        result = plain(self)
        warnings = result.pop("warnings")
        result = {name: value for name, value in result.items() if value is not None or name == "request_id"}
        return result if self.status == "error" else {**result, "warnings": warnings}

    @classmethod
    def ok(cls, data: Any, *, request_id: str = "", warnings=()) -> OperationResult:
        return cls(request_id, "ok", data, warnings=warnings)

    @classmethod
    def failure(cls, error: DomainError, *, request_id: str = "") -> OperationResult:
        return cls(request_id, "error", error=error.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> OperationResult:
        return cls(**value)
