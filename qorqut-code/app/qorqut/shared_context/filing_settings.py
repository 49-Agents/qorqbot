"""The owner's view of and change to the Context filing setting (/api/root/context-filing)."""
from __future__ import annotations

from qorqut.managed_runtime import models, options
from qorqut.shared_context import filing_client
from qorqut_operations.contracts import DomainError

LABEL = "Context filing"


def _fixed(runtime):
    """The explicit configuration that decides instead of the setting, if this service was started with one."""
    services = getattr(runtime, "context_services", None)
    pipeline = getattr(getattr(services, "composition", None), "pipeline", None)
    runner = getattr(pipeline, "runner", None)
    if (pipeline is None or isinstance(runner, filing_client.FollowingRunner)
            or callable(getattr(runner, "for_attempt", None))):
        return None
    from qorqut_context.claude_runner import is_claude
    config = pipeline.config
    return {"client": filing_client.CLAUDE if is_claude(config) else filing_client.CODEX, "model": config.model}


def _coordinator(runtime, ready):
    return filing_client.coordinator_client(runtime.database, runtime.paths, ready)


def _view(runtime, ready):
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
    if not isinstance(body, dict):
        raise DomainError("validation_error", "The Context filing setting must be an object")
    if unknown := sorted(set(body) - set(filing_client.FIELDS)):
        raise DomainError("validation_error", "Request fields are invalid",
                          field_errors={name: "unknown field" for name in unknown})
    ready = ready or options.ready_function()
    current = filing_client.read(runtime.paths)
    try:
        client, model = (options._valid(name, body[name]) if name in body else getattr(current, name)
                         for name in filing_client.FIELDS)
    except options.OptionsError as error:
        raise DomainError(error.code, str(error)) from None
    after = filing_client.choose(client, _coordinator(runtime, ready), ready)
    if model and not models.fits(after, model):
        if "model" in body:
            raise DomainError("validation_error", models.mismatch_text(after, model, LABEL))
        body = {**body, "model": None}  # the stored model no longer fits the new client
    try:
        filing_client.write(runtime.paths, **body)
    except options.OptionsError as error:
        raise DomainError(error.code, str(error)) from None
    except (OSError, ValueError):
        raise DomainError("operation_unavailable", "The Context filing setting could not be saved") from None
    return _view(runtime, ready)
