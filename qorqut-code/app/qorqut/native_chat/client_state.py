from __future__ import annotations

from qorqut.managed_runtime import clients as table

CODES = CLI_UNAVAILABLE, CLI_NOT_SIGNED_IN = "cli_unavailable", "cli_not_signed_in"
READY = "ready"
NAME_LIMIT = 40
PLACE = "Settings > Agents"

_OWN_COPY = f"Download Qorqbot's own copy under {PLACE}"
_REFUSALS = {
    "not_installed": (CLI_UNAVAILABLE, "{} isn't installed yet", f"Download it under {PLACE}"),
    "downloading": (CLI_UNAVAILABLE, "{} is still downloading", f"Wait for the download to finish under {PLACE}"),
    "too_old": (CLI_UNAVAILABLE, "the {} on this computer is too old", _OWN_COPY),
    "no_version": (CLI_UNAVAILABLE, "the {} on this computer didn't report its version", _OWN_COPY),
    "signing_in": (CLI_NOT_SIGNED_IN, "{} isn't signed in yet", f"Finish signing in in your browser, or start again under {PLACE}"),
    "not_signed_in": (CLI_NOT_SIGNED_IN, "{} isn't signed in yet", f"Sign in under {PLACE}"),
}


def _state(row) -> str:
    """One of ``_REFUSALS`` or ``ready``, from a row of ``owner_settings.agent_clients_view``."""
    if not isinstance(row, dict):
        return "not_installed"
    install, sign_in = (row[part] if isinstance(row.get(part), dict) else {} for part in ("install", "sign_in"))
    if row.get("installed"):
        return READY if row.get("signed_in") else "signing_in" if sign_in.get("state") == "connecting" else "not_signed_in"
    if install.get("phase") == "downloading":
        return "downloading"
    message = str(install.get("message") or "").lower()
    return "too_old" if "too old" in message else "no_version" if "did not report its version" in message else "not_installed"


def states() -> dict:
    """``unknown``, which refuses nothing, when the status cannot be read."""
    try:
        from qorqut import owner_settings
        view = owner_settings.agent_clients_view()
        return {name: {"state": _state(view.get(name))} for name in table.CLIENTS}
    except Exception:
        return {name: {"state": "unknown"} for name in table.CLIENTS}


def ready_function(found: dict):
    return lambda client: (found.get(client) or {}).get("state") == READY


def _who(label) -> str:
    return (str(label).strip() or "This agent")[:NAME_LIMIT]


def refusal(label, client, found: dict):
    """``(code, sentence)``, or None when the client is ready or its state is not known."""
    state = (found.get(client) or {}).get("state")
    if state not in _REFUSALS:
        return None
    code, problem, action = _REFUSALS[state]
    name, who, other = table.NAMES[client], _who(label), table.CODEX if client == table.CLAUDE else table.CLAUDE
    ending = f", or switch {who} to {table.NAMES[other]} there." if ready_function(found)(other) else ", then send again."
    return code, f"{who} is set to use {name}, and {problem.format(name)}. {action}{ending}"


def missing_text(label, client) -> str:
    """The launch did not find the client although the status said otherwise."""
    name = table.NAMES[client]
    return f"{_who(label)} is set to use {name}, and {name} couldn't be found. Download it under {PLACE}, then send again."
