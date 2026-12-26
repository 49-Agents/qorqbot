from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from qorqut_operations.contracts import ArtifactRef, DomainError, freeze, plain

from qorqut import retired_operations
from qorqut.catalog.packages import ID, VERSION, validate_policy

GLOBAL_CAPABILITIES = frozenset({
    "coordinate_projects", "read_global_context", "read_agent_experience", "manage_calendar",
    "manage_shared_instructions", "publish_roles", "publish_plugins", "manage_global_routines",
    "manage_ecosystem_agents", "manage_agentic_layer"})
# A saved or inactive profile may still hold these names; they authorize nothing and are never granted.
RETIRED_GLOBAL_CAPABILITIES = frozenset({
    "manage_ideas", "manage_project_setup", "read_personal_context", "manage_personal_context",
    "write_project_strategy", "manage_delegated_assignments"})
# Grants of optional provider packages, kept in a saved profile after the package is removed.
_OPTIONAL_CAPABILITIES = frozenset({"manage_fastmail", "manage_gmail"})


def _record(properties, required=None):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties) if required is None else required, "properties": properties}


def _text(maximum, minimum=None):
    return {"type": "string", **({} if minimum is None else {"minLength": minimum}), "maxLength": maximum}


def scope_schema(capabilities):
    return _record({"kind": {"const": "ecosystem"}, "global_capabilities": {
        "type": "array", "items": {"enum": sorted(capabilities)}, "uniqueItems": True}})


REFERENCE_SCHEMA = _record({"id": ID, "version": VERSION,
                            "digest": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}})
PLUGIN_GRANT_SCHEMA = _record({**REFERENCE_SCHEMA["properties"], "config": {"type": "object"}})
PROFILE_SCHEMA = _record({
    "schema_version": {"const": 2},
    "generated": {"const": True},
    "agent_id": {"type": "string", "format": "uuid"},
    "profile_revision": {"type": "integer", "minimum": 1},
    "name": ID,
    "display_name": _text(100, 1),
    "status": {"enum": ["active", "inactive"]},
    "runtime": {"enum": ["claude-code", "codex"]},
    "role": REFERENCE_SCHEMA,
    "scope": scope_schema(GLOBAL_CAPABILITIES),
    "assignment_brief": _text(600, 1),
    "plugins": {"type": "array", "items": PLUGIN_GRANT_SCHEMA, "maxItems": 20},
    "tool_policy": _record({"overrides": {"type": "object",
                                          "additionalProperties": {"enum": ["allow", "signoff", "deny"]}}}),
    "presentation": {"type": "object", "additionalProperties": False,
                     "properties": {"icon": _text(50), "color": _text(50)}},
    "created_at": {"type": "string", "format": "date-time"}})
PROFILE_SCHEMA["required"].remove("generated")


@dataclass(frozen=True)
class AgentScope:
    kind: str
    global_capabilities: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> AgentScope:
        return cls(value["kind"], tuple(value.get("global_capabilities", ())))

    def to_dict(self) -> dict:
        return {"kind": self.kind, "global_capabilities": list(self.global_capabilities)}


@dataclass(frozen=True)
class AgentProfile:
    data: Mapping[str, Any]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any], registry: Any, *, stored: bool = False) -> AgentProfile:
        """``stored=True`` reads a saved profile: it, like any inactive one, may still hold a retired capability."""
        def invalid(message):
            return DomainError("invalid_profile", message)

        data = plain(value)
        fields = data if isinstance(data, dict) else {}
        if isinstance(policy := fields.get("tool_policy"), dict):
            # Settings under a tool's former name move to its present one; those of a removed tool are dropped.
            renamed = retired_operations.translate_overrides(policy.get("overrides"), registry)
            data["tool_policy"] = {**policy, "overrides": retired_operations.without_removed(renamed, registry)}
        capabilities = GLOBAL_CAPABILITIES | frozenset(getattr(registry, "extension_global_capabilities", ()))
        if stored or fields.get("status") == "inactive":
            capabilities |= RETIRED_GLOBAL_CAPABILITIES | _OPTIONAL_CAPABILITIES
        schema = {**PROFILE_SCHEMA, "properties": {**PROFILE_SCHEMA["properties"], "scope": scope_schema(capabilities)}}
        error = min(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(data),
                    key=lambda found: str(found.path), default=None)
        if error:
            raise invalid(error.message)
        data.pop("generated", None)
        if str(UUID(data["agent_id"])) != data["agent_id"]:
            raise invalid("Profile IDs must be canonical UUIDs")
        if not (data["assignment_brief"].strip() and data["display_name"].strip()):
            raise invalid("Display name and assignment cannot be blank")
        if len({grant["id"] for grant in data["plugins"]}) < len(data["plugins"]):
            raise invalid("Plugin grants must have unique IDs")
        overrides = data["tool_policy"]["overrides"]
        validate_policy(overrides, registry)
        for name, mode in overrides.items():
            # A deny of a tool this installation does not have is kept: it holds again when its extension returns.
            if mode != "deny" and registry.known(name) and registry.metadata(name).owner_only:
                raise invalid(f"Owner-only operation cannot be granted: {name}")
        data["plugins"].sort(key=lambda grant: grant["id"])
        data["scope"]["global_capabilities"].sort()
        return cls(freeze(data))

    @property
    def agent_id(self) -> str:
        return self.data["agent_id"]

    @property
    def revision(self) -> int:
        return self.data["profile_revision"]

    @property
    def scope(self) -> AgentScope:
        return AgentScope.from_dict(self.data["scope"])

    @property
    def role(self) -> ArtifactRef:
        return ArtifactRef(**self.data["role"])

    def to_dict(self, *, generated: bool = False) -> dict:
        return {**plain(self.data), **({"generated": True} if generated else {})}


@dataclass(frozen=True)
class EffectiveAgentConfig:
    data: Mapping[str, Any]

    def __post_init__(self):
        object.__setattr__(self, "data", freeze(self.data))

    @property
    def effective_config_id(self) -> str:
        return self.data["effective_config_id"]

    def to_dict(self) -> dict:
        return plain(self.data)
