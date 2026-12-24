"""Preserve the installation's maintenance gate across a recovery capture."""

from dataclasses import dataclass, replace

from qorqut_operations.contracts import DomainError


RECOVERY_MESSAGE = "Installation recovery in progress"


@dataclass(frozen=True)
class GateClosure:
    database_identity: tuple[int, int]
    previous: dict | None
    revision: int | None
    updated_at: str | None = None       # of the closed row, when this closure closed it
    saved: bool = True                  # False: the closing ended in an error, and whether it was saved is not known


class DatabaseMaintenanceGate:
    def __init__(self, database):
        self.database = database
        self.begun = None               # the closure that the running or last ``close`` began to write, if it came that far

    def _identity(self):
        try:
            info = self.database.path.stat()
        except OSError:
            raise DomainError("recovery_not_quiescent", "Recovery database identity is unavailable") from None
        return info.st_dev, info.st_ino

    def close(self):
        """Close the gate. After an error ``begun`` is what the caller still has to undo: ``restore`` finds out whether the
        closing was saved."""
        self.begun = None
        identity = self._identity()
        with self.database.transaction() as uow:
            repository = uow.repository("maintenance_state")
            previous = repository.get("service")
            if previous and previous["state"] != "open":
                return GateClosure(identity, previous, None)
            values = {"state": "closed", "message": RECOVERY_MESSAGE}
            current = (repository.update("service", values, expected_revision=previous["revision"])
                       if previous else repository.insert({"id": "service", **values}))
            self.begun = GateClosure(identity, previous, current["revision"], current["updated_at"], saved=False)
            self.closing(self.begun)
        return replace(self.begun, saved=True)

    def closing(self, closure):
        """The last step before this closure is saved. An error here leaves the gate as it was."""

    def established(self, closure):
        """The window behind this closure is complete and its copy may begin. The plain gate keeps no record of it."""

    def restore(self, closure):
        # A restored or replaced database must retain its own closed authority
        # gates, even when record revisions happen to match the old database.
        if self._identity() != closure.database_identity:
            raise DomainError("recovery_not_quiescent", "Database identity changed; maintenance remains closed")
        if closure.revision is None:
            return  # This capture did not open or close the existing gate.
        with self.database.transaction() as uow:
            repository = uow.repository("maintenance_state")
            current = repository.get("service")
            if not closure.saved and current == closure.previous:
                return  # The closing was never saved.
            if current is None or current["revision"] != closure.revision or current["state"] != "closed":
                raise DomainError("recovery_not_quiescent", "Maintenance ownership changed during recovery")
            if closure.previous is None:
                repository.delete("service", expected_revision=current["revision"])
            else:
                repository.update("service", {"state": closure.previous["state"], "message": closure.previous["message"]},
                                  expected_revision=current["revision"])
