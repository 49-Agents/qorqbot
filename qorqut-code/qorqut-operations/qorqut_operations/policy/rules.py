from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields

from qorqut_operations.contracts import DomainError, PolicyDecision

# (name, defaults, overrides, registry, *, role_id, scope, resolve) -> PolicyDecision, or None to leave it to the next rule.
# ``resolve(other_operation, scope="project")`` resolves another operation under the same maps.
PolicyRule = Callable[..., "PolicyDecision | None"]


@dataclass(frozen=True)
class PolicyRules:
    """What the domains add, in their order, before and after the agent's override and after the role default."""

    before_override: tuple[PolicyRule, ...] = ()
    after_override: tuple[PolicyRule, ...] = ()
    after_default: tuple[PolicyRule, ...] = ()

    def __post_init__(self):
        for item in fields(self):
            rules = tuple(getattr(self, item.name))
            if not all(map(callable, rules)):
                raise ValueError(f"{item.name} must be callable policy rules")
            object.__setattr__(self, item.name, rules)


def validate_modes(values, registry):
    def refuse(message):
        raise DomainError("invalid_policy", message)

    if not isinstance(values, Mapping):
        refuse("Permission rules must be an operation map")
    for name, mode in values.items():
        known = registry.known(name)
        if not known and mode == "deny":
            continue  # it denies a tool that is not installed here
        if not known or registry.canonical_name(name) != name:
            refuse("Permission rules require known canonical operation IDs")
        if mode not in ("allow", "signoff", "deny"):
            refuse("Unknown permission mode")
        metadata = registry.metadata(name)
        if mode == "signoff" and not metadata.supports_signoff:
            refuse("This operation cannot support exact-change signoff")
        if mode != "deny" and metadata.owner_only:
            refuse("Owner-only decisions cannot be granted to an agent or worker")


def resolve_operation_policy(operation_name, defaults, overrides, registry, *, rules: PolicyRules, role_id=None, scope="project"):
    """The first decision wins. ``scope`` is "project" or "global" and means something to the contributed rules only."""
    if not isinstance(rules, PolicyRules):
        raise TypeError("Policy resolution requires the trusted PolicyRules of the composed domains")
    validate_modes(defaults, registry)
    validate_modes(overrides, registry)
    if registry.known(operation_name):
        name = registry.canonical_name(operation_name)
        if registry.metadata(name).owner_only:
            return PolicyDecision("deny", "owner_only")

        def resolve(other, scope="project"):
            return resolve_operation_policy(other, defaults, overrides, registry, rules=rules, role_id=role_id, scope=scope)

        for phase, modes, provenance in ((rules.before_override, overrides, "agent_override"),
                                         (rules.after_override, defaults, "role_default"), (rules.after_default, {}, "")):
            for rule in phase:
                decision = rule(name, defaults, overrides, registry, role_id=role_id, scope=scope, resolve=resolve)
                if isinstance(decision, PolicyDecision):
                    return decision
                if decision is not None:
                    raise DomainError("invalid_policy", "A policy rule returned an invalid decision")
            if name in modes:
                return PolicyDecision(modes[name], provenance)
    return PolicyDecision("deny", "fallback")
