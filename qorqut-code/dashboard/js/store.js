// ---------------------------------------------------------------- change store
// Who wants to know what events.js's stream says. Not a normalised entity
// cache -- just a subscription registry, so a view can react to "something I
// render changed" instead of polling on a timer.
// The ETag cache (js/core.js, PR4) still owns getting the actual fresh data;
// this only ever decides *when* to ask for it again.
//
// `scope` is a project id, or null for "every project". An aggregate view
// (a Global tab, the personal taskbox) subscribes with null and is matched
// by every event; a coarse or genuinely global-scoped write likewise carries
// a null project_id on the wire and matches every subscriber, project-
// scoped or not. Mirrors PR3's server-side ALSO_GLOBAL_KINDS/GLOBAL_ONLY_KINDS
// reasoning: over-matching costs an unnecessary refresh and is always safe;
// under-matching misses a real change and is not.
const storeSubs = new Set();
const storePending = new Set();
// `scopes`: one scope, or those of a change event, where 'global' is what belongs to no project and so can show in any.
function storeMatches(sub, kind, scopes) {
  return sub.kinds.has(kind) && (sub.scope == null || scopes == null || [scopes].flat().some(scope => scope === sub.scope || scope === 'global'));
}
const STORE_DEBOUNCE_MS = 250, STORE_MAX_WAIT_MS = 1000;
function storeClearTiming(sub) { clearTimeout(sub.timer); sub.timer = null; sub.first = null; }
function storeFire(sub) {
  if (sub.disposed) return;
  if (sub.now) { sub.handler(); return; }
  if (document.hidden) { storeClearTiming(sub); storePending.add(sub); return; }
  storePending.delete(sub);
  const now = Date.now();
  if (sub.first === null) sub.first = now;
  clearTimeout(sub.timer);
  sub.timer = setTimeout(() => {
    if (sub.disposed) return;
    storeClearTiming(sub);
    if (document.hidden) { storePending.add(sub); return; }
    sub.handler();
  }, Math.max(0, Math.min(now + STORE_DEBOUNCE_MS, sub.first + STORE_MAX_WAIT_MS) - now));
}
// Views subscribe with the kinds they render and their scope (a project id,
// or null for every project); the store calls `handler` -- debounced 250ms
// per subscription (and never later than 1000ms after the first unhandled event), queued instead while document.hidden and flushed once on
// visibilitychange -- whenever a matching event arrives. Returns an
// unsubscribe function; call it from the view's teardown.
// `{now: true}` is for marking a shared read as old (js/read-cache.js): it runs with the event itself, so before every view's handler.
function onChange(kinds, scope, handler, {now = false} = {}) {
  const sub = { kinds: new Set(kinds), scope, handler, now, timer: null, first: null, disposed: false };
  storeSubs.add(sub);
  return () => { sub.disposed = true; storeSubs.delete(sub); storePending.delete(sub); storeClearTiming(sub); };
}
// The id by which a change event names the project; null, so every project, while the page does not know it.
const changeScope = slug => { const project = (state.projects || []).find(one => one.slug === slug); return project?.id || project?.project_id || null; };
// events.js's own ingestion API; a view calls onChange, never these directly.
function storeNotify(kind, scopes) {
  for (const sub of storeSubs) if (storeMatches(sub, kind, scopes)) storeFire(sub);
}
// A page's own successful write announces itself the same way the server's change event will, so both land in one debounced run
// of each subscriber instead of every view reading again by itself.
function storeLocalChange(kind, scope) { storeNotify(kind, scope); }
function storeInvalidateAll() {
  for (const sub of storeSubs) storeFire(sub);
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  const due = [...storePending]; storePending.clear();
  due.forEach(storeFire);
});

// ---------------------------------------------------------------- hidden tab
// A tab that is not visible asks the server for nothing the person could perceive from outside it. What can be perceived
// from outside is a desktop notification (js/desktop-notify.js): the reads behind those four kinds keep their pace while the
// tab is hidden when that kind is on for this browser, and everything else waits until the tab is back.
// True while the tab is hidden and nothing outside the page depends on this read. `kind` is the desktop-notification kind the
// read feeds, if any.
function tabHiddenFor(kind) {
  if (!document.hidden) return false;
  return !(kind && typeof desktopNotify !== "undefined" && desktopNotify.wants(kind));
}
// Runs `handler` when the tab comes back to the front. Returning raises the visibility change and the window focus together:
// the handler runs for the first and not again within a second. It never runs while the tab is hidden, and going hidden clears
// the second, so every return runs it. A window focus with the tab visible all along runs it too. `{focus: false}` listens to
// the visibility change only.
function onTabBack(handler, {focus = true} = {}) {
  let last = -Infinity;
  const run = () => {
    if (document.hidden) { last = -Infinity; return; }
    const now = Date.now();
    if (now - last < 1000) return;
    last = now;
    handler();
  };
  document.addEventListener("visibilitychange", run);
  if (focus) window.addEventListener("focus", run);
}
