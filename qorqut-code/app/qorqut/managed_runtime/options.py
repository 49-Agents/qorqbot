from __future__ import annotations

import functools
import json
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

from qorqut_system import private_files

from . import clients, state as layout
from .protocol import EFFORTS

FIELDS = ("client", "model", "effort")
_write_lock = threading.RLock()


class OptionsError(ValueError):
    code = "validation_error"


@dataclass(frozen=True)
class Options:
    client: str | None = None
    model: str | None = None
    effort: str | None = None

    def public(self) -> dict:
        return asdict(self)


def options_file(paths, agent_id) -> Path:
    if isinstance(agent_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", agent_id):
        return layout.agent_state(paths, agent_id) / "options.json"
    raise ValueError("An agent is named by its identity only")


def _valid(field, value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise OptionsError(f"{field} must be text or null")
    value = value.strip()
    if field == "client":
        allowed, rule = value in clients.CLIENTS, "claude or codex"
    elif field == "effort":
        allowed, rule = value in EFFORTS, "one of " + ", ".join(EFFORTS)
    else:
        allowed = re.fullmatch(r"(?!-)[A-Za-z0-9._:/\[\]-]{1,100}", value)
        rule = "at most 100 characters of letters, digits and . _ : / [ ] -, and not start with -"
    if value and not allowed:
        raise OptionsError(f"{field} must be {rule}")
    return value or None


def read(paths, agent_id) -> Options:
    try:
        stored = layout.read_json(options_file(paths, agent_id), 4096) or {}
    except (ValueError, AttributeError, TypeError):
        stored = {}
    found = {}
    for field in FIELDS if stored.get("schema_version") == 1 else ():
        try:
            found[field] = _valid(field, stored.get(field))
        except OptionsError:
            pass
    return Options(**found)


def write(paths, agent_id, **changes) -> Options:
    unknown = sorted(changes.keys() - set(FIELDS))
    if unknown:
        raise OptionsError("unknown option: " + ", ".join(name[:30] for name in unknown))
    changes = {field: _valid(field, value) for field, value in changes.items()}
    path = options_file(paths, agent_id)
    with _write_lock:
        merged = {**read(paths, agent_id).public(), **changes}
        for folder in (path.parent.parent, path.parent):
            if folder.is_symlink():
                raise OSError("managed state paths cannot follow symlinks")
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            private_files.set_private(folder, mode=0o700)
        layout.write_json_private(path, {"schema_version": 1, **merged})
    return Options(**merged)


def _profile_document(profile):
    value = profile.get("profile_json") if isinstance(profile, dict) else None
    try:
        value = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def profile_client(profile):
    """``profile`` is a profile row or any dict with ``runtime``."""
    source = _profile_document(profile)
    if source is None:
        source = profile if isinstance(profile, dict) else {}
    return clients.runtime_client(source.get("runtime"))


def profile_role(profile):
    role = (_profile_document(profile) or {}).get("role")
    role_id = role.get("id") if isinstance(role, dict) else None
    return role_id if isinstance(role_id, str) else None


def choose(stored, profile, ready) -> str:
    if stored in clients.CLIENTS:
        return stored
    wanted = profile_client(profile) or clients.CLAUDE
    other = clients.CODEX if wanted == clients.CLAUDE else clients.CLAUDE
    try:
        return other if not ready(wanted) and ready(other) else wanted
    except Exception:
        return wanted


def effective_client(paths, agent_id, profile, ready) -> str:
    return choose(read(paths, agent_id).client, profile, ready)


def remember(paths, agent_id, client) -> bool:
    """Stores the client an agent was first opened with; True when it was stored now. Never raises."""
    try:
        with _write_lock:
            if client not in clients.CLIENTS or read(paths, agent_id).client:
                return False
            write(paths, agent_id, client=client)
            return True
    except (OSError, ValueError):
        return False


def clients_ready(environ=None, run=None) -> dict:
    try:
        from qorqut import owner_settings
        view = owner_settings.agent_clients_view(environ, **({} if run is None else {"run": run}))
    except Exception:
        view = {}
    states = {name: view.get(name) for name in clients.CLIENTS}
    return {name: {"ready": bool(isinstance(item, dict) and item.get("installed") and item.get("signed_in"))}
            for name, item in states.items()}


def ready_function(environ=None, run=None):
    view = functools.cache(lambda: clients_ready(environ, run))
    return lambda client: view().get(client, {}).get("ready", False)
