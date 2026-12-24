"""Instance-owned launch choices for sessions.

``config/session-models.json`` contains ``default`` and an ordered ``models`` list. A session stores an entry's name;
``resolve`` supplies its client, the client's model id, and any command/home overrides. Commands must be executable
files that exec into Claude Code or Codex, preserving the client process identity. A wrapper may omit ``model`` and
choose its own. A missing home means the same client home used by other managed agents.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil

from qorqut_operations.contracts import DomainError

FILE = Path("config") / "session-models.json"
MAX_BYTES = 1024 * 1024
_NAME = re.compile(r"^[A-Za-z0-9._:/\[\]-]{1,100}$")
CLIENTS = ("claude", "codex")
LOG = logging.getLogger(__name__)


def path(instance) -> Path:
    return Path(getattr(instance, "instance_root", instance)) / FILE


def _text(value):
    return isinstance(value, str) and bool(_NAME.fullmatch(value)) and not value.startswith("-")


def _invalid(message):
    raise DomainError("validation_error", message)


def _entry(source, names) -> dict:
    if not isinstance(source, dict) or set(source) - {"name", "client", "model", "command", "home"}:
        _invalid("A session model entry has invalid fields")
    name, client = source.get("name"), source.get("client")
    if not _text(name) or name in names or client not in CLIENTS:
        _invalid("A session model entry has an invalid or duplicate name or client")
    if "model" in source and not _text(source["model"]):
        _invalid("A session model entry has an invalid model id")
    if "command" in source:
        command = source["command"]
        if not isinstance(command, str) or not os.path.isabs(command) or not os.path.isfile(command) or not os.access(command, os.X_OK):
            _invalid("A session model command must be an executable file")
    if "home" in source:
        home = source["home"]
        if not isinstance(home, str) or not os.path.isabs(home) or "\0" in home:
            _invalid("A session model home must be an absolute path")
    return dict(source)


def validate(document, *, strict=True) -> dict:
    """The list as written. ``strict`` (writing) refuses the whole list for one bad entry; reading (``strict=False``) drops only
    that entry, so a removed wrapper disables its own model and not every session."""
    if not isinstance(document, dict) or set(document) != {"default", "models"} or not isinstance(document["models"], list):
        _invalid("The session model list must contain a default and a models list")
    if not _text(document["default"]):
        _invalid("The session model list default is invalid")
    models, names = [], set()
    for source in document["models"]:
        try:
            entry = _entry(source, names)
        except DomainError:
            if strict:
                raise
            LOG.warning("session model entry %r is not usable and is skipped", source.get("name") if isinstance(source, dict) else None)
            continue
        names.add(entry["name"])
        models.append(entry)
    if document["default"] not in names:
        if strict or not models:
            _invalid("The session model list default does not name an entry")
        LOG.warning("session model default %r is not usable; %r is the default for now", document["default"], models[0]["name"])
        return {"default": models[0]["name"], "models": models}
    return {"default": document["default"], "models": models}


def default_document() -> dict:
    """The list of an instance whose file was never seeded: Sonnet (the default) and Haiku, on Claude."""
    return validate({"default": "sonnet", "models": [{"name": "sonnet", "client": "claude", "model": "claude-sonnet-5-5"},
                                                      {"name": "haiku", "client": "claude", "model": "claude-haiku-5-5"}]})


def load(instance) -> dict:
    """The instance's list. No file (never seeded) gives ``default_document``; an unreadable or invalid file is an error."""
    if instance is None or not path(instance).exists():
        return default_document()
    try:
        file = path(instance)
        if file.stat().st_size > MAX_BYTES:
            _invalid("The session model list is too large")
        document = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise DomainError("operation_unavailable", "The session model list could not be read") from None
    return validate(document, strict=False)


def resolve(instance, name=None, client=None) -> dict:
    """Resolve a stored entry name and optional client, or the default when neither was supplied."""
    document = load(instance)
    if name is not None and not _text(name):
        _invalid("The session model name is invalid")
    if client is not None and client not in CLIENTS:
        _invalid("The session client must be claude or codex")
    if name is None and client is None:
        name = document["default"]
    found = next((item for item in document["models"] if (name is None or item["name"] == name)
                  and (client is None or item["client"] == client)), None)
    if found is None and name is not None and client is not None:
        other = next((item for item in document["models"] if item["name"] == name), None)
        if other is not None:
            _invalid(f'{name} runs on {other["client"]}, not {client}')
    if found is None:
        _invalid("No session model matches the requested model and client")
    return dict(found)


def seed_document(source) -> dict:
    """Convert the source model entries once; wrapper commands choose their own model."""
    entries = source.get("models") if isinstance(source, dict) else None
    if not isinstance(entries, dict):
        _invalid("The seed source does not contain a model mapping")
    models = []
    for name, value in entries.items():
        if not isinstance(value, dict) or value.get("backend") not in ("claude-code", "codex"):
            continue
        client = "claude" if value["backend"] == "claude-code" else "codex"
        command = value.get("claude_command" if client == "claude" else "codex_command")
        item = {"name": name, "client": client}
        if command:
            command = command if os.path.isabs(command) else shutil.which(command)
            if not command or not os.path.isfile(command) or not os.access(command, os.X_OK):
                continue        # a wrapper that is not an executable file here cannot be launched: left out, not guessed
            item["command"] = command
        else:
            item["model"] = value.get("model") or name
        models.append(item)
    names = {item["name"] for item in models}
    for name, model in reversed((("sonnet", "claude-sonnet-5-5"), ("haiku", "claude-haiku-5-5"))):
        if name not in names:
            models.insert(0, {"name": name, "client": "claude", "model": model})
    return validate({"default": "sonnet", "models": models})


def entry_for_row(instance, row) -> dict:
    """The model-list entry a stored session row names (``row["model"]``; else its ``client``'s default). A row whose stored client
    differs from the entry's is refused."""
    entry = resolve(instance, row.get("model"), row.get("client"))
    return entry


def launch_choice(instance, row) -> dict:
    """What starting the session in ``row`` needs: ``client``, ``model`` (None for a wrapper that picks its own), ``effort``,
    ``command`` (executable of a wrapper, else None) and ``home`` (client home folder, else None)."""
    entry = entry_for_row(instance, row)
    return {"client": entry["client"], "model": entry.get("model"), "effort": row.get("effort") or None,
            "command": entry.get("command"), "home": entry.get("home"), "name": entry["name"]}


def apply_live(host_client, instance, name=None, effort=None) -> bool:
    """Change the model and/or effort of a running session through the host's ``model`` command (the same one the owner's
    ``/model`` uses). ``name`` is a model-list entry; its ``model`` id is sent (a wrapper entry has none: only ``effort`` goes).
    True when the host accepted. Raises ``DomainError`` ``validation_error`` for an unknown entry."""
    model = resolve(instance, name).get("model") if name is not None else None
    if model is None and effort is None:
        return False
    reply = host_client.command("model", model=model, effort=effort)
    return isinstance(reply, dict) and reply.get("status") == "ok" and bool(reply.get("accepted"))
