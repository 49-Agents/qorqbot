import os
from pathlib import Path
import tempfile


def atomic_write(path: Path, content: bytes, *, mode: int) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # No import from the package: tools load this file by its path.
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(descriptor, mode)
            stream.write(content)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, target)
    finally:
        # A folder that cannot be searched any more must not hide the first error.
        if os.path.exists(temporary):
            os.unlink(temporary)
