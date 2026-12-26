from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from qorqut_operations.contracts import DomainError

from .clients import CLIENTS, CODEX, runtime_client

LOG = logging.getLogger(__name__)
PICTURE_HOOK = Path(__file__).with_name("text_only_hook.py")
MIN_CONTEXT_TOKENS = 100_000
# The fields of an entry. model: the id the client is given (default: the name). command and home: a wrapper's program and
# client home. pictures and web_search: false when the model has neither. context_tokens: what it holds. note: one line for
# the manager. tool_search: false when its client cannot load tool forms later, so a session is sent them at its start
# (the common ones whole, the rest by name: ``transport/mcp.py``).
_FIELDS = {"name", "client", "model", "command", "home", "pictures", "web_search", "context_tokens", "note", "tool_search"}


def path(instance) -> Path:
    """``instance`` is the instance's folder, or anything with an ``instance_root``."""
    return Path(getattr(instance, "instance_root", instance), "config", "session-models.json")


def _require(valid, message):
    if not valid:
        raise DomainError("validation_error", message)


def _is_name(value):
    return isinstance(value, str) and re.fullmatch(r"(?!-)[A-Za-z0-9._:/\[\]-]{1,100}", value) is not None


def is_program(file) -> bool:
    return os.path.isfile(file) and os.access(file, os.X_OK)


def _entry(source, taken) -> dict:
    _require(isinstance(source, dict) and source.keys() <= _FIELDS, "A session model entry has invalid fields")
    name, tokens, note = source.get("name"), source.get("context_tokens", MIN_CONTEXT_TOKENS), source.get("note", "-")
    command, home = source.get("command"), source.get("home")
    _require(_is_name(name) and name not in taken and source.get("client") in CLIENTS,
             "A session model entry has an invalid or duplicate name or client")
    _require(_is_name(source.get("model", name)), "A session model entry has an invalid model id")
    _require("command" not in source or isinstance(command, str) and os.path.isabs(command) and is_program(command),
             "A session model command must be an executable file")
    _require("home" not in source or isinstance(home, str) and os.path.isabs(home) and "\0" not in home,
             "A session model home must be an absolute path")
    _require(all(isinstance(source.get(key, True), bool) for key in ("pictures", "web_search", "tool_search")),
             "pictures, web_search and tool_search of a session model are true or false")
    _require(type(tokens) is int and tokens >= MIN_CONTEXT_TOKENS,
             f"context_tokens of a session model is a number of at least {MIN_CONTEXT_TOKENS}")
    _require(isinstance(note, str) and note.strip() and len(note) <= 200 and note.isprintable(),
             "The note of a session model is one line of up to 200 characters")
    return {**source}


def validate(document, *, strict=True) -> dict:
    """``strict`` refuses the list for one bad entry; without it the entry is left out, and the first one stands in for a
    default that is gone."""
    _require(isinstance(document, dict) and document.keys() == {"default", "models"} and isinstance(document["models"], list),
             "The session model list must contain a default and a models list")
    default, entries = document["default"], {}
    _require(_is_name(default), "The session model list default is invalid")
    for source in document["models"]:
        try:
            entry = _entry(source, entries)
        except DomainError:
            if strict:
                raise
            LOG.warning("session model entry %r is not usable and is skipped",
                        source.get("name") if isinstance(source, dict) else None)
        else:
            entries[entry["name"]] = entry
    if default not in entries:
        _require(entries and not strict, "The session model list default does not name an entry")
        wanted, default = default, next(iter(entries))
        LOG.warning("session model default %r is not usable; %r is the default for now", wanted, default)
    return {"default": default, "models": [*entries.values()]}


def _standard(taken=()) -> list:
    return [{"name": name, "client": "claude", "model": model}
            for name, model in (("sonnet", "claude-sonnet-5-6"), ("haiku", "claude-haiku-5-5")) if name not in taken]


def load(instance) -> dict:
    file = None if instance is None else path(instance)
    if file is None or not file.exists():
        return {"default": "sonnet", "models": _standard()}
    try:
        _require(file.stat().st_size <= 1024 * 1024, "The session model list is too large")
        document = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise DomainError("operation_unavailable", "The session model list could not be read") from None
    return validate(document, strict=False)


def resolve(instance, name=None, client=None) -> dict:
    document = load(instance)
    _require(name is None or _is_name(name), "The session model name is invalid")
    _require(client is None or client in CLIENTS, "The session client must be claude or codex")
    if name is None and client is None:
        name = document["default"]
    named = [entry for entry in document["models"] if name in (None, entry["name"])]
    found = next((entry for entry in named if client in (None, entry["client"])), None)
    _require(found, f'{name} runs on {named[0]["client"]}, not {client}' if name and named
             else "No session model matches the requested model and client")
    return {**found}


def limits(entry) -> list:
    tokens = entry.get("context_tokens")
    return [*filter(None, (entry.get("pictures") is False and "takes no pictures and no PDF pages",
                           entry.get("web_search") is False and "has no web search",
                           tokens and f"holds {tokens:,} tokens", entry.get("note")))]


def listing(instance) -> list:
    document = load(instance)
    shown = []
    for entry in document["models"]:
        item = {"name": entry["name"], "client": entry["client"]}
        if entry["name"] == document["default"]:
            item["default"] = True
        if said := limits(entry):
            item["limits"] = said
        shown.append(item)
    return shown


def seed_document(source) -> dict:
    """The list made from an older installation's ``models`` mapping; a wrapper that cannot run here is left out."""
    given = source.get("models") if isinstance(source, dict) else None
    _require(isinstance(given, dict), "The seed source does not contain a model mapping")
    models = []
    for name, value in given.items():
        client = runtime_client(value.get("backend")) if isinstance(value, dict) else None
        if client is None:
            continue
        command = value.get(client + "_command")
        if not command:
            choice = {"model": value.get("model") or name}
        else:
            choice = {"command": command if os.path.isabs(command) else shutil.which(command)}
            if not choice["command"] or not is_program(choice["command"]):
                continue
        models.append({"name": name, "client": client, **choice})
    return validate({"default": "sonnet", "models": _standard({entry["name"] for entry in models}) + models})


def entry_for_row(instance, row) -> dict:
    """The entry that a stored session row (``model``, ``client``) names."""
    return resolve(instance, row.get("model"), row.get("client"))


def limited_arguments(client, entry, args) -> list:
    """``args`` with the entry's limits applied. Claude's settings file, when one is named, is replaced by its content."""
    said = limits(entry)
    if not said:
        return args
    told = ("The model you run on has limits: " + "; ".join(said) + ". Plan the work within them. If the job needs what this "
            "model cannot do, report blocked and say so: your manager can change the model.")
    searches = entry.get("web_search") is not False
    if client == CODEX:
        return [*args, *(() if searches else ("-c", 'web_search="disabled"')),
                "-c", "developer_instructions=" + json.dumps(told, ensure_ascii=False)]
    args, settings = [*args, "--append-system-prompt", told], {}
    if "--settings" in args:
        settings = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))
    else:
        args += ["--settings", ""]
    if not searches:
        settings.setdefault("permissions", {}).setdefault("deny", []).append("WebSearch")
    if entry.get("pictures") is False:
        run = {"type": "command", "command": shlex.join([sys.executable, "-I", "-S", str(PICTURE_HOOK)]), "timeout": 60}
        hooks = settings.setdefault("hooks", {})
        hooks.setdefault("PreToolUse", []).append({"matcher": "Read", "hooks": [run]})
        hooks.setdefault("PostToolUse", []).append({"hooks": [run]})
    args[args.index("--settings") + 1] = json.dumps(settings)
    return args


def _fixed(entry):
    """What a running client was started with and cannot change."""
    return [entry["client"], *map(entry.get, ("command", "home")),
            *(entry.get(key, True) for key in ("pictures", "web_search", "tool_search"))]


def change(host_client, old, new, effort=None) -> bool:
    """Moves a running session from the entry ``old`` (None: not known) to ``new`` (None: the model stays) and to ``effort``.

    True when the running client confirmed it. False when its host closes after the turn instead, so that the next message
    starts the client the session's row names."""
    if new is None or old and new.get("model") and _fixed(old) == _fixed(new):
        try:
            reply = host_client.command("model", model=new and new["model"], effort=effort)
            if isinstance(reply, dict) and reply.get("status") == "ok" and reply.get("accepted"):
                return True
        except Exception:
            LOG.warning("a live model change was not confirmed")
    reply = host_client.close("after_turn")
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        raise DomainError("operation_unavailable", "The running session could not take the change")
    return False


def _pictured(content):
    if isinstance(content, dict):
        return content.get("type") in ("image", "document") or _pictured(content.get("content"))
    return isinstance(content, list) and any(map(_pictured, content))


def holds_pictures(path) -> bool:
    """Whether the Claude Code transcript at ``path`` holds a picture or PDF: a model that takes none refuses it whole."""
    try:
        with open(path, "rb") as lines:
            return any(_pictured((json.loads(line).get("message") or {}).get("content")) for line in lines
                       if b'"type":"image"' in line or b'"type":"document"' in line)
    except (OSError, TypeError, ValueError, AttributeError):
        return False
