_HOMES = {"Runtime": "runtime", "build_runtime": "runtime", "create_app": "web"}
__all__ = list(_HOMES)


# Lazy, because ``changes`` must be importable before the runtime that is built from it.
def __getattr__(name):
    if name not in _HOMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module
    return getattr(import_module(f"{__name__}.{_HOMES[name]}"), name)
