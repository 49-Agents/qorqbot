from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import time

from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError

from qorqut.management.identity import installation_owner

from .providers import digest

logger = logging.getLogger(__name__)

STATUSES = ('pending', 'completed', 'cancelled', 'rescheduled')
MAX_ITEMS = 10000
ID_LIMIT = 2000
REQUEST_ID_LIMIT = 200
LOCK_SECONDS = 10.0
ID_FIELDS = ('connection_id', 'calendar_id', 'event_id')
TARGET_FIELDS = (*ID_FIELDS, 'occurrence_start')
PUBLIC_FIELDS = (*TARGET_FIELDS, 'status', 'revision')
REQUEST_FIELDS = (*TARGET_FIELDS, 'status', 'expected_revision', 'request_id')

# ASCII digits only: ``\d`` also matches other scripts' digits.
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
_INSTANT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,3})?)?'
                      r'(?:Z|[+-](?P<hours>[0-9]{2}):(?P<minutes>[0-9]{2}))')


def canonical_occurrence(value):
    """As stored: '', an ISO date or a UTC instant in milliseconds; None when invalid."""
    if value == '':
        return ''
    try:
        if _DATE.fullmatch(value):
            return date.fromisoformat(value).isoformat()
        found = _INSTANT.fullmatch(value)
        # ``fromisoformat`` folds an overflowing offset (+05:99) into another instant, so bound its parts first.
        if found and (found['hours'] or '00') <= '23' and (found['minutes'] or '00') <= '59':
            moment = datetime.fromisoformat(value).astimezone(timezone.utc)
            return moment.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        pass
    return None


def _field_error(name, value):
    if name == 'occurrence_start':
        if not isinstance(value, str) or canonical_occurrence(value) is None:
            return 'must be empty, YYYY-MM-DD, or an ISO date-time with a UTC offset'
    elif name == 'status':
        if value not in STATUSES:
            return 'must be one of ' + ', '.join(STATUSES)
    elif name == 'expected_revision':
        if type(value) is not int or value < 0:
            return 'must be an integer of at least 0'
    else:
        limit = REQUEST_ID_LIMIT if name == 'request_id' else ID_LIMIT
        # A lone surrogate cannot be encoded.
        if not isinstance(value, str) or not 1 <= len(value) <= limit or re.search(r'[\ud800-\udfff]', value):
            return f'must be a nonempty string of at most {limit} characters'


def validated_save(change):
    if not isinstance(change, dict):
        raise DomainError('validation_error', 'Supply a calendar status request object')
    errors = {name: 'unknown field' for name in sorted(set(change) - set(REQUEST_FIELDS))}
    errors.update({name: 'required' for name in REQUEST_FIELDS if name not in change})
    errors.update({name: error for name in REQUEST_FIELDS
                   if name in change and (error := _field_error(name, change[name]))})
    if errors:
        raise DomainError('validation_error', 'Calendar status request fields are invalid', field_errors=errors)
    return {**change, 'occurrence_start': canonical_occurrence(change['occurrence_start'])}


def _digest(value):
    return digest(value, separators=(',', ':'))


def _key(item):
    return _digest([item[name] for name in TARGET_FIELDS])


def _public(item):
    return {name: item[name] for name in PUBLIC_FIELDS}


def _unreadable(reason):
    return DomainError('operation_failed', f'Saved calendar statuses {reason}; nothing was changed')


def _failed(message, reason):
    """Log the exception being handled and return the error to raise."""
    logger.exception(message)
    return _unreadable(reason)


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate key')
    return value


def _reject_constant(value):
    raise ValueError('nonfinite number')


def _stored(key, item):
    return (isinstance(item, dict) and set(item) == {*PUBLIC_FIELDS, 'request_id', 'request_hash'}
            and not any(_field_error(name, item[name]) for name in (*TARGET_FIELDS, 'status', 'request_id'))
            and canonical_occurrence(item['occurrence_start']) == item['occurrence_start']
            and type(item['revision']) is int and item['revision'] >= 1
            and isinstance(item['request_hash'], str) and re.fullmatch('[0-9a-f]{64}', item['request_hash'])
            and key == _key(item))


def _parse(data):
    try:
        document = json.loads(data, object_pairs_hook=_unique, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise _unreadable('are not valid JSON') from None
    if not (isinstance(document, dict) and set(document) == {'version', 'items'} and type(document['version']) is int
            and document['version'] == 1 and isinstance(document['items'], dict) and len(document['items']) <= MAX_ITEMS):
        raise _unreadable('have an unrecognized layout')
    if not all(_stored(key, item) for key, item in document['items'].items()):
        raise _unreadable('contain an invalid entry')
    return document['items']


def _owner_stem(owner_id):
    if not isinstance(owner_id, str) or not owner_id:
        raise DomainError('forbidden', 'Calendar statuses are owner-only')
    return hashlib.sha256(owner_id.encode()).hexdigest() + '.calendar-statuses'


@contextmanager
def _folder(runtime_directory, create):
    """The preferences folder handle, or None when it is absent and not to be created."""
    try:
        folder = private_files.open_folder(Path(runtime_directory) / 'dashboard-preferences', create=create)
    except FileNotFoundError:
        if create:
            raise _unreadable('cannot be stored') from None
        folder = None
    except OSError:
        raise _failed('Calendar status directory is not usable', 'cannot be reached') from None
    if folder is None:
        yield None
        return
    try:
        if not private_files.is_mine(private_files.stat_folder(folder)):
            raise _unreadable('are in a directory owned by another user')
        yield folder
    finally:
        folder.close()


def _load(directory, name):
    """The stored items; empty only without a file, so an unreadable store is never taken for an empty one."""
    try:
        descriptor = private_files.open_read(directory, name)
    except FileNotFoundError:
        return {}
    except OSError:
        raise _failed('Calendar statuses could not be opened', 'could not be opened') from None
    try:
        with os.fdopen(descriptor, 'rb') as stream:
            status = private_files.stat_folder(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or not private_files.is_private_and_mine(status):
                raise _unreadable('are not a private regular file')
            data = stream.read()
    except OSError:
        raise _failed('Calendar statuses could not be read', 'could not be read') from None
    return _parse(data)


@contextmanager
def _locked(directory, name):
    try:
        handle = locks.open_lock(directory, name)
    except (OSError, PrivateFileError):
        raise _failed('Calendar status lock could not be opened', 'could not be locked') from None
    try:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                handle.acquire(wait=False)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DomainError('busy', 'Calendar statuses are being saved; retry shortly', retryable=True) from None
                time.sleep(0.002)
        try:
            yield
        finally:
            handle.release()
    finally:
        handle.close()


def read_statuses(runtime_directory, owner_id):
    name = _owner_stem(owner_id) + '.json'
    with _folder(runtime_directory, False) as directory:
        items = {} if directory is None else _load(directory, name)
    ordered = sorted(items.values(), key=lambda item: [item[field] for field in TARGET_FIELDS])
    return [_public(item) for item in ordered]


def save_status(runtime_directory, owner_id, change):
    request = validated_save(change)
    stem = _owner_stem(owner_id)
    name, temporary = stem + '.json', f'.{stem}-'
    request_hash = _digest({field: request[field] for field in REQUEST_FIELDS if field != 'request_id'})
    with _folder(runtime_directory, True) as directory, _locked(directory, stem + '.lock'):
        # Every writer holds the lock, so a leftover temporary file is a crashed writer's.
        for leftover in private_files.list_entries(directory):
            if leftover.startswith(temporary):
                private_files.remove_entry(directory, leftover, missing_ok=True)
        items = _load(directory, name)
        for item in items.values():
            if item['request_id'] == request['request_id']:
                if item['request_hash'] != request_hash:
                    raise DomainError('idempotency_conflict', 'This request ID was already used for different content')
                return _public(item)
        target = {field: request[field] for field in TARGET_FIELDS}
        key = _key(target)
        current = items.get(key)
        revision = current['revision'] if current else 0
        if request['expected_revision'] != revision:
            raise DomainError('revision_conflict', 'This status changed elsewhere; refresh and try again',
                              current_revision=revision)
        if current is None and len(items) >= MAX_ITEMS:
            raise DomainError('validation_error', f'The limit of {MAX_ITEMS} saved calendar statuses is reached')
        saved = {**target, 'status': request['status'], 'revision': revision + 1,
                 'request_id': request['request_id'], 'request_hash': request_hash}
        payload = json.dumps({'version': 1, 'items': {**items, key: saved}}, separators=(',', ':'), sort_keys=True)
        try:
            private_files.replace_entry(directory, name, payload.encode(), mode=0o600, prefix=temporary)
        except OSError:
            raise _failed('Calendar statuses could not be saved', 'could not be saved') from None
        # The swap is visible now: a failed flush leaves the outcome uncertain, not undone.
        try:
            private_files.sync_folder(directory)
        except OSError:
            logger.exception('Calendar status directory could not be flushed after the swap')
            raise DomainError('operation_failed', 'The calendar status may have been saved but could not be confirmed '
                              'durable; reload it and retry with the same request ID', retryable=True) from None
        return _public(saved)


def statuses(runtime, ctx, change=None):
    with runtime.database.read() as uow:
        owner = installation_owner(uow)
    if ctx.principal_kind != 'human' or not owner or ctx.principal_id != owner:
        raise DomainError('forbidden', 'Calendar statuses are owner-only')
    if change is None:
        return {'items': read_statuses(runtime.paths.runtime, ctx.principal_id)}
    return {'item': save_status(runtime.paths.runtime, ctx.principal_id, change)}
