from __future__ import annotations

from qorqut_operations.contracts import DomainError

FORBIDDEN = "Only a loaded and ready extension sets the fields of its own records"


class RecordFields:
    def __init__(self, runtime):
        self.runtime = runtime

    def set(self, *, extension, project_id, task_id, values):
        """No events or wake-ups; True when something changed."""
        registry = self.runtime.extension_registry
        try:
            caller = registry.get(extension)
        except DomainError:
            caller = None
        if caller is None or caller.manifest is None or caller.status != "ready" or extension not in registry.loaded:
            raise DomainError("forbidden", FORBIDDEN)

        def write(uow):
            self.runtime.application.ensure_writes_open(uow)
            return self.runtime.domains.tasks.set_record_fields(uow, project_id, task_id, values, extension=extension)

        return self.runtime.database.write_if_needed(write, operation="extension_record_fields.set")
