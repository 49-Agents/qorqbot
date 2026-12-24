"""Instance-owned launch choices for sessions.

``config/session-models.json`` contains ``default`` and an ordered ``models`` list. A session stores an entry's name;
``resolve`` supplies its client, the client's model id, and any command/home overrides. Commands must be executable
files that exec into Claude Code or Codex, preserving the client process identity. A wrapper may omit ``model`` and
choose its own. A missing home means the same client home used by other managed agents.

An entry may also say what its model cannot do: ``"pictures": false``, ``"web_search": false``, ``context_tokens`` (its whole
context, when that is less than its client believes) and ``note`` (one line for whoever chooses). ``listing`` shows it where a
model is chosen, ``limited_arguments`` applies it to the session's process, and the size guard keeps to ``context_tokens``.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import sys

from qorqut_operations.contracts import DomainError

FILE = Path("config") / "session-models.json"
MAX_BYTES = 1024 * 1024
_NAME = re.compile(r"^[A-Za-z0-9._:/\[\]-]{1,100}$")
CLIENTS = ("claude", "codex")
MIN_CONTEXT_TOKENS = 100_000        # less than this does not hold a session's own instructions and tools with room to work
PICTURE_HOOK = Path(__file__).with_name("text_only_hook.py")
LOG = logging.getLogger(__name__)


def path(instance) -> Path:
    return Path(getattr(instance, "instance_root", instance)) / FILE


def _text(value):
    return isinstance(value, str) and bool(_NAME.fullmatch(value)) and not value.startswith("-")


def _invalid(message):
    raise DomainError("validation_error", message)


def _entry(source, names) -> dict:
    if not isinstance(source, dict) or set(source) - {
            "name", "client", "model", "command", "home", "pictures", "web_search", "context_tokens", "note"}:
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
    if any(not isinstance(source.get(key, True), bool) for key in ("pictures", "web_search")):
        _invalid("pictures and web_search of a session model are true or false")
    if "context_tokens" in source and (type(source["context_tokens"]) is not int or source["context_tokens"] < MIN_CONTEXT_TOKENS):
        _invalid(f"context_tokens of a session model is a number of at least {MIN_CONTEXT_TOKENS}")
    if "note" in source and (not isinstance(source["note"], str) or not source["note"].strip() or len(source["note"]) > 200
                             or not source["note"].isprintable()):
        _invalid("The note of a session model is one line of up to 200 characters")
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


def limits(entry) -> list:
    """What this model cannot do, in a few words each; empty for an entry that states nothing."""
    return [said for said in (
        "takes no pictures and no PDF pages" if entry.get("pictures") is False else None,
        "has no web search" if entry.get("web_search") is False else None,
        f"holds {entry['context_tokens']:,} tokens" if entry.get("context_tokens") else None,
        entry.get("note")) if said]


def listing(instance) -> list:
    """The models a session can be given, as whoever chooses one reads them."""
    document = load(instance)
    return [{"name": entry["name"], "client": entry["client"], **({"default": True} if entry["name"] == document["default"] else {}),
             **({"limits": limits(entry)} if limits(entry) else {})} for entry in document["models"]]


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
    ``command`` (executable of a wrapper, else None), ``home`` (client home folder, else None) and the ``entry`` itself."""
    entry = entry_for_row(instance, row)
    return {"client": entry["client"], "model": entry.get("model"), "effort": row.get("effort") or None,
            "command": entry.get("command"), "home": entry.get("home"), "name": entry["name"], "entry": entry}


def limited_arguments(client, entry, args) -> list:
    """A launch's ``args`` for a model that states limits: the session is told them, WebSearch is not offered to a model that has
    none, and Claude Code runs ``text_only_hook`` for one that takes no pictures. They belong to the process, so another model
    starts without them. Codex has no such hook: it leaves pictures out itself for a model its own catalog marks so."""
    said = limits(entry)
    if not said:
        return args
    told = ("The model you run on has limits: " + "; ".join(said) + ". Plan the work within them. If the job needs what this "
            "model cannot do, report blocked and say so: your manager can change the model.")
    if client == "codex":
        return [*args, *(["-c", 'web_search="disabled"'] if entry.get("web_search") is False else []),
                "-c", "developer_instructions=" + json.dumps(told, ensure_ascii=False)]
    args = [*args, "--append-system-prompt", told]
    if "--settings" in args:
        at = args.index("--settings") + 1
        settings = json.loads(Path(args[at]).read_text(encoding="utf-8"))
    else:
        at, settings = len(args) + 1, {}
        args += ["--settings", ""]
    if entry.get("web_search") is False:
        settings.setdefault("permissions", {}).setdefault("deny", []).append("WebSearch")
    if entry.get("pictures") is False:
        hook = {"type": "command", "command": shlex.join([sys.executable, "-I", "-S", str(PICTURE_HOOK)]), "timeout": 60}
        for event, matcher in (("PreToolUse", {"matcher": "Read"}), ("PostToolUse", {})):
            settings.setdefault("hooks", {}).setdefault(event, []).append({**matcher, "hooks": [hook]})
    args[at] = json.dumps(settings)
    return args


def _process(entry) -> tuple:
    """What a running client cannot change: who answers it, where its conversations are, and what it was started without."""
    return (entry["client"], entry.get("command"), entry.get("home"), entry.get("pictures", True), entry.get("web_search", True))


def change(host_client, old, new, effort=None) -> bool:
    """Take a running session from the entry ``old`` to ``new`` (either may be None: the model stays, or is not known) and/or to
    ``effort``. True when the running client confirmed it (the host's ``model`` command, the same one the owner's ``/model``
    uses). False when only another process can do it, or the client did not confirm: the host then closes after the current turn,
    and the next message continues the conversation as the session's row says. Raises when neither could be asked."""
    if new is None or old is not None and new.get("model") and _process(old) == _process(new):
        try:
            reply = host_client.command("model", model=new and new["model"], effort=effort)
            if isinstance(reply, dict) and reply.get("status") == "ok" and reply.get("accepted"):
                return True
        except Exception:  # noqa: BLE001 - not confirmed: the close below makes it true either way
            LOG.warning("a live model change was not confirmed")
    reply = host_client.close("after_turn")
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        raise DomainError("operation_unavailable", "The running session could not take the change")
    return False


def holds_pictures(path) -> bool:
    """Whether the Claude Code transcript at ``path`` holds a picture or PDF pages: a model that takes none refuses it whole."""
    def found(value):
        if isinstance(value, list):
            return any(found(item) for item in value)
        return isinstance(value, dict) and (value.get("type") in ("image", "document") or found(value.get("content")))
    try:
        with open(path, "rb") as stream:
            return any(found((json.loads(line).get("message") or {}).get("content")) for line in stream
                       if b'"type":"image"' in line or b'"type":"document"' in line)
    except (OSError, TypeError, ValueError, AttributeError):
        return False
