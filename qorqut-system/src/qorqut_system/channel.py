from __future__ import annotations

import hmac
import secrets
import sys

if sys.platform == "win32":
    from .channel_windows import (check_caller, connect, connect_in_directory, connect_socket, listen, listen_here,
                                  listen_in_directory, new_socket, path_fits, peer, remove_in_directory)
else:
    from .channel_unix import (check_caller, connect, connect_in_directory, connect_socket, listen, listen_here,
                               listen_in_directory, new_socket, path_fits, peer, remove_in_directory)

__all__ = ["check_caller", "connect", "connect_in_directory", "connect_socket", "listen", "listen_here",
           "listen_in_directory", "new_socket", "new_token", "path_fits", "peer", "remove_in_directory",
           "token_matches"]

TOKEN_BYTES = 32


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_matches(expected, given) -> bool:
    return (isinstance(expected, str) and isinstance(given, str)
            and hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")))
