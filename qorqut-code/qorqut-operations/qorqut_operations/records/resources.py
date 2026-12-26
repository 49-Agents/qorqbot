from __future__ import annotations

from pathlib import PurePosixPath

from qorqut_operations.actions.models import one_line
from qorqut_operations.actions.writeback import linked_action
from qorqut_operations.application.plans import ref
from qorqut_operations.contracts import DomainError, InvocationOptions
from qorqut_operations.items import authorize_item_read
from qorqut_operations.tasks.types import attributes
from qorqut_operations.tasks.workers import project_workers
from .vocabulary import DOCUMENT_READS

# Names a caller can ask documents of certain stored kinds by.
DOCUMENT_TYPES = {"notes": {"project_note", "agent_note", "journal", "project_owned_note"},
                  "uploads": {"context_upload", "context_dump", "asset", "data_upload"}}
# A host adds the read operations of its own tables to a copy.
READ_OPERATIONS = {"tasks": "tasks_get", "action_logs": "actions_get", "agent_profiles": "agents_get",
                   "documents": "context_get", "signoffs": "signoffs_get", "data_tables": "tables_get"}


def pin(builder, ctx, table, identity, row):
    """Expects the row in the scope that stores it. From inside a project, a Global record is a reference that is only read."""
    project_id, scope = ctx.project_id, None
    if table == "action_logs":
        identity, project_id = row["id"], row["project_id"]
    elif table in ("principals", "agent_profiles"):
        project_id, scope = None, "ecosystem" if project_id and table == "agent_profiles" else None
    if table in ("action_logs", "signoffs") and not project_id:
        scope = "global"
    builder.expect(ref(table, identity, project_id, scope), row)


def _task_view(uow, row):
    typed = attributes(row)
    view = {"task_type": typed["task_type"]}
    if typed["task_type"] == "customer":
        view |= {"customer_kind": typed["customer_kind"], "customer_state": typed["customer_state"] or ""}
    return {**view, **project_workers(uow, row)}


class RelatedResources:
    """Reads one record of a resource table for display, with every check of its own domain. ``host`` has

    * ``read_special(ctx, uow, table, identity, builder)``: reads, authorizes and pins a row of the host's own tables or an agent
      profile; None for any other table;
    * ``project_special(table, row)``: the view of such a row, or None for the view made here."""

    def __init__(self, application, documents, *, host, read_operations):
        if application is None or documents is None:
            raise ValueError("Related resources need the Application and the document service")
        if host is None or read_operations is None:
            raise ValueError("Related resources need the resource host and its read operations")
        self.application, self.documents, self.host, self.read_operations = application, documents, host, read_operations

    def _document(self, ctx, uow, kind, identity, allow_busy):
        try:
            row = self.documents.store.get(ctx, identity, uow)
        except DomainError as error:
            if error.code != "busy" or not allow_busy:
                raise
            # The row alone, as last committed: a receipt still owns the files.
            row = uow.repository("documents", project_id=ctx.project_id).get(identity, required=True)
        if row["project_id"] != ctx.project_id:
            raise DomainError("not_found", "Choose a document in this project")
        if row["kind"] not in DOCUMENT_TYPES.get(kind, (row["kind"],)):
            raise DomainError("not_found", f"Document is not a {kind} resource")
        return row

    def get(self, ctx, uow, kind, identity, builder=None, *, allow_busy=False):
        """``kind`` is a resource table, or one of ``DOCUMENT_TYPES``. ``allow_busy`` admits a document whose files are being written."""
        table = "documents" if kind in DOCUMENT_TYPES else kind
        registry = self.application.registry
        if table == "documents":
            row = self._document(ctx, uow, kind, identity, allow_busy)
        elif (row := self.host.read_special(ctx, uow, table, identity, builder)) is None:
            if table == "signoffs":
                view = registry.get("signoffs_get").read(ctx, {"signoff_id": identity}, InvocationOptions(), uow)["signoff"]
            if table == "action_logs":
                row = linked_action(ctx, uow, identity)
                if row is None:
                    raise DomainError("not_found", "Resource does not exist")
            else:
                row = uow.repository(table, project_id=ctx.project_id).get(identity, required=True)
        if builder and table != "agent_profiles":
            pin(builder, ctx, table, identity, row)
        operation = self.read_operations[table]
        if table == "documents":
            operation = DOCUMENT_READS.get(row["kind"], "context_get")
        authorize_item_read(self.application, ctx, operation, uow)
        if table == "data_tables":
            registry.get(operation).read(ctx, {"table_id": identity}, InvocationOptions(), uow)
        if table == "signoffs":
            return {"label": view["title"], "state": view["state"], "kind": "signoff", "revision": view["status_revision"]}
        if (special := self.host.project_special(table, row)) is not None:
            return special
        metadata, path = row.get("metadata_json", {}), row.get("path")
        if table == "action_logs":
            label = one_line(row["action_text"])
        else:
            payload = row.get("payload_json", {})
            label = (row.get("title") or row.get("summary") or row.get("subject") or metadata.get("title") or metadata.get("name")
                     or metadata.get("filename") or payload.get("subject") or payload.get("title")
                     or row.get("profile_json", {}).get("display_name") or row.get("name")
                     or (PurePosixPath(path).stem.replace("-", " ").replace("_", " ").title() if path else identity))
        return {**(_task_view(uow, row) if table == "tasks" else {}), "label": label,
                "state": row.get("status", row.get("state", metadata.get("status"))), "path": path, "kind": row.get("kind"),
                "revision": row.get("revision")}
