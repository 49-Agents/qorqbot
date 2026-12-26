from __future__ import annotations

import json
import os
import select
import subprocess
import threading
import time
from contextlib import contextmanager, suppress

from qorqut_system import private_files, processes

from .clients import CLAUDE, CLIENTS
from .protocol import EFFORTS

TTL_SECONDS = 30 * 60
RETRY_SECONDS = 60
ASK_SECONDS = 25
NO_CURRENT = {"model": None, "effort": None, "efforts": {}}

_asking = {client: threading.Lock() for client in CLIENTS}
_kept: dict = {}        # client -> (when, its catalog, or None when it could not be asked)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _line(value, limit=100):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _effort(value):
    return value if value in EFFORTS else None


def _shaped(items, key, details) -> list:
    """The catalog's models; ``details(item, id)`` gives the fields that each client reports in its own way."""
    named = [(_line(item.get(key)), item) for item in (items if isinstance(items, list) else ()) if isinstance(item, dict)]
    return [{"id": name, "label": _line(item.get("displayName"), 60) or name,
             "description": _line(item.get("description"), 160), **details(item, name)} for name, item in named if name]


def claude_models(models) -> list:
    def details(item, name):
        levels = item.get("supportedEffortLevels") if item.get("supportsEffort") else None
        return {"efforts": [*filter(_effort, levels if isinstance(levels, list) else ())], "default_effort": None,
                "default": name == "default", "older": name.startswith("claude-"),
                "resolved": _line(item.get("resolvedModel")) or None}

    return _shaped(models, "value", details)


def claude_current(settings) -> dict:
    applied, effective = (_dict(_dict(settings).get(key)) for key in ("applied", "effective"))
    return {"model": _line(applied.get("model")) or None, "effort": _effort(applied.get("effort")),
            "efforts": {name: effort for model, kept in _dict(effective.get("modelSettings")).items()
                        if (name := _line(model)) and (effort := _effort(_dict(kept).get("effortLevel")))}}


def codex_models(data) -> list:
    def details(item, name):
        levels = [_dict(level).get("reasoningEffort") for level in item.get("supportedReasoningEfforts") or ()]
        return {"efforts": [*filter(_effort, levels)], "default_effort": _effort(item.get("defaultReasoningEffort")),
                "default": item.get("isDefault") is True, "older": False, "resolved": None}

    shown = [item for item in data if not _dict(item).get("hidden")] if isinstance(data, list) else None
    return _shaped(shown, "id", details)


def _messages(stream):
    deadline, rest = time.monotonic() + ASK_SECONDS, b""
    while (left := deadline - time.monotonic()) > 0:
        if not select.select([stream], [], [], left)[0]:
            continue
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            return
        *lines, rest = (rest + chunk).split(b"\n")
        for line in lines:
            with suppress(ValueError):
                message = json.loads(line)
                if isinstance(message, dict):
                    yield message


@contextmanager
def _client(command, env, cwd):
    """``(write, messages)`` of a client process that is ended with its whole group afterwards."""
    process = processes.start_in_background(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, env=env, cwd=cwd)

    def write(message):
        process.stdin.write(json.dumps(message).encode() + b"\n")
        process.stdin.flush()

    try:
        yield write, _messages(process.stdout)
    finally:
        with suppress(OSError):
            process.stdin.close()
        with suppress(OSError):
            processes.terminate_process_group(process.pid)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with suppress(OSError):
                processes.kill_process_group(process.pid)
            process.wait(timeout=3)


def _ask_claude(path, env, cwd):
    command = [path, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--no-session-persistence"]
    models = None
    with _client(command, env, cwd) as (write, messages):

        def request(name, subtype):
            write({"type": "control_request", "request_id": name, "request": {"subtype": subtype}})

        request("catalog", "initialize")
        for message in messages:
            response = _dict(message.get("response")) if message.get("type") == "control_response" else {}
            body = response.get("response") if response.get("subtype") == "success" else None
            if response.get("request_id") == "catalog":
                if not isinstance(body, dict):
                    break
                models = claude_models(body.get("models"))
                request("settings", "get_settings")
            elif response.get("request_id") == "settings":
                return models, claude_current(body)
    return models, NO_CURRENT


def _ask_codex(path, env, cwd, arguments):
    with _client([path, *arguments, "app-server"], env, cwd) as (write, messages):
        write({"id": 1, "method": "initialize",
               "params": {"clientInfo": {"name": "qorqbot-models", "title": "Qorqbot", "version": "0"}}})
        asked = False
        for message in messages:
            if message.get("id") == 1 and not asked:
                if "error" in message:
                    break
                write({"method": "initialized"})
                write({"id": 2, "method": "model/list", "params": {}})
                asked = True
            elif message.get("id") == 2 and "method" not in message:
                return codex_models(_dict(message.get("result")).get("data")), NO_CURRENT
    return None, NO_CURRENT


def _ask(client):
    from qorqut import agent_cli_sign_in as cli
    env = cli.cli_environment(client)
    path = (cli.resolve_cli(client, env) or {}).get("path")
    if not path:
        return None
    with private_files.temporary_folder(prefix="qorqbot-models-") as cwd:
        if client == CLAUDE:
            models, current = _ask_claude(path, env, cwd)
        else:
            models, current = _ask_codex(path, env, cwd, cli.launch_arguments(client))
    return {"client": client, "models": models, "current": {**current}} if models else None


def catalog(client, *, ask=None, now=time.monotonic):
    """None for an unknown client and for one that could not be asked; ``ask(client)`` stands in for the client's own answer."""
    if client not in CLIENTS:
        return None
    with _asking[client]:
        when, found = _kept.get(client, (None, None))
        if when is None or now() - when >= (RETRY_SECONDS if found is None else TTL_SECONDS):
            try:
                found = (ask or _ask)(client)
            except (OSError, ValueError, subprocess.SubprocessError):
                found = None
            _kept[client] = now(), found
        return found


def forget():
    _kept.clear()
