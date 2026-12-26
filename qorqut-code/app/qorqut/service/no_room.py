import errno

from qorqut_operations.storage.database import could_not_write

EXIT_NO_ROOM = 74  # sysexits' EX_IOERR; the launcher reads it
TEXT = ("Qorqbot does not start. It could not write to the disk. The disk may be full. Free some space. "
        "Then start Qorqbot again.")


def stopped_by_disk(error) -> bool:
    seen = []
    while error is not None and not any(error is one for one in seen):
        if could_not_write(error) or isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
            return True
        seen.append(error)
        error = error.__cause__
    return False
