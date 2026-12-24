"""Which client and model a session starts with.

``sessions_start`` takes ``model`` (a name of the model list), ``client``, or neither: the client comes from the model's entry;
a client that differs from it is a ``validation_error``; only a client gives that client's default model; nothing gives the
list's default (Sonnet). The list has one source, ``managed_runtime/session_models.py`` (``config/session-models.json`` of the
instance; Sonnet and Haiku when the file was never seeded): this module only shapes its answer for the start."""
from qorqut.managed_runtime import session_models

RUNTIMES = {'claude': 'claude-code', 'codex': 'codex'}


def resolve(model=None, client=None, instance=None) -> dict:
    """``{name, client, model}``: the entry chosen, its ``model`` the id the client is given (the entry's name for a wrapper)."""
    entry = session_models.resolve(instance, model, client)
    return {'name': entry['name'], 'client': entry['client'], 'model': entry.get('model') or entry['name']}
