import sys

if sys.platform == "win32":
    from . import publication_windows as _half
else:
    from . import publication_unix as _half

__all__ = ["RENAME_EXCL", "Pending", "anonymous_file", "discard", "prepare_publication", "publish",
           "publication_supported", "require_anonymous_publication", "require_same_device"]
globals().update({name: getattr(_half, name) for name in __all__})
