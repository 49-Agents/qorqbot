"""Known operation metadata and installed, typed domain implementations."""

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

from qorqut_operations.contracts import DomainError, OPERATION_NAME, canonical_bytes, freeze, plain

# Schemas that already passed the Draft 2020-12 metaschema, least recently used first. Only successes are kept.
SCHEMA_CHECK_CACHE_LIMIT = 2048
_CHECKED_SCHEMAS: OrderedDict[bytes, None] = OrderedDict()
_CHECKED_SCHEMAS_LOCK = threading.Lock()
_CHECKED_SCHEMAS_PID = os.getpid()


def _load_cache_enabled() -> bool:
    """``QORQUT_DISABLE_LOAD_CACHE=1`` turns this cache off, so every schema is checked again.

    The value is read per call so a test can turn the cache on and off inside one process."""
    return os.environ.get("QORQUT_DISABLE_LOAD_CACHE") != "1"


def check_schema_cached(schema) -> None:
    """Raise unless ``schema`` is a valid Draft 2020-12 schema, checking each distinct schema once per process.

    The key is the schema's complete canonical JSON, never its identity or an operation name, so a changed schema is
    a different key and an equivalent one built elsewhere is a hit. A miss validates a value decoded from the key
    itself; an invalid schema is checked, and rejected, every time. ``QORQUT_DISABLE_LOAD_CACHE=1`` checks every
    schema every time, exactly as an empty cache does.
    """
    canonical = canonical_bytes(schema)
    key = hashlib.sha256(canonical).digest()
    if _load_cache_enabled():
        _reset_schema_cache_after_fork()
        with _CHECKED_SCHEMAS_LOCK:
            if key in _CHECKED_SCHEMAS:
                _CHECKED_SCHEMAS.move_to_end(key)
                return
    Draft202012Validator.check_schema(json.loads(canonical))
    if _load_cache_enabled():
        _reset_schema_cache_after_fork()
        with _CHECKED_SCHEMAS_LOCK:
            _CHECKED_SCHEMAS[key] = None
            _CHECKED_SCHEMAS.move_to_end(key)
            while len(_CHECKED_SCHEMAS) > SCHEMA_CHECK_CACHE_LIMIT:
                _CHECKED_SCHEMAS.popitem(last=False)


def _reset_schema_cache_after_fork() -> None:
    """Discard inherited checks and replace a lock that may belong to a vanished thread."""
    global _CHECKED_SCHEMAS, _CHECKED_SCHEMAS_LOCK, _CHECKED_SCHEMAS_PID
    if _CHECKED_SCHEMAS_PID != os.getpid():
        _CHECKED_SCHEMAS = OrderedDict()
        _CHECKED_SCHEMAS_LOCK = threading.Lock()
        _CHECKED_SCHEMAS_PID = os.getpid()


@dataclass(frozen=True)
class CatalogEntry:
    name: str
    supports_signoff: bool
    effect_kind: str
    exposure: frozenset[str] = field(default_factory=lambda: frozenset({"mcp", "dashboard", "worker"}))
    owner_only: bool = False
    # A successful result of this operation proves that the thing it is about was changed, so its receipt gets a public ID
    # (``records/receipt_ids.py``). This flag is the only place that says so; an operation that records what its caller
    # says (a comment, a note on what was done) is never proof.
    proof: bool = False

    def __post_init__(self):
        if not OPERATION_NAME.fullmatch(self.name):
            raise ValueError("Operation names must be snake_case")
        if self.effect_kind not in ("read", "records", "files", "job", "compound"):
            raise ValueError("Unknown operation effect kind")
        if self.effect_kind == "read" and self.supports_signoff:
            raise ValueError("Read operations cannot require signoff")
        if self.owner_only and "mcp" in self.exposure:
            raise ValueError("Owner-only operations cannot be agent tools")
        object.__setattr__(self, "exposure", frozenset(self.exposure))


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
    scope_kinds: frozenset[str] = field(default_factory=lambda: frozenset({"project"}))
    exposure: frozenset[str] = field(default_factory=lambda: frozenset({"mcp", "dashboard", "worker"}))
    owner_only: bool = False
    # The human installation owner may name a record of an ARCHIVED project in this operation's plan (to keep or release it). Every
    # other operation leaves archived projects out of the owner's reach.
    owner_reaches_archived: bool = False
    # Selected dashboard/worker routes may be callable through the
    # authenticated owner route without becoming ordinary agent MCP tools.
    owner_session: bool = False
    plugin_requirement: str | None = None
    global_capability: str | None = None
    derived_effects: tuple[str, ...] = ()
    signoff_category: str = "internal_change"
    description: str = ""
    read: Callable | None = None
    prepare: Callable | None = None
    apply: Callable | None = None
    validate_targets: Callable | None = None
    # ``validate_targets`` reads this installation only, never a provider, so waiting approvals are checked with it too.
    local_check: bool = False
    # Optional owner amendment: rebuild a pending plan, never apply or approve it.
    editable_fields: tuple[str, ...] = ()
    revise: Callable | None = None
    # The owner may reject this operation's Signoff without a note (normally a rejection needs one).
    rejection_note_optional: bool = False
    # Provider calls run after authorization, outside any transaction, before apply's short write transaction.
    external: Callable | None = None
    # Optional delivery phase for a prepared record action, called outside write transactions before apply.
    deliver: Callable | None = None
    # Identity rows this operation re-derives in full inside validate_targets, so
    # the engine must not also compare their revision counters.  Declaring a type
    # here is a statement that approval re-checks the same facts from current
    # state; an operation that only reads such a row while deciding must not.
    rederived_basis: frozenset[str] = field(default_factory=frozenset)
    resolve_namespace: Callable | None = None
    # Optional, for every caller except an internal worker: ``(context, arguments, uow) -> (arguments, namespace | None)``. Finds the owning
    # namespace of the record an argument names when the caller selected no project, before namespace resolution,
    # authorization and idempotency hashing (see ``Application._locate``). ``None`` keeps the caller's own selection; it
    # may refuse. The arguments it returns may differ from the caller's in two ways only: the identifier it looked up in
    # its stored form, and, for an operation that selects Global through an argument, that argument stating the Global
    # scope it found (the Signoff tools' ``scope``), returned with namespace ``global``. Never consulted for a prepared plan.
    locate_scope: Callable | None = None
    # Optional, for every caller: ``(application, context, arguments, uow) -> arguments``. Writes the project into each
    # record reference in the arguments that names none (``records/references.py``), before ``locate_scope``, namespace
    # resolution, authorization and idempotency hashing, so the call is the one with full references in every respect.
    # It changes nothing else and never refuses. Never consulted for a prepared plan.
    complete_references: Callable | None = None
    # Optional: ``(arguments, field_errors) -> str | None``. The operation's own one-line explanation of a schema
    # rejection it can state more plainly than "Operation arguments are invalid", naming the field to fix by its
    # argument path (the generic path keeps the field in ``field_errors`` and loses it in the message). ``None`` keeps
    # the generic message, and so does a refusal the explanation does not recognise.
    describe_refusal: Callable | None = None
    # Optional current-authority check run before a saved idempotency receipt is returned: (context, arguments, result, uow).
    # It may only refuse; a replay never reapplies the mutation. Absent for operations whose receipts carry no private data.
    replay_validator: Callable | None = None
    external_read: bool = False
    # Optional second entry point for a read: ``(context, arguments, options)``. With it set the engine closes the
    # read unit before calling it, so a provider call holds no pooled connection; ``read`` stays required and is
    # unchanged for the callers that read inside a unit of their own.
    read_outside: Callable | None = None
    transport_only: bool = False
    # How many times the server itself runs the call again when storage was busy or a stored revision moved under it. The
    # failed attempt rolled back whole. Never set on an operation with a provider call.
    server_retries: int = 0
    # False for a write that never reads ``expected_revision``: the tool schema then does not offer that option.
    takes_revision: bool = True
    # The operation queues one job that sends a message or an email, so the call may say before which time it must not go
    # out (``InvocationOptions.not_before``).
    sends: bool = False
    # Read-only widening of the Global gate. A caller in the global namespace is admitted when it holds
    # ``global_capability`` OR one capability named here. The primary stays required of every declaration (it is what
    # project policy, catalogs and bindings continue to name); an empty set, the default, leaves a descriptor exactly as
    # before. Allowed only on a plain read with no composed effects, never on a mutation or platform action.
    global_read_capability_alternatives: frozenset[str] = field(default_factory=frozenset)
    # The standing mode an operation takes when neither the agent's explicit override nor its role default names it.
    # Only a provider package that is selected for the installation declares this for its own operations; access
    # still requires every other gate (plugin grant, global capability, scope), so it never grants by itself.
    default_mode: str | None = None
    # Compatibility aliases are normalized before hashing, authorization and plan binding.
    normalize_arguments: Callable | None = None
    # Public vocabulary only: called after execution/replay, never on durable receipts or plans.
    project_result: Callable | None = None
    # Optional, for a staged operation: ``(context, plan, error, uow)``, called in the unit that records a failed
    # application, after the applying transaction rolled back. It writes what must survive that rollback and returns True
    # when the effect may exist; if it raises, its own writes are undone and the failure is still recorded.
    apply_failed: Callable | None = None
    # The catalog flag of an operation that no ``CatalogEntry`` declares beforehand (``CatalogEntry.proof``).
    proof: bool = False

    def __post_init__(self):
        CatalogEntry(self.name, self.supports_signoff, self.effect_kind, self.exposure, self.owner_only)
        if type(self.version) is not int or self.version < 1:
            raise ValueError("Operation version must be positive")
        if self.external is not None and self.supports_signoff:
            raise ValueError("External provider phases cannot be staged for signoff")
        if self.deliver is not None and (self.effect_kind != "records" or self.transport_only or self.external is not None):
            raise ValueError("Delivery phases require a local record mutation without an external phase")
        if self.transport_only:
            if (self.exposure != {"mcp"} or self.supports_signoff or self.effect_kind != "compound"
                    or any(handler is not None for handler in (self.read, self.prepare, self.apply))):
                raise ValueError("Transport-only descriptors require MCP-only compound metadata without domain handlers or blanket signoff")
        elif self.effect_kind == "read":
            if self.read is None or self.prepare is not None or self.apply is not None:
                raise ValueError("Read descriptors require only a read handler")
        elif self.prepare is None or self.apply is None or self.read is not None:
            raise ValueError("Mutation descriptors require prepare and apply handlers")
        if self.read_outside is not None and self.effect_kind != "read":
            raise ValueError("Only a read operation may run its handler outside the database unit")
        if self.signoff_category not in {"internal_change", "platform_action"}:
            raise ValueError("Unknown Signoff category")
        if self.signoff_category == "platform_action" and (not self.supports_signoff or self.effect_kind == "read"):
            raise ValueError("Platform proposals require exact-change Signoff support")
        schema = plain(self.input_schema)
        if schema.get("type") != "object":
            raise ValueError("Operation inputs must be objects")
        if schema.get("additionalProperties", False) is not False:
            raise ValueError("Operation inputs must reject unknown top-level fields")
        schema["additionalProperties"] = False
        check_schema_cached(schema)
        check_schema_cached(plain(self.output_schema))
        object.__setattr__(self, "input_schema", freeze(schema))
        object.__setattr__(self, "output_schema", freeze(self.output_schema))
        for name in ("scope_kinds", "exposure"):
            object.__setattr__(self, name, frozenset(getattr(self, name)))
        for name in ("aliases", "derived_effects"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if set(self.plugin_aliases) - set(self.aliases) or set(self.alias_bindings) - set(self.aliases):
            raise ValueError("Alias grants and bindings must refer to declared aliases")
        object.__setattr__(self, "plugin_aliases", freeze(self.plugin_aliases))
        object.__setattr__(self, "alias_bindings", freeze(self.alias_bindings))
        if not self.scope_kinds or not self.scope_kinds <= {"project", "global", "agent_workspace"}:
            raise ValueError("Unknown operation scope kind")
        alternatives = self.global_read_capability_alternatives
        if isinstance(alternatives, (str, bytes)):
            raise ValueError("Alternative global capabilities are a set of names")
        alternatives = frozenset(alternatives)
        if alternatives:
            if (self.effect_kind != "read" or self.read is None or self.supports_signoff or self.derived_effects
                    or self.signoff_category != "internal_change" or self.owner_only or self.transport_only):
                raise ValueError("Alternative global capabilities are allowed only on plain read operations")
            if not self.global_capability or "global" not in self.scope_kinds:
                raise ValueError("Alternative global capabilities require the primary capability on a Global-capable operation")
            if any(not isinstance(item, str) or not item or item == self.global_capability for item in alternatives):
                raise ValueError("Alternative global capabilities must be other, nonempty names")
        object.__setattr__(self, "global_read_capability_alternatives", alternatives)
        if self.default_mode is not None:
            if self.default_mode not in {"allow", "signoff", "deny"}:
                raise ValueError("Unknown default permission mode")
            if self.default_mode == "signoff" and not self.supports_signoff:
                raise ValueError("A default signoff mode requires exact-change Signoff support")
            if self.owner_only and self.default_mode != "deny":
                raise ValueError("Owner-only operations cannot default to an agent grant")

    @property
    def metadata(self) -> CatalogEntry:
        return CatalogEntry(self.name, self.supports_signoff, self.effect_kind, self.exposure, self.owner_only, self.proof)

    def global_capability_selected(self, granted) -> str | None:
        """The one declared capability that admits a caller holding ``granted``: the primary when held, otherwise the
        first (by name) held alternative, else ``None``. The single eligibility rule shared by namespace validation,
        policy resolution and discovery; composed effects and mutations only ever honour the primary."""
        if self.global_capability in granted:
            return self.global_capability
        return next((item for item in sorted(self.global_read_capability_alternatives) if item in granted), None)

    def global_capability_evidence(self, granted) -> dict[str, Any]:
        """Policy-binding evidence of the capability gate; alternatives appear only on descriptors that declare them."""
        evidence: dict[str, Any] = {"global_capability": self.global_capability}
        if self.global_read_capability_alternatives:
            evidence["global_capability_alternatives"] = sorted(self.global_read_capability_alternatives)
            evidence["global_capability_selected"] = self.global_capability_selected(granted)
        return evidence

    @cached_property
    def project_policy(self):
        """Reuse immutable operation metadata; authority is still resolved per call."""
        return (replace(self, global_capability=None, global_read_capability_alternatives=frozenset())
                if self.global_capability else self)

    def validate(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        try:
            arguments = plain(arguments)
        except ValueError as exc:
            raise DomainError("validation_error", str(exc)) from exc
        errors = sorted(Draft202012Validator(plain(self.input_schema), format_checker=FormatChecker()).iter_errors(arguments),
                        key=lambda e: tuple(str(x) for x in e.absolute_path))
        if errors:
            fields = {}
            for error in errors:
                while error.context:
                    nested = best_match([error])
                    if nested is error:
                        # best_match leaves equal-ranked alternatives at the enclosing oneOf/anyOf.
                        depth = max(len(item.absolute_path) for item in error.context)
                        nested = best_match(item for item in error.context if len(item.absolute_path) == depth)
                    error = nested
                path = '.'.join(str(x) for x in error.absolute_path) or '$'
                message = error.message
                if isinstance(error.instance, (dict, list)):
                    message = message.replace(repr(error.instance), 'an object' if isinstance(error.instance, dict) else 'an array')
                elif isinstance(error.instance, str) and len(repr(error.instance)) > 200:
                    message = message.replace(repr(error.instance), 'the value')
                fields.setdefault(path, []).append(message[:297] + '...' if len(message) > 300 else message)
            # Required/extra-field errors share the same object path. A dict
            # comprehension silently kept only the final missing field.
            fields = {path: '; '.join(messages) for path, messages in fields.items()}
            # The operation may say its own refusal in one line, naming the field to fix (``describe_refusal``).
            refusal = self.describe_refusal(arguments, fields) if self.describe_refusal is not None else None
            raise DomainError("validation_error", refusal or "Operation arguments are invalid", field_errors={
                path: message[:297] + '...' if len(message) > 300 else message for path, message in fields.items()})
        return arguments

    def validate_output(self, result):
        if result.status not in ("ok", "accepted") or result.data is None:
            return result
        errors = list(Draft202012Validator(plain(self.output_schema), format_checker=FormatChecker()).iter_errors(plain(result.data)))
        if errors:
            raise DomainError("invalid_result", "Operation result violates its registered output contract")
        return result


class OperationRegistry:
    """Trusted operation metadata and handlers. Registration belongs to assembly code, never to a caller:
    ``freeze`` ends it, so nothing can be declared or installed once the application serves traffic."""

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

    def _require_open(self) -> None:
        if self._frozen:
            raise ValueError("Operation registry is frozen; registration belongs to trusted assembly")

    def declare(self, entry: CatalogEntry) -> None:
        self._require_open()
        old = self._entries.get(entry.name)
        if old is not None and old != entry:
            raise ValueError(f"Operation metadata conflict: {entry.name}")
        self._entries[entry.name] = entry

    def register(self, descriptor: OperationDescriptor) -> None:
        self._require_open()
        if descriptor.name in self._descriptors:
            raise ValueError(f"Operation already installed: {descriptor.name}")
        if descriptor.name in self._aliases:
            raise ValueError("Operation name conflicts with an alias")
        old = self._entries.get(descriptor.name)
        if old is not None and (old.supports_signoff != descriptor.supports_signoff
                                or old.owner_only != descriptor.owner_only
                                or not descriptor.exposure <= old.exposure):
            raise ValueError(f"Operation registration changes its authority metadata: {descriptor.name}")
        for alias in descriptor.aliases:
            if not OPERATION_NAME.fullmatch(alias) or alias in self._aliases or alias in self._entries:
                raise ValueError(f"Invalid or duplicate operation alias: {alias}")
        self._entries[descriptor.name] = replace(descriptor.metadata, proof=descriptor.proof or bool(old and old.proof))
        self._descriptors[descriptor.name] = descriptor
        self._aliases.update({alias: descriptor.name for alias in descriptor.aliases})

    def add_retired_name(self, old: str, canonical: str) -> None:
        """Make ``old``, the name an installed operation had before it was renamed, resolve to that operation.

        Only ``known``, ``canonical_name``, ``get`` and what they serve see it: a stored plan, a queued job or a call that
        still names the old operation runs the installed one. It is declared by no descriptor, so it is never an alias a
        caller is offered, and it can take the place of no name the registry already has."""
        self._require_open()
        if canonical not in self._descriptors:
            raise ValueError(f"Operation is not installed: {canonical}")
        if not OPERATION_NAME.fullmatch(old) or old in self._entries or old in self._aliases:
            raise ValueError(f"Invalid or duplicate retired operation name: {old}")
        self._aliases[old] = canonical

    def canonical_name(self, name: str) -> str:
        canonical = self._aliases.get(name, name)
        if canonical not in self._entries:
            raise DomainError("operation_unavailable", "Unknown operation")
        return canonical

    def metadata(self, name: str) -> CatalogEntry:
        return self._entries[self.canonical_name(name)]

    def known(self, name: str) -> bool:
        return name in self._entries or name in self._aliases

    def get(self, name: str) -> OperationDescriptor:
        name = self.canonical_name(name)
        if name not in self._descriptors:
            raise DomainError("operation_unavailable", "Operation is not installed")
        return self._descriptors[name]

    def required_plugin_for(self, name: str) -> str | None:
        descriptor = self.get(name)
        return descriptor.plugin_aliases.get(name, descriptor.plugin_requirement)

    def bind_arguments(self, name: str, arguments, *, translate=None):
        """The call's arguments as the operation receives them: alias bindings, then ``translate`` (which the application
        sets to the public-id translation, so what validates, hashes and plans is always the internal id), then the
        operation's own validation and normalization."""
        descriptor = self.get(name)
        if not isinstance(arguments, Mapping):
            return descriptor.validate(arguments)
        arguments = plain(arguments)
        for key, value in descriptor.alias_bindings.get(name, {}).items():
            if key in arguments and arguments[key] != plain(value):
                raise DomainError("validation_error", "Alias has a fixed operation binding", field_errors={key: "fixed by alias"})
            arguments[key] = plain(value)
        if translate is not None:
            arguments = translate(arguments)
        arguments = descriptor.validate(arguments)
        return descriptor.normalize_arguments(arguments) if descriptor.normalize_arguments else arguments

    def schema_for(self, name: str):
        descriptor = self.get(name)
        schema = plain(descriptor.input_schema)
        fixed = descriptor.alias_bindings.get(name, {})
        for key in fixed:
            schema.get("properties", {}).pop(key, None)
        if "required" in schema:
            schema["required"] = [key for key in schema["required"] if key not in fixed]
        return schema

    def entries(self) -> tuple[CatalogEntry, ...]:
        return tuple(self._entries[name] for name in sorted(self._entries))

    def installed(self) -> tuple[OperationDescriptor, ...]:
        return tuple(self._descriptors[name] for name in sorted(self._descriptors))


Registry = OperationRegistry
