"""Transport-independent values shared by application, domains, and adapters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID, uuid4

# Defined on its own so that a module needing only the error can import it without this vocabulary.
from .errors import DomainError

Mode = Literal["allow", "signoff", "deny"]
PrincipalKind = Literal["human", "agent", "system", "integration"]
Source = Literal["mcp", "dashboard", "worker"]
OPERATION_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
HASH = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_id() -> str:
    return str(uuid4())


def namespace_of(project_id: str | None) -> str:
    """The name of an owning scope: a project's, or Global when there is none."""
    return "global" if project_id is None else "project:" + project_id


def selected_namespace(ctx, arguments) -> str:
    """The caller's own namespace: its selected project, otherwise Global (which needs a global capability)."""
    return "project:" + ctx.project_id if ctx.project_id else "global"


def plain(value: Any) -> Any:
    """Make a fresh JSON value; reject values whose canonical meaning is unclear."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in fields(value) if not f.name.startswith("_")}
    if isinstance(value, Mapping):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("JSON object keys must be strings")
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError(f"Unsupported JSON value: {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(plain(value), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def freeze(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return MappingProxyType({f.name: freeze(getattr(value, f.name)) for f in fields(value)
                                 if not f.name.startswith("_")})
    if isinstance(value, Mapping):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("JSON object keys must be strings")
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(freeze(v) for v in value)
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError(f"Unsupported JSON value: {type(value).__name__}")


def _uuid(value: str | None, name: str) -> None:
    if value is None:
        return
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{name} must be a canonical UUID") from exc


@dataclass(frozen=True)
class ArtifactRef:
    id: str
    version: str
    digest: str
    kind: str = "role"

    def __post_init__(self):
        if not self.id or not self.version or not HASH.fullmatch(self.digest):
            raise ValueError("Artifact references require ID, version, and SHA-256 digest")
        if self.kind not in ("role", "plugin", "foundation", "scope"):
            raise ValueError("Unknown artifact kind")


@dataclass(frozen=True)
class Principal:
    id: str
    kind: PrincipalKind
    display_name: str = ""
    active: bool = True

    def __post_init__(self):
        if not isinstance(self.id, str):
            raise ValueError("principal.id is required")
        _uuid(self.id, "principal.id")
        if self.kind not in ("human", "agent", "system", "integration") or type(self.active) is not bool:
            raise ValueError("Invalid principal")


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
    # Trusted provenance set by the owner-session transport from credential
    # metadata. It is never populated from operation arguments or options.
    owner_session_project_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.principal, Principal):
            raise ValueError("Context requires an authenticated Principal")
        for name in ("project_id", "review_project_id", "initiated_by_principal_id", "job_id",
                     "owner_session_project_id"):
            _uuid(getattr(self, name), name)
        object.__setattr__(self, "allowed_project_ids", frozenset(self.allowed_project_ids))
        object.__setattr__(self, "global_capabilities", frozenset(self.global_capabilities))
        object.__setattr__(self, "enabled_plugin_refs", tuple(self.enabled_plugin_refs))
        for value in self.allowed_project_ids:
            _uuid(value, "allowed_project_ids")
        if self.source not in ("mcp", "dashboard", "worker"):
            raise ValueError("Unknown invocation source")
        if self.owner_session_project_id is not None and (
                self.principal.kind != "human" or self.source != "mcp"):
            raise ValueError("Owner-session provenance requires the authenticated human MCP route")
        if self.job_id is not None and (self.source != "worker" or self.principal.kind != "system"):
            raise ValueError("Only authenticated system worker invocations may carry a registered job ID")
        for name in ("profile_revision", "policy_revision"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{name} must be a positive integer")

    @property
    def principal_id(self) -> str:
        return self.principal.id

    @property
    def principal_kind(self) -> PrincipalKind:
        return self.principal.kind

    @property
    def agent_id(self) -> str | None:
        return self.principal.id if self.principal.kind == "agent" else None

    def select_project(self, project_id: str | None) -> InvocationContext:
        target = project_id if project_id is not None else self.project_id
        if target is not None and target not in self.allowed_project_ids:
            raise DomainError("forbidden", "Project is outside the principal's scope")
        return replace(self, project_id=target)


REASON_LIMIT = 500


@dataclass(frozen=True)
class InvocationOptions:
    expected_revision: int | None = None
    idempotency_key: str | None = None
    project_id: str | None = None
    review_project_id: str | None = None
    supersedes_signoff_id: str | None = None
    expected_superseded_status_revision: int | None = None
    # Why an agent's tool call is made, for the owner's card: "" when the call did not say, None where no tool call is made.
    # It is no part of the call: neither the idempotency hash nor what is carried out knows it.
    reason: str | None = None
    # When a message or an email may go out at the earliest (see ``plans.held_until``); kept as a UTC instant.
    not_before: str | None = None
    # The Tasks the card of this call is about (``signoffs.about``): None when the call says nothing, empty for no Task.
    about_tasks: tuple[str, ...] | None = None
    # Transport-internal read projection hint. It is deliberately absent from
    # public option schemas: callers select it through MCP response_detail.
    omit_work_briefing: bool = False

    def __post_init__(self):
        for name in ("expected_revision", "expected_superseded_status_revision"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 1):
                raise DomainError("validation_error", f"{name} must be a positive integer")
        if self.not_before is not None:
            try:
                moment = datetime.fromisoformat(self.not_before)
                if moment.tzinfo is None:
                    raise ValueError("no offset")
            except (TypeError, ValueError) as exc:
                raise DomainError("validation_error", "not_before must be a time with its offset, for example 2026-12-22T09:00:00-04:00") from exc
            object.__setattr__(self, "not_before", moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"))
        if type(self.omit_work_briefing) is not bool:
            raise DomainError("validation_error", "omit_work_briefing must be a boolean")
        if self.about_tasks is not None:
            if (not isinstance(self.about_tasks, (list, tuple))
                    or not all(isinstance(task, str) and 0 < len(task) <= 300 for task in self.about_tasks)):
                raise DomainError("validation_error", "about_tasks is a list of Task ids, empty for no Task")
            object.__setattr__(self, "about_tasks", tuple(self.about_tasks))
        if self.idempotency_key is not None and (
                not isinstance(self.idempotency_key, str) or not self.idempotency_key.strip()
                or len(self.idempotency_key) > 200 or "\0" in self.idempotency_key):
            raise DomainError("validation_error", "idempotency_key must contain 1-200 characters")
        if self.reason is not None and (not isinstance(self.reason, str) or len(self.reason) > REASON_LIMIT or "\0" in self.reason):
            raise DomainError("validation_error", f"reason must be text of at most {REASON_LIMIT} characters")
        if bool(self.supersedes_signoff_id) != (self.expected_superseded_status_revision is not None):
            raise DomainError("validation_error", "Signoff replacement requires its ID and current status revision")
        for name in ("project_id", "review_project_id", "supersedes_signoff_id"):
            try:
                _uuid(getattr(self, name), name)
            except ValueError as exc:
                raise DomainError("validation_error", str(exc)) from exc

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None) -> InvocationOptions:
        values = dict(values or {})
        unknown = values.keys() - {f.name for f in fields(cls)}
        if unknown:
            raise DomainError("validation_error", "Unknown invocation options",
                              field_errors={key: "unknown field" for key in sorted(unknown)})
        return cls(**values)


@dataclass(frozen=True)
class ResourceRef:
    resource_type: str
    resource_id: str
    project_id: str | None = None
    namespace: str | None = None

    def __post_init__(self):
        if (not isinstance(self.resource_type, str) or not OPERATION_NAME.fullmatch(self.resource_type)
                or not isinstance(self.resource_id, str) or not self.resource_id):
            raise ValueError("Invalid resource reference")
        _uuid(self.project_id, "resource.project_id")


@dataclass(frozen=True)
class ExpectedTarget:
    resource: ResourceRef
    revision: int | None = None
    content_hash: str | None = None
    exists: bool = True

    def __post_init__(self):
        if not isinstance(self.resource, ResourceRef):
            raise ValueError("Expected target requires a resource reference")
        if type(self.exists) is not bool:
            raise ValueError("Expected existence must be a boolean")
        if self.revision is not None and (type(self.revision) is not int or self.revision < 1):
            raise ValueError("Expected revision must be positive")
        if self.content_hash is not None and not HASH.fullmatch(self.content_hash):
            raise ValueError("Expected content hash must be SHA-256")
        if not self.exists and (self.revision is not None or self.content_hash is not None):
            raise ValueError("An absent resource cannot have an expected revision or hash")


@dataclass(frozen=True)
class PreparedChange:
    kind: Literal["record", "file", "job"]
    resource: ResourceRef
    action: str
    values: Mapping[str, Any]
    operation_name: str | None = None

    def __post_init__(self):
        if not isinstance(self.resource, ResourceRef):
            raise ValueError("Prepared change requires a resource reference")
        if self.kind not in ("record", "file", "job") or not self.action:
            raise ValueError("Invalid prepared change")
        if self.operation_name is not None and not OPERATION_NAME.fullmatch(self.operation_name):
            raise ValueError("Invalid effect operation name")
        object.__setattr__(self, "values", freeze(self.values))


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
        object.__setattr__(self, "before", freeze(self.before))
        object.__setattr__(self, "after", freeze(self.after))


@dataclass(frozen=True)
class StructuredPreview:
    resource: PreviewResource
    fields: tuple[FieldChange, ...]
    kind: Literal["structured"] = field(default="structured", init=False)

    def __post_init__(self):
        object.__setattr__(self, "fields", tuple(sorted(self.fields, key=lambda item: item.path)))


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
    # What the program itself tells the owner beside the change: {"label", "text"} and, for a past event, its instant "at".
    facts: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "affected_scope", freeze(self.affected_scope))
        for name in ("resources", "changes", "effects", "facts"):
            object.__setattr__(self, name, tuple(getattr(self, name)))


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
    encoding_version: int = 1
    _canonical: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        if not OPERATION_NAME.fullmatch(self.operation_name):
            raise ValueError("Invalid operation name")
        if not isinstance(self.principal_id, str):
            raise ValueError("Prepared changes require a principal ID")
        if type(self.operation_version) is not int or self.operation_version < 1 or not self.target_namespace:
            raise ValueError("Invalid operation version/namespace")
        for name in ("principal_id", "review_project_id", "proposer_agent_id", "initiated_by_principal_id"):
            _uuid(getattr(self, name), name)
        for name in ("arguments", "affected_scope", "policy_binding", "preview"):
            object.__setattr__(self, name, freeze(getattr(self, name)))
        object.__setattr__(self, "expected_targets", tuple(self.expected_targets))
        object.__setattr__(self, "changes", tuple(self.changes))
        if any(not isinstance(value, ExpectedTarget) for value in self.expected_targets):
            raise ValueError("Expected targets must use the typed target contract")
        if any(not isinstance(value, PreparedChange) for value in self.changes):
            raise ValueError("Changes must use the typed effect contract")
        value = plain(self)
        if self.encoding_version == 1:
            if self.review_scope is not None:
                raise ValueError("Legacy plans cannot carry a review scope")
            value.pop("review_scope")
            value.pop("encoding_version")
        elif self.encoding_version == 2:
            expected = ({"kind": "project", "project_id": self.review_project_id}
                        if self.review_project_id else {"kind": "global"})
            if self.review_scope != expected:
                raise ValueError("Prepared review scope is invalid")
            object.__setattr__(self, "review_scope", freeze(self.review_scope))
        else:
            raise ValueError("Unsupported prepared plan encoding")
        object.__setattr__(self, "_canonical", canonical_bytes(value))

    @property
    def canonical(self) -> bytes:
        return self._canonical

    @property
    def payload_hash(self) -> str:
        return hashlib.sha256(self._canonical).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self._canonical)

    @classmethod
    def from_bytes(cls, value: bytes, *, expected_hash: str | None = None) -> ChangeSet:
        try:
            row = json.loads(value)
            expected = tuple(ExpectedTarget(resource=ResourceRef(**x["resource"]),
                                           **{k: v for k, v in x.items() if k != "resource"})
                             for x in row.pop("expected_targets"))
            changes = tuple(PreparedChange(resource=ResourceRef(**x["resource"]),
                                           **{k: v for k, v in x.items() if k != "resource"})
                            for x in row.pop("changes"))
            result = cls(**row, expected_targets=expected, changes=changes)
            if result.canonical != value:
                raise ValueError("Stored plan is not canonical")
            if expected_hash is not None and result.payload_hash != expected_hash.removeprefix("sha256:"):
                raise ValueError("Stored plan hash does not match")
            return result
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise DomainError("invalid_plan", "Stored prepared change is invalid") from exc


@dataclass(frozen=True)
class PolicyDecision:
    mode: Mode
    provenance: str = "fallback"
    binding: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.mode not in ("allow", "signoff", "deny"):
            raise ValueError("Invalid policy mode")
        object.__setattr__(self, "binding", freeze(self.binding))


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
    # The public receipt ID of a proof write (``records/receipt_ids.py``); attached to the answer, never saved with it.
    receipt_id: str | None = None

    def __post_init__(self):
        if self.status not in ("ok", "signoff_required", "accepted", "error"):
            raise ValueError("Invalid operation result status")
        if (self.status == "error") != (self.error is not None):
            raise ValueError("Error status requires an error, success forbids one")
        if self.status == "signoff_required" and self.signoff is None:
            raise ValueError("Signoff result requires a proposal reference")
        for name in ("data", "signoff", "job", "error"):
            object.__setattr__(self, name, freeze(getattr(self, name)))
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_dict(self) -> dict[str, Any]:
        result = {"request_id": self.request_id, "status": self.status}
        for name in ("data", "signoff", "job", "error", "configuration_revision", "context_refresh_required",
                     "receipt_id"):
            value = getattr(self, name)
            if value is not None:
                result[name] = plain(value)
        if self.status != "error":
            result["warnings"] = list(self.warnings)
        return result

    @classmethod
    def ok(cls, data: Any, *, request_id: str = "", warnings=()) -> OperationResult:
        return cls(request_id=request_id, status="ok", data=data, warnings=tuple(warnings))

    @classmethod
    def failure(cls, error: DomainError, *, request_id: str = "") -> OperationResult:
        return cls(request_id=request_id, status="error", error=error.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> OperationResult:
        return cls(**value)
