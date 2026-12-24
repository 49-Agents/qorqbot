"""A start that the disk stops, and what the owner reads then.

The service exits with ``EXIT_NO_ROOM`` (sysexits' ``EX_IOERR``, 74), so that the launcher can say it where the owner looks
(``tools/distribution/native_launch.py``): in the window of ``./qorqbot``, or in the desktop app. ``TEXT`` also goes to the
service's log, which a service manager shows."""
from __future__ import annotations

import errno

from qorqut_operations.storage.database import could_not_write

EXIT_NO_ROOM = 74
TEXT = ("Qorqbot does not start. It could not write to the disk. The disk may be full. Free some space. "
        "Then start Qorqbot again.")


def stopped_by_disk(error) -> bool:
    """Whether the disk took no write, by the error itself or by one it was raised from."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if could_not_write(error) or (isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT)):
            return True
        error = error.__cause__
    return False
