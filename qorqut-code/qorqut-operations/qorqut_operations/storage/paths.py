from __future__ import annotations

from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_operations.storage.files import RegisteredFileTarget


def registered_path(root, value):
    root = Path(root).resolve(strict=True)
    try:
        relative = Path(value).relative_to(root) if Path(value).is_absolute() else Path(value)
    except ValueError as exc:
        raise DomainError("invalid_configuration", "Registered data path is outside the operations root") from exc
    return RegisteredFileTarget(root, relative.as_posix()).resolve()
