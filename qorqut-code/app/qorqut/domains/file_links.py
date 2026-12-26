from __future__ import annotations

import posixpath
from uuid import UUID as _UUID

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application import OperationDescriptor
from qorqut_operations.application.plans import UUID, schema
from qorqut_operations.contracts import DomainError
from qorqut.file_viewer.paths import MAX_LABEL_CHARS, MAX_PATH_CHARS, markdown_link, normalize_path, viewer_url


def namespace(ctx, _arguments):
    if ctx.project_id:
        return f"project:{ctx.project_id}"
    if "read_global_context" in ctx.global_capabilities:
        return "global"
    if ctx.agent_id:
        return f"agent:{ctx.agent_id}"
    raise DomainError("scope_required", "Select a project or Global scope")


class FileLinks:
    """Builds viewer links. A path is checked as text only, so a link tells nothing about the files that exist."""

    def __init__(self, documents, paths):
        self.documents = documents
        self.roots = tuple(dict.fromkeys(map(str, (paths.operations, paths.operations.resolve()))))

    def register(self, registry):
        fields = {"path": {"type": "string", "minLength": 1, "maxLength": MAX_PATH_CHARS}, "document_id": UUID,
                  "label": {"type": "string", "minLength": 1, "maxLength": MAX_LABEL_CHARS},
                  "version": {"type": "integer", "minimum": 1, "maximum": 999_999_999}}
        registry.register(OperationDescriptor(
            "files_link", schema(fields), effect_kind="read", supports_signoff=False, exposure=frozenset({"mcp", "dashboard"}),
            scope_kinds=frozenset({"project", "global", "agent_workspace"}), global_capability="read_global_context",
            resolve_namespace=namespace, description=instruction_text('file-links-build-an-ordinary-link-the-owner-can'),
            read=self.read))
        return self

    def read(self, ctx, args, options, uow):
        version = args.get("version")
        if ("path" in args) is ("document_id" in args):
            raise DomainError("validation_error", "Give exactly one of path or document_id")
        if "path" in args:
            if "version" in args:
                raise DomainError("validation_error", "version applies only to a document_id link")
            path = normalize_path(args["path"], self.roots)
            url, target, checked = viewer_url(path=path), {"type": "path", "path": path}, "not_checked"
            note = ("Built from the path text alone; nothing was read, listed or verified. The owner's viewer "
                    "checks the file when the link is opened and always shows its current contents.")
        else:
            row = self.documents.store.get(ctx, str(_UUID(args["document_id"])), uow)
            if row["project_id"] != ctx.project_id:
                raise DomainError("not_found", "Document not found")
            path, checked = row["path"], "document_readable"
            target = {"type": "document", "document_id": row["id"], "project_id": ctx.project_id, "version": version}
            url = viewer_url(document_id=row["id"], project_id=ctx.project_id, version=version)
            note = "The document is registered and readable in your scope; the owner's viewer shows its current file" + (
                f" and saved version {version}, which is checked when opened." if version else
                " and its saved versions. The link survives the document being moved.")
        return {"viewer_url": url, "markdown": markdown_link(args.get("label") or posixpath.basename(path), url),
                "target": target, "checked": checked, "note": note}
