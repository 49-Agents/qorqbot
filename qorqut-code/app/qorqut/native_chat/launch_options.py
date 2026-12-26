"""The owner's client, model and effort of one agent; the storage and its rules are ``qorqut.managed_runtime.options``."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext

from qorqut_operations.contracts import DomainError

from qorqut.bootstrap import codex_config
from qorqut.managed_runtime import clients, mode, models, options as stored

from . import store

FIELDS = stored.FIELDS
PRODUCTS = ("claude", "codex")


def session_open(managed, agent_id: str, *, unverified: bool = True) -> bool:
    """``unverified`` is the answer for a session that cannot be verified now."""
    try:
        return managed is not None and managed.handle(agent_id) is not None
    except Exception:
        return unverified


def _owned_profile(chat, principal_id, agent_id) -> dict:
    with chat.database.read() as uow:
        return chat._target(uow, principal_id, agent_id)


@contextmanager
def _domain_errors():
    try:
        yield
    except stored.OptionsError as error:
        raise DomainError(error.code, str(error)) from None


def _view(chat, runtime, profile, agent_id, ready, applied=False) -> dict:
    chosen, client = stored.read(runtime.paths, agent_id), stored.effective_client(runtime.paths, agent_id, profile, ready)
    role = stored.profile_role(profile)
    codex = client == clients.CODEX
    model, effort = codex_config.role_model_default(role) or (None, None) if codex else clients.role_defaults(client, role)
    running = not mode.is_terminal(runtime.paths) and session_open(getattr(chat, "managed", None), agent_id)
    return {**chosen.public(), "default_model": model, "default_effort": effort, "effective_client": client,
            "model_fits": models.fits(client, chosen.model), "clients": {name: {"ready": bool(ready(name))} for name in PRODUCTS},
            "suggestions": {name: list(models.SUGGESTIONS[name]) for name in PRODUCTS}, "session_open": running, "applied": applied}


def view(chat, runtime, principal_id: str, agent_id: str, *, ready=None) -> dict:
    profile = _owned_profile(chat, principal_id, agent_id)
    return _view(chat, runtime, profile, agent_id, ready or stored.ready_function())


def change(chat, runtime, principal_id: str, agent_id: str, body, *, ready=None) -> dict:
    """``None`` clears a field. The client changes only while no session is open; a stored model that the new client cannot use is
    cleared with it. A model or effort that is set reaches an open session at once (``applied``)."""
    profile = _owned_profile(chat, principal_id, agent_id)
    if not isinstance(body, dict):
        raise DomainError("validation_error", "The options must be an object")
    unknown = sorted(set(body) - set(FIELDS))
    if unknown:
        raise DomainError("validation_error", "Request fields are invalid", field_errors=dict.fromkeys(unknown, "unknown field"))
    ready, paths = ready or stored.ready_function(), runtime.paths
    in_terminals, moves = mode.is_terminal(paths), "client" in body
    managed = None if in_terminals else getattr(chat, "managed", None)
    # With the agent's lifecycle held no open can start on the client that is being replaced.
    with managed.hold(agent_id) if moves and hasattr(managed, "hold") else nullcontext():
        now = stored.read(paths, agent_id)
        with _domain_errors():
            wanted = stored._valid("client", body["client"]) if moves else now.client
        if moves:
            if in_terminals and wanted == "codex":
                raise DomainError("validation_error", "Only Claude Code agents can run in terminals.")
            before = stored.effective_client(paths, agent_id, profile, ready)
            if session_open(managed, agent_id) and stored.choose(wanted, profile, ready) != before:
                raise DomainError("session_open", "A session is open. End it, then change the client")
        with _domain_errors():
            client = stored.choose(wanted, profile, ready)
            model = stored._valid("model", body["model"]) if "model" in body else now.model
        if model and not models.fits(client, model):
            if "model" in body:
                raise DomainError("validation_error", models.mismatch_text(client, model, _label(profile)))
            body = {**body, "model": None}
        try:
            with _domain_errors():
                stored.write(paths, agent_id, **body)
        except (OSError, ValueError):
            raise DomainError("operation_unavailable", "The options could not be saved") from None
        applied = _apply_live(managed, agent_id, body.get("model"), body.get("effort"))
    return _view(chat, runtime, profile, agent_id, ready, applied)


def _label(profile) -> str | None:
    try:
        return store.profile_label(profile) or None
    except Exception:
        return None


def _apply_live(managed, agent_id, model, effort) -> bool:
    if managed is None or model is None and effort is None:
        return False
    try:
        host = managed.handle(agent_id)
        reply = None if host is None else host.client.command("model", model=model, effort=effort)
    except Exception:  # the stored value still applies from the next start
        return False
    return isinstance(reply, dict) and reply.get("status") == "ok" and bool(reply.get("accepted"))


def models_view(chat, runtime, principal_id: str, agent_id: str, *, ready=None, catalog=None) -> dict:
    """What the client that an open would use offers; ``models`` is empty when it could not be asked."""
    from qorqut.managed_runtime import model_catalog
    profile = _owned_profile(chat, principal_id, agent_id)
    client = stored.effective_client(runtime.paths, agent_id, profile, ready or stored.ready_function())
    offered = client and (catalog or model_catalog.catalog)(client) or {}
    return {"client": client, "models": offered.get("models") or [],
            "current": offered.get("current") or dict(model_catalog.NO_CURRENT)}
