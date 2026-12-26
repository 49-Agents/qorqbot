from __future__ import annotations

from qorqut_agentic.behavior.tool_help import text as instruction_text

from qorqut_operations.application.plans import UUID
from qorqut_operations.documents.relocation import COUNTS, MAXIMUM_DOCUMENTS

from qorqut.domains.tables.moves import TableMoves, expect_rows
from qorqut.domains.tasks.moves import selection

PREVIEW = "notes_move_to_project_preview"
MOVE = "notes_move_to_project"
OPERATIONS = (PREVIEW, MOVE)


class NoteMoves(TableMoves):
    PREVIEW, MOVE, KEY, NOUN, COUNTS = PREVIEW, MOVE, "document_ids", "notes", COUNTS
    VISIBILITY = ("Ordinary access to these notes follows the destination project's rules once they are moved. Their earlier "
                  "versions come with them; links whose other end stays behind are kept in this project as history.")
    SELECTION = selection({**UUID, "description": instruction_text("moves-the-project-the-notes-are-in-now")},
                          KEY, UUID, MAXIMUM_DOCUMENTS, instruction_text("moves-project-notes-to-move-with-their-history"))
    SOURCE_OPERATIONS, DESTINATION_OPERATIONS = ("notes_get", "notes_update"), ("notes_create", "notes_update")
    DESCRIPTIONS = ("moves-owner-and-configured-ordubashy-read-exactly-what-moving-notes",
                    "moves-owner-and-configured-ordubashy-move-the-previewed-notes")
    TITLE, ATTRIBUTE = "Move notes to project", "note_moves"

    def __init__(self, application, documents, **options):
        super().__init__(application, documents=documents, relocation=documents, **options)

    @staticmethod
    def listed(inspection):
        return {"notes": inspection.documents}

    @staticmethod
    def expect(builder, inspection, source, uow):
        expect_rows(builder, "documents", inspection.ids, source, uow)

    def relocate(self, selected, uow, args, move_id, at):
        return self._relocate(self.relocation.relocate, selected, uow, args, move_id, at)
