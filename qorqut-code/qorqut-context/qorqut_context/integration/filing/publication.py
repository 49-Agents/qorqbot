from __future__ import annotations

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.repositories import decode_row

from .filing import PRESENTED_KINDS


class ContextPublication:
    def __init__(self, filing=None):
        self.filing = filing

    def _presented(self, row):
        return self.filing is not None and row["kind"] in PRESENTED_KINDS

    def source_filing(self, uow, ctx, row):
        return self.filing.document_filing(uow, ctx, row)[0] if self._presented(row) else None

    def job_filing(self, uow, ctx, job):
        return self.filing and self.filing.job_filing(uow, ctx, job)

    def present_view(self, view, row, ctx, uow):
        if self._presented(row):
            view["filing"], status = self.filing.document_filing(uow, ctx, row)
            view["metadata"] = {**view["metadata"], "status": status}
        return view

    def present_item(self, item, row, ctx, uow):
        if not self._presented(row):
            return item
        # The library's own row is a projection, so the digest is taken from the registered one.
        document, filing = decode_row(uow.connection.execute(
            "SELECT * FROM documents WHERE id=? AND availability='ready'", (row["id"],)).fetchone()), None
        try:
            filing = document and self.filing.document_filing(uow, ctx, document)[0]
        except (DomainError, OSError) as error:
            if getattr(error, "code", None) not in ("document_unavailable", "invalid_document", "busy", None):
                raise
        return {**item, "filing": filing, "filing_status": filing and filing["status"]}
