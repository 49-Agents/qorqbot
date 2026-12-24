"""Open what a service start opens, without starting a service and without writing."""
from contextlib import contextmanager

from qorqut_agentic.layer import AgenticLayer
from qorqut_operations.contracts import DomainError

from qorqut.agentic.installation import _open_validated_record, _validated_installed_binding
from qorqut.bootstrap.extension_change import change_path
from qorqut.bootstrap.extension_install import require_complete
from qorqut.bootstrap.legacy_selection import effective_selection
from qorqut.composition.assembly import require_selected_storage
from qorqut.composition.extension_tables import recorded
from qorqut.operations_history.composition import history_for
from qorqut.storage.installation_parts import (FINISH_EXTENSION, INTERRUPTED_INSTRUCTION, owner_name,
                                                require_needed)


def _refusal(part, message, owner_message=None):
    details = {"part": part} if owner_message is None else {"owner_message": owner_message}
    if owner_message is None:
        details["parts"] = [owner_name(part)]
    return DomainError("backup_incomplete", message, details=details)


@contextmanager
def _opening(part, message, owner_message=None):
    try:
        yield
    except Exception as error:
        if isinstance(error, DomainError) and (error.retryable or "part" in (error.details or {})
                                               or "owner_message" in (error.details or {})):
            raise
        raise _refusal(part, message, owner_message) from error


def check_start(paths, database, extensions):
    """Raise ``DomainError`` with the owner's name of a part, or with the fixed text of a cause that no part names,
    unless a service start could open this installation."""
    require_needed(paths)
    with _opening("settings", FINISH_EXTENSION, FINISH_EXTENSION):
        require_complete(paths)
        if change_path(paths).exists():
            raise ValueError("pending extension change")
    with _opening("database", "The database does not open with the installed extensions."):
        database.open_existing()
        require_selected_storage(database.assembly, extensions, tables=recorded(paths.database))
    with _opening("settings", "The list of selected extensions cannot be read."):
        # As a start does: only an extension from this list needs instructions of its own in the Agentic layer. The running
        # selection ``extensions`` also holds the built-in extensions and those from a folder, which bring theirs with them.
        selected = paths.instance_root / "config/extensions.json"
        selected = effective_selection(selected).ids if selected.exists() else ()
    with _opening("agentic", "The agents' instructions do not open."):
        with _validated_installed_binding(paths, timeout=10) as record:
            if AgenticLayer.open(paths.agentic_root, paths.agentic_runtime).recovery_required:
                raise _refusal("agentic", "An instruction change was interrupted.", INTERRUPTED_INSTRUCTION)
            _open_validated_record(paths, record, selected)
    with _opening("history", "The history store does not open."):
        history_for(database, paths).validate()
