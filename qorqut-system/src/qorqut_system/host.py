import sys

if sys.platform == "win32":
    from .host_windows import local_addresses, mounts
else:
    from .host_unix import local_addresses, mounts

__all__ = ["local_addresses", "mounts"]
