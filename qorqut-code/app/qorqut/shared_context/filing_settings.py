"""The owner's Context filing setting (client and model), behind one owner-only route.

``GET  /api/root/context-filing``  -> the view
``POST /api/root/context-filing``  ``{client?, model?}`` (``null`` or empty clears one) -> the same view

The view is ``{client, model, effective_client, effective_model, model_default, model_fits, coordinator_client, automatic_client, clients:
{claude: {ready}, codex: {ready}}, defaults, suggestions, fixed}``: ``client`` and ``model`` are what is stored (``null`` =
Automatic / the client's default), ``effective_*`` what the next filing attempt uses (``filing_client.selection``),
``coordinator_client`` the client Ordubashy uses (what Automatic follows), ``automatic_client`` the client Automatic picks now, ``clients`` which CLIs are installed and signed in,
``defaults`` and ``suggestions`` the model names per client. ``fixed`` is ``{client, model}`` when this service was started with
an explicit ``--context-config``, which then decides instead of this setting (the setting is still stored for later starts);
otherwise ``null``.

A model must belong to the client that files after the change (``managed_runtime.models``): a named model of the other client is
refused with a plain sentence; a stored model that no longer fits because the client changed is cleared in the same write. A
change applies from the next filing attempt, including a retry of a blocked input. The storage and the choice are
``filing_client``; the route and its owner guard are in ``transport/http.py``.
"""

from __future__ import annotations

from qorqut_operations.contracts import DomainError

from qorqut.managed_runtime import models, options
from qorqut.shared_context import filing_client

LABEL = "Context filing"


def _fixed(runtime) -> dict | None:
    """The explicit configuration this service runs with instead of the setting, or None when the setting decides."""
    services = getattr(runtime, "context_services", None)
    pipeline = getattr(getattr(services, "composition", None), "pipeline", None)
    runner = getattr(pipeline, "runner", None)
    if pipeline is None or isinstance(runner, filing_client.FollowingRunner) or callable(getattr(runner, "for_attempt", None)):
        return None
    from qorqut_context.claude_runner import is_claude
    config = pipeline.config
    return {"client": filing_client.CLAUDE if is_claude(config) else filing_client.CODEX, "model": config.model}


def _coordinator(runtime, ready):
    return filing_client.coordinator_client(runtime.database, runtime.paths, ready)


def _view(runtime, ready) -> dict:
    stored = filing_client.read(runtime.paths)
    coordinator = _coordinator(runtime, ready)
    chosen = filing_client.selection(runtime.paths, coordinator, ready)
    return {**stored.public(), "effective_client": chosen["client"], "effective_model": chosen["model"],
            "model_default": chosen["model_default"], "model_fits": models.fits(chosen["client"], stored.model),
            "coordinator_client": coordinator, "automatic_client": filing_client.choose(None, coordinator, ready),
            "clients": {name: {"ready": bool(ready(name))} for name in filing_client.CLIENTS},
            "defaults": dict(filing_client.DEFAULT_MODELS),
            "suggestions": {name: list(values) for name, values in filing_client.SUGGESTIONS.items()},
            "fixed": _fixed(runtime)}


def view(runtime, *, ready=None) -> dict:
    return _view(runtime, ready or options.ready_function())


def change(runtime, body, *, ready=None) -> dict:
    """Apply the owner's change and return the new view. ``DomainError``: ``validation_error`` (a bad body or value, or a model of
    the other client), ``operation_unavailable`` (the setting could not be saved)."""
    if not isinstance(body, dict):
        raise DomainError("validation_error", "The Context filing setting must be an object")
    unknown = sorted(set(body) - set(filing_client.FIELDS))
    if unknown:
        raise DomainError("validation_error", "Request fields are invalid", field_errors={name: "unknown field" for name in unknown})
    ready = ready or options.ready_function()
    current = filing_client.read(runtime.paths)
    try:
        client = options._valid("client", body["client"]) if "client" in body else current.client
        model = options._valid("model", body["model"]) if "model" in body else current.model
    except options.OptionsError as error:
        raise DomainError(error.code, str(error)) from None
    # The client that files once this change is in.
    after = filing_client.choose(client, _coordinator(runtime, ready), ready)
    if model and not models.fits(after, model):
        if "model" in body:
            raise DomainError("validation_error", models.mismatch_text(after, model, LABEL))
        body = {**body, "model": None}
    try:
        filing_client.write(runtime.paths, **body)
    except options.OptionsError as error:
        raise DomainError(error.code, str(error)) from None
    except (OSError, ValueError):
        raise DomainError("operation_unavailable", "The Context filing setting could not be saved") from None
    return _view(runtime, ready)
