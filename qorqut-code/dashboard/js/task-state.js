// Server observations (`confirmed`) stay apart from local intent (`desired`), so a slow list read cannot undo a click.
// A scope is a project slug, or null for Global.
const _taskStateEntries = new Map();
const _taskStateListeners = new Set();
const _taskStateScope = scope => scope == null ? null : String(scope);
const _taskStateKey = (scope, id) => JSON.stringify([_taskStateScope(scope), String(id)]);
function _taskStateRevision(task) {
  const revision = task ? Number(task.revision) : NaN;
  return Number.isInteger(revision) && revision > 0 ? revision : null;
}
function _taskStateEntry(scope, id) {
  const key = _taskStateKey(scope, id);
  let entry = _taskStateEntries.get(key);
  if (!entry) {
    _taskStateEntries.set(key, entry = {scope: _taskStateScope(scope), id: String(id), confirmed: null, task: null,
      desired: undefined, inFlight: false, fetchPromise: null, waiters: [], error: null});
  }
  return entry;
}
// The confirmed task with the pending status laid over it.
function _taskStateProjected(entry) {
  if (!entry.confirmed) return entry.task || null;
  const task = {...entry.confirmed};
  const work = entry.desired ?? task.work_status ?? task.status;
  if (task.work_status !== undefined) task.work_status = work;
  task.status = task.input_needed ? 'needs_input' : work;
  return task;
}
const _taskStateSnapshot = entry => ({task: _taskStateProjected(entry), pending: entry.desired === undefined ? null : entry.desired, error: entry.error || null});
function _taskStateEmit(entry) {
  const snapshot = _taskStateSnapshot(entry);
  for (const listener of [..._taskStateListeners]) {
    try { listener(entry.scope, entry.id, snapshot); }
    catch (error) { setTimeout(() => { throw error; }, 0); }
  }
}
// Merges one observation; returns whether it changed what is confirmed. With `invalid`, the task comes from a reply:
// it must be this task with a revision, else that error is thrown.
function _taskStateInstall(entry, task, invalid) {
  if (invalid && (!task || String(task.id) !== entry.id || _taskStateRevision(task) == null)) throw new Error(invalid);
  if (!task || task.id == null) return false;
  const current = entry.confirmed;
  const next = _taskStateRevision(task), held = _taskStateRevision(current);
  // Input-request fields have their own version, independent of the revision.
  const newerInput = Number.isInteger(task.input_version) && (!Number.isInteger(current?.input_version) || task.input_version >= current.input_version);
  const input = newerInput ? task : current;
  const withInput = merged => {
    for (const key of ['input_version', 'input_needed', 'input_requests', 'input_request_missing']) {
      if (input && key in input) merged[key] = input[key];
    }
    if (merged.work_status !== undefined) merged.status = merged.input_needed ? 'needs_input' : merged.work_status;
    return merged;
  };
  // A stale or revision-less observation may only fill in fields that are still missing.
  if (held != null && (next == null || next < held)) {
    entry.confirmed = withInput({...task, ...current});
    return entry.confirmed.input_version !== current.input_version;
  }
  const merged = {...current, ...task};
  // A caller often passes the projected object back: at an equal revision it must not turn intent into fact.
  if (current && next === held && (held != null || entry.desired !== undefined)) {
    merged.status = current.status;
    if (current.work_status !== undefined) merged.work_status = current.work_status;
  }
  entry.confirmed = withInput(merged);
  entry.task = _taskStateProjected(entry);
  return true;
}
function taskStateObserve(scope, task) {
  if (!task || task.id == null) return task || null;
  const entry = _taskStateEntry(scope, task.id);
  const before = entry.confirmed;
  const installed = _taskStateInstall(entry, task);
  entry.task = _taskStateProjected(entry);
  const after = entry.confirmed;
  const held = _taskStateRevision(before), revision = _taskStateRevision(after);
  if (installed && (!before || held !== revision || before.status !== after.status || before.input_version !== after.input_version)) {
    if (held == null || revision > held) entry.error = null;
    _taskStateEmit(entry);
  }
  return entry.task;
}
function taskStateForget(scope, ids) {
  ids.forEach(id => _taskStateEntries.delete(_taskStateKey(scope, id)));
}
function taskStateSnapshot(scope, id) {
  return _taskStateSnapshot(_taskStateEntry(scope, id));
}
function taskStateSubscribe(callback) {
  if (typeof callback !== 'function') return () => {};
  _taskStateListeners.add(callback);
  return () => _taskStateListeners.delete(callback);
}
async function _taskStateRequest(entry, operation, body) {
  const base = entry.scope == null ? '/root' : `/project/${encodeURIComponent(entry.scope)}`;
  const path = `${base}/operations/${operation}`;
  if (typeof AbortController !== 'function') return post(path, body);
  const controller = new AbortController();
  let timer;
  const request = post(path, body, {signal: controller.signal});
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      controller.abort();
      reject(Object.assign(new Error('The task request timed out; its result is unknown.'), {code: 'request_timeout'}));
    }, 15000);
  });
  try { return await Promise.race([request, timeout]); }
  finally { clearTimeout(timer); }
}
function _taskStateRead(entry) {
  return entry.fetchPromise ||= _taskStateRequest(entry, 'tasks_get', {task_id: entry.id}).then(coreData)
    .then(data => {
      _taskStateInstall(entry, data?.task, 'The server returned an invalid task.');
      entry.task = _taskStateProjected(entry);
      return data.task;
    })
    .finally(() => { entry.fetchPromise = null; });
}
async function _taskStateDrain(entry) {
  if (entry.inFlight) return;
  entry.inFlight = true;
  const publish = () => {
    entry.task = _taskStateProjected(entry);
    entry.inFlight = false;
    _taskStateEmit(entry);
  };
  const settle = () => {
    const snapshot = _taskStateSnapshot(entry);
    entry.waiters.splice(0).forEach(resolve => resolve(snapshot));
  };
  const stop = () => {
    entry.desired = undefined;
    publish();
    settle();
  };
  try {
    if (_taskStateRevision(entry.confirmed) == null) await _taskStateRead(entry);
  } catch (error) {
    entry.error = error;
    return stop();
  }
  const {desired, confirmed} = entry;
  if (desired === undefined || desired === (confirmed?.work_status ?? confirmed?.status)) return stop();
  try {
    const result = await _taskStateRequest(entry, 'tasks_update', {task_id: entry.id, changes: {status: desired},
      expected_revision: _taskStateRevision(confirmed), idempotency_key: newRequestId()});
    const code = result?.status;
    if (code === 'accepted' || code === 'signoff_required') {
      throw Object.assign(new Error(code === 'signoff_required' ? 'Waiting for approval. The status has not changed.'
        : 'Sent, but not confirmed yet. The status has not changed.'), {code});
    }
    _taskStateInstall(entry, coreData(result)?.task, 'The server returned an invalid updated task.');
    entry.error = null;
    // A newer click made meanwhile stays queued.
    if (entry.desired === desired) entry.desired = undefined;
    publish();
    if (entry.desired !== undefined) return _taskStateDrain(entry);
    settle();
  } catch (error) {
    // The write may have committed: reconcile by one read, and never replay a queued click blindly.
    try {
      const current = await _taskStateRead(entry);
      const matches = current && (current.work_status ?? current.status) === desired;
      const queued = entry.desired !== desired;
      if (matches && queued) entry.error = Object.assign(new Error('Latest change was not saved; try again.'), {code: 'queued_change_not_saved'});
      else entry.error = matches && error.code !== 'signoff_required' ? null : error;
    } catch (_) {
      entry.error = error;
    }
    stop();
  }
}
function taskStateSet(scope, task, next) {
  if (!task || task.id == null) return Promise.resolve({task: task || null, pending: null, error: new Error('Task identity is required.')});
  const entry = _taskStateEntry(scope, task.id);
  _taskStateInstall(entry, task);
  entry.task = _taskStateProjected(entry);
  const desired = next && typeof next === 'object' ? next.status : next;
  if (desired == null) return Promise.resolve(_taskStateSnapshot(entry));
  Object.assign(entry, {error: null, desired});
  entry.task = _taskStateProjected(entry);
  _taskStateEmit(entry);
  const settled = new Promise(resolve => entry.waiters.push(resolve));
  _taskStateDrain(entry);
  return settled;
}
