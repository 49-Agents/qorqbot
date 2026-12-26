from __future__ import annotations

from functools import partial

from qorqut_operations.contracts import DomainError
from qorqut_operations.document_history.reads import DocumentHistory as DocumentHistoryReads
from qorqut_operations.document_history.text import latest, namespace
from qorqut.storage import history


def learning_source(kind, ctx, source_id, uow):
    """``(namespace, history document id, current revision)``; a deleted row keeps its history in the scope that owned it."""
    table, space = history.SOURCE_KINDS[kind], namespace(ctx.project_id)
    row = uow.repository(table, project_id=ctx.project_id).get(source_id)
    if row is not None:
        return space, history.sql_document_id(table, row), row.get("revision")
    document = f"{history.SQL_DOCUMENTS[table][0]}:{source_id}"
    if latest(uow.connection, space, document) is None:
        raise DomainError("not_found", "Document not found")
    return space, document, None


class DocumentHistory(DocumentHistoryReads):
    def __init__(self, documents):
        super().__init__(documents.store, private_kinds={history.WORKING_MEMORY: "Working-memory history is not readable"},
                         source_resolvers={kind: partial(learning_source, kind) for kind in ("learning_candidate", "learning_decision")})
