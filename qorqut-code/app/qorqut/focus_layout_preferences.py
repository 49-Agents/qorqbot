import hashlib
import json
import logging
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from qorqut_operations.application.plans import timestamp
from qorqut_operations.contracts import DomainError
from qorqut_system import locks, private_files
from qorqut_system.errors import PrivateFileError
from qorqut.management.identity import is_active_installation_owner

logger = logging.getLogger(__name__)

MAX_BLOCKS = 200
MAX_TEXT = 100000
MAX_REQUEST_BYTES = 1024 * 1024
MAX_AGENTS = 100
MAX_STORE_BYTES = 32 * 1024 * 1024
LOCK_SECONDS = 10.0
STORE_VERSION = 1
MAX_STATUSES = 2000
SAVE_FIELDS = ('expected_revision', 'blocks')
OPTIONAL_SAVE_FIELDS = ('statuses',)
STATUSES = ('todo', 'white', 'in_progress', 'done', 'blocked', 'cancelled')  # of "-" task lines, by trimmed text
BLOCK_FIELDS = ('id', 'text', 'before_id', 'after_id')
FLAGS = ('include_archived', 'include_deferred')
_LINKS = BLOCK_FIELDS[2:]
_NOT_A_ROOT = 'must be a root Focus card, not a text block'
# ASCII only, one canonical form
_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def _uuid(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _text(value):
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def _field_errors(value, required, optional=(), prefix=''):
    errors = {prefix + str(name) if prefix else name: 'unknown field'
              for name in sorted(set(value) - {*required, *optional})}
    errors.update({prefix + name: 'required' for name in required if name not in value})
    return errors


def _block_errors(blocks):
    """{field: problem}, never echoing text."""
    if not isinstance(blocks, list):
        return {'blocks': 'must be a list'}
    if len(blocks) > MAX_BLOCKS:
        return {'blocks': f'must have at most {MAX_BLOCKS} blocks'}
    errors, ids = {}, set()
    for index, block in enumerate(blocks):
        where = f'blocks[{index}]'
        if not isinstance(block, dict):
            errors[where] = 'must be an object'
            continue
        errors.update(_field_errors(block, BLOCK_FIELDS, prefix=where + '.'))
        if 'id' in block:
            if not _uuid(block['id']):
                errors[where + '.id'] = 'must be a lowercase UUID'
            elif block['id'] in ids:
                errors[where + '.id'] = 'must be unique'
            else:
                ids.add(block['id'])
        if 'text' in block and not _text(block['text']):
            errors[where + '.text'] = f'must be a text string of at most {MAX_TEXT} characters'
        errors.update({f'{where}.{name}': 'must be a lowercase UUID or null'
                       for name in _LINKS if block.get(name) is not None and not _uuid(block[name])})
    return errors or {f'blocks[{index}].{name}': _NOT_A_ROOT
                      for index, block in enumerate(blocks) for name in _LINKS if block[name] in ids}


def _status_errors(statuses):
    problem = None
    if not isinstance(statuses, dict):
        problem = 'must be an object'
    elif len(statuses) > MAX_STATUSES:
        problem = f'must have at most {MAX_STATUSES} entries'
    elif not all(map(_text, statuses)):
        problem = f'must be keyed by task text of at most {MAX_TEXT} characters'
    elif not all(isinstance(status, str) and status in STATUSES for status in statuses.values()):
        problem = 'must hold only ' + ', '.join(STATUSES)
    return {'statuses': problem} if problem else {}


def _canonical(blocks):
    return [{name: block[name] for name in BLOCK_FIELDS} for block in blocks]


def validated_save(change):
    """(expected_revision, blocks, statuses); omitted statuses mean every task line is open."""
    if not isinstance(change, dict):
        raise DomainError('validation_error', 'Supply a Focus layout request object')
    errors = _field_errors(change, SAVE_FIELDS, OPTIONAL_SAVE_FIELDS)
    revision = change.get('expected_revision', 0)
    if type(revision) is not int or revision < 0:
        errors['expected_revision'] = 'must be an integer of at least 0'
    if 'blocks' in change:
        errors.update(_block_errors(change['blocks']))
    if 'statuses' in change:
        errors.update(_status_errors(change['statuses']))
    if errors:
        raise DomainError('validation_error', 'Focus layout request fields are invalid', field_errors=errors)
    return revision, _canonical(change['blocks']), dict(change.get('statuses', {}))


def query_flags(pairs):
    flags, seen = dict.fromkeys(FLAGS, False), set()
    for name, value in pairs:
        if name not in flags or name in seen or value not in ('0', '1'):
            raise DomainError(
                'validation_error', 'The query accepts include_archived and include_deferred, each once, as 0 or 1',
                field_errors={name: 'must be given once as 0 or 1' if name in flags else 'unknown parameter'})
        seen.add(name)
        flags[name] = value == '1'
    return flags


def _unreadable(reason):
    return DomainError('operation_failed', f'Saved Focus layouts {reason}; nothing was changed')


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate key')
    return value


def _nonfinite(value):
    raise ValueError('nonfinite number')


def _parse(data):
    try:
        document = json.loads(data, object_pairs_hook=_unique, parse_constant=_nonfinite)
    except (ValueError, RecursionError):
        raise _unreadable('are not valid JSON') from None
    if not (isinstance(document, dict) and set(document) == {'version', 'agents'}
            and type(document['version']) is int and document['version'] == STORE_VERSION
            and isinstance(document['agents'], dict) and len(document['agents']) <= MAX_AGENTS):
        raise _unreadable('have an unrecognized layout')
    for agent_id, entry in document['agents'].items():
        if not (_uuid(agent_id) and isinstance(entry, dict) and set(entry) - {'statuses'} == {'revision', 'blocks'}
                and type(entry['revision']) is int and entry['revision'] >= 1
                and not _block_errors(entry['blocks']) and not _status_errors(entry.get('statuses', {}))):
            raise _unreadable('contain an invalid entry')
    return document['agents']


def _open_directory(runtime_directory, *, create):
    """A folder handle all later access is relative to; None when absent and not to be created."""
    try:
        folder = private_files.open_folder(Path(runtime_directory) / 'dashboard-preferences', create=create)
    except FileNotFoundError:
        if create:
            raise _unreadable('cannot be stored') from None
        return None
    except OSError:
        logger.exception('Focus layout directory is not usable')
        raise _unreadable('cannot be reached') from None
    if not private_files.is_mine(private_files.stat_folder(folder)):
        folder.close()
        raise _unreadable('are in a directory owned by another user')
    return folder


def _load(directory, name):
    try:
        descriptor = private_files.open_read(directory, name)
    except FileNotFoundError:
        return {}
    except OSError:
        logger.exception('Focus layouts could not be opened')
        raise _unreadable('could not be opened') from None
    try:
        with os.fdopen(descriptor, 'rb') as stream:
            found = private_files.stat_folder(stream.fileno())
            if not stat.S_ISREG(found.st_mode) or not private_files.is_private_and_mine(found):
                raise _unreadable('are not a private regular file')
            data = stream.read(MAX_STORE_BYTES + 1)
    except OSError:
        logger.exception('Focus layouts could not be read')
        raise _unreadable('could not be read') from None
    if len(data) > MAX_STORE_BYTES:
        raise _unreadable('are larger than their limit')
    return _parse(data)


def _replace(directory, name, agents, prefix):
    payload = json.dumps({'version': STORE_VERSION, 'agents': agents}, ensure_ascii=False, separators=(',', ':'),
                         sort_keys=True).encode('utf-8')
    if len(payload) > MAX_STORE_BYTES:
        raise DomainError('validation_error', 'The limit of saved Focus layout text is reached')
    try:
        private_files.replace_entry(directory, name, payload, mode=0o600, prefix=prefix)
    except OSError:
        logger.exception('Focus layouts could not be saved')
        raise _unreadable('could not be saved') from None
    try:
        private_files.sync_folder(directory)
    except OSError:  # the swap is visible already, so the outcome is uncertain, not undone
        logger.exception('Focus layout directory could not be flushed after the swap')
        raise DomainError('operation_failed', 'The Focus layout may have been saved but could not be confirmed durable; '
                          'reload it and retry', retryable=True) from None


@contextmanager
def _locked(directory, name):
    """A holder stuck for LOCK_SECONDS gives a retryable `busy` instead of a hung request."""
    try:
        handle = locks.open_lock(directory, name)
    except (OSError, PrivateFileError):
        logger.exception('Focus layout lock could not be opened')
        raise _unreadable('could not be locked') from None
    try:
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                handle.acquire(wait=False)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DomainError('busy', 'Focus layouts are being saved; retry shortly', retryable=True) from None
                time.sleep(0.002)
        try:
            yield
        finally:
            handle.release()
    finally:
        handle.close()


def _entry(agents, agent_id):
    entry = agents.get(agent_id)
    return (entry['revision'], entry['blocks'], entry.get('statuses', {})) if entry else (0, [], {})


def _public(revision, blocks, statuses):
    return {'revision': revision, 'blocks': _canonical(blocks), 'statuses': dict(statuses)}


def _digest(owner_id):
    if not isinstance(owner_id, str) or not owner_id:
        raise DomainError('forbidden', 'Focus layouts are owner-only')
    return hashlib.sha256(owner_id.encode()).hexdigest()


def read_layout(runtime_directory, owner_id, agent_id):
    """Revision 0 without blocks when nothing is saved; creates nothing."""
    name = _digest(owner_id) + '.focus-layouts.json'
    directory = _open_directory(runtime_directory, create=False)
    if directory is None:
        return _public(0, [], {})
    try:
        return _public(*_entry(_load(directory, name), agent_id))
    finally:
        directory.close()


def save_layout(runtime_directory, owner_id, agent_id, change):
    expected, blocks, statuses = validated_save(change)
    digest = _digest(owner_id)
    name = digest + '.focus-layouts.json'
    directory = _open_directory(runtime_directory, create=True)
    try:
        with _locked(directory, digest + '.focus-layouts.lock'):
            temporary = '.' + digest + '.focus-layouts-'
            for leftover in private_files.list_entries(directory):  # of a crashed writer: all writers hold the lock
                if leftover.startswith(temporary):
                    private_files.remove_entry(directory, leftover, missing_ok=True)
            agents = _load(directory, name)
            revision, old_blocks, old_statuses = _entry(agents, agent_id)
            if (blocks, statuses) == (old_blocks, old_statuses):
                return _public(revision, old_blocks, old_statuses)
            if expected != revision:
                raise DomainError('revision_conflict', 'This layout changed elsewhere; reload it and try again',
                                  current_revision=revision)
            if agent_id not in agents and len(agents) >= MAX_AGENTS:
                raise DomainError('validation_error',
                                  f'The limit of {MAX_AGENTS} agents with saved Focus layouts is reached')
            # an emptied layout keeps its entry, so revisions never restart; no statuses key when none is set
            agents[agent_id] = {'revision': revision + 1, 'blocks': blocks,
                                **({'statuses': statuses} if statuses else {})}
            _replace(directory, name, agents, temporary)
            return _public(revision + 1, blocks, statuses)
    finally:
        directory.close()


def _owned_agent(runtime, ctx, agent_id):
    """The lowercase agent ID, once the caller is the active owner and the agent active."""
    with runtime.database.read() as uow:
        ctx = runtime.application.current_context(replace(ctx, project_id=None, review_project_id=None), uow)
        if not is_active_installation_owner(uow, ctx.principal_id, ctx.principal_kind):
            raise DomainError('forbidden', 'Focus layouts are owner-only')
        agent_id = agent_id.lower() if isinstance(agent_id, str) else None
        if not _uuid(agent_id) or uow.connection.execute(
                "SELECT 1 FROM principals p JOIN agent_profiles a ON a.agent_id=p.id "
                "WHERE p.id=? AND p.kind='agent' AND p.active=1 AND a.status='active'", (agent_id,)).fetchone() is None:
            raise DomainError('not_found', 'Agent is unavailable')
    return agent_id


def card_ids(runtime, *, include_archived=False, include_deferred=False):
    """All Focus card IDs in board order that the filters keep."""
    clauses, params = [], []
    if not include_archived:
        clauses.append('archived=0')
    if not include_deferred:
        clauses.append('(deferred_until IS NULL OR deferred_until<=?)')
        params.append(timestamp(runtime.focus.inbox.clock))
    with runtime.database.read() as uow:
        return [row[0] for row in uow.connection.execute(
            'SELECT id FROM focus_cards' + (' WHERE ' + ' AND '.join(clauses) if clauses else '')
            + ' ORDER BY position,id', params)]


def layout(runtime, ctx, agent_id, change=None, *, include_archived=False, include_deferred=False):
    agent_id = _owned_agent(runtime, ctx, agent_id)
    saved = (read_layout(runtime.paths.runtime, ctx.principal_id, agent_id) if change is None
             else save_layout(runtime.paths.runtime, ctx.principal_id, agent_id, change))
    return {'agent_id': agent_id, **saved,
            'card_ids': card_ids(runtime, include_archived=include_archived, include_deferred=include_deferred)}
