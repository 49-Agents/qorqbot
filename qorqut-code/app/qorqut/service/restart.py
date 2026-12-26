from __future__ import annotations

import logging
import os
import threading

# The launcher starts the service again on this code. Windows' os module has no EX_TEMPFAIL.
EXIT_RESTART = getattr(os, "EX_TEMPFAIL", 75)

_lock = threading.Lock()
_server = _reason = None


def attach(server) -> None:
    """``server.stop()`` must end serving without a signal: uvicorn raises a recorded one again, which hides the exit code."""
    global _server, _reason
    with _lock:
        _server, _reason = server, None


def request_restart(reason: str) -> bool:
    global _reason
    with _lock:
        if _server is None or _reason is not None:
            return _server is not None
        _reason = reason
    # The service's log shows nothing below a warning.
    logging.getLogger(__name__).warning("Restart requested: %s", reason)
    _server.stop()
    return True


def requested() -> str | None:
    with _lock:
        return _reason
