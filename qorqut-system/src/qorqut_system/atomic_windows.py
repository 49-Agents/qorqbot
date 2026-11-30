"""Atomic replacement of one small file on Windows.

The new content is written beside the old file, flushed to the disk, and then renamed over it, so a reader sees either
the old file or the new one. A mode that names no group or other permission cannot be kept as bits here: it is kept as
the private access list, set on the new file before the rename, so the file is never at its name without it. Any other
mode cannot be expressed and is applied on a best-effort basis. Another program may hold the target open for a moment,
and a file that is being deleted is still in the way until the system finishes; a replacement therefore retries a few
times before it gives up.
"""
from __future__ import annotations

import os
from pathlib import Path
import time

from .private_files_windows import make_temporary_file, set_private

RETRIES = 10
FIRST_WAIT = 0.05
# A refused replacement that is worth another try: the target is still held open or is being deleted.
HELD_OPEN = (5, 32, 33, 303)


def atomic_write(path: Path, content: bytes, *, mode: int) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = make_temporary_file(path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, mode)
        except OSError:
            pass
        if not mode & 0o077:                  # owner-only: the private list, set before the file is given its name
            set_private(temporary)
        for attempt in range(RETRIES):
            try:
                os.replace(temporary, path)
                return
            except OSError as error:
                if getattr(error, "winerror", None) not in HELD_OPEN or attempt + 1 == RETRIES:
                    raise
                time.sleep(FIRST_WAIT * (attempt + 1))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)