import json
import os
from pathlib import Path
import shutil

from qorqut_system import platform as _platform
from qorqut_system import programs

# A GUI-launched service may lack these on PATH, and npx's shebang must find Node.
SYSTEM_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _system_folders():
    if _platform.family() == "windows":
        return list(filter(None, programs.system_path().split(os.pathsep)))
    return list(SYSTEM_PATH)


def _probe_environment(environ=None):
    """Undoes QORQUT_NATIVE_USER_ENV (a JSON object; null removes a key)."""
    env = dict(os.environ if environ is None else environ)
    try:
        native = json.loads(env.get("QORQUT_NATIVE_USER_ENV") or "{}")
    except ValueError:
        native = None
    if isinstance(native, dict):
        for key, value in native.items():
            if value is None:
                env.pop(key, None)
            elif isinstance(value, str):
                env[key] = value
    if not shutil.which("claude", path=env.get("PATH")):
        local = str(Path(env.get("HOME", "/")) / ".local/bin")
        env["PATH"] = os.pathsep.join([env.get("PATH", ""), *_system_folders(), local])
    return env


def host_platform(proc_version=_platform.KERNEL_RELEASE):
    """Answers "darwin", "wsl" or "linux"."""
    return _platform.host_kind(proc_version)


def _contract_items(runtime):
    registry = getattr(runtime, "extension_registry", None)
    if registry is None or not registry.in_use():
        return []
    from qorqut import extension_connections
    with runtime.database.read() as uow:
        return extension_connections.items(registry, uow.connection, runtime=runtime)


def view(runtime, *, environ=None):
    return {"connectors": _contract_items(runtime), "platform": host_platform()}
