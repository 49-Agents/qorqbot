"""What the host supplies to ``RelationshipOperations``.

* materials: ``filters`` (properties of ``context_items_list``), ``material_types`` and ``tags`` (schema); ``matches(value, args)``
  filters a resolved item; ``prepare`` and ``apply`` are the handlers of ``materials_update``.
* archive: ``prepare`` and ``apply`` of ``context_items_archive``.
* navigation: ``read(ctx, args, uow)`` of ``context_navigation_get``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any

from qorqut_operations.contracts import OPERATION_NAME
from qorqut_operations.items import KIND
from qorqut_operations.storage.assembly import TABLE_NAME, require

ROLE = {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"}
MaterialClassification = ItemArchive = ContextNavigation = Any


def _text(value, pattern=None):
    return isinstance(value, str) and bool(pattern.fullmatch(value) if pattern else value)


@dataclass(frozen=True)
class ReviewEdit:
    """An operation that a review can carry out on the reviewed item, which ``argument`` must name. The item is of ``item_kind``,
    or its record is in the table ``resource_type``."""

    item_kind: str | None
    argument: str
    resource_type: str | None = None
    apply_through_domain: bool = False  # by the handler of the operation; else as plain records

    def __post_init__(self):
        kind, table = self.item_kind, self.resource_type
        require(kind is None or _text(kind, KIND), "A review edit's item kind is a lowercase snake_case name")
        require(table is None or _text(table, TABLE_NAME), "A review edit's resource type is a table name")
        require(kind is not None or table is not None, "A review edit names the item kind or the resource type it may change")
        require(_text(self.argument), "A review edit names the argument that identifies the edited resource")
        require(type(self.apply_through_domain) is bool, "apply_through_domain is a boolean")


@dataclass(frozen=True)
class RelationshipPorts:
    roles: Mapping[str, tuple[str, str]]  # role: its label seen from the source, and from the target
    workflow_roles: Mapping[str, str]  # role: the text that names the only tool that may change it
    materials: MaterialClassification
    archive: ItemArchive
    navigation: ContextNavigation
    review_edits: Mapping[str, ReviewEdit]  # by operation name

    def __post_init__(self):
        def mapping(name, *, empty=False):
            value = getattr(self, name)
            require(isinstance(value, Mapping) and (value or empty), f"Required relationship port missing: {name}")
            return dict(value)

        def provides(name, methods, attributes=()):
            port = getattr(self, name)
            require(port is not None, f"Required relationship port missing: {name}")
            missing = [method for method in methods if not callable(getattr(port, method, None))]
            missing += [attribute for attribute in attributes if getattr(port, attribute, None) is None]
            require(not missing, f"Relationship port {name} must provide {', '.join(missing)}")

        roles, valid_role = mapping("roles"), re.compile(ROLE["pattern"])
        require(all(_text(role, valid_role) and isinstance(labels, (tuple, list)) and len(labels) == 2 and all(map(_text, labels))
                    for role, labels in roles.items()), "Roles map a snake_case role to its label and inverse label")
        workflow = mapping("workflow_roles", empty=True)
        require(all(map(_text, workflow.values())) and workflow.keys() <= roles.keys(),
                "Workflow roles name a known role and the dedicated tool text that changes it")
        provides("materials", ("matches", "prepare", "apply"), ("filters", "material_types", "tags"))
        materials, types = self.materials, self.materials.material_types
        require(isinstance(materials.filters, Mapping) and isinstance(materials.tags, Mapping) and not isinstance(types, (str, bytes))
                and types and all(isinstance(value, str) for value in types),
                "Relationship port materials must provide filter and tag schemas and the type enum")
        provides("archive", ("prepare", "apply"))
        provides("navigation", ("read",))
        edits = mapping("review_edits")
        require(all(_text(name, OPERATION_NAME) and type(edit) is ReviewEdit for name, edit in edits.items()),
                "Review edits map operation names to typed ReviewEdit values")
        roles = {role: tuple(labels) for role, labels in roles.items()}
        for name, value in (("roles", roles), ("workflow_roles", workflow), ("review_edits", edits)):
            object.__setattr__(self, name, MappingProxyType(value))
