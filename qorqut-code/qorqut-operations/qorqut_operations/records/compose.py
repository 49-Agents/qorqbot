from __future__ import annotations

from dataclasses import dataclass

from qorqut_operations.application.plans import utc_clock
from qorqut_operations.items import ItemContribution, ItemResolver
from qorqut_operations.relationships import ContextReviews, RelationshipOperations
from .resources import RelatedResources
from .vocabulary import ITEM_TYPES


@dataclass(frozen=True)
class NeutralItems:
    related: RelatedResources
    items: ItemResolver
    relationships: RelationshipOperations
    reviews: ContextReviews


def compose_neutral_items(application, *, related, lookup, candidates, ports, extensions=(), clock=utc_clock) -> NeutralItems:
    """``extensions`` are further ``ItemContribution`` values; ``ports(items)`` returns the relationship ports."""
    items = ItemResolver(application, (ItemContribution("host-items", ITEM_TYPES, lookup), *extensions), candidates=candidates)
    relationships = RelationshipOperations(items, ports(items), clock=clock)
    return NeutralItems(related, items, relationships, relationships.reviews)
