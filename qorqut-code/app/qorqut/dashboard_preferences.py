"""Owner UI preferences, outside versioned releases and operational records."""
import fcntl
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path

from qorqut_operations.contracts import DomainError


def _owner_file(runtime_directory, owner_id, suffix):
    return Path(runtime_directory) / 'dashboard-preferences' / (hashlib.sha256(owner_id.encode()).hexdigest() + suffix)


def testing_mode(runtime_directory, owner_id, change=None):
    """Read or set the owner's explicit Testing mode preference.

    The boolean lives in its own file, so enabling or disabling Testing mode
    never rewrites the saved agent pins. A missing file is the normal default:
    Testing mode is off until the owner explicitly turns it on.
    """
    path = _owner_file(runtime_directory, owner_id, '.testing-mode.json')

    def read():
        if not path.exists():
            return False
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError, UnicodeError):
            raise DomainError('operation_failed', 'The saved Testing mode preference could not be read') from None
        if not isinstance(saved, dict) or set(saved) != {'enabled'} or type(saved['enabled']) is not bool:
            raise DomainError('operation_failed', 'The saved Testing mode preference is not valid')
        return saved['enabled']

    if change is not None:
        if not isinstance(change, dict) or set(change) != {'enabled'} or type(change['enabled']) is not bool:
            raise DomainError('validation_error', 'Supply exactly an enabled boolean')
        enabled = change['enabled']
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.testing-mode-')
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump({'enabled': enabled}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return {'enabled': enabled}
    return {'enabled': read()}


def pins(runtime_directory, owner_id, change=None):
    """Read, initialize once, or set one pin under a cross-process lock.

    Per-item writes avoid clobbering changes made in another browser. Retried
    writes set a desired value rather than toggling it. An empty saved list is
    authoritative, so stale browser caches never resurrect removed pins.
    """
    directory = Path(runtime_directory) / 'dashboard-preferences'
    directory.mkdir(parents=True, exist_ok=True)
    # Owner identity comes from the authenticated installation, never the URL.
    path = directory / (hashlib.sha256(owner_id.encode()).hexdigest() + '.json')
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = json.loads(path.read_text()) if path.exists() else None
        ids = list(saved['pinned_agents']) if saved is not None else []
        if change is not None:
            if set(change) == {'initialize'}:
                incoming = change['initialize']
                if not isinstance(incoming, list) or len(incoming) > 200 or any(not isinstance(x, str) or not 1 <= len(x) <= 200 for x in incoming):
                    raise DomainError('validation_error', 'Invalid saved agent pins')
                if saved is None: ids = list(dict.fromkeys(incoming))
            elif set(change) == {'agent_id', 'pinned'}:
                identity = change['agent_id']
                if not isinstance(identity, str) or not 1 <= len(identity) <= 200 or type(change['pinned']) is not bool:
                    raise DomainError('validation_error', 'Supply an agent ID and pinned boolean')
                ids = [x for x in ids if x != identity]
                if change['pinned']: ids.append(identity)
                if len(ids) > 200: raise DomainError('validation_error', 'Too many agent pins')
            else:
                raise DomainError('validation_error', 'Invalid pin preference update')
            fd, temporary = tempfile.mkstemp(dir=directory, prefix='.pins-')
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump({'pinned_agents': ids}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try: os.fsync(directory_fd)
                finally: os.close(directory_fd)
            finally:
                if os.path.exists(temporary): os.unlink(temporary)
            saved = {'pinned_agents': ids}
        return {'initialized': saved is not None, 'pinned_agents': ids}


# What the owner's dashboards show, as set from outside a browser: theme, text size and the four desktop alerts.
DISPLAY_FIELDS = {
    'theme': ('dark', 'light', 'system'),
    'text_size': ('small', 'default', 'large'),
    'notify_replies': (True, False),
    'notify_signoffs': (True, False),
    'notify_reminders': (True, False),
    'notify_routines': (True, False),
}


def display(runtime_directory, owner_id, change=None):
    """Read or set the display choices made for the owner outside a browser (the coordinator's ``settings_set``).

    Theme, text size and desktop alerts live in each browser. A choice saved here is a request to every one of the owner's
    browsers: each applies a field once, when it first sees that field's revision, and keeps it as its own choice from then on.
    So a later change made in a browser stays until a newer revision of the same field arrives. ``change`` is a mapping of
    fields to values; each changed field gets the next revision. Returns ``{"fields": {name: {"value", "revision"}},
    "revision"}``, where ``revision`` is the highest one given so far (0 when nothing was ever set).
    """
    path = _owner_file(runtime_directory, owner_id, '.display.json')

    def valid(name, value):
        return name in DISPLAY_FIELDS and type(value) is type(DISPLAY_FIELDS[name][0]) and value in DISPLAY_FIELDS[name]

    def read():
        if not path.exists():
            return {}
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError, UnicodeError):
            raise DomainError('operation_failed', 'The saved display choices could not be read') from None
        fields = saved.get('fields') if isinstance(saved, dict) else None
        if not isinstance(fields, dict):
            raise DomainError('operation_failed', 'The saved display choices are not valid')
        return {name: {'value': item['value'], 'revision': item['revision']} for name, item in fields.items()
                if isinstance(item, dict) and valid(name, item.get('value')) and type(item.get('revision')) is int and item['revision'] > 0}

    def answer(fields):
        return {'fields': fields, 'revision': max((item['revision'] for item in fields.values()), default=0)}

    if change is None:
        return answer(read())
    if not isinstance(change, dict) or not change or any(not valid(name, value) for name, value in change.items()):
        raise DomainError('validation_error', 'Supply display fields with allowed values: ' + ', '.join(sorted(DISPLAY_FIELDS)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fields = read()
        revision = answer(fields)['revision']
        for name in sorted(change):
            revision += 1
            fields[name] = {'value': change[name], 'revision': revision}
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.display-')
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump({'fields': fields}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return answer(fields)


def operational_timezone(runtime_directory, change=None):
    """Read or set the owner's timezone for the whole installation (Settings > Timezone), and apply it to this process.

    One file for the installation (it has exactly one owner), not one per owner id, so startup can apply it before any
    session exists. ``change`` is ``{'timezone': name}`` (an installed IANA zone) and takes effect at once, without a
    restart. Returns ``{'timezone', 'source'}`` where ``source`` is ``owner``, ``environment`` (QORQUT_TIMEZONE) or
    ``default`` (UTC); the dashboard fills an unset zone from the browser once, so it needs the source.
    """
    from qorqut.atomic_write import atomic_write
    from qorqut_operations import local_time
    path = Path(runtime_directory) / 'dashboard-preferences' / 'operational-timezone.json'

    def view():
        return {'timezone': local_time.current_timezone(), 'source': local_time.timezone_source()}

    if change is None:
        return view()
    if not isinstance(change, dict) or set(change) != {'timezone'}:
        raise DomainError('validation_error', 'Supply exactly a timezone name')
    name = local_time.valid_zone(change['timezone'])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        atomic_write(path, json.dumps({'timezone': name}).encode(), mode=0o600)
        local_time.set_owner_timezone(name)
    return view()


def browser_timezone(runtime_directory, change=None):
    """The last browser time zone the owner's dashboard reported, kept for agent-facing text only.

    ``change`` is ``{'timezone': name}`` and replaces it at once; ``None`` reads it. It never replaces Settings >
    Timezone: that zone still governs every stored date and reminder. Returns ``{'timezone'}`` where ``timezone`` is
    the reported name, or None when no browser has reported one since the app started.
    """
    from qorqut.atomic_write import atomic_write
    from qorqut_operations import local_time
    path = Path(runtime_directory) / 'dashboard-preferences' / 'browser-timezone.json'

    def view():
        return {'timezone': local_time.browser_timezone(), 'effective': local_time.agent_timezone()}

    if change is None:
        return view()
    if not isinstance(change, dict) or set(change) != {'timezone'}:
        raise DomainError('validation_error', 'Supply exactly a timezone name')
    name = local_time.valid_zone(change['timezone'])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        atomic_write(path, json.dumps({'timezone': name}).encode(), mode=0o600)
        local_time.set_agent_timezone(name)
    return view()


def apply_browser_timezone(runtime_directory):
    """At startup: apply the last browser time zone, if any. Unreadable or unknown values are ignored."""
    from qorqut_operations import local_time
    path = Path(runtime_directory) / 'dashboard-preferences' / 'browser-timezone.json'
    try:
        saved = json.loads(path.read_text())
        local_time.set_agent_timezone(saved['timezone'])
    except FileNotFoundError:
        local_time.set_agent_timezone(None)
    except (OSError, ValueError, UnicodeError, KeyError, TypeError, DomainError):
        logging.getLogger(__name__).warning('The saved browser timezone is not usable; agents use the owner zone')
        local_time.set_agent_timezone(None)


def apply_operational_timezone(runtime_directory):
    """At startup: apply the saved owner timezone, if any. An unreadable or no longer installed value is logged and ignored
    (the environment or UTC applies) rather than stopping the service."""
    from qorqut_operations import local_time
    path = Path(runtime_directory) / 'dashboard-preferences' / 'operational-timezone.json'
    try:
        saved = json.loads(path.read_text())
        local_time.set_owner_timezone(saved['timezone'])
    except FileNotFoundError:
        local_time.set_owner_timezone(None)
    except (OSError, ValueError, UnicodeError, KeyError, TypeError, DomainError):
        logging.getLogger(__name__).warning('The saved owner timezone is not usable; using the environment or UTC')
        local_time.set_owner_timezone(None)
