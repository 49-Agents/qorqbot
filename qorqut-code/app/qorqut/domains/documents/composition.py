from __future__ import annotations

from qorqut_operations.application.plans import UUID, utc_clock
from qorqut_operations.contracts import DomainError
from qorqut_operations.documents.journal import JournalOperations
from qorqut_operations.documents.library import SourceLibrary
from qorqut_operations.documents.operations import DocumentSources
from qorqut_operations.documents.serialization import BODY, HASH
from qorqut_operations.documents.store import DocumentStore
from qorqut_operations.projects.settings_operations import ProjectConfigOperations

from qorqut_context.integration.filing.filing import ContextFiling
from qorqut_context.integration.filing.operations import FilingOperations
from qorqut_context.integration.filing.publication import ContextPublication

from qorqut.composition.locations import document_root
from qorqut.management.identity import configured_ordubashy
from .project_config import HostSettings

SHARED = "shared_instructions_update"


class SharedInstructions:
    """The one Global instruction document, written through the source service."""

    def __init__(self, sources):
        self.sources = sources

    def register(self, registry):
        registry.register(DocumentSources.mutation_descriptor(
            SHARED, {"document_id": UUID, "body": BODY, "expected_content_hash": HASH}, ("document_id", "body"),
            prepare=self.prepare, apply=self.sources.apply, validate_targets=self.sources.validate_targets,
            scope_kinds={"global"}, resolve_namespace=None, global_capability="manage_shared_instructions",
            exposure={"mcp", "dashboard", "worker"}))

    def prepare(self, ctx, args, options, uow):
        sources = self.sources
        builder = sources.builder(SHARED, ctx, args, namespace="global")
        document = sources.store.get(ctx, args["document_id"], uow, write=True,
                                     kinds={"context", "shared_instruction", "shared_instructions"})
        sources.note_target(ctx, args, document)
        if (document["project_id"], document["owning_agent_id"]) != (None, None):
            raise DomainError("forbidden", "Shared instructions must be a registered global document")
        sources.edit_document(builder, uow, document, args, options, namespace=builder.namespace)
        return sources.finalize(builder, uow, SHARED, args)


class DocumentOperations:
    """The document domain of the host: builds and registers its services and passes on what other host code reads of them."""

    def __init__(self, database, paths, *, clock=utc_clock, job_programs=None, filing=None):
        """Without ``filing`` (the Context queue's ``FilingPorts``) the filing operations are unavailable."""
        def root(project, path):
            return document_root(paths, project, path)

        def coordinator(uow):
            return configured_ordubashy(uow)

        self.clock, self.programs = clock, job_programs
        self.store = DocumentStore(database, operations_root=paths.operations, document_root=root)
        self.filing = filing if filing is None else ContextFiling(self.store, job_programs, filing)
        self.publication = ContextPublication(self.filing)
        self.library = SourceLibrary(self.store, present=self.publication.present_item)
        self.sources = DocumentSources(self.store, self.library, clock=clock, present=self.publication.present_view)
        self.filing_operations = FilingOperations(self.sources, self.filing, global_upload_agent=coordinator)
        self.project_config = ProjectConfigOperations(host=HostSettings(), clock=clock)
        self.journal = JournalOperations(self.store, coordinator, sources=self.sources)
        self.shared_instructions = self.shared_context = None

    def register(self, registry, application, *, shared_context):
        if shared_context is None:
            raise TypeError("The document domain needs the host's published Context reader to register")
        self.shared_context, self.shared_instructions = shared_context, SharedInstructions(self.sources)
        self.sources.register(registry, application)
        for service in (self.filing_operations, self.shared_instructions, self.project_config, self.journal):
            service.register(registry)
        return self

    def validate_targets(self, ctx, plan, uow):
        return self.sources.validate_targets(ctx, plan, uow)

    def require_filing(self):
        return self.filing_operations.require_filing()

    def job_filing(self, uow, ctx, job):
        return self.publication.job_filing(uow, ctx, job)

    def source_filing(self, uow, ctx, row):
        return self.publication.source_filing(uow, ctx, row)

    def present(self, view, row, ctx, uow):
        return self.publication.present_view(view, row, ctx, uow)

    def prepare_learning_intake(self, ctx, args, uow, *, metadata, source_refs):
        return self.filing_operations.prepare_learning_intake(ctx, args, uow, metadata=metadata, source_refs=source_refs)
