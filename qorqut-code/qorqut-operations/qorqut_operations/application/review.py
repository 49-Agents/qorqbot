from __future__ import annotations

from dataclasses import dataclass, field
import json
from types import MappingProxyType
from typing import Mapping

from qorqut_operations.contracts import DomainError, _check, _convert


@dataclass(frozen=True)
class BoundResource:
    """A resource whose id, or the field ``json_key`` of its composite id, is the value of an operation argument."""

    argument: str
    json_key: str | None = None

    def matches(self, resource, arguments) -> bool:
        wanted, identity = arguments.get(self.argument), resource.resource_id
        if self.json_key is not None:
            try:
                fields = json.loads(identity)
            except (ValueError, TypeError):
                return False
            identity = fields.get(self.json_key) if isinstance(fields, dict) else None
        return wanted is not None and identity == wanted


@dataclass(frozen=True)
class ReviewScopeException:
    """Lets a Global plan of ``operations`` change project content: any resource of ``resource_types``, and those of
    ``bound_resources`` (by type) that match."""

    operations: frozenset[str]
    resource_types: frozenset[str] = frozenset()
    bound_resources: Mapping[str, BoundResource] = field(default_factory=dict)
    principal_kinds: frozenset[str] | None = None  # None: any

    def __post_init__(self):
        _check(self.operations and all(isinstance(name, str) for name in self.operations), "A review exception names its operations")
        _convert(self, dict, "bound_resources")
        _check(all(isinstance(value, BoundResource) for value in self.bound_resources.values()),
               "Bound resources must be BoundResource values")
        _convert(self, MappingProxyType, "bound_resources")
        _convert(self, frozenset, "operations", "resource_types")
        if self.principal_kinds is not None:
            _convert(self, frozenset, "principal_kinds")

    def permits(self, context, plan, resource) -> bool:
        if (plan.operation_name not in self.operations
                or self.principal_kinds is not None and context.principal_kind not in self.principal_kinds):
            return False
        bound = self.bound_resources.get(resource.resource_type)
        return resource.resource_type in self.resource_types or bound is not None and bound.matches(resource, plan.arguments)


def review_scope(context, plan, exceptions=()):
    """Where ``plan`` is reviewed: with what it targets."""
    kind, _, project = plan.target_namespace.partition(":")
    if kind == "project" and project:
        return {"kind": "project", "project_id": project}
    for change in plan.changes:
        if change.resource.project_id and not any(exception.permits(context, plan, change.resource) for exception in exceptions):
            raise DomainError("invalid_plan", "Project content requires a separate project-owned proposal")
    return {"kind": "global"}
