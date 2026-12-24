"""The quiet field write (docs/EXTENSION-CONTRACT.md section 10): how a contract extension's code stores a value it
measures itself, such as a date a background service works out, on a record of its own record type.

``runtime.record_fields.set`` checks and writes the value as any Task write does, but it is not work: no inbox event, no
thread entry, no wake-up and no end of a snooze (``TaskOperations.set_record_fields``)."""

from __future__ import annotations

from collections.abc import Mapping

from qorqut_operations.contracts import DomainError

FORBIDDEN = "Only a loaded and ready extension sets the fields of its own records"


class RecordFields:
    def __init__(self, runtime):
        self.runtime = runtime

    def set(self, *, extension: str, project_id: str | None, task_id: str, values: Mapping[str, object]) -> bool:
        """Set ``values`` on the record ``task_id`` of ``project_id`` (None: Global); True when something changed. Opens
        its own transaction, and holds the writer only when there is something to write. ``DomainError``: ``forbidden``
        (the extension is not loaded and ready, or the record or a field is not its own), ``not_found`` (no such record)
        and, as for any Task write, ``validation_error`` and ``maintenance``."""
        registry = self.runtime.extension_registry
        try:
            caller = registry.get(extension)
        except DomainError:            # removed or never installed: for the caller, a refusal, not a fault of the door
            caller = None
        if caller is None or caller.manifest is None or caller.status != "ready" or extension not in registry.loaded:
            raise DomainError("forbidden", FORBIDDEN)

        def write(uow):
            self.runtime.application.ensure_writes_open(uow)
            return self.runtime.domains.tasks.set_record_fields(uow, project_id, task_id, values, extension=extension)

        return self.runtime.database.write_if_needed(write, operation="extension_record_fields.set")
