"""The owner's journal is Global. Older entries keep the project in which they were written."""

from qorqut_operations.errors import require
from qorqut_operations.global_agents import is_coordinator
from qorqut_operations.storage.repositories import decode_row
from qorqut_operations.team_channel import is_installation_owner as is_owner

JOURNAL_KINDS = frozenset({"global_note", "project_note", "journal"})
JOURNAL_WRITES = frozenset({"journal_entry_create", "journal_entry_update", "journal_entry_archive"})


def require_owner(ctx, uow):
    require(is_owner(ctx, uow), "Only the owner may change the personal journal", "forbidden")


def require_writer(ctx, uow, operation):
    """The owner, or in Global the coordinator with one of ``JOURNAL_WRITES``."""
    if not (operation in JOURNAL_WRITES and ctx.principal_kind == "agent" and ctx.project_id is None
            and is_coordinator(uow.connection, ctx.principal_id)):
        require_owner(ctx, uow)


def entries(uow):
    return [decode_row(row) for row in uow.connection.execute(
        "SELECT * FROM documents WHERE kind IN ('global_note','project_note','journal') AND archived=0")]
