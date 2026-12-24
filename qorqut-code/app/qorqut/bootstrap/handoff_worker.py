"""The host worker of the service: model-free, one per execution host, and it never restarts a native client.

It repairs a session's local binding after a failed hook, delivers queued hook receipts and the one context-recovery wake, keeps
``state/agent-context`` and the recovery episodes bounded, and retires the pins of exited processes. It does not poll or notify:
pending inbox work is announced by the backend's nudge dispatcher, which needs nothing on the agent's side.

``HandoffWork`` holds the passes. ``AgentWorker`` runs them on a daemon thread of the service (``service/runtime.py``): it holds
``state/supervisor-<host>.lock`` while it runs, so that a hook (``handoff.running``) hands its bootstrap to the worker and waits for
it at most ``handoff.HOOK_WAIT``; without the worker a hook bootstraps synchronously. A failure in the worker is logged and never
reaches the service."""
from __future__ import annotations
import json
import logging
from pathlib import Path
import threading
import time
import socket
from concurrent.futures import ThreadPoolExecutor

from qorqut_operations.contracts import DomainError
from qorqut_system import locks as _locks
from .client import (BOOTSTRAP_TIMEOUT, REQUEST_TIMEOUT, BootstrapClient,
                     load_registration, path_has_symlink, receipt_path, write_json_private)
from .codex_session import owner_alive
from qorqut.release_worker.lifetime import atomic_json
from . import handoff as _handoff

PERMANENT = {'forbidden','invalid_principal','inactive_agent','invalid_credential',
             'missing_credential','missing_registration','invalid_registration',
             'registration_conflict','inbox_session_superseded','inbox_generation_stale','inbox_selection_required'}


class HandoffWork:
    """One ``tick`` is one pass of every job that is due: the request slots always, the follow-ups and the context-recovery seeding
    every ``SLOW`` seconds, the sweep and the process-pin collection every ``MAINTENANCE`` seconds."""
    SLOW = 2
    MAINTENANCE = 300

    def __init__(self, config, *, alive=owner_alive):
        self.config, self.alive = config, alive
        self.root = Path(config['root'])
        self.recoveries = {}
        self.retry_at = {}
        self.followups = {}
        self.followup_retry = {}
        self.context_check_at = 0  # the seeding of context recovery
        self.followup_at = 0
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.reference_future = None
        self.reference_check_at = 0
        from . import handoff
        self.sweep = handoff.ContextSweep(self.root, alive)
        self.sweep_future = None
        self.sweep_at = 0  # the first pass runs at start: it clears the backlog of earlier versions
        self.slot_seen = {}
        self.recent_slots = {}  # slots this process published, looked at for an hour even before a binding names them

    def recover(self,item):
        registration = load_registration(Path(item['registration_path']))
        from . import handoff
        def matches():
            try:
                native=handoff.observation(registration)
                return all(native.get(name)==item[name] for name in ('registration_id','session_id','owner','runtime'))
            except (OSError,ValueError,KeyError):return False
        if not matches():raise DomainError('inbox_generation_stale','Pending repair no longer matches its native hook observation')
        client = BootstrapClient(registration,timeout=BOOTSTRAP_TIMEOUT)
        try:
            response = client.post('/api/agent/bootstrap', item.get('bootstrap_body') or {
                'registration_id':item['registration_id'], 'session_id':item['session_id'],
                'event':item['event'],'runtime':item['runtime'],'last_effective_config_id':None})
            if response.get('ready') is not True:
                error = response.get('error') or {}
                raise DomainError(error.get('code','reprepare_required'), error.get('message','Configuration is unavailable'),
                    retryable=error.get('retryable') is True)
        except DomainError as error:
            if item.get('request_id') and matches():
                from . import recovery
                warm = bool((item.get('bootstrap_body') or {}).get('last_effective_config_id'))
                if not warm or error.code not in {'bootstrap_unavailable', 'busy'}:
                    recovery.record(registration,item['session_id'],item['runtime'],error.code,owner=item['owner'],details=error.details)
                if error.code in PERMANENT or not error.retryable and error.code not in {'busy','bootstrap_unavailable'}:
                    handoff.publish(self.root,registration,item,error={
                        'code':error.code,'message':error.message,'retryable':error.retryable})
                    return True
            raise
        if not matches():raise DomainError('inbox_generation_stale','Native selection changed during background repair')
        def publish_context():
            if item.get('request_id'):
                from . import handoff
                # Publish only after the binding writes. The next hook may
                # consume this immediately and then use its matching MCP binding.
                handoff.publish(self.root,registration,item,response=response)
        if response.get('inbox_generation') is None:
            if item.get('request_id'):
                publish_context();return True
            raise DomainError(response.get('inbox_binding_error','bootstrap_unavailable'),'Binding recovery is unavailable')
        if not matches():raise DomainError('inbox_generation_stale','Native selection changed during background repair')
        binding = {'registration_id':item['registration_id'],'session_id':item['session_id'],
            'generation':response['inbox_generation'],'owner':item['owner'],'runtime':item['runtime'],
            'host':item.get('host',socket.gethostname()),'registration_path':item['registration_path'],'desired_state':response.get('inbox_desired_state','running')}
        write_json_private(Path(registration['workspace'])/'.qorqut/session-binding.json',binding)
        atomic_json(self.root/'state/agent-supervisor'/f"{item['registration_id']}.json",binding)
        publish_context()
        return True

    def followup(self,item):
        registration = load_registration(Path(item['registration_path']))
        from . import handoff
        native = handoff.observation(registration)
        if not handoff.same(native,item) or not self.alive(item['owner']):
            return True
        client = BootstrapClient(registration,timeout=REQUEST_TIMEOUT)
        try:
            result = client.post(item['route'],item['body'])
        except DomainError as error:
            if error.code in PERMANENT | {'stale_delivery'}:return True
            raise
        return result.get('state') != 'deferred'  # a wake that was not typed yet is retried; every other state is final

    def reconcile_followups(self):
        from . import handoff, recovery
        # A prepared handoff may wake the existing session once. Its durable
        # notification ID survives supervisor restarts and uncertain submissions.
        now = time.monotonic()
        self.recent_slots = {path: until for path,until in self.recent_slots.items() if until > now}
        slots = list(dict.fromkeys([*handoff.current_slots(self.root), *self.recent_slots]))
        self.slot_seen = {path: seen for path, seen in self.slot_seen.items() if path in slots}
        for path in slots:
            try:
                status = path.stat()
                signature = (status.st_mtime_ns, status.st_size)
                if self.slot_seen.get(path) == signature:continue  # unchanged since a pass that finished with it
                item = handoff.read(path)
                response = item.get('response') or {}
                if item.get('consumed') or item.get('wake_queued') or item.get('wake_skipped') or not response.get('inbox_available'):
                    self.slot_seen[path] = signature;continue
                registration = load_registration(Path(item['registration_path']))
                episode = recovery.read(registration,item['session_id'])
                # No episode yet: the slot is looked at again on the next pass, since the episode may be recorded later.
                if not episode or episode.get('code') in recovery.DENIALS:continue
                if episode.get('owner') not in (None,item['owner']):continue
                held = False  # the session already holds this setup (a compaction or clear empties it): the next prompt's hook clears the episode, no wake turn
                try:
                    delivery = receipt_path(registration,item['session_id'])
                    receipt = {} if path_has_symlink(delivery) else json.loads(delivery.read_text())
                    held = (item.get('event') not in (None,'compact','clear') and receipt.get('registration_id') == item['registration_id'] and receipt.get('session_id') == item['session_id']
                            and bool(response.get('effective_config_id')) and receipt.get('effective_config_id') == response['effective_config_id'])
                except (OSError,ValueError,AttributeError):pass
                if held:
                    with recovery.locked(registration,item['session_id']):
                        current = handoff.read(path)
                        if current.get('request_id') == item['request_id']:
                            write_json_private(path,{**current,'wake_skipped':True})
                    continue
                handoff.queue(registration,item,'/api/agent/inbox/recovery',{
                    'registration_id':item['registration_id'],'consumer_id':item['session_id'],
                    'notification_id':episode['failure_id'],'runtime':item['runtime'],'owner':item['owner'],
                    'binding_generation':response.get('inbox_generation',0)})
                with recovery.locked(registration,item['session_id']):
                    current = handoff.read(path)
                    if current.get('request_id') == item['request_id']:
                        write_json_private(path,{**current,'wake_queued':True})
            except (OSError,ValueError,KeyError,DomainError):continue
        now = time.monotonic()
        for path,future in list(self.followups.items()):
            if not path.exists() and future.done():
                del self.followups[path]
                self.followup_retry.pop(path,None)
        for path in self.root.joinpath('state/agent-followups').glob('*.json'):
            try:
                item = handoff.read(path)
                future = self.followups.get(path)
                if future is not None and future.done():
                    done = False
                    try:done = future.result()
                    except Exception:pass
                    if done and item.get('request_id') == future.request_id:
                        registration = load_registration(Path(item['registration_path']))
                        with recovery.locked(registration,item['session_id']):
                            if handoff.read(path).get('request_id') == future.request_id:
                                path.unlink(missing_ok=True)
                        self.followup_retry.pop(path,None)
                    else:
                        failures = self.followup_retry.get(path,(0,0))[1]+1
                        self.followup_retry[path] = (now+min(30,2**min(failures,5)),failures)
                    del self.followups[path]
                elif future is None and now >= self.followup_retry.get(path,(0,0))[0]:
                    future = self.pool.submit(self.followup,item)
                    future.request_id = item['request_id']
                    self.followups[path] = future
            except (OSError,ValueError,KeyError):continue

    def seed_context_recovery(self):
        """Continue a failed native hook even when the helper was replaced while it was idle."""
        from . import handoff, recovery
        for path in self.root.joinpath('state/agent-supervisor').glob('*.json'):
            try:
                binding = handoff.read(path)
                if binding.get('host',socket.gethostname()) != socket.gethostname():continue
                if binding['desired_state'] != 'running' or not self.alive(binding['owner']):continue
                registration_path = Path(binding['registration_path'])
                registration = load_registration(registration_path)
                episode = recovery.read(registration,binding['session_id'])
                if not episode or episode['code'] in recovery.DENIALS:continue
                native = handoff.observation(registration)
                if not handoff.same(native,binding) or episode.get('owner') not in (None,native['owner']):continue
                handoff.offer(self.root,registration_path,registration,native,{
                    'registration_id':native['registration_id'],'session_id':native['session_id'],
                    'runtime':native['runtime'],'event':'prompt'})
            except (OSError,ValueError,KeyError,DomainError):continue

    def sweep_context(self):
        """Bound ``state/agent-context`` and the recovery episodes of dead owners, off the tick thread."""
        if (self.sweep_future is None or self.sweep_future.done()) and time.monotonic() >= self.sweep_at:
            self.sweep_future = self.pool.submit(self.sweep.run)
            self.sweep_at = time.monotonic() + self.MAINTENANCE

    def tick(self):
        self.sweep_context()
        if time.monotonic() >= self.context_check_at:
            self.seed_context_recovery()
            self.context_check_at = time.monotonic()+self.SLOW
        # Reference probes run automatically and cannot stall session supervision.
        if (self.reference_future is None or self.reference_future.done()) and time.monotonic() >= self.reference_check_at:
            from qorqut.release_worker.reference_targets import reconcile
            self.reference_future = self.pool.submit(reconcile, self.config, retire_exited=True)
            self.reference_check_at = time.monotonic() + self.MAINTENANCE
        for path,future in list(self.recoveries.items()):
            if not path.exists() and future.done():
                del self.recoveries[path];self.retry_at.pop(path,None)
        for path in sorted(self.root.joinpath('state/agent-recovery').glob('*.json'))[:1000]:
            try:
                from .handoff import discard_pending
                item = json.loads(path.read_text())
                if item.get('host',socket.gethostname())!=socket.gethostname():continue
                if not self.alive(item['owner']):
                    discard_pending(path,item); continue
                if not item.get('request_id'):
                    from . import handoff
                    registration_path = Path(item['registration_path'])
                    registration = load_registration(registration_path)
                    if handoff.same(handoff.observation(registration), item):
                        handoff.offer(self.root, registration_path, registration, item, {
                            'registration_id': item['registration_id'], 'session_id': item['session_id'],
                            'runtime': item['runtime'], 'event': 'prompt', 'last_effective_config_id': None})
                        item = handoff.read(path)
                future = self.recoveries.get(path)
                if future is None and item.get('request_id'):
                    from .handoff import read, result_path
                    # A crash after publishing, before reaping the future, must
                    # not refetch or reset the saved notification state.
                    if read(result_path(self.root,item)).get('request_id') == item['request_id']:
                        discard_pending(path,item)
                        continue
                if future and future.done():
                    if item.get('request_id') != getattr(future,'request_id',None):
                        del self.recoveries[path]
                        self.retry_at.pop(path,None)
                        continue  # A later hook queued a new request in the same slot.
                    try:
                        future.result(); discard_pending(path,item); self.retry_at.pop(path,None)
                        self.recent_slots[_handoff.result_path(self.root,item)] = time.monotonic()+3600
                    except Exception as error:
                        if isinstance(error,DomainError) and error.code in PERMANENT:
                            atomic_json(self.root/'state/agent-recovery-denied'/path.name,
                                {**item,'denial':error.code})
                            discard_pending(path,item);self.retry_at.pop(path,None)
                            del self.recoveries[path]
                            continue
                        failures = self.retry_at.get(path,(0,0))[1]+1
                        delay = (1,2,5,10,30)[min(failures-1,4)]
                        self.retry_at[path] = (time.monotonic()+delay,failures)
                    del self.recoveries[path]
                elif future is None and time.monotonic() >= self.retry_at.get(path,(0,0))[0]:
                    self.recoveries[path] = self.pool.submit(self.recover,item)
                    self.recoveries[path].request_id = item.get('request_id')
            except (OSError,ValueError,KeyError,DomainError): continue
        if time.monotonic() >= self.followup_at:
            self.reconcile_followups()
            self.followup_at = time.monotonic()+self.SLOW


LOGGER = logging.getLogger(__name__)


class AgentWorker:
    """``HandoffWork`` on a daemon thread of the service, holding this host's ``state/supervisor-<host>.lock`` while it runs.

    ``start`` takes the lock before it returns, so that a hook started after the service is up already finds the worker. When
    another process holds the lock (a supervisor of an earlier release that has not stopped yet) the thread is started all the same
    and tries again every ``RETRY`` seconds, doing nothing until it holds the lock. ``stop`` ends the thread, drops the jobs that
    are in flight and releases the lock. An exception in a pass is logged (once a minute at most) and the loop goes on; nothing the
    worker does reaches the service."""
    INTERVAL = .25
    RETRY = 5.0

    def __init__(self, config, *, alive=owner_alive, work=None, interval=None, retry=None):
        self.config = config
        self.root = Path(config['root'])
        self.work = work if work is not None else HandoffWork(config, alive=alive)
        self.interval = self.INTERVAL if interval is None else interval
        self.retry = self.RETRY if retry is None else retry
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = None
        self.failures = 0
        self._logged_at = None
        self._guard = threading.Lock()

    @property
    def lock_path(self):
        return self.root / 'state' / f'supervisor-{socket.gethostname()}.lock'

    @property
    def holding(self):
        return self.lock is not None

    def _acquire(self):
        """Take the host lock; False when another process holds it or it cannot be opened."""
        with self._guard:
            if self.lock is not None:
                return True
            handle = None
            try:
                path = self.lock_path
                path.parent.mkdir(parents=True, exist_ok=True)
                handle = _locks.open_lock(path.parent, path.name)
                handle.acquire(wait=False)
            except (BlockingIOError, OSError, ValueError):
                if handle is not None:
                    handle.close()
                return False
            self.lock = handle
            return True

    def _release(self):
        with self._guard:
            handle, self.lock = self.lock, None
        if handle is not None:
            try:
                handle.close()  # closing the descriptor releases the flock
            except OSError:
                pass

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return self
        self.stop_event.clear()
        self._acquire()
        self.thread = threading.Thread(target=self._loop, name='qorqut-agent-worker', daemon=True)
        self.thread.start()
        return self

    def stop(self, timeout=10):
        """Void stop (the lifetime's contract): returns nothing, raises ``TimeoutError`` when the thread does not end in time."""
        self.stop_event.set()
        thread = self.thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError('The agent worker is still running')
            self.thread = None
        self._release()

    def _report(self, error):
        self.failures += 1
        now = time.monotonic()
        if self._logged_at is None or now - self._logged_at >= 60:
            self._logged_at = now
            LOGGER.warning('The agent worker pass failed (%d so far): %s', self.failures, type(error).__name__, exc_info=error)

    def _loop(self):
        try:
            while not self.stop_event.is_set():
                if not self._acquire():
                    self.stop_event.wait(self.retry)
                    continue
                try:
                    self.work.tick()
                except Exception as error:  # noqa: BLE001 - a pass that fails must not end the worker or touch the service
                    self._report(error)
                self.stop_event.wait(self.interval)
        finally:
            try:
                self.work.pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
            self._release()
