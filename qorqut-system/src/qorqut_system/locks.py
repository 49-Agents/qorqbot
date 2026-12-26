import sys

if sys.platform == "win32":
    from .locks_windows import LockFile, acquire, held, lock, open_descriptor, open_lock, release
else:
    from .locks_unix import LockFile, acquire, held, lock, open_descriptor, open_lock, release

__all__ = ["LockFile", "acquire", "held", "lock", "open_descriptor", "open_lock", "release"]
