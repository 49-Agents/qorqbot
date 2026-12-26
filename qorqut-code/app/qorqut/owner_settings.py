from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

CLI_TIMEOUT = 15
_NAMES = {"claude": "Claude Code", "codex": "Codex"}
_VERSIONS: dict = {}  # (path, mtime_ns) -> (monotonic expiry or None, version)


def _payload_version(root):
    try:
        return json.loads((Path(root) / "runtime" / "PAYLOAD.json").read_text()).get("version")
    except (OSError, ValueError, AttributeError):
        return None


def about_view(environ=None, runtime_directory=None) -> dict:
    """`chrome_installed` false makes the dashboard ask the owner to install Google Chrome."""
    from qorqut.connectors import host_platform
    from qorqut.browser import managed_chrome
    if runtime_directory is None:
        chrome = managed_chrome.external_choice() or managed_chrome.google_chrome() is not None
    else:
        chrome = managed_chrome.chrome_available(runtime_directory)
    root = (os.environ if environ is None else environ).get("QORQUT_FOLDER_ROOT")
    folder = Path(root) if root and Path(root).is_absolute() else None
    instance = folder and folder / "instance"
    logs = instance and instance / "logs"
    return {"version": folder and _payload_version(folder), "install_folder": folder and str(folder),
            "data_folder": str(instance) if instance and instance.is_dir() else None,
            "logs_folder": str(logs) if logs and logs.is_dir() else None,
            "platform": host_platform(), "chrome_installed": chrome}


VERSION_FAILURE_TTL = 120  # seconds


def _version(path, env, run, last_word):
    try:
        key = (path, os.stat(path).st_mtime_ns)
    except OSError:
        key = None
    cached = _VERSIONS.get(key)
    if cached and (cached[0] is None or time.monotonic() < cached[0]):
        return cached[1]
    try:
        done = run([path, "--version"], capture_output=True, text=True, timeout=CLI_TIMEOUT,
                   stdin=subprocess.DEVNULL, env=env, cwd=env.get("HOME") or "/")
        lines = (done.stdout or "").strip().splitlines() if done.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        lines = []
    version = lines[0].strip().split(" ")[-1 if last_word else 0] if lines else None
    if key is not None:
        _VERSIONS[key] = (None, version) if version else (time.monotonic() + VERSION_FAILURE_TTL, None)
    return version


def _client(provider, env, run):
    from qorqut import account_state, agent_cli_sign_in as sign_in
    found = sign_in.resolve_cli(provider, env)
    install = sign_in.install_status(provider, found, env)
    codex = provider == "codex"
    row = {"installed": found is not None, "source": found["source"] if found else None,
           "install": {key: install.get(key) for key in ("phase", "progress", "message")},
           "sign_in": {**sign_in.sign_in_state(provider), **sign_in.sign_in_details(provider)},
           "sign_in_methods": {"available": ["browser", "device_code"] if codex else ["browser"],
                               "default": sign_in.default_method(provider)},
           "limit": account_state.limit(provider), "switched": account_state.switch(provider)}
    if not found:
        return {**row, "version": install.get("version"), "signed_in": False, "account": None}
    run_env = {**env, **sign_in.launch_environment(provider)}
    version = found.get("version") or _version(found["path"], run_env, run, codex)
    read_status = sign_in.codex_status if codex else sign_in.claude_status
    status = read_status(run_env, cli_path=found["path"], run=run)
    return {**row, "path": found["path"], "version": version,
            "signed_in": status["signed_in"], "account": status["account"]}


def agent_clients_view(environ=None, run=subprocess.run) -> dict:
    from qorqut import account_state
    from qorqut.connectors import _probe_environment
    env = _probe_environment(environ)
    view = {provider: _client(provider, env, run) for provider in _NAMES}
    account_state.remember_clients(view)
    return view


def for_agents(view) -> dict:
    """Without the sign-in page and code: what an agent reads ends up in its conversation record."""
    return {name: {**row, "sign_in": {**row["sign_in"], "page_url": None, "user_code": None}}
            if isinstance(row, dict) and isinstance(row.get("sign_in"), dict) else row
            for name, row in view.items()}


ACTIONS = ("download", "cancel_download", "connect", "switch", "cancel_connect", "submit_code")


def agent_clients_action(provider, action, environ=None, run=subprocess.run, code=None, method=None) -> dict:
    from qorqut import agent_cli_sign_in as sign_in
    from qorqut.errors import DomainError
    if provider not in sign_in.PROVIDERS or action not in ACTIONS:
        raise DomainError("validation_error", "Unknown agent client or action")
    if action in ("download", "cancel_download"):
        install = sign_in._install()
        if install is None:
            raise DomainError("operation_unavailable", "Downloading agent clients is not available in this build")
        (install.start_download if action == "download" else install.cancel_download)(provider)
    elif action in ("connect", "switch"):
        if action == "switch" and not agent_clients_view(environ, run=run)[provider]["signed_in"]:
            raise DomainError("validation_error", f"{_NAMES[provider]} is not signed in. Sign in first.")
        try:
            sign_in.start_sign_in(provider, environ=environ, **({"method": method} if method else {}))
        except sign_in.SignInError as error:
            raise DomainError(error.code, error.message) from None
    elif action == "submit_code":
        try:
            sign_in.submit_code(provider, code)
        except sign_in.SignInError as error:
            raise DomainError(error.code, error.message) from None
    else:
        sign_in.cancel_sign_in(provider)
    return agent_clients_view(environ, run=run)
