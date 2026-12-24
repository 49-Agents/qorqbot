"""The local record of a session's binding, written by the hooks and by the service when the binding changes.

``register`` writes the receipt a session's MCP bridge reads (in the agent's own folder) and, on a server installation, the record
the service's host worker reads (``state/agent-supervisor``); ``register_pending`` leaves the repair the worker services when a hook
could not finish, and ``clear_pending`` takes it back once the hook's own response settled the matter."""
from __future__ import annotations
import json
from pathlib import Path
import socket

from qorqut.installation import installation_config
from qorqut.release_worker.lifetime import atomic_json, exclusion
from .client import load_registration, write_json_private


def register_pending(registration_path,native):
    config = installation_config()
    if config is None: return False
    root = Path(config['root'])
    atomic_json(root/'state/agent-recovery'/f"{native['registration_id']}-{native['session_id']}.json",
        {**native,'registration_path':str(registration_path)})
    return True


def clear_pending(registration_path,native):
    """Remove this session's pending repair once the synchronous bootstrap has settled it without a binding to record."""
    config = installation_config()
    if config is None: return False
    pending = Path(config['root'])/'state/agent-recovery'/f"{native['registration_id']}-{native['session_id']}.json"
    try:
        if json.loads(pending.read_text()).get('owner')==native['owner']:
            pending.unlink();return True
    except (OSError,ValueError):pass
    return False


def register(registration_path, native, response):
    if response.get('inbox_generation') is None:
        return False
    config = installation_config()
    registration = load_registration(registration_path)
    binding = {'registration_id':registration['registration_id'],'session_id':native['session_id'],
        'generation':response['inbox_generation'],'owner':native['owner'],'runtime':native['runtime'],
        'host':native.get('host',socket.gethostname()),'registration_path':str(registration_path),'desired_state':response.get('inbox_desired_state','running')}
    write_json_private(Path(registration['workspace'])/'.qorqut/session-binding.json',binding)
    # A folder or desktop installation has no installation configuration and no host worker: the receipt in the agent's own
    # folder is its whole binding, and its MCP bridge reads it there. A server installation also records it for the service's host worker.
    if config is None:
        return True
    root = Path(config['root'])
    # Preserve cached command paths against native process start, independent
    # of configuration rewrites. Observation-based migration releases them.
    cached = Path(registration['workspace'])/'.qorqut/cached-runtime-references.json'
    if cached.is_file():
        values = json.loads(cached.read_text())
        from .runtime_references import cache
        cache(root,native['owner'],values['references'],registration_id=registration['registration_id'],
              session_id=native['session_id'])
    with exclusion(root,shared=True):
        atomic_json(root/'state/agent-supervisor'/f"{registration['registration_id']}.json",binding)
        pending=root/'state/agent-recovery'/f"{native['registration_id']}-{native['session_id']}.json"
        if pending.is_file():
            try:
                if json.loads(pending.read_text()).get('owner')==native['owner']:pending.unlink()
            except (OSError,ValueError):pass
    return True
