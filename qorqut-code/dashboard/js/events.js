// One EventSource per tab says what changed and brings the changes of the views the page keeps (live-views.js); the polls go on.
// The page reopens it itself after a drop: the address names the last change seen and the tags of the views held. The server sends
// what was missed, or `reset` when it cannot tell. Without a position (an older server) every reopening counts as a reset.
let changeEvents = null;
const EVENTS_RETRY_MS = 1000, EVENTS_RETRY_MAX_MS = 15000;
const EVENTS_HIDDEN_MS = 30000; // a tab hidden for longer keeps the stream, without the views
function receiveChanges(payload) {
  if (typeof dataChanged === 'function') dataChanged(payload?.kinds, payload?.project_id, payload?.scopes);
  const kinds = payload?.kinds || [];
  if (!payload || kinds.includes('*')) return storeInvalidateAll();
  // context_queue names no project: all of them may have changed, as with an event without scopes.
  kinds.forEach(kind => storeNotify(kind, kind === 'context_queue' ? null : payload.scopes?.[kind] ?? null));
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
  // `at`: the position of the change feed this page has seen, {seq, nonce}; at first the one before the page's start read anything.
  let es = null, at = null, opened = false, closed = false, parked = false, delay = EVENTS_RETRY_MS, retryTimer = null, parkTimer = null;
  function open() {
    clearTimeout(retryTimer);
    es?.close();
    liveViews.stream(false);
    if (closed) return;
    const query = [at && `since=${at.seq}&nonce=${encodeURIComponent(at.nonce)}`, !parked && liveViews.query()].filter(Boolean).join('&');
    const source = es = new EventSource(evUrl('/root/events') + (query && `?${query}`));
    source.onopen = () => {
      delay = EVENTS_RETRY_MS;
      if (opened && !at) publish(null); // the first open needs no refresh
      opened = true;
      liveViews.stream(!parked);
    };
    source.onerror = () => {
      source.close();
      liveViews.stream(false);
      if (source !== es) return;
      retryTimer = setTimeout(open, delay);
      delay = Math.min(delay * 2, EVENTS_RETRY_MAX_MS);
    };
    source.addEventListener('reset', event => {
      // Everything is read again, so the next opening goes on from where the feed is now. An older server does not say where.
      const now = JSON.parse(event.data);
      if (now.nonce) at = now;
      publish(null);
    });
    source.addEventListener('view', event => {
      let message;
      try { message = JSON.parse(event.data); } catch (_) { return; }
      if (source === es && !liveViews.receive(message)) open();
    });
    source.onmessage = event => {
      let payload;
      try { payload = JSON.parse(event.data); } catch (_) { return; }
      if (at && event.lastEventId) at = {...at, seq: event.lastEventId};
      publish(payload);
    };
  }
  // A hidden tab shows nothing of the views; its desktop notifications have reads of their own.
  const visibility = () => {
    clearTimeout(parkTimer);
    if (document.hidden) parkTimer = setTimeout(() => { if (!parked && document.hidden) { parked = true; open(); } }, EVENTS_HIDDEN_MS);
    else if (parked) { parked = false; if (es) open(); }
  };
  document.addEventListener('visibilitychange', visibility);
  visibility();
  changeEvents = {close() {
    closed = true;
    clearTimeout(parkTimer);
    document.removeEventListener('visibilitychange', visibility);
    open();
  }};
  void pageStart.position().then(from => { at = from.at; liveViews.hold(from.views); open(); });
  return changeEvents;
}
