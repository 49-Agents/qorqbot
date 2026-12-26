// ---------------------------------------------------------------- change events
// One EventSource to /api/root/events per tab. It says what changed, and brings the changes of the views that the page keeps
// (js/live-views.js). Push is an optimisation over polling, never a correctness mechanism on its own.
//
// The page opens it again itself after a drop, not the browser: the address names the last change this page has seen and the tags of
// the views it holds. The server then sends what was missed, or an explicit `reset` when it cannot tell (its ring buffer wrapped, its
// queue for this connection overflowed, it was restarted): anything may have changed, and every subscriber refreshes. Without a
// position to go on from (an older server) every reopening means the same. Heartbeats are SSE comment lines (": heartbeat"), which
// EventSource never dispatches as a message; there is nothing to handle for them here.
let changeEvents = null;
const EVENTS_RETRY_MS = 1000, EVENTS_RETRY_MAX_MS = 15000;
const EVENTS_HIDDEN_MS = 30000;   // a tab hidden for longer keeps the stream, without the views
function receiveChanges(payload) {
  if (typeof dataChanged === 'function') dataChanged(payload?.kinds, payload?.project_id, payload?.scopes);
  if (!payload || (payload.kinds || []).includes('*')) { storeInvalidateAll(); return; }
  // `context_queue` is scope-wide: a blocked head in one project changes every project's queue-waiting status.
  // An event without scopes counts for every project.
  (payload.kinds || []).forEach(kind => storeNotify(kind, kind === 'context_queue' ? null : payload.scopes?.[kind] ?? null));
}
function connectEvents() {
  if (changeEvents) return changeEvents;
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane && parent !== window) {
    const receive = event => receiveChanges(event.detail);
    parent.addEventListener('qorqut-data-change', receive);
    changeEvents = {close: () => parent.removeEventListener('qorqut-data-change', receive)};
    window.addEventListener('pagehide', () => changeEvents.close(), {once: true});
    return changeEvents;
  }
  const publish = payload => {
    receiveChanges(payload);
    window.dispatchEvent(new CustomEvent('qorqut-data-change', {detail: payload}));
  };
  // `at`: the position of the change feed that this page has seen, {seq, nonce}; at first the one before the page's start read anything.
  let es = null, at = null, opened = false, closed = false, parked = false, delay = EVENTS_RETRY_MS, retryTimer = null, parkTimer = null;
  function open() {
    clearTimeout(retryTimer); es?.close(); liveViews.stream(false);
    if (closed) return;
    const query = [at && `since=${at.seq}&nonce=${encodeURIComponent(at.nonce)}`, !parked && liveViews.query()].filter(Boolean).join('&');
    const source = es = new EventSource(evUrl("/root/events") + (query && `?${query}`));
    // The initial page load already fetches everything it needs on its own, so only a *re*-opening may have missed something.
    source.onopen = () => {
      delay = EVENTS_RETRY_MS;
      if (opened && !at) publish(null);
      opened = true; liveViews.stream(!parked);
    };
    source.onerror = () => {
      source.close(); liveViews.stream(false);
      if (source !== es) return;
      retryTimer = setTimeout(open, delay); delay = Math.min(delay * 2, EVENTS_RETRY_MAX_MS);
    };
    source.addEventListener("reset", event => {
      // Everything is read again, so the next opening goes on from where the feed is now. An older server does not say where.
      const now = JSON.parse(event.data);
      if (now.nonce) at = now;
      publish(null);
    });
    source.addEventListener("view", event => {
      let message;
      try { message = JSON.parse(event.data); } catch (e) { return; }
      if (source === es && !liveViews.receive(message)) open();
    });
    source.onmessage = event => {
      let payload;
      try { payload = JSON.parse(event.data); } catch (e) { return; }
      if (at && event.lastEventId) at = {...at, seq: event.lastEventId};
      // A wildcard (an external writer invalidated everything -- changes.py's
      // publish_wildcard) means the same thing as an explicit reset: this tab
      // cannot know exactly what changed, so assume everything may have.
      publish(payload);
    };
  }
  // A hidden tab shows nothing of the views; its desktop notifications have reads of their own.
  const visibility = () => {
    clearTimeout(parkTimer);
    if (document.hidden) parkTimer = setTimeout(() => { if (!parked && document.hidden) { parked = true; open(); } }, EVENTS_HIDDEN_MS);
    else if (parked) { parked = false; if (es) open(); }
  };
  document.addEventListener('visibilitychange', visibility); visibility();
  changeEvents = {close() { closed = true; clearTimeout(parkTimer); document.removeEventListener('visibilitychange', visibility); open(); }};
  void pageStart.position().then(from => { at = from.at; liveViews.hold(from.views); open(); });
  return changeEvents;
}
