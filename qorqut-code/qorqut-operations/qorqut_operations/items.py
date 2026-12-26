from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any

from qorqut_operations.application.engine import Application
from qorqut_operations.application.plans import IDENTITY, schema
from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.assembly import OWNER, require

KIND = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Lists and graphs skip an item whose lookup refuses with one of these.
UNAVAILABLE = frozenset({"busy", "document_unavailable", "forbidden", "invalid_assignee", "not_found", "operation_unavailable"})
# Host objects with the methods that ``ItemResolver`` passes on under the same names. A lookup authorizes its own reads (with
# ``authorize_item_read``) and adds the targets it read to a given plan builder; candidates are not authorized yet.
ItemLookup = ItemCandidates = Any


def item_revision(row: Mapping[str, Any]):
    return next((row[name] for name in ("revision", "status_revision", "record_revision") if name in row), 1)


def authorize_item_read(application, ctx, operation: str, uow) -> None:
    descriptor = application.registry.get(operation)
    if ctx.project_id is not None and descriptor.global_capability and "project" in descriptor.scope_kinds:
        descriptor = descriptor.project_policy
    if application.policy.resolve(ctx, descriptor, (), uow).mode != "allow":
        raise DomainError("forbidden", "The item's read operation is not permitted")


@dataclass(frozen=True)
class ItemContribution:
    owner: str
    kinds: tuple[str, ...]
    lookup: ItemLookup

    def __post_init__(self):
        require(isinstance(self.owner, str) and OWNER.fullmatch(self.owner), "An item contribution requires a lowercase owner name")
        require(isinstance(self.kinds, tuple) and self.kinds, "An item contribution names a nonempty tuple of item kinds")
        require(all(isinstance(kind, str) and KIND.fullmatch(kind) for kind in self.kinds),
                "Item kinds are lowercase snake_case names")
        require(len(set(self.kinds)) == len(self.kinds), "An item contribution lists each kind once")
        missing = [name for name in ("resource", "resolve", "relationship_item", "fingerprint")
                   if not callable(getattr(self.lookup, name, None))]
        require(not missing, f"Item lookup for {self.owner} must provide {', '.join(missing)}")


class ItemResolver:
    __slots__ = ("_application", "_contributions", "_lookups", "_candidates", "_item_schema")

    def __init__(self, application, contributions: Sequence[ItemContribution], *, candidates: ItemCandidates):
        require(isinstance(application, Application) and application.policy is not None,
                "The item resolver needs the Application, with its policy, that authorizes item reads")
        require(not isinstance(contributions, (str, bytes, Mapping)), "Item contributions are a sequence of ItemContribution values")
        contributions = tuple(contributions)
        require(contributions and all(type(value) is ItemContribution for value in contributions),
                "Item contributions are typed values made by trusted assembly code")
        require(callable(getattr(candidates, "candidates", None)), "The item resolver needs an item candidates port providing candidates")
        require(len({value.owner for value in contributions}) == len(contributions),
                "An item contribution is already registered for this owner")
        self._lookups = {}
        for contribution in contributions:
            for kind in contribution.kinds:
                require(kind not in self._lookups, f"Item kind already registered: {kind}")
                self._lookups[kind] = contribution.lookup
        self._application, self._contributions, self._candidates = application, contributions, candidates
        self._item_schema = schema({"type": {"enum": list(self._lookups)}, "id": IDENTITY}, ("type", "id"))

    @property
    def application(self):
        return self._application

    @property
    def contributions(self) -> tuple[ItemContribution, ...]:
        return self._contributions

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(self._lookups)

    @property
    def item_schema(self) -> dict[str, Any]:
        return deepcopy(self._item_schema)

    def _lookup(self, item):
        if item["type"] not in self._lookups:
            raise DomainError("not_found", "Context item does not exist in this project")
        return self._lookups[item["type"]]

    def authorize(self, ctx, operation: str, uow) -> None:
        authorize_item_read(self._application, ctx, operation, uow)

    def resource(self, ctx, item, uow):
        return self._lookup(item).resource(ctx, item, uow)

    def resolve(self, ctx, item, uow, builder=None, *, allow_busy: bool = False):
        return self._lookup(item).resolve(ctx, item, uow, builder, allow_busy=allow_busy)

    def relationship_item(self, ctx, item, uow):
        """The item that relationships name: a message stands for its conversation."""
        return self._lookup(item).relationship_item(ctx, item, uow)

    def fingerprint(self, ctx, item, uow, builder=None):
        return self._lookup(item).fingerprint(ctx, item, uow, builder)

    def candidates(self, ctx, uow, kind: str | None = None):
        return self._candidates.candidates(ctx, uow, kind=kind)
