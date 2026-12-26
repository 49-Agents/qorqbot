// Server-side owner preference; unknown or failed reads keep Overseer closed.
const testingMode = {status: 'unknown', enabled: false, error: null, pending: null};
const testingModeListeners = new Set();
let testingModeRefreshQueued = false, testingModeChannel = null;
try { testingModeChannel = new BroadcastChannel('qorqut-testing-mode'); } catch (_) {}

function testingModeEnabled() { return testingMode.status === 'on' && testingMode.enabled === true; }
function testingModeFailed() { return testingMode.status === 'error'; }
function testingModeMessage() { return testingMode.error?.message || 'Testing mode preference is unavailable. Overseer stays off.'; }
function testingModeSubscribe(listener) {
  if (typeof listener !== 'function') return () => {};
  testingModeListeners.add(listener);
  return () => testingModeListeners.delete(listener);
}
function testingModeChanged() {
  for (const listener of [...testingModeListeners]) try { listener(testingMode); } catch (_) {}
}
function testingModeSetState(enabled, error = null) {
  const status = enabled ? 'on' : 'off';
  const changed = testingMode.status !== status || testingMode.enabled !== enabled || testingMode.error !== error;
  Object.assign(testingMode, {status, enabled: enabled === true, error});
  if (changed) testingModeChanged();
}
async function testingModeLoad(force = false) {
  if (!force && ['on', 'off'].includes(testingMode.status)) return testingMode;
  if (testingMode.pending) {
    // So a change announced during a read is not lost.
    testingModeRefreshQueued ||= force;
    return testingMode.pending;
  }
  return testingMode.pending = (async () => {
    try {
      const data = coreData(await api('/root/testing-mode', {cache: 'no-store'}));
      if (typeof data?.enabled !== 'boolean') throw new Error('The Testing mode preference is unavailable.');
      testingModeSetState(data.enabled);
    } catch (error) {
      Object.assign(testingMode, {status: 'error', enabled: false, error});
      testingModeChanged();
    } finally {
      testingMode.pending = null;
      if (testingModeRefreshQueued) {
        testingModeRefreshQueued = false;
        void testingModeLoad(true);
      }
    }
    return testingMode;
  })();
}
function testingModeReady() { return testingModeLoad(false); }
async function testingModeSet(enabled) {
  if (typeof enabled !== 'boolean') throw new Error('Testing mode requires an explicit boolean.');
  const data = coreData(await post('/root/testing-mode', {enabled}));
  if (typeof data?.enabled !== 'boolean') throw new Error('The saved Testing mode preference is unavailable.');
  testingModeSetState(data.enabled);
  try { testingModeChannel?.postMessage({enabled: data.enabled}); } catch (_) {}
  return data.enabled;
}
if (testingModeChannel) testingModeChannel.onmessage = () => { void testingModeLoad(true); };
