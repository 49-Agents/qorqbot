from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import stat

from qorqut_operations.errors import DomainError
from qorqut.instance_paths import InstancePaths
from qorqut_system import private_files


def _selected(path, message, valid, strict=False):
    """The format 1 JSON file at `path`, or None without a path."""
    if not path:
        return None
    try:
        path = Path(path).resolve(strict=True) if strict else Path(path)
        value = json.loads(path.read_text())
        if value["format"] != 1 or not valid(value):
            raise ValueError
        return value
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DomainError("invalid_installation", message) from exc


def _has_components(manifest):
    roots = (Path(manifest["components"][name]["path"]) for name in ("core", "dashboard"))
    return all(root.is_absolute() and root.is_dir() for root in roots)


@lru_cache(maxsize=1)
def app_manifest():
    return _selected(os.environ.get("QORQUT_APP_MANIFEST"), "Selected application manifest is unavailable",
                     _has_components, strict=True)


def component(paths: InstancePaths, name: str) -> Path:
    if not isinstance(paths, InstancePaths):
        raise DomainError("invalid_configuration", "Component locations require the explicit instance paths")
    return paths.component(name)


def installation_config():
    return _selected(os.environ.get("QORQUT_INSTALLATION_CONFIG"), "Installation configuration is unavailable",
                     lambda value: Path(value["root"]).is_absolute())


def extensions_configuration(path):
    """The --extensions-config file, {"extensions": ...} of at most 64 KiB, never read through a link."""
    try:
        path = Path(path)
        with os.fdopen(private_files.open_read(path.parent, path.name), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = stream.read(65537)
        value = json.loads(data) if len(data) <= 65536 else None
        if not isinstance(value, dict) or set(value) != {"extensions"}:
            raise ValueError
        return value
    except (OSError, ValueError, TypeError) as exc:
        raise DomainError("invalid_installation", "The extensions configuration is unavailable or is not an object "
                          "with an extensions list") from exc


def helper_launcher():
    config = installation_config()
    return config and str(Path(config["root"], "bin/agent-helper"))
