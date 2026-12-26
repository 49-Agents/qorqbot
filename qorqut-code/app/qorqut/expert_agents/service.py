from __future__ import annotations

import logging

from .common import attempt
from .http import ExpertHttp

LOG = logging.getLogger(__name__)


def build(runtime_parts, *, endpoint=None) -> ExpertHttp:
    """Starts and writes nothing. ``endpoint`` is the address the service advertises to its sessions."""
    from qorqut.agents.preferences import load_preferences

    from . import access, credentials, startup
    from .found import FoundConversations
    from .recording import Recorder
    from .runtime import ExpertRuntime
    from .store import SessionStore

    def of_class(question):
        return lambda class_def: question(class_def, runtime_parts.application, runtime_parts.resolver)

    root = runtime_parts.paths.expert_agents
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

    runtime = ExpertRuntime(
        operations_root=runtime_parts.paths.operations, runtime_root=runtime_parts.paths.expert_agents_runtime,
        store=store, classes_root=root, endpoint=_endpoint(runtime_parts) if endpoint is None else str(endpoint),
        issue_credential=lambda session_id, class_id: credentials.issue(runtime_parts.database, session_id, class_id),
        missing_tools=of_class(lambda *parts: access.catalog_for(*parts).missing),
        skills=skills,
        skills_signal=skills_signal,
        startup_context=of_class(lambda _, *parts: startup.startup_text(*parts)),
        defaults=defaults, discovery=FoundConversations(root))
    return ExpertHttp(store=store, runtime=runtime, classes_root=root, providers=_providers(runtime_parts),
                      session_work=getattr(runtime_parts.native_chat, "session_work", None),
                      recording=Recorder(root, rows=lambda: store.list(include_archived=True)))


def defaults(provider: str):
    from qorqut.agents.roles import ORDUBASHY_ROLE
    from qorqut.bootstrap import codex_config
    from qorqut.managed_runtime import clients

    if provider == clients.CODEX:
        return codex_config.role_model_default(ORDUBASHY_ROLE) or (None, None)
    return clients.role_defaults(provider, ORDUBASHY_ROLE)


def _providers(runtime_parts):
    def providers():
        from qorqut.managed_runtime import clients, options
        ready = options.ready_function()    # asked once per call
        return {"providers": [{"id": name, "name": clients.NAMES[name], "ready": bool(ready(name))}
                              for name in clients.CLIENTS],
                "default_provider": _default_provider(runtime_parts, ready)}
    return providers


def _default_provider(runtime_parts, ready):
    """Ordubashy's own client, or the first ready one when his cannot run here; his again when none is ready."""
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
    except Exception:  # noqa: BLE001
        LOG.debug("Ordubashy's client could not be read", exc_info=True)
    return next((name for name in (preferred, *clients.CLIENTS) if attempt(False, ready, name)), preferred)


def _endpoint(runtime_parts) -> str:
    origins = getattr(runtime_parts, "service_origins", ()) or ("",)
    return str(origins[0]).rstrip("/")
