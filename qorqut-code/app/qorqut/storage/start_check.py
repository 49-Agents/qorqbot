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

from qorqut.storage.installation_parts import FINISH_EXTENSION, INTERRUPTED_INSTRUCTION, owner_name, require_needed


def _refusal(part, message, owner_message=None):
    return DomainError("backup_incomplete", message, details=(
        {"part": part, "parts": [owner_name(part)]} if owner_message is None else {"owner_message": owner_message}))


@contextmanager
def _opening(part, message, owner_message=None):
    try:
        yield
    except Exception as error:
        if isinstance(error, DomainError) and (error.retryable or {"part", "owner_message"} & set(error.details or ())):
            raise
        raise _refusal(part, message, owner_message) from error


def check_start(paths, database, extensions):
    require_needed(paths)
    with _opening("settings", FINISH_EXTENSION, FINISH_EXTENSION):
        require_complete(paths)
        if change_path(paths).exists():
            raise ValueError("pending extension change")
    with _opening("database", "The database does not open with the installed extensions."):
        database.open_existing()
        require_selected_storage(database.assembly, extensions, tables=recorded(paths.database))
    with _opening("settings", "The list of selected extensions cannot be read."):
        # Only extensions of this list need instructions in the Agentic layer; the others of ``extensions`` bring their own.
        listed = paths.instance_root / "config/extensions.json"
        selected = effective_selection(listed).ids if listed.exists() else ()
    with (_opening("agentic", "The agents' instructions do not open."),
          _validated_installed_binding(paths, timeout=10) as record):
        if AgenticLayer.open(paths.agentic_root, paths.agentic_runtime).recovery_required:
            raise _refusal("agentic", "An instruction change was interrupted.", INTERRUPTED_INSTRUCTION)
        _open_validated_record(paths, record, selected)
    with _opening("history", "The history store does not open."):
        history_for(database, paths).validate()
