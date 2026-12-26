// A scope is a project id; null, on a subscriber or an event, matches every scope. An event may name several; its 'global' is what
// belongs to no project and so can show in any.
const storeSubs = new Set(), storePending = new Set();

function storeMatches(sub, kind, scopes) {
  return sub.kinds.has(kind) && (sub.scope == null || scopes == null
    || [scopes].flat().some(scope => scope === sub.scope || scope === 'global'));
}
// milliseconds: the quiet time before a run, and the longest an event waits under a stream of them
const STORE_DEBOUNCE_MS = 250, STORE_MAX_WAIT_MS = 1000;
function storeClearTiming(sub) { clearTimeout(sub.timer); sub.timer = sub.first = null; }
function storeFire(sub) {
  if (sub.disposed) return;
  if (sub.now) { sub.handler(); return; }
  if (document.hidden) { storeClearTiming(sub); storePending.add(sub); return; }
  storePending.delete(sub);
  const now = Date.now();
  sub.first ??= now;
  clearTimeout(sub.timer);
  sub.timer = setTimeout(() => {
    if (sub.disposed) return;
    storeClearTiming(sub);
    if (document.hidden) storePending.add(sub); else sub.handler();
  }, Math.max(0, Math.min(STORE_DEBOUNCE_MS, sub.first + STORE_MAX_WAIT_MS - now)));
}
// `{now: true}` marks a shared read as old (read-cache.js): it runs with the event itself, so before every view's handler.
function onChange(kinds, scope, handler, {now = false} = {}) {
  const sub = {kinds: new Set(kinds), scope, handler, now, timer: null, first: null, disposed: false};
  storeSubs.add(sub);
  return () => { sub.disposed = true; storeSubs.delete(sub); storePending.delete(sub); storeClearTiming(sub); };
}
// The id by which a change event names the project; null, so every project, while the page does not know it.
function changeScope(slug) {
  const project = (state.projects || []).find(one => one.slug === slug);
  return project?.id || project?.project_id || null;
}
function storeNotify(kind, scopes) {
  for (const sub of storeSubs) if (storeMatches(sub, kind, scopes)) storeFire(sub);
}
// A page's own write is announced like the server's event, so one debounced run covers both.
function storeLocalChange(kind, scope) { storeNotify(kind, scope); }
function storeInvalidateAll() { for (const sub of storeSubs) storeFire(sub); }
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  const due = [...storePending];
  storePending.clear();
  due.forEach(storeFire);
});

// `kind`: the desktop-notification kind the read feeds; while that kind is on, a hidden tab keeps reading.
function tabHiddenFor(kind) {
  return !!document.hidden && !(kind && typeof desktopNotify !== 'undefined' && desktopNotify.wants(kind));
}
// Return raises both visibility and focus, so runs within a second count once; hiding resets that.
function onTabBack(handler, {focus = true} = {}) {
  let last = -Infinity;
  const back = () => {
    const now = Date.now();
    if (document.hidden) last = -Infinity;
    else if (now - last >= 1000) { last = now; handler(); }
  };
  document.addEventListener('visibilitychange', back);
  if (focus) window.addEventListener('focus', back);
}
