"""Extensions the owner sets up for their agents: what each one is and whether it is ready.

Each entry is a Qorqbot extension written into this screen by hand (OpenRouter, WhatsApp, Google, Slack), set up
through that extension. Extensions that follow the contract follow them, one entry each of kind ``contract``
(``qorqut.extension_connections``); treg is one of those, drawn from its manifest. Its tools reach the agents through
Qorqbot, so they work for every agent client. The core never contacts these services and keeps no copy of their data; an
extension makes its own requests (OpenRouter's are described in ``qorqut_openrouter``).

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
CATALOG = (
    {"id": "openrouter", "kind": "extension", "clients": ["claude-code", "codex"]},
    {"id": "whatsapp", "kind": "extension", "clients": ["claude-code", "codex"]},
    {"id": "google", "kind": "extension", "clients": ["claude-code", "codex"]},
    {"id": "slack", "kind": "extension", "clients": ["claude-code", "codex"]},
)
HAND_WRITTEN = frozenset(entry["id"] for entry in CATALOG)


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


# Extensions written into this screen by hand that the owner turns on by saving a key; each reports its own
# ``status()``. A contract extension's key is set up through its own card and its set-up handler.
KEYED = frozenset({"openrouter"})


def _keyed_status(runtime, identity) -> dict:
    """Whether a keyed extension is part of this install and the owner has saved its key. No key is read here."""
    selected = getattr(getattr(runtime, "selection", None), "extensions", ())
    extension = next((item for item in selected if item.id == identity), None)
    return {"status": "not_installed" if extension is None else extension.status()}


def _whatsapp_status(runtime) -> dict:
    """The WhatsApp extension's own setup state (``qorqut_whatsapp.setup``): unsupported, not_set_up, linking, finishing,
    connected or failed, with its note; ``not_installed`` when the extension is not selected. Reads local files only."""
    selected = getattr(getattr(runtime, "selection", None), "extensions", ())
    extension = next((item for item in selected if item.id == "whatsapp"), None)
    setup = getattr(extension, "setup", None)
    if setup is None:
        return {"status": "not_installed"}
    try:
        view = setup.status()
    except Exception:  # noqa: BLE001 - one unreadable card never hides the others
        return {"status": "failed", "note": "WhatsApp's setup could not be read right now."}
    return {"status": view["state"], "note": view["note"], "send_ready": view["send_ready"]}


def _google_status(runtime) -> dict:
    """The Google extension's own set-up state (``qorqut_google.setup``): not_set_up, setting_up (approved or waiting for
    Google's page), connected or needs_attention, with the address once connected. ``not_installed`` when the extension is
    not selected. Reads local files only (the email engine's word on the account when it is running); no key, secret or code is
    ever part of what comes back."""
    selected = getattr(getattr(runtime, "selection", None), "extensions", ())
    extension = next((item for item in selected if item.id == "google"), None)
    setup = getattr(extension, "setup", None)
    if setup is None:
        return {"status": "not_installed"}
    try:
        view = setup.status()
    except Exception:  # noqa: BLE001 - one unreadable card never hides the others
        return {"status": "needs_attention"}
    state = {"approved": "setting_up", "waiting_for_google": "setting_up"}.get(view.get("state"), view.get("state"))
    result = {"status": state if state in ("not_set_up", "setting_up", "connected", "needs_attention") else "needs_attention"}
    if result["status"] in ("connected", "needs_attention") and isinstance(view.get("email"), str):
        result["email"] = view["email"]
    return result


def _slack_status(runtime) -> dict:
    """The Slack extension's own set-up state (``qorqut_slack.setup``): not_set_up, connected or needs_attention, with the
    workspace and user once connected. ``not_installed`` when the extension is not selected. Reads local files only; no
    token is ever part of what comes back."""
    selected = getattr(getattr(runtime, "selection", None), "extensions", ())
    extension = next((item for item in selected if item.id == "slack"), None)
    setup = getattr(extension, "setup", None)
    if setup is None:
        return {"status": "not_installed"}
    try:
        view = setup.status()
    except Exception:  # noqa: BLE001 - one unreadable card never hides the others
        return {"status": "needs_attention"}
    state = view.get("state")
    result = {"status": state if state in ("not_set_up", "connected", "needs_attention") else "needs_attention"}
    if result["status"] == "connected":
        result.update({key: view[key] for key in ("workspace", "user") if isinstance(view.get(key), str)})
    return result


def host_platform(proc_version=_platform.KERNEL_RELEASE) -> str:
    """"darwin", "wsl" (Windows through WSL2) or "linux"."""
    return _platform.host_kind(proc_version)


def _contract_items(runtime) -> tuple[list, set]:
    """The card entries of the extensions that follow the contract (``qorqut.extension_connections``), from the status
    the registry holds, and the ids of those whose folder is fine; no set-up handler is asked. Empty while none is
    found."""
    registry = getattr(runtime, "extension_registry", None)
    if registry is None or not registry.in_use():
        return [], set()
    from qorqut import extension_connections
    with runtime.database.read() as uow:
        entries = registry.list(connection=uow.connection)
        listed = extension_connections.items(registry, uow.connection, runtime=runtime)
    fine = {entry.id for entry in entries if entry.manifest is not None and not entry.refused_findings}
    return listed, fine


def view(runtime, *, environ=None) -> dict:
    """Every extension with its status, for the owner's dashboard. Reads local files only."""
    platform = host_platform()
    contract, fine = _contract_items(runtime)
    # Only a fine folder replaces a hand-written entry; a broken one of the same name leaves today's card as it is.
    converted = {item["id"] for item in contract if item["id"] in fine}
    contract = [item for item in contract if item["id"] in converted or item["id"] not in HAND_WRITTEN]
    items = []
    for entry in CATALOG:
        if entry["id"] in converted:     # a converted extension is shown once, by its contract entry
            continue
        item = dict(entry)
        if entry["id"] in KEYED:
            item.update(_keyed_status(runtime, entry["id"]))
        elif entry["id"] == "google":
            item.update(_google_status(runtime))
        elif entry["id"] == "slack":
            item.update(_slack_status(runtime))
        else:
            item.update(_whatsapp_status(runtime))
        items.append(item)
    return {"connectors": items + contract, "platform": platform}
