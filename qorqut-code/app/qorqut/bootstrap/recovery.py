"""Session-local preparation failures, advisory only; never grant authority."""
import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

from qorqut_system import locks
from .client import path_has_symlink, write_json_private

DENIALS = frozenset({'forbidden', 'invalid_principal', 'inactive_agent', 'invalid_credential',
    'missing_credential', 'missing_registration', 'invalid_registration', 'registration_conflict'})


@contextmanager
def locked(registration, session):
    """Serialize short local state updates, never HTTP or native delivery."""
    path = state_path(registration, session)
    if path is None:
        yield
        return
    with locked_path(path):
        yield


@contextmanager
def locked_path(path):
    """The same lock for one episode file, named by its path instead of its session."""
    path = path.with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locks.lock(path.parent, path.name, mode=0o600):
        yield


def state_path(registration, session):
    if not isinstance(session, str) or not session or 'workspace' not in registration:
        return None
    path = Path(registration['workspace']) / '.qorqut/preparation-recovery' / (
        hashlib.sha256(session.encode()).hexdigest() + '.json')
    if path_has_symlink(path):
        raise OSError('Preparation state cannot follow symlinks')
    return path


def read(registration, session):
    path = state_path(registration, session)
    if path is None or not path.exists():
        return None
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or value.get('runtime') not in {'codex', 'claude-code'}:
            raise ValueError('Invalid preparation state')
    except ValueError as exc:
        raise OSError('Invalid preparation state') from exc
    if value.get('registration_id') != registration['registration_id']:
        return None
    return value


def record(registration, session, runtime, code, *, owner=None, details=None):
    path = state_path(registration, session)
    if path:
        with locked(registration, session):
            prior = read(registration, session)
            same = prior and prior.get('runtime') == runtime and prior.get('owner') == owner
            value = {**(prior if same else {}), 'registration_id': registration['registration_id'], 'runtime': runtime,
                'code': code, 'owner': owner,
                'failure_id': prior['failure_id'] if same else str(uuid.uuid4())}
            if prior and prior.get('told'):
                value['told'] = True
            if isinstance(details,dict) and isinstance(details.get('reason'),str) and re.fullmatch('[a-z_]{1,80}',details['reason']):
                value['last_request'] = {'code':code,'reason':details['reason']}
                if type(details.get('elapsed_ms')) in (int,float):
                    value['last_request']['elapsed_ms'] = details['elapsed_ms']
            write_json_private(path, value)
            return value


def mark_told(registration, session):
    """The conversation was shown this failure, so its end is worth one line."""
    path = state_path(registration, session)
    if path:
        with locked(registration, session):
            current = read(registration, session)
            if current and not current.get('told'):
                write_json_private(path, {**current, 'told': True})


def clear(registration, session, *, failure_id=None):
    path = state_path(registration, session)
    if path:
        with locked(registration, session):
            current = read(registration, session)
            if failure_id is None or current and current.get('failure_id') == failure_id:
                path.unlink(missing_ok=True)


def close_dead(registration, alive):
    """Close the episodes of this agent whose native process is gone; an episode of a live or unknown owner is never touched.

    Returns the number closed. A workspace that no longer exists has nothing to close and is not recreated."""
    directory = Path(registration['workspace']) / '.qorqut/preparation-recovery'
    if not directory.is_dir() or path_has_symlink(directory):
        return 0
    closed = 0
    for path in directory.glob('*.json'):
        try:
            with locked_path(path):
                value = json.loads(path.read_text())
                owner = value.get('owner') if isinstance(value, dict) else None
                if (isinstance(value, dict) and value.get('registration_id') == registration['registration_id']
                        and isinstance(owner, str) and not alive(owner)):
                    path.unlink(missing_ok=True)
                    closed += 1
        except (OSError, ValueError):
            continue
    return closed
