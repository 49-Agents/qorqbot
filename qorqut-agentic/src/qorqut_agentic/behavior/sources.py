import json
import re
from functools import lru_cache
from importlib.resources import files

ROOT = "operations/source-instructions"


def packaged(path):
    return files("qorqut_agentic").joinpath("resources/defaults", path)


def _is_alias(source, path, more):
    return (re.fullmatch("[a-z][a-z0-9-]*", source) and "\\" not in path and not {"", ".", ".."} & set(path.split("/"))
            and more.keys() <= {"retired"} and more.get("retired", True) is True)


@lru_cache(maxsize=1)
def _index():
    document = json.loads(packaged(ROOT + "/index.json").read_text())
    if document.get("format") != 1:
        raise ValueError("Invalid instruction source index")
    found, gone = {}, set()
    for entry in document["entries"]:
        more = dict(entry)
        alias = source, path = more.pop("source"), more.pop("path")
        if alias in found or not _is_alias(source, path, more):
            raise ValueError("Invalid or duplicate instruction source alias")
        found[alias] = f"{ROOT}/{source}/{path}"
        if more:
            gone.add(alias)
    return found, frozenset(gone)


def locations():
    return _index()[0]


def retired():
    """Aliases that still resolve, because installed catalogs and histories name them, but supply no text."""
    return _index()[1]


def location(source, path):
    return locations().get((source, path))


def paths(source, root, *, include_retired=False):
    prefix = root.rstrip("/") + "/" if root else ""
    return tuple(alias[1] for alias in locations() if alias[0] == source and alias[1].startswith(prefix)
                 and (include_retired or alias not in retired()))


def seed_bytes(source, path):
    target = location(source, path)
    if target is None:
        raise ValueError(f"Undeclared Agentic instruction source: {source}:{path}")
    if (source, path) in retired():
        raise ValueError(f"Retired Agentic instruction source: {source}:{path}")
    return packaged(target).read_bytes()
