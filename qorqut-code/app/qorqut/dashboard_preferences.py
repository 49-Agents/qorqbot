from contextlib import contextmanager
import hashlib
import json
import logging
from pathlib import Path

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files


def _folder(runtime_directory):
    return Path(runtime_directory) / 'dashboard-preferences'


def _owner_file(runtime_directory, owner_id, suffix):
    return _folder(runtime_directory) / (hashlib.sha256(owner_id.encode()).hexdigest() + suffix)


@contextmanager
def _locked(path):
    """Cross-process lock of one preferences file; creates the folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock, locks.held(lock):
        yield


def _save(path, value, prefix):
    private_files.replace_entry(path.parent, path.name, json.dumps(value).encode(), mode=0o600, prefix=prefix,
                                chmod=False)
    private_files.fsync_directory(path.parent)


def _load(path, message):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        raise DomainError('operation_failed', message) from None


def testing_mode(runtime_directory, owner_id, change=None):
    path = _owner_file(runtime_directory, owner_id, '.testing-mode.json')

    def valid(value):
        return isinstance(value, dict) and set(value) == {'enabled'} and type(value['enabled']) is bool

    if change is not None:
        if not valid(change):
            raise DomainError('validation_error', 'Supply exactly an enabled boolean')
        saved = dict(change)
        with _locked(path):
            _save(path, saved, '.testing-mode-')
        return saved
    if not path.exists():
        return {'enabled': False}
    saved = _load(path, 'The saved Testing mode preference could not be read')
    if not valid(saved):
        raise DomainError('operation_failed', 'The saved Testing mode preference is not valid')
    return saved


def _is_agent_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 200


def pins(runtime_directory, owner_id, change=None):
    """change: {'initialize': ids}, ignored once saved, or {'agent_id', 'pinned'}. A saved empty list stays empty."""
    path = _owner_file(runtime_directory, owner_id, '.json')
    with _locked(path):
        saved = json.loads(path.read_text()) if path.exists() else None
        ids = list(saved['pinned_agents']) if saved is not None else []
        if change is not None:
            if set(change) == {'initialize'}:
                incoming = change['initialize']
                if not isinstance(incoming, list) or len(incoming) > 200 or not all(map(_is_agent_id, incoming)):
                    raise DomainError('validation_error', 'Invalid saved agent pins')
                if saved is None:
                    ids = list(dict.fromkeys(incoming))
            elif set(change) == {'agent_id', 'pinned'}:
                agent, pinned = change['agent_id'], change['pinned']
                if not _is_agent_id(agent) or type(pinned) is not bool:
                    raise DomainError('validation_error', 'Supply an agent ID and pinned boolean')
                ids = [other for other in ids if other != agent] + ([agent] if pinned else [])
                if len(ids) > 200:
                    raise DomainError('validation_error', 'Too many agent pins')
            else:
                raise DomainError('validation_error', 'Invalid pin preference update')
            saved = {'pinned_agents': ids}
            _save(path, saved, '.pins-')
        return {'initialized': saved is not None, 'pinned_agents': ids}


# The first value of a field also gives its type.
DISPLAY_FIELDS = {
    'theme': ('dark', 'light', 'system'),
    'text_size': ('small', 'default', 'large'),
    **dict.fromkeys(('notify_replies', 'notify_signoffs', 'notify_reminders', 'notify_routines'), (True, False)),
}


def display(runtime_directory, owner_id, change=None):
    """Display choices set outside a browser; each browser applies a field once per new revision.

    Returns {"fields": {name: {"value", "revision"}}, "revision": highest so far, 0 if never set}.
    """
    path = _owner_file(runtime_directory, owner_id, '.display.json')

    def valid(name, value):
        return name in DISPLAY_FIELDS and type(value) is type(DISPLAY_FIELDS[name][0]) and value in DISPLAY_FIELDS[name]

    def read():
        if not path.exists():
            return {}
        saved = _load(path, 'The saved display choices could not be read')
        fields = saved.get('fields') if isinstance(saved, dict) else None
        if not isinstance(fields, dict):
            raise DomainError('operation_failed', 'The saved display choices are not valid')
        return {name: {'value': item['value'], 'revision': item['revision']} for name, item in fields.items()
                if isinstance(item, dict) and valid(name, item.get('value'))
                and type(item.get('revision')) is int and item['revision'] > 0}

    def answer(fields):
        return {'fields': fields, 'revision': max((item['revision'] for item in fields.values()), default=0)}

    if change is None:
        return answer(read())
    if not isinstance(change, dict) or not change or not all(valid(*item) for item in change.items()):
        raise DomainError('validation_error',
                          'Supply display fields with allowed values: ' + ', '.join(sorted(DISPLAY_FIELDS)))
    with _locked(path):
        fields = read()
        for revision, name in enumerate(sorted(change), answer(fields)['revision'] + 1):
            fields[name] = {'value': change[name], 'revision': revision}
        _save(path, {'fields': fields}, '.display-')
    return answer(fields)


def operational_timezone(runtime_directory, change=None):
    from qorqut.atomic_write import atomic_write
    from qorqut_operations import local_time
    path = _folder(runtime_directory) / 'operational-timezone.json'
    if change is not None:
        if not isinstance(change, dict) or set(change) != {'timezone'}:
            raise DomainError('validation_error', 'Supply exactly a timezone name')
        name = local_time.valid_zone(change['timezone'])
        with _locked(path):
            atomic_write(path, json.dumps({'timezone': name}).encode(), mode=0o600)
            local_time.set_owner_timezone(name)
    return {'timezone': local_time.current_timezone(), 'source': local_time.timezone_source()}


def apply_operational_timezone(runtime_directory):
    from qorqut_operations import local_time
    path = _folder(runtime_directory) / 'operational-timezone.json'
    try:
        saved = json.loads(path.read_text())
        local_time.set_owner_timezone(saved['timezone'])
    except (OSError, ValueError, KeyError, TypeError, DomainError) as error:
        if not isinstance(error, FileNotFoundError):
            logging.getLogger(__name__).warning('The saved owner timezone is not usable; using the environment or UTC')
        local_time.set_owner_timezone(None)
