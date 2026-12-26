"""Bounded native-hook wait, with HTTP and telemetry owned by the host supervisor.

One response slot per native session, replaced on the next request. Saved context
is input to the trusted hook, never authority for an operation or another owner.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import time
import uuid

from qorqut_operations.errors import DomainError
from qorqut_system import locks
from qorqut.installation import installation_config
from .client import path_has_symlink, write_json_private
from .recovery import locked

HOOK_WAIT = 15.0  # as client.BOOTSTRAP_TIMEOUT: the bootstrap usually takes a few seconds, a slow one ten or so
CONTEXT_MAX_AGE = 24 * 3600  # a result slot older than this is never kept, unless a live owner still has not consumed it
IDENTITY = ('registration_id', 'session_id', 'owner', 'runtime')


def same(left, right):
    return all(left.get(key) == right.get(key) for key in IDENTITY)


def read(path):
    if path_has_symlink(path):
        raise OSError('Bootstrap handoff cannot follow symlinks')
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}


def running(root):
    path = root / 'state' / f'supervisor-{socket.gethostname()}.lock'
    try:
        handle = locks.open_lock(path.parent, path.name, create=False, write=True)
    except FileNotFoundError:
        return False
    try:
        try:
            handle.acquire(wait=False)
        except BlockingIOError:
            return True
        return False
    finally:
        handle.close()


def result_path(root, item):
    session = hashlib.sha256(item['session_id'].encode()).hexdigest()
    return root / 'state/agent-context' / f"{item['registration_id']}-{session}.json"


def pending_path(root, item):
    # Matches the existing supervisor pending-repair location.
    return root / 'state/agent-recovery' / f"{item['registration_id']}-{item['session_id']}.json"


def offer(root, registration_path, registration, native, body, revision=None, reuse=True):
    """Reuse only a result or in-flight request for this identity and revision."""
    result = result_path(root, native)
    pending = pending_path(root, native)
    with locked(registration, native['session_id']):
        saved = read(result)
        item = read(pending)
        saved_revision = ((saved.get('response') or {}).get('agentic_catalog_revision')
                          if not saved.get('error') else saved.get('catalog_revision'))
        usable = body.get('event') == 'prompt' or bool((saved.get('response') or {}).get('mandatory_context')) or bool(saved.get('error'))
        matching_result = (same(saved, native) and usable and (revision is None or saved_revision == revision)
                           and (not item.get('request_id') or item.get('request_id') == saved.get('request_id')))
        recent = (reuse and revision is not None and matching_result and saved.get('consumed') and not saved.get('error')
                  and body.get('event') == 'prompt' and body.get('last_effective_config_id')
                  == (saved.get('response') or {}).get('effective_config_id')
                  and 0 <= time.time() - saved.get('published_at', 0) < 30)
        if recent or (matching_result and not saved.get('consumed')):
            return result
        if not (same(item, native) and item.get('request_id')
                and item.get('request_id') != saved.get('request_id')
                and (revision is None or item.get('catalog_revision') == revision)):
            item = {**native, 'registration_path': str(registration_path),
                    'request_id': str(uuid.uuid4()), 'bootstrap_body': dict(body), 'catalog_revision': revision}
            write_json_private(pending, item)
    return result


def request(registration_path, registration, native, body, *, reuse=True):
    """``reuse`` off: a result another input already consumed does not answer this one."""
    config = installation_config()
    if not native or not config or not running(Path(config['root'])):
        return None
    from .catalog_revision import open_observer
    root = Path(config['root'])
    deadline = time.monotonic() + HOOK_WAIT
    with open_observer(root, deadline) as observer:
        return _request_with_observer(root, registration_path, registration, native, body, deadline, observer, reuse)


def _request_with_observer(root, registration_path, registration, native, body, deadline, observer, reuse=True):
    # A hint can schedule an authenticated refresh but never authorize delivery.
    # Both successful paths below require the full observation before returning.
    revision = observer.hint()
    result = offer(root, registration_path, registration, native, body, revision, reuse)
    while True:
        saved = read(result)
        response = saved.get('response') or {}
        usable = (body.get('event') == 'prompt' or bool(response.get('mandatory_context')) or saved.get('error'))
        pending = read(pending_path(root, native))
        matching = (same(saved, native) and usable and response.get('agentic_catalog_revision') == revision
                    and (not pending.get('request_id') or pending.get('request_id') == saved.get('request_id')))
        if matching and not saved.get('consumed'):
            current = observer.observe()
            if current != revision:
                revision = current
                offer(root, registration_path, registration, native, body, revision, reuse)
                continue
            return response, saved
        if reuse and matching and saved.get('consumed') and body.get('event') == 'prompt' and not saved.get('error'):
            if (body.get('last_effective_config_id') == response.get('effective_config_id')
                    and 0 <= time.time() - saved.get('published_at', 0) < 30):
                current = observer.observe()
                if current != revision:
                    revision = current
                    offer(root, registration_path, registration, native, body, revision)
                    continue
                return {**response, 'refresh_required': False}, {**native, 'registration_path': str(registration_path), 'deferred': True}
        # A permanent error belongs to the current offered request, not a stale result.
        if (same(saved, native) and saved.get('error') and not saved.get('consumed')
                and saved.get('catalog_revision') == revision
                and (not pending.get('request_id') or pending.get('request_id') == saved.get('request_id'))):
            consume(root, registration, saved)
            error = saved['error']
            raise DomainError(error['code'], error['message'], retryable=error.get('retryable', False))
        if time.monotonic() >= deadline:
            raise DomainError('bootstrap_pending', 'The helper is refreshing this session in the background', retryable=True)
        time.sleep(min(.025, max(0, deadline - time.monotonic())))


def publish(root, registration, item, *, response=None, error=None):
    if response:
        from qorqut.agents.context import MAX_CONTEXT_CHARACTERS
        context = response.get('mandatory_context')
        if isinstance(context,dict):context = context.get('rendered')
        if (not isinstance(response.get('effective_config_id'),str)
                or (response.get('refresh_required') is not False and
                    (not isinstance(context,str) or not context.strip() or len(context)>MAX_CONTEXT_CHARACTERS))):
            response,error = None,{'code':'invalid_bootstrap','message':'Mandatory context is unavailable','retryable':False}
    with locked(registration, item['session_id']):
        if read(pending_path(root, item)).get('request_id') != item['request_id']:
            return False
        write_json_private(result_path(root, item), {**{k: item[k] for k in IDENTITY},
            'registration_path': item['registration_path'], 'request_id': item['request_id'],
            'catalog_revision': item.get('catalog_revision'), 'event': (item.get('bootstrap_body') or {}).get('event'), 'response': response, 'error': error, 'consumed': False, 'published_at': time.time()})
        return True


def discard_pending(path, item):
    """Do not delete a newer hook's request while reaping an older future."""
    from .client import load_registration
    registration = load_registration(Path(item['registration_path']))
    with locked(registration,item['session_id']):
        current = read(path)
        if same(current,item) and current.get('request_id') == item.get('request_id'):
            path.unlink(missing_ok=True)
            return True
    return False


def consume(root, registration, item):
    with locked(registration, item['session_id']):
        path = result_path(root, item)
        saved = read(path)
        if same(saved, item) and saved.get('request_id') == item['request_id']:
            write_json_private(path, {**saved, 'consumed': True})


def queue(registration, item, route, body):
    """Latest receipt/observation per session; removed after delivery, no history copies."""
    config = installation_config()
    if not config:
        return False
    slot = result_path(Path(config['root']), item).name.removesuffix('.json')
    path = Path(config['root']) / 'state/agent-followups' / (slot + '-' + route.rsplit('/', 1)[1] + '.json')
    with locked(registration, item['session_id']):
        write_json_private(path, {**{k: item[k] for k in IDENTITY},
            'registration_path': item['registration_path'], 'request_id': str(uuid.uuid4()),
            'route': route, 'body': body})
    return True


def observation(registration):
    """Read a hook observation; callers still verify its native process and backend ownership."""
    base = Path(registration['workspace']) / '.qorqut'
    native = read(base / 'native-binding.json')
    if native:
        return native
    legacy = read(base / 'terminal-chat.json')
    if (legacy.get('agent_id') != registration['agent_id']
            or legacy.get('workspace') != registration['workspace'] or legacy.get('event') == 'SessionEnd'):
        return {}
    return {**legacy, 'registration_id': registration['registration_id'],
            'owner': f"{legacy['pid']}:{legacy['started']}", 'legacy_observation': True}


def current_slots(root, limit=1000):
    """Result slots a pass has reason to look at: the slot of each current binding and of each pending request.

    The folder itself is never scanned: it holds one slot per session ever seen, and its size is not bounded by the live agents."""
    paths = {}
    for folder in ('state/agent-supervisor', 'state/agent-recovery'):
        for source in sorted((root / folder).glob('*.json'))[:limit]:
            try:
                item = json.loads(source.read_text())
                paths[result_path(root, item)] = None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return list(paths)


class ContextSweep:
    """Keep ``state/agent-context`` bounded: delete a slot that was consumed by an owner that is gone, or that is older than a day.

    An unconsumed slot of a live owner is never deleted. A slot is read again only when its (mtime, size) changed, so a
    repeated pass costs one directory listing and one liveness check per remembered slot."""

    def __init__(self, root, alive, *, max_age=CONTEXT_MAX_AGE, clock=time.time):
        self.root, self.alive, self.max_age, self.clock = Path(root), alive, max_age, clock
        self.known = {}

    def _summary(self, path):
        try:
            value = read(path)
        except (OSError, ValueError):
            value = {}
        return {'consumed': bool(value.get('consumed')), 'owner': value.get('owner'),
                'registration_path': value.get('registration_path'), 'session_id': value.get('session_id'),
                'request_id': value.get('request_id')}

    def run(self):
        """One pass; returns the number of slots deleted."""
        from .client import load_registration
        from . import recovery
        directory = self.root / 'state/agent-context'
        removed, now, seen = 0, self.clock(), set()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return 0
        registrations = {}
        for entry in entries:
            if not entry.name.endswith('.json') or entry.is_symlink():
                continue
            seen.add(entry.name)
            try:
                status = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            signature = (status.st_mtime_ns, status.st_size)
            known = self.known.get(entry.name)
            if known is None or known[0] != signature:
                known = self.known[entry.name] = (signature, self._summary(Path(entry.path)))
            summary = known[1]
            owner = summary['owner']
            live = isinstance(owner, str) and bool(self.alive(owner))
            consumed = summary['consumed']
            if not ((consumed and not live) or now - status.st_mtime > self.max_age) or (live and not consumed):
                continue
            if self._delete(Path(entry.path), signature, summary):
                removed += 1
                seen.discard(entry.name)
                self.known.pop(entry.name, None)
                if not live and isinstance(summary['registration_path'], str) and isinstance(summary['session_id'], str):
                    try:
                        registration = registrations.get(summary['registration_path'])
                        if registration is None:
                            registration = registrations[summary['registration_path']] = load_registration(
                                Path(summary['registration_path']))
                        recovery.close_dead(registration, self.alive)
                    except (OSError, ValueError, KeyError, DomainError):
                        pass
        for name in set(self.known) - seen:
            del self.known[name]
        self.close_dead_episodes(registrations)
        return removed

    def close_dead_episodes(self, registrations):
        """Close the recovery episodes of every registration with a current binding whose native process is gone."""
        from .client import load_registration
        from . import recovery
        for source in sorted((self.root / 'state/agent-supervisor').glob('*.json'))[:1000]:
            try:
                path = json.loads(source.read_text())['registration_path']
                registration = registrations.get(path) or load_registration(Path(path))
                registrations[path] = registration
                recovery.close_dead(registration, self.alive)
            except (OSError, ValueError, KeyError, TypeError, DomainError):
                continue

    def _delete(self, path, signature, summary):
        """Delete under the session's recovery lock, and only if the slot is still the one that was judged."""
        from .client import load_registration
        from contextlib import nullcontext
        guard = nullcontext()
        try:
            if isinstance(summary['registration_path'], str) and isinstance(summary['session_id'], str):
                registration = load_registration(Path(summary['registration_path']))
                if Path(registration['workspace']).is_dir():  # a lock must not recreate a removed workspace
                    guard = locked(registration, summary['session_id'])
        except (OSError, ValueError, KeyError, DomainError):
            pass
        try:
            with guard:
                status = path.stat()
                if (status.st_mtime_ns, status.st_size) != signature:
                    return False
                path.unlink()
                return True
        except OSError:
            return False
