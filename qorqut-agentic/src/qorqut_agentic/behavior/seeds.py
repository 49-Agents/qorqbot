from functools import lru_cache

from .instructions import PACKAGE, from_catalog
from .sources import packaged


@lru_cache(maxsize=1)
def runtime_defaults():
    return from_catalog(lambda path: packaged(f"operations/{PACKAGE}/{path}").read_text(encoding="utf-8"))


def runtime_text(key, **values):
    return runtime_defaults().render(key, **values)
