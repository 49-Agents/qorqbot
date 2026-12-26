from __future__ import annotations

from dataclasses import dataclass

from qorqut_operations.storage.assembly import _check_owner, _set, require
from . import batches
from .registry import CatalogEntry, OperationDescriptor, OperationRegistry
from .review import ReviewScopeException


@dataclass(frozen=True)
class CatalogContribution:
    owner: str
    entries: tuple[CatalogEntry, ...] = ()
    descriptors: tuple[OperationDescriptor, ...] = ()
    review_exceptions: tuple[ReviewScopeException, ...] = ()

    def __post_init__(self):
        _check_owner(self)
        for name, kind in (("entries", CatalogEntry), ("descriptors", OperationDescriptor),
                           ("review_exceptions", ReviewScopeException)):
            values = tuple(getattr(self, name))
            require(all(type(value) is kind for value in values), f"Catalog {name} must be typed {kind.__name__} values")
            _set(self, **{name: values})


@dataclass(frozen=True)
class CatalogComposition:
    registry: OperationRegistry
    review_exceptions: tuple[ReviewScopeException, ...]


def compose_catalog(contributions=(), *, include_batch: bool = True) -> CatalogComposition:
    registry, owners, exceptions, descriptors = OperationRegistry(), set(), [], []
    for contribution in contributions:
        require(type(contribution) is CatalogContribution,
                "Only typed catalog contributions made by trusted assembly code can be registered")
        require(contribution.owner not in owners, f"Catalog contribution already registered for owner {contribution.owner}")
        owners.add(contribution.owner)
        for entry in contribution.entries:
            require(not registry.known(entry.name), "Operation metadata is declared by more than one contribution")
            registry.declare(entry)
        exceptions += contribution.review_exceptions
        descriptors += contribution.descriptors
    if include_batch:
        descriptors.append(batches.descriptor())
    # After every entry is declared: a descriptor must agree with its entry.
    for descriptor in descriptors:
        registry.register(descriptor)
    return CatalogComposition(registry.freeze(), tuple(exceptions))
