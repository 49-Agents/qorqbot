from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
import hashlib
import json
import os
import threading
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import best_match

from qorqut_operations.contracts import DomainError, OPERATION_NAME, _check, _convert, canonical_bytes, freeze, plain

SCHEMA_CHECK_CACHE_LIMIT = 2048
# Hashes of the schemas that passed the metaschema, least recently used first.
_CHECKED_SCHEMAS: OrderedDict[bytes, None] = OrderedDict()
_CHECKED_SCHEMAS_LOCK = threading.Lock()


def _forget_checked_schemas():
    global _CHECKED_SCHEMAS, _CHECKED_SCHEMAS_LOCK
    _CHECKED_SCHEMAS, _CHECKED_SCHEMAS_LOCK = OrderedDict(), threading.Lock()


if hasattr(os, "register_at_fork"):
    # In a child the lock may belong to a thread that does not exist there.
    os.register_at_fork(after_in_child=_forget_checked_schemas)


def _load_cache_enabled() -> bool:
    return os.environ.get("QORQUT_DISABLE_LOAD_CACHE") != "1"


def check_schema_cached(schema) -> None:
    """Raises for an invalid Draft 2020-12 schema. A valid one is checked once per process, however often it is built."""
    canonical = canonical_bytes(schema)
    key = hashlib.sha256(canonical).digest()
    if _load_cache_enabled():
        with _CHECKED_SCHEMAS_LOCK:
            if key in _CHECKED_SCHEMAS:
                return _CHECKED_SCHEMAS.move_to_end(key)
    Draft202012Validator.check_schema(json.loads(canonical))
    if _load_cache_enabled():
        with _CHECKED_SCHEMAS_LOCK:
            _CHECKED_SCHEMAS[key] = None
            _CHECKED_SCHEMAS.move_to_end(key)
            while len(_CHECKED_SCHEMAS) > SCHEMA_CHECK_CACHE_LIMIT:
                _CHECKED_SCHEMAS.popitem(last=False)


def schema_errors(schema, value):
    """``value`` is plain JSON."""
    return Draft202012Validator(plain(schema), format_checker=FormatChecker()).iter_errors(value)


def _innermost(error):
    """The most telling error among the alternatives of a oneOf or anyOf."""
    while error.context:
        nested = best_match([error])
        if nested is error:  # its alternatives rank equal
            depth = max(len(item.absolute_path) for item in error.context)
            nested = best_match(item for item in error.context if len(item.absolute_path) == depth)
        error = nested
    return error


def _cut(message):
    return message[:297] + "..." if len(message) > 300 else message


def _error_text(error):
    """The message without a long value in it."""
    shown, given = repr(error.instance), error.instance
    if isinstance(given, (dict, list)):
        return _cut(error.message.replace(shown, "an object" if isinstance(given, dict) else "an array"))
    return _cut(error.message.replace(shown, "the value") if isinstance(given, str) and len(shown) > 200 else error.message)


def _default(*names):
    return field(default_factory=lambda: frozenset(names))


@dataclass(frozen=True)
class CatalogEntry:
    name: str
    supports_signoff: bool
    effect_kind: str
    exposure: frozenset[str] = _default("mcp", "dashboard", "worker")
    owner_only: bool = False
    # A success proves that the thing it is about was changed, so its receipt gets a public id. Never for an operation that
    # only records what its caller says.
    proof: bool = False

    def __post_init__(self):
        _check(OPERATION_NAME.fullmatch(self.name), "Operation names must be snake_case")
        _check(self.effect_kind in ("read", "records", "files", "job", "compound"), "Unknown operation effect kind")
        _check(self.effect_kind != "read" or not self.supports_signoff, "Read operations cannot require signoff")
        _check(not self.owner_only or "mcp" not in self.exposure, "Owner-only operations cannot be agent tools")
        _convert(self, frozenset, "exposure")


@dataclass(frozen=True)
class OperationDescriptor:
    name: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any] = field(default_factory=lambda: {"type": "object"})
    version: int = 1
    aliases: tuple[str, ...] = ()
    plugin_aliases: Mapping[str, str] = field(default_factory=dict)
    alias_bindings: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    effect_kind: str = "records"
    supports_signoff: bool = True
    scope_kinds: frozenset[str] = _default("project")
    exposure: frozenset[str] = _default("mcp", "dashboard", "worker")
    owner_only: bool = False
    # The installation owner may name a record of an archived project in the plan.
    owner_reaches_archived: bool = False
    # Callable through the authenticated owner session without being an agent tool.
    owner_session: bool = False
    plugin_requirement: str | None = None
    global_capability: str | None = None
    derived_effects: tuple[str, ...] = ()
    signoff_category: str = "internal_change"
    description: str = ""
    read: Callable | None = None  # (context, arguments, options, uow)
    prepare: Callable | None = None  # (context, arguments, options, uow) -> ChangeSet
    apply: Callable | None = None  # (context, plan, uow)
    validate_targets: Callable | None = None  # (context, plan, uow)
    # ``validate_targets`` asks no provider, so it also runs for a Signoff that only waits.
    local_check: bool = False
    # What the owner may amend in a waiting plan, and what rebuilds it.
    editable_fields: tuple[str, ...] = ()
    revise: Callable | None = None
    rejection_note_optional: bool = False
    # (context, plan), before the applying transaction and outside any: a provider call, or the delivery of a record change.
    external: Callable | None = None
    deliver: Callable | None = None
    # Resource types that ``validate_targets`` derives again in full, so that a newer revision of one is no conflict.
    rederived_basis: frozenset[str] = _default()
    resolve_namespace: Callable | None = None  # (context, arguments)
    # (context, arguments, uow) -> (arguments, namespace or None): where the named record is, when the caller selects no project.
    # Neither it nor ``complete_references`` is asked for a prepared plan.
    locate_scope: Callable | None = None
    # (application, context, arguments, uow) -> arguments: adds the project to each record reference without one; never refuses.
    complete_references: Callable | None = None
    # (arguments, field_errors) -> a plainer message for a schema refusal, or None.
    describe_refusal: Callable | None = None
    # (context, arguments, result, uow): may refuse to return a saved result.
    replay_validator: Callable | None = None
    external_read: bool = False
    # (context, arguments, options): runs in place of ``read`` once the unit is closed, so a provider call holds no connection.
    read_outside: Callable | None = None
    transport_only: bool = False
    # Further attempts after a busy store or a moved revision; not for an operation that calls a provider.
    server_retries: int = 0
    # False for a write that never reads ``expected_revision``, which its tool then does not offer.
    takes_revision: bool = True
    # Queues one job that sends a message, so the call may give ``not_before``.
    sends: bool = False
    # Any of these admits a Global caller to a plain read as ``global_capability`` does.
    global_read_capability_alternatives: frozenset[str] = _default()
    # The mode without an override or a role default; declared only by a provider package for its own operations.
    default_mode: str | None = None
    normalize_arguments: Callable | None = None
    # The answer in public words; receipts and plans keep the original.
    project_result: Callable | None = None
    # (context, plan, error, uow) after a staged plan failed and was rolled back; True when its effect may exist.
    apply_failed: Callable | None = None
    proof: bool = False

    def __post_init__(self):
        CatalogEntry(self.name, self.supports_signoff, self.effect_kind, self.exposure, self.owner_only)
        reads, signoff, platform = self.effect_kind == "read", self.supports_signoff, self.signoff_category == "platform_action"
        _check(type(self.version) is int and self.version > 0, "Operation version must be positive")
        _check(self.external is None or not signoff, "External provider phases cannot be staged for signoff")
        _check(self.deliver is None or self.effect_kind == "records" and not self.transport_only and self.external is None,
               "Delivery phases require a local record mutation without an external phase")
        if self.transport_only:
            _check(self.exposure == {"mcp"} and not signoff and self.effect_kind == "compound"
                   and self.read is self.prepare is self.apply is None,
                   "Transport-only descriptors require MCP-only compound metadata without domain handlers or blanket signoff")
        elif reads:
            _check(self.read is not None and self.prepare is self.apply is None, "Read descriptors require only a read handler")
        else:
            _check(self.read is None and self.prepare is not None and self.apply is not None,
                   "Mutation descriptors require prepare and apply handlers")
        _check(reads or self.read_outside is None, "Only a read operation may run its handler outside the database unit")
        _check(platform or self.signoff_category == "internal_change", "Unknown Signoff category")
        _check(not platform or signoff and not reads, "Platform proposals require exact-change Signoff support")
        schema = plain(self.input_schema)
        _check(schema.get("type") == "object", "Operation inputs must be objects")
        _check(schema.setdefault("additionalProperties", False) is False, "Operation inputs must reject unknown top-level fields")
        check_schema_cached(schema)
        check_schema_cached(self.output_schema)
        object.__setattr__(self, "input_schema", schema)
        alternatives = self.global_read_capability_alternatives
        _convert(self, frozenset, "scope_kinds", "exposure")
        _convert(self, tuple, "aliases", "derived_effects")
        _check({*self.plugin_aliases, *self.alias_bindings} <= {*self.aliases}, "Alias grants and bindings must refer to declared aliases")
        _convert(self, freeze, "input_schema", "output_schema", "plugin_aliases", "alias_bindings")
        _check(self.scope_kinds and self.scope_kinds <= {"project", "global", "agent_workspace"}, "Unknown operation scope kind")
        _check(not isinstance(alternatives, (str, bytes)), "Alternative global capabilities are a set of names")
        _convert(self, frozenset, "global_read_capability_alternatives")
        if self.global_read_capability_alternatives:
            _check(reads and not (self.derived_effects or self.owner_only),
                   "Alternative global capabilities are allowed only on plain read operations")
            _check(self.global_capability and "global" in self.scope_kinds,
                   "Alternative global capabilities require the primary capability on a Global-capable operation")
            _check(all(isinstance(name, str) and name and name != self.global_capability
                       for name in self.global_read_capability_alternatives),
                   "Alternative global capabilities must be other, nonempty names")
        _check(self.default_mode in (None, "allow", "signoff", "deny"), "Unknown default permission mode")
        _check(self.default_mode != "signoff" or signoff, "A default signoff mode requires exact-change Signoff support")
        _check(not self.owner_only or self.default_mode in (None, "deny"), "Owner-only operations cannot default to an agent grant")

    @property
    def metadata(self) -> CatalogEntry:
        return CatalogEntry(self.name, self.supports_signoff, self.effect_kind, self.exposure, self.owner_only, self.proof)

    def global_capability_selected(self, granted) -> str | None:
        """The declared capability that admits a holder of ``granted``: the primary one before any alternative."""
        declared = self.global_capability, *sorted(self.global_read_capability_alternatives)
        return next((name for name in declared if name in granted), None)

    def global_capability_evidence(self, granted) -> dict[str, Any]:
        evidence = {"global_capability": self.global_capability}
        if self.global_read_capability_alternatives:
            evidence |= {"global_capability_alternatives": sorted(self.global_read_capability_alternatives),
                         "global_capability_selected": self.global_capability_selected(granted)}
        return evidence

    @cached_property
    def project_policy(self):
        """The operation as policy sees it inside a project, where no Global capability counts."""
        if not self.global_capability:
            return self
        return replace(self, global_capability=None, global_read_capability_alternatives=frozenset())

    def validate(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        try:
            arguments = plain(arguments)
        except ValueError as exc:
            raise DomainError("validation_error", str(exc)) from exc
        fields = {}
        for error in sorted(schema_errors(self.input_schema, arguments), key=lambda error: [str(part) for part in error.absolute_path]):
            error = _innermost(error)
            fields.setdefault(".".join(map(str, error.absolute_path)) or "$", []).append(_error_text(error))
        if fields:
            fields = {path: "; ".join(messages) for path, messages in fields.items()}
            refusal = self.describe_refusal and self.describe_refusal(arguments, fields)
            raise DomainError("validation_error", refusal or "Operation arguments are invalid",
                              field_errors={path: _cut(message) for path, message in fields.items()})
        return arguments

    def validate_output(self, result):
        if result.status in ("ok", "accepted") and result.data is not None and any(schema_errors(self.output_schema, plain(result.data))):
            raise DomainError("invalid_result", "Operation result violates its registered output contract")
        return result


class OperationRegistry:
    def __init__(self, entries=()):
        self._entries: dict[str, CatalogEntry] = {}
        self._descriptors: dict[str, OperationDescriptor] = {}
        self._aliases: dict[str, str] = {}
        self._frozen = False
        for entry in entries:
            self.declare(entry)

    @property
    def frozen(self) -> bool:
        return self._frozen

    def freeze(self) -> OperationRegistry:
        self._frozen = True
        return self

    def _require_open(self):
        _check(not self._frozen, "Operation registry is frozen; registration belongs to trusted assembly")

    def _free(self, name):
        return OPERATION_NAME.fullmatch(name) and not self.known(name)

    def declare(self, entry: CatalogEntry) -> None:
        self._require_open()
        _check(self._entries.setdefault(entry.name, entry) == entry, f"Operation metadata conflict: {entry.name}")

    def register(self, descriptor: OperationDescriptor) -> None:
        self._require_open()
        name, declared = descriptor.name, self._entries.get(descriptor.name)
        _check(name not in self._descriptors, f"Operation already installed: {name}")
        _check(name not in self._aliases, "Operation name conflicts with an alias")
        _check(declared is None or descriptor.exposure <= declared.exposure
               and (declared.supports_signoff, declared.owner_only) == (descriptor.supports_signoff, descriptor.owner_only),
               f"Operation registration changes its authority metadata: {name}")
        for alias in descriptor.aliases:
            _check(self._free(alias), f"Invalid or duplicate operation alias: {alias}")
        self._entries[name] = replace(descriptor.metadata, proof=descriptor.proof or bool(declared and declared.proof))
        self._descriptors[name] = descriptor
        self._aliases.update(dict.fromkeys(descriptor.aliases, name))

    def add_retired_name(self, old: str, canonical: str) -> None:
        """Stored plans and jobs that name ``old`` run ``canonical``; no caller is offered the old name."""
        self._require_open()
        _check(canonical in self._descriptors, f"Operation is not installed: {canonical}")
        _check(self._free(old), f"Invalid or duplicate retired operation name: {old}")
        self._aliases[old] = canonical

    def canonical_name(self, name: str) -> str:
        if not self.known(name):
            raise DomainError("operation_unavailable", "Unknown operation")
        return self._aliases.get(name, name)

    def metadata(self, name: str) -> CatalogEntry:
        return self._entries[self.canonical_name(name)]

    def known(self, name: str) -> bool:
        return name in self._entries or name in self._aliases

    def get(self, name: str) -> OperationDescriptor:
        if descriptor := self._descriptors.get(self.canonical_name(name)):
            return descriptor
        raise DomainError("operation_unavailable", "Operation is not installed")

    def required_plugin_for(self, name: str) -> str | None:
        descriptor = self.get(name)
        return descriptor.plugin_aliases.get(name, descriptor.plugin_requirement)

    def bind_arguments(self, name: str, arguments, *, translate=None):
        """The arguments as the operation gets them. ``translate`` sees them with the alias bindings and before validation."""
        descriptor = self.get(name)
        if not isinstance(arguments, Mapping):
            return descriptor.validate(arguments)
        arguments = plain(arguments)
        for key, value in plain(descriptor.alias_bindings.get(name, {})).items():
            if arguments.setdefault(key, value) != value:
                raise DomainError("validation_error", "Alias has a fixed operation binding", field_errors={key: "fixed by alias"})
        arguments = descriptor.validate(translate(arguments) if translate else arguments)
        return descriptor.normalize_arguments(arguments) if descriptor.normalize_arguments else arguments

    def schema_for(self, name: str):
        descriptor = self.get(name)
        schema, fixed = plain(descriptor.input_schema), descriptor.alias_bindings.get(name, {})
        for key in fixed:
            schema.get("properties", {}).pop(key, None)
        if "required" in schema:
            schema["required"] = [key for key in schema["required"] if key not in fixed]
        return schema

    def entries(self) -> tuple[CatalogEntry, ...]:
        return tuple(entry for _, entry in sorted(self._entries.items()))

    def installed(self) -> tuple[OperationDescriptor, ...]:
        return tuple(descriptor for _, descriptor in sorted(self._descriptors.items()))
