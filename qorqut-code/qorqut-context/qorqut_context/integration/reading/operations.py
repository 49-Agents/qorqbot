from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text
from qorqut_context.schema import pick
from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.catalog import CatalogContribution
from qorqut_operations.application.registry import CatalogEntry
from qorqut_operations.contracts import DomainError

from . import schemas
from .reader import SharedContextReader

AGENT_READS = ("context_home", "context_object", "context_expand", "context_find", "personal_get")
ENTRIES = (
    *(CatalogEntry(name, False, "read") for name in AGENT_READS),
    CatalogEntry("context_changes", False, "read", frozenset({"dashboard", "worker"}), True),
    CatalogEntry("context_overview", False, "read", frozenset({"dashboard"}), True))
DESCRIPTIONS = {
    "context_home": instruction_text("operations-the-shared-published-context-graph-a-bounded-page"),
    "context_object": instruction_text("operations-one-published-node-relationship-edge-note-or-source"),
    "context_find": instruction_text("operations-literal-word-and-prefix-search-over-published-node"),
    "context_expand": instruction_text("operations-the-relationships-around-a-published-node-out-to"),
    "context_changes": instruction_text("operations-owner-view-published-change-events-newest-first-with"),
    "personal_get": instruction_text("operations-the-owner-s-personal-record-as-plain-facts"),
    # Not in the instruction library, which holds only texts that agents are sent.
    "context_overview": ("Owner view: the whole published Context graph at one revision, nodes most connected first as "
                         "{id, name, type, degree} and edges as {id, from, to, name, tag}, for the dashboard's graph view."),
}
# The reader method, whose arguments are the input properties, with its schemas.
_READS = {
    "context_home": ("home", schemas.HOME_INPUT, schemas.HOME_OUTPUT),
    "context_object": ("object", schemas.OBJECT_INPUT, schemas.OBJECT_OUTPUT),
    "context_find": ("find", schemas.FIND_INPUT, schemas.FIND_OUTPUT),
    "context_expand": ("expand", schemas.EXPAND_INPUT, schemas.EXPAND_OUTPUT),
    "context_changes": ("changes", schemas.CHANGES_INPUT, schemas.CHANGES_OUTPUT),
    "context_overview": ("overview", schemas.OVERVIEW_INPUT, schemas.OVERVIEW_OUTPUT),
    "personal_get": ("personal", schemas.PERSONAL_INPUT, schemas.PERSONAL_OUTPUT),
}
_OWNER_VIEWS = {"context_changes": "Change attribution is an owner view",
                "context_overview": "The whole-graph overview is an owner view"}


def _namespace(ctx, args):
    return f"project:{ctx.project_id}" if ctx.project_id else "global"


class SharedContextOperations:
    def __init__(self, reader: SharedContextReader):
        if not isinstance(reader, SharedContextReader):
            raise TypeError("SharedContextOperations requires a SharedContextReader")
        self.reader = reader

    def contribution(self) -> CatalogContribution:
        return CatalogContribution(owner="shared-context", entries=ENTRIES, descriptors=self.descriptors())

    def descriptors(self) -> tuple[OperationDescriptor, ...]:
        return tuple(map(self._descriptor, ENTRIES))

    def _descriptor(self, entry):
        method, properties, output = _READS[entry.name]

        def read(ctx, args):
            if entry.name in _OWNER_VIEWS and ctx.principal_kind != "human":
                raise DomainError("forbidden", _OWNER_VIEWS[entry.name])
            return getattr(self.reader, method)(**pick(args, *properties))

        return OperationDescriptor(
            entry.name, {"type": "object", "properties": properties,
                         "required": ["ref"] if method in ("object", "expand") else [], "additionalProperties": False},
            output, effect_kind="read", supports_signoff=False, exposure=entry.exposure, owner_only=entry.owner_only,
            description=DESCRIPTIONS[entry.name], scope_kinds=frozenset({"project", "global"}),
            global_capability="read_global_context", read=lambda ctx, args, options, uow: read(ctx, args),
            resolve_namespace=_namespace)


def shared_context_contribution(reader: SharedContextReader) -> CatalogContribution:
    return SharedContextOperations(reader).contribution()
