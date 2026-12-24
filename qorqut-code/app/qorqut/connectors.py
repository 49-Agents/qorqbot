"""Extensions the owner sets up for their agents: what each one is and whether it is ready.

Every extension follows the contract: one entry each of kind ``contract`` (``qorqut.extension_connections``), drawn from its
manifest (treg, OpenRouter, Slack, WhatsApp and Google). Their tools reach the agents through Qorqbot, so they work for every
agent client. The core never contacts these services and keeps no copy of their data; an extension makes its own requests.

Connectors of the owner's Claude account are not listed or set up here. An agent running in Claude Code still receives
whatever that account has connected, and ``qorqut.connector_gate`` keeps such a call from changing anything before the
owner approves it.
"""
import json
import os
from pathlib import Path
import shutil

from qorqut_system import platform as _platform
from qorqut_system import programs

# Standard locations a GUI-launched service may be missing from PATH; Node itself must be findable by npx's shebang.
SYSTEM_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")


def _system_folders():
    """The folders a client on this system is found in when the owner's own PATH names none of them.

    Windows answers from the machine's own registry and program folders, by the layer's reading of them, and keeps the
    answer to this system's spelling; the other systems keep the list they had."""
    if _platform.family() == "windows":
        return [path for path in programs.system_path().split(os.pathsep) if path]
    return list(SYSTEM_PATH)


def _probe_environment(environ=None):
    """The environment the owner's own command line gets: the invoking user's own HOME and CLI
    configuration, with keys the user did not set removed. Claude keeps a separate sign-in per CLAUDE_CONFIG_DIR, so an
    explicit default would report a different account than the agents use."""
    base = dict(os.environ if environ is None else environ)
    try:
        native = json.loads(base.get("QORQUT_NATIVE_USER_ENV") or "{}")
    except ValueError:
        native = {}
    for key, value in (native.items() if isinstance(native, dict) else ()):
        if value is None:
            base.pop(key, None)
        elif isinstance(value, str):
            base[key] = value
    if not shutil.which("claude", path=base.get("PATH")):
        base["PATH"] = os.pathsep.join([base.get("PATH", ""), *_system_folders(),
                                        str(Path(base.get("HOME", "/")) / ".local/bin")])
    return base


def host_platform(proc_version=_platform.KERNEL_RELEASE) -> str:
    """"darwin", "wsl" (Windows through WSL2) or "linux"."""
    return _platform.host_kind(proc_version)


def _contract_items(runtime) -> list:
    """The card entries of the extensions that follow the contract (``qorqut.extension_connections``), from the status
    the registry holds; no set-up handler is asked. Empty while none is found."""
    registry = getattr(runtime, "extension_registry", None)
    if registry is None or not registry.in_use():
        return []
    from qorqut import extension_connections
    with runtime.database.read() as uow:
        return extension_connections.items(registry, uow.connection, runtime=runtime)


def view(runtime, *, environ=None) -> dict:
    """Every extension with its status, for the owner's dashboard. Reads local files only."""
    return {"connectors": _contract_items(runtime), "platform": host_platform()}
