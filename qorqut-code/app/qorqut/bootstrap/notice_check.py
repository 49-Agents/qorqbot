"""A system notice does not prepare everything again.

A conversation whose preparation was delivered keeps the service's digest of it: rules, skills, preferences, profile, tools,
prepared files and the inbox owner. For a system notice its hook asks only whether that digest still stands. It does: the input
goes on without a preparation. Changed, unknown or failing: the full preparation, as for every other input. Each waiting
notice asks for itself, so none runs on an answer older than its own.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

from qorqut_operations.errors import DomainError
from .client import REQUEST_TIMEOUT, path_has_symlink, write_json_private

ROUTE = '/api/agent/bootstrap/check'
# The application's own inputs: from the first character to the last inside its tags.
NOTICE = re.compile(r'<qorqut-.*</qorqut-[a-z-]+>', re.S)
# What a prompt's output still takes from a preparation that changed nothing.
KEPT = ('effective_config_id', 'first_conversation', 'context_reads_available')


def system_notice(prompt, runtime) -> bool:
    """Whether the whole input is system notices. The owner's own words, also beside a notice, are not."""
    from .activity_hook import CLAUDE_PASTE
    if not isinstance(prompt, str):
        return False
    match = CLAUDE_PASTE.fullmatch(prompt) if runtime == 'claude-code' else None
    return NOTICE.fullmatch((match.group(2) if match else prompt).strip()) is not None


def _stamp(registration, session_id) -> Path:
    name = hashlib.sha256(session_id.encode()).hexdigest() + '.json'
    path = Path(registration['workspace']) / '.qorqut/notice-check' / name
    if path_has_symlink(path):
        raise OSError('The preparation stamp cannot follow symlinks')
    return path


def keep(registration, session_id, response) -> None:
    """Remember the preparation this conversation now holds; ``None`` or an answer without a digest forgets the last one."""
    try:
        path = _stamp(registration, session_id)
        if not response or not isinstance(response.get('state'), str):
            path.unlink(missing_ok=True)
            return
        write_json_private(path, {'registration_id': registration['registration_id'], 'state': response['state'],
                                  'inbox_generation': response.get('inbox_generation'),
                                  **{key: response[key] for key in KEPT if key in response}})
    except (DomainError, OSError, ValueError, TypeError):
        pass  # Without a stamp the next notice gets the full preparation.


def confirmed(client, registration, session_id, runtime, native, last_config_id) -> dict | None:
    """The kept preparation as a bootstrap answer when the service confirms that it still stands, else ``None``."""
    from qorqut.installation import installation_config
    from .handoff import read
    timeout = getattr(client, 'timeout', None)
    try:
        stamp = json.loads(_stamp(registration, session_id).read_text())
        if (stamp['registration_id'] != registration['registration_id']
                or not last_config_id or stamp['effective_config_id'] != last_config_id):
            return None
        config = installation_config()
        root = Path(config['root']) if config else None
        if root and (root / 'state/agent-recovery' / f"{registration['registration_id']}-{session_id}.json").exists():
            return None  # A repair of this session is still open.
        if stamp['inbox_generation'] is not None:
            # The agent's tools read these records, and only a preparation writes them again.
            records = [Path(registration['workspace']) / '.qorqut/session-binding.json']
            if root:
                records.append(root / 'state/agent-supervisor' / f"{registration['registration_id']}.json")
            for record in map(read, records):
                if (record.get('session_id'), record.get('owner'), record.get('generation')) != (
                        session_id, native['owner'], stamp['inbox_generation']):
                    return None
        client.timeout = REQUEST_TIMEOUT
        answer = client.post(ROUTE, {'registration_id': registration['registration_id'], 'session_id': session_id,
                                     'runtime': runtime, 'owner': native['owner'], 'state': stamp['state']})
        if answer.get('unchanged') is not True:
            return None
        return {**{key: stamp[key] for key in KEPT if key in stamp}, 'ready': True, 'refresh_required': False}
    except (DomainError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    finally:
        if timeout is not None:
            client.timeout = timeout


# The service's side.

def digest(runtime, principal, *, registration_id, session_id, owner=None, config_id, first_conversation) -> str | None:
    """One digest of everything a prompt's preparation depends on, or ``None`` when this conversation must not rely on one:
    another conversation or process owns the agent's inbox."""
    from qorqut_operations.contracts import canonical_hash
    from qorqut.agents.resolver import _stat, _tree_signature
    from qorqut.installation import app_manifest
    from .diagnostics import prepared_helpers
    from .preparation import managed_skill_directories
    with runtime.database.read() as uow:
        registration = uow.connection.execute('SELECT * FROM machine_registrations WHERE id=? AND principal_id=?',
                                              (registration_id, principal.id)).fetchone()
        inbox = uow.connection.execute(
            'SELECT consumer_id,binding_json,generation,desired_state FROM native_session_owners WHERE agent_id=?',
            (principal.id,)).fetchone()
    if registration is None:
        return None
    if inbox is not None:
        bound = json.loads(inbox['binding_json']).get('owner')
        if inbox['consumer_id'] != session_id or (owner and str(bound).split(':')[:2] != owner.split(':')[:2]):
            return None
    workspace = Path(registration['workspace'])
    projection = json.loads(registration['projection_json'])
    helpers = prepared_helpers(projection, str(workspace))
    return canonical_hash({
        'config': config_id, 'first': first_conversation, 'application': app_manifest(), 'registration': dict(registration),
        'inbox': None if inbox is None else [inbox['consumer_id'], inbox['generation'], inbox['desired_state']],
        'files': [[name, _stat(workspace / name)] for name in sorted(projection.get('files', {}))],
        'skills': [[str(path), _stat(path), _tree_signature(path) if path.is_dir() else None]
                   for path in managed_skill_directories(workspace)],
        'helpers': [helpers.get('ready'), helpers.get('reason')]})


def unchanged(runtime, principal, *, registration_id, session_id, state, owner=None, agent_runtime='claude-code') -> bool:
    """Whether ``state`` is still this conversation's digest. A read from one verified catalogue: no preparation, no repair."""
    resolver = runtime.resolver
    with resolver.require_agentic_view().read_snapshot():
        config = resolver.resolve_agent_config(principal, include_preparation=False)
    management = getattr(resolver, 'management', None)
    current = digest(runtime, principal, registration_id=registration_id, session_id=session_id, owner=owner,
                     config_id=config.effective_config_id,
                     first_conversation=management.first_conversation(principal) if management else '')
    if current is None or current != state:
        return False
    if runtime.activity:  # As a preparation does: a session whose record was removed is recorded again.
        runtime.activity.register_session(SimpleNamespace(principal_id=principal.id), registration_id, session_id,
                                          agent_runtime)
    return True
