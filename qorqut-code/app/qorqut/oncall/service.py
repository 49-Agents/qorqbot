"""Compose On-call for the running service.

The one module that names the other parts: the start block and the feed (``startup.py``, ``feed.py``), the tool modules and
their server (``mcp.py``). ``build`` composes inert parts once, when the service starts up; ``transport/http.py`` reaches
the result as ``runtime.oncall``, the service lifetime starts and stops it, and ``service/web.py`` mounts the server
``mcp_transport`` answers. Nothing here runs on import, and nothing starts a process before the owner presses Start.
"""

from __future__ import annotations

import importlib
from functools import partial
from pathlib import Path

from qorqut.managed_runtime import state as layout
from qorqut_operations.contracts import DomainError

from .http import OnCallHttp

TOOL_MODULES = ("status", "history", "operations", "ordubashy", "signoffs")
VOICE_FILE = "voice.json"
ENGINE = ("private", "extensions", "video_studio", "engines", "voice", "pocket-tts")


def build(parts, *, endpoint=None) -> OnCallHttp:
    """``parts`` is the service's ``Runtime``; ``endpoint`` the address the service advertises to its managed sessions."""
    from qorqut.expert_agents.service import _endpoint

    from . import launch
    from .runtime import OnCallRuntime
    from .store import ConversationStore

    folder = parts.paths.oncall_runtime          # <operations>/.runtime/oncall
    runtime = OnCallRuntime(
        folder=folder,
        store=ConversationStore(folder),
        credentials=_Credentials(parts.database),
        start_block=lambda call: _part("startup").start_block(parts, call),
        make_feed=lambda gate: _part("feed").Feed(parts, gate),
        launch=partial(launch.start, endpoint=str(endpoint) if endpoint is not None else _endpoint(parts)),
        close_client=launch.close,
        make_voice=_Voices(parts, folder))
    changes = getattr(parts, "changes", None)
    if changes is not None:                      # both only schedule work: they are called from the committing thread
        changes.add_commit_listener(runtime.changed)
        changes.add_wildcard_listener(runtime.changed)
    return OnCallHttp(runtime=runtime, session_work=getattr(parts.native_chat, "session_work", None))


def mcp_transport(parts, authentication, origins):
    """The server of ``/mcp/oncall``, with every tool module's tools behind the runtime's gate; None when On-call is not
    composed."""
    surface = getattr(parts, "oncall", None)
    if surface is None:
        return None
    tools = [tool for name in TOOL_MODULES for tool in _part(name).tools(parts, surface.runtime)]
    return _part("mcp").OnCallMcp(parts, authentication, origins, surface.runtime, tools)


def _part(name):
    return importlib.import_module(f"{__package__}.{name}")


def engine_folder(parts, folder) -> Path:
    """The usual folder of the voice engine (``ENGINE``), unless ``voice.json`` in On-call's folder names another."""
    if not (folder / VOICE_FILE).exists():
        return parts.paths.instance_root.joinpath(*ENGINE)
    named = (layout.read_json(folder / VOICE_FILE) or {}).get("engine")
    if not isinstance(named, str) or not named:
        raise DomainError("voice_unavailable", 'On-call\'s voice.json cannot be used: it must be a private file (mode 600) '
                                               'holding {"engine": "<folder>"}.')
    return Path(named)


class _Voices:
    """The service's one ``voice.Voice``, made at the first call."""

    def __init__(self, parts, folder):
        self.parts, self.folder, self.voice = parts, folder, None

    def __call__(self, on_change):
        engine = engine_folder(self.parts, self.folder)
        if not engine.is_dir():
            raise DomainError("voice_unavailable",
                              "The azelma voice is not installed here: its engine folder is missing.")
        if self.voice is None:
            self.voice = _part("voice").Voice(engine, on_change=on_change)
        return self.voice


class _Credentials:
    def __init__(self, database):
        self.database = database

    def issue(self, session_id):
        from . import credentials
        return credentials.issue(self.database, session_id)

    def revoke(self):
        from . import credentials
        credentials.revoke(self.database)
