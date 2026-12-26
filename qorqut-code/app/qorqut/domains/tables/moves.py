from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import UUID, ref, utc_clock
from qorqut_operations.tables.relocation import COUNTS as CORE_COUNTS, MAXIMUM_TABLES, TableRelocation

from qorqut.domains.tasks.moves import RecordMoves, selection

from .relocation import TableHostRelocation

PREVIEW = "tables_move_to_project_preview"
MOVE = "tables_move_to_project"
OPERATIONS = (PREVIEW, MOVE)
COUNTS = (*CORE_COUNTS, "private_messages", "focus_cards", "input_links")
VISIBILITY = ("Ordinary access to these tables follows the destination project's rules once they are moved. Links whose other "
              "end stays behind are kept in this project as history; moving grants no one membership and no new access.")


class TableMoves(RecordMoves):
    """With ``documents`` (the host's ``DocumentRelocation``) the file a table was imported from moves with the table."""

    PREVIEW, MOVE, KEY, NOUN, COUNTS, VISIBILITY = PREVIEW, MOVE, "table_ids", "tables", COUNTS, VISIBILITY
    TITLE = "Move tables to project"
    SOURCE_OPERATIONS, DESTINATION_OPERATIONS = ("tables_get", "tables_update"), ("tables_create", "tables_update")
    SELECTION = selection({**UUID, "description": instruction_text("moves-the-project-the-tables-are-in-now")},
                          KEY, UUID, MAXIMUM_TABLES, instruction_text("moves-tables-to-move-with-their-rows-history"))
    DESCRIPTIONS = ("moves-owner-and-configured-ordubashy-read-exactly-what-moving-tables",
                    "moves-owner-and-configured-ordubashy-move-the-previewed-tables")
    ATTRIBUTE = "table_moves"
    PERMISSION = property(lambda self: self.NOUN)

    def __init__(self, application, *, clock=utc_clock, documents=None, relocation=None):
        self.application, self.clock, self.documents = application, clock, documents
        self.relocation = relocation or TableRelocation((TableHostRelocation(),), documents=documents)

    def preview(self, ctx, args, uow):
        if self.documents is not None:
            self.documents.sweep(uow)  # retires the source files of committed moves
        return super().preview(ctx, args, uow)

    @staticmethod
    def listed(inspection):
        return {"tables": inspection.tables}

    @staticmethod
    def expect(builder, inspection, source, uow):
        expect_rows(builder, "data_tables", inspection.move.ids, source, uow)


def expect_rows(builder, table, ids, source, uow):
    rows = uow.repository(table, project_id=source)
    for identity in ids:
        builder.expect(ref(table, identity, source), rows.get(identity))
