"""The process and user at the other end of a connected Unix-domain socket.

Linux answers with ``SO_PEERCRED`` (``struct ucred``: pid, uid, gid). macOS has no ``SO_PEERCRED``; it answers at the
``SOL_LOCAL`` level (0) with ``LOCAL_PEERPID`` (a ``pid_t``) and ``LOCAL_PEERCRED`` (``struct xucred``: version, uid,
ngroups, groups[16]). Other platforms cannot say. Standard library only, so the detached managed host can use it too.
"""
from __future__ import annotations

import socket
import struct
import sys

SOL_LOCAL = 0
LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 0x001)
LOCAL_PEERPID = getattr(socket, "LOCAL_PEERPID", 0x002)
XUCRED_VERSION = 0
XUCRED_SIZE = 76                     # u_int + uid_t + short (padded to 4) + 16 gid_t


def peer_credentials(connection):
    """``(pid, uid)`` of the peer; either is ``None`` when the platform cannot say, so a caller comparing them fails closed."""
    pid = uid = None
    try:
        if sys.platform == "darwin":
            pid = struct.unpack("=i", connection.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4)[:4])[0]
            credential = connection.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, XUCRED_SIZE)
            version, found = struct.unpack("=II", credential[:8])
            if version == XUCRED_VERSION:
                uid = found
        else:
            pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    except (OSError, AttributeError, ValueError, struct.error):
        pass
    return pid, uid


def peer_uid(connection):
    """The peer's user id, or ``None`` when the platform cannot say."""
    return peer_credentials(connection)[1]
