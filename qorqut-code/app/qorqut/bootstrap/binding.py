from __future__ import annotations

import json
from pathlib import Path
import socket

from qorqut.installation import installation_config
from qorqut.release_worker.lifetime import atomic_json, exclusion
from .client import load_registration, write_json_private


def binding_record(registration_id, native, response, registration_path):
    return {"registration_id": registration_id, "session_id": native["session_id"],
            "generation": response["inbox_generation"], "owner": native["owner"], "runtime": native["runtime"],
            "host": native.get("host", socket.gethostname()), "registration_path": registration_path,
            "desired_state": response.get("inbox_desired_state", "running")}


def _pending(root, native):
    return Path(root) / "state/agent-recovery" / f"{native['registration_id']}-{native['session_id']}.json"


def _drop_pending(root, native):
    path = _pending(root, native)
    try:
        if json.loads(path.read_text()).get("owner") == native["owner"]:
            path.unlink()
            return True
    except (OSError, ValueError):
        pass
    return False


def register_pending(registration_path, native):
    """Queue the repair the host worker services when a hook could not finish."""
    config = installation_config()
    if config is None:
        return False
    atomic_json(_pending(config["root"], native), {**native, "registration_path": str(registration_path)})
    return True


def clear_pending(registration_path, native):
    config = installation_config()
    return False if config is None else _drop_pending(config["root"], native)


def register(registration_path, native, response):
    if response.get("inbox_generation") is None:
        return False
    config = installation_config()
    registration = load_registration(registration_path)
    registration_id = registration["registration_id"]
    workspace = Path(registration["workspace"])
    binding = binding_record(registration_id, native, response, str(registration_path))
    write_json_private(workspace / ".qorqut/session-binding.json", binding)
    if config is None:  # a folder or desktop installation has no host worker: the receipt above is the whole binding
        return True
    root = Path(config["root"])
    cached = workspace / ".qorqut/cached-runtime-references.json"
    if cached.is_file():  # cached command paths are pinned against the native process start
        from .runtime_references import cache
        cache(root, native["owner"], json.loads(cached.read_text())["references"],
              registration_id=registration_id, session_id=native["session_id"])
    with exclusion(root, shared=True):
        atomic_json(root / "state/agent-supervisor" / f"{registration_id}.json", binding)
        _drop_pending(root, native)
    return True
