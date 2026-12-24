"""Compose the expert sessions' parts for the running service.

The one module that imports the real modules of the parts: the session store, the credential helper and the runtime, beside
the HTTP surface and the recording of the conversations
its clients keep (``recording.py``). The classes are read where the routes need them. ``build`` composes inert parts
once, at the service's start-up, and ``transport/http.py`` reaches the result as ``runtime.expert_agents``; ``assemble``
attaches it and the runtime's service lifetime starts and stops its ``tick``, and the recording's own thread, with the
other service threads.

Nothing here runs on import and nothing starts a process or writes a file: the store writes only when a session exists or a
conversation is found, the runtime starts nothing until a session opens, and the credentials are issued per session at that
open. The discovery reads the clients' own homes and writes nothing at all; the recording reads them too, and writes only
the archive below ``<operations>/expert-agents/transcripts`` and the note beside each conversation, on its own thread.
"""

from __future__ import annotations

import logging

from .http import ExpertHttp

LOG = logging.getLogger(__name__)


def build(runtime_parts, *, endpoint=None) -> ExpertHttp:
    """Build the expert sessions' parts from the host runtime and return their owner HTTP surface.

    ``runtime_parts`` is the service's ``Runtime``: its instance paths name the installation's folders, its database the
    store the session credentials belong to, and its service origins the address an expert session's client is pointed at.
    ``endpoint`` is that address as the service advertises it to its managed sessions (``service/main.py`` passes the
    same one to ``ManagedLaunch``: ``--service-url``/``QORQUT_MCP_URL`` or ``http://<host>:<port>/mcp``); when it is not
    given, the dashboard's first configured origin stands in. The runtime's ``prepare`` normalises either with
    ``bootstrap.client.service_url`` before appending ``/mcp/expert``."""
    from qorqut.agents.preferences import load_preferences

    from . import access, credentials, startup
    from .found import FoundConversations
    from .recording import Recorder
    from .runtime import ExpertRuntime
    from .store import SessionStore

    paths = runtime_parts.paths
    root = paths.expert_agents                       # <operations>/expert-agents: the classes, index.json and work folders
    store = SessionStore(root)

    # The owner's general preferences are read with each class's group skills, so they reach every expert and a change of
    # them moves the signal, also for a class without groups. The view is asked for per read: it may be attached later.
    def skills(class_def):
        view = getattr(runtime_parts.resolver, "agentic_view", None)
        marker = None if view is None else view.change_marker()    # before the read: a change made while it runs shows
        found = access.group_skills(class_def, runtime_parts.application, runtime_parts.resolver)
        if view is not None:
            try:
                found.preferences = load_preferences(view).text
            except Exception:  # noqa: BLE001 - the folder keeps the preferences it holds, and the next read tries again
                marker = None
            found.signal = None if found.signal is None or marker is None else (found.signal, marker)
        return found

    def skills_signal(class_def):
        signal = access.group_signal(class_def, runtime_parts.application, runtime_parts.resolver)
        view = getattr(runtime_parts.resolver, "agentic_view", None)
        if view is None:
            return signal
        marker = view.change_marker()
        return None if signal is None or marker is None else (signal, marker)

    sessions = ExpertRuntime(
        operations_root=paths.operations,
        runtime_root=paths.expert_agents_runtime,    # <operations>/.runtime/expert-agents
        store=store,
        classes_root=root,
        endpoint=str(endpoint) if endpoint is not None else _endpoint(runtime_parts),
        issue_credential=lambda session_id, class_id: credentials.issue(runtime_parts.database, session_id, class_id),
        # The read tools a class names that this installation does not have: surface the computed catalog
        # (``access.py``), so the session is told which tools are missing.
        missing_tools=lambda class_def: access.catalog_for(class_def, runtime_parts.application, runtime_parts.resolver).missing,
        # The skills the extensions in the class's groups give it, from the packages in the agentic layer, so a session
        # reads the same instructions the coordinator's agents do.
        skills=skills,
        # What moves when those skills or the owner's preferences may have changed, asked before reading them again.
        skills_signal=skills_signal,
        # The startup context block the session's instruction file opens with: the coordinator's copied sections and the
        # live snapshot, read when the session opens.
        startup_context=lambda class_def: startup.startup_text(runtime_parts.application, runtime_parts.resolver),
        defaults=defaults,
        # The conversations the clients started in the folder or below it: the runtime's tick takes them in, so every one
        # of them is in the list within a few seconds of its first message.
        discovery=FoundConversations(root),
    )
    # Every conversation of that folder is kept as it grows, beside Ordubashy's own transcripts: its own thread, so a first
    # run over a folder that already holds hundreds of megabytes delays neither a request nor the service's start.
    recording = Recorder(root, rows=lambda: store.list(include_archived=True))
    return ExpertHttp(store=store, runtime=sessions, classes_root=root, providers=_providers(runtime_parts),
                      session_work=getattr(runtime_parts.native_chat, "session_work", None), recording=recording)


def defaults(provider: str):
    """Ordubashy's role defaults for a client: the ``(model, effort)`` a session of it starts with when the row names
    neither. The existing code's own tables decide: Claude Code's ``CLAUDE_ROLE_DEFAULTS`` and Codex's
    ``ROLE_MODEL_DEFAULTS`` (``managed_runtime/clients.py``, ``bootstrap/codex_config.py``)."""
    from qorqut.agents.roles import ORDUBASHY_ROLE
    from qorqut.bootstrap import codex_config
    from qorqut.managed_runtime import clients

    if provider == clients.CODEX:
        return codex_config.role_model_default(ORDUBASHY_ROLE) or (None, None)
    return clients.role_defaults(provider, ORDUBASHY_ROLE)


def _providers(runtime_parts):
    """``providers()`` for the surface: the clients this installation offers and the one a new session starts on."""
    def providers():
        from qorqut.managed_runtime import clients, options
        ready = options.ready_function()             # the status Settings reads, asked once per call
        return {"providers": [{"id": name, "name": clients.NAMES[name], "ready": bool(ready(name))}
                              for name in clients.CLIENTS],
                "default_provider": _default_provider(runtime_parts, ready)}
    return providers


def _default_provider(runtime_parts, ready) -> str:
    """The client a new session starts on: Ordubashy's effective client (``managed_runtime/options.py``), unless this
    installation cannot run it now; then the first client that is ready, so a fresh install does not preselect one whose
    first message would fail. With nothing ready at all, Ordubashy's own client stays."""
    from qorqut.managed_runtime import clients, options
    from qorqut.management.identity import configured_ordubashy
    from qorqut.native_chat import store as profiles

    preferred = options.choose(None, None, ready)
    try:
        with runtime_parts.database.read() as uow:
            agent_id = configured_ordubashy(uow)
            profile = profiles.active_profile(uow.connection, agent_id, runtime_parts.paths) if agent_id else None
        if profile is not None:
            preferred = options.effective_client(runtime_parts.paths, agent_id, profile, ready)
    except Exception:  # noqa: BLE001 - a client that cannot be read is offered as the first ready one
        LOG.debug("Ordubashy's client could not be read", exc_info=True)
    if _ready(ready, preferred):
        return preferred
    return next((name for name in clients.CLIENTS if _ready(ready, name)), preferred)


def _ready(ready, client) -> bool:
    """Whether this installation can run a client now; a status that cannot be read is "not ready"."""
    try:
        return bool(ready(client))
    except Exception:  # noqa: BLE001
        return False


def _endpoint(runtime_parts) -> str:
    """The fallback address when the service does not pass its advertised endpoint: its own first configured origin
    (``runtime.service_origins``; the dashboard's address is first)."""
    origins = getattr(runtime_parts, "service_origins", ()) or ()
    return str(origins[0]).rstrip("/") if origins else ""


__all__ = ["build", "defaults"]