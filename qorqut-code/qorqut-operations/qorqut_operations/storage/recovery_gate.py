from dataclasses import dataclass, replace

from qorqut_operations.contracts import DomainError

RECOVERY_MESSAGE = "Installation recovery in progress"


@dataclass(frozen=True)
class GateClosure:
    database_identity: tuple
    previous: dict | None
    # None when the gate was not open before, and then ``restore`` leaves it alone.
    revision: int | None
    updated_at: str | None = None
    # False when the closing raised, so that it is not known whether it was saved.
    saved: bool = True


class DatabaseMaintenanceGate:
    def __init__(self, database):
        self.database = database
        # What the caller has to ``restore`` when ``close`` raised.
        self.begun = None

    def _identity(self):
        try:
            found = self.database.path.stat()
        except OSError:
            raise DomainError("recovery_not_quiescent", "Recovery database identity is unavailable") from None
        return found.st_dev, found.st_ino

    def close(self):
        self.begun, identity = None, self._identity()
        with self.database.transaction() as uow:
            states = uow.repository("maintenance_state")
            previous = states.get("service")
            if previous and previous["state"] != "open":
                return GateClosure(identity, previous, None)
            closed = {"state": "closed", "message": RECOVERY_MESSAGE}
            row = (states.update("service", closed, expected_revision=previous["revision"]) if previous
                   else states.insert({"id": "service", **closed}))
            self.begun = GateClosure(identity, previous, row["revision"], row["updated_at"], saved=False)
            self.closing(self.begun)
        return replace(self.begun, saved=True)

    def closing(self, closure):
        """For a host's gate: an error here undoes the closing, which is not saved yet."""

    def established(self, closure):
        """For a host's gate: the copy may begin."""

    def restore(self, closure):
        if self._identity() != closure.database_identity:
            raise DomainError("recovery_not_quiescent", "Database identity changed; maintenance remains closed")
        if closure.revision is None:
            return
        with self.database.transaction() as uow:
            states = uow.repository("maintenance_state")
            current, previous = states.get("service"), closure.previous
            if not closure.saved and current == previous:
                return
            if current is None or (current["revision"], current["state"]) != (closure.revision, "closed"):
                raise DomainError("recovery_not_quiescent", "Maintenance ownership changed during recovery")
            if previous is None:
                states.delete("service", expected_revision=closure.revision)
            else:
                states.update("service", {name: previous[name] for name in ("state", "message")}, expected_revision=closure.revision)
