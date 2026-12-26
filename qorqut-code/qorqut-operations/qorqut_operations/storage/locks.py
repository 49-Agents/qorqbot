from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
import time

from qorqut_operations.contracts import DomainError
from qorqut_system.locks import open_lock


@dataclass(frozen=True)
class LockPaths:
    """The folders of application claims and of receipt locks, and the installation's lock file."""

    application: Path
    apply: Path
    recovery: Path

    def __post_init__(self):
        for item in fields(self):
            path = Path(getattr(self, item.name))
            if not path.is_absolute():
                raise DomainError("invalid_configuration", "Lock paths must be explicit absolute paths")
            object.__setattr__(self, item.name, path)

    @classmethod
    def under(cls, directory) -> LockPaths:
        directory = Path(directory)
        return cls(directory / "application-locks", directory / "apply-locks", directory / "recovery.lock")


@contextmanager
def held_lock(path, busy, *, timeout=0, exclusive=True):
    """Raises ``busy`` when the lock file is still held elsewhere after ``timeout`` seconds."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = open_lock(path.parent, path.name)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                handle.acquire(exclusive=exclusive, wait=False)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise busy from exc
            time.sleep(0.01)
        yield
    finally:
        handle.release()
        handle.close()
