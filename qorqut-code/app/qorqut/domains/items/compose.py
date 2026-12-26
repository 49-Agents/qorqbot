from qorqut_operations.application.plans import utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.items import UNAVAILABLE, ItemContribution
from qorqut_operations.records.adapters import NOT_A_MATERIAL, REVIEW_EDITS, ROLES, RecordArchive, RecordMaterials
from qorqut_operations.records.compose import NeutralItems, compose_neutral_items
from qorqut_operations.records.lookup import RecordCandidates, RecordItems
from qorqut_operations.records.vocabulary import RESOURCE_TYPES
from qorqut_operations.relationships import RelationshipPorts

from ..projects.lookup import ProjectLookup
from .lookup import HostLookup
from .resources import build_related


class HostMaterialRules:
    def validate_material(self, ctx, table, row, material, uow):
        if row.get("kind") == "email_message":
            raise DomainError("workflow_required", NOT_A_MATERIAL)

    def fixed_material(self, table, row):
        return False


class HostNavigation:
    """``context_navigation_get``. ``counts.person`` comes only from the published Context graph and is None, never 0, when the
    graph cannot be read; ``context`` then says why."""

    def __init__(self, items, documents):
        self.items, self.documents = items, documents

    def _current(self, ctx, item, uow):
        try:
            found = self.items.resolve(ctx, item, uow)
        except DomainError as error:
            if error.code in UNAVAILABLE:
                return False
            raise
        return not (found["raw_source"] or found["archived"])

    def _people(self, ctx, uow):
        reader = getattr(self.documents, "shared_context", None)
        if reader is None:
            return None, {"status": "unavailable", "revision": None, "reason": {
                "code": "not_configured", "message": "No shared published Context is configured"}}
        self.items.authorize(ctx, "context_find", uow)
        found = reader.count_nodes({"basic_entity_type": ["person"]})
        ready = found["status"] == "ready"
        return found["count"] if ready else None, {
            "status": found["status"], "reason": None if ready else found.get("reason"), "revision": found.get("revision")}

    def read(self, ctx, args, uow):
        tables = sum(self._current(ctx, item, uow) for item in self.items.candidates(ctx, uow, kind="table"))
        people, context = self._people(ctx, uow)
        return {"navigation_only": True, "counts": {"table": tables, "person": people}, "context": context}


def build_neutral_items(application, *, documents, clock=utc_clock, extensions=()) -> NeutralItems:
    """``extensions`` are the selected extensions' ``ItemContribution`` values; the host's own ``project`` kind precedes them."""
    related, host = build_related(application, documents), HostLookup()
    contributions = (ItemContribution("projects", ("project",), ProjectLookup(application)), *extensions)

    def ports(items):
        return RelationshipPorts(
            roles=ROLES, workflow_roles={"assigned_to": "tasks_assign", "blocked_by": "tasks_update"},
            materials=RecordMaterials(items, host=HostMaterialRules(), clock=clock),
            archive=RecordArchive(items, documents, direct_record_tables=frozenset({"context_entities"}), clock=clock),
            navigation=HostNavigation(items, documents), review_edits=REVIEW_EDITS)

    return compose_neutral_items(
        application, related=related, lookup=RecordItems(application, documents, related, RESOURCE_TYPES, host),
        candidates=RecordCandidates(RESOURCE_TYPES, host, contributions), ports=ports, extensions=contributions, clock=clock)
