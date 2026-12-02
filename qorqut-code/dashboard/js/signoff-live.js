'use strict';
// A browser-action Signoff's live view (mounted by signoffs.js with agliveMount): how large it is drawn, and its full-screen view.
//
// Size. The picture keeps the page's shape (a pointer position maps straight back to the page), so its limit is whichever of the
// width and the height runs out first. The width is the pane's. The height is what is left of the visible pane below the picture's
// top, so the picture, the answer buttons under it and, when the text above is short, that text are all in view at once; it never
// gets smaller than SG_LIVE_MIN_HEIGHT, the pane scrolls instead. The room is written on the host as --sg-live-max-height and
// signoffs.css turns it into a width for the page's shape (agent-browser-live.js writes that shape as --aglive-ratio).

const SG_LIVE_MIN_HEIGHT = 300, SG_LIVE_GAP = 12;

// The nearest ancestor that scrolls, or null when the page itself does.
function sgLiveScroller(element) {
  for (let node = element.parentElement; node && node !== document.documentElement; node = node.parentElement) {
    const overflow = getComputedStyle(node).overflowY;
    if (overflow === 'auto' || overflow === 'scroll') return node;
  }
  return null;
}

// Keeps `host`'s --sg-live-max-height at the room below its picture's top inside `viewport()` (an element, or null for the page).
// Returns {refit, stop}: refit after anything above the picture changed, stop when the view goes away.
function sgFitLive(host, viewport) {
  let last = '', frame = 0;
  const fit = () => {
    frame = 0;
    const stage = host.querySelector('.aglive-stage');
    if (!stage || !host.isConnected) return;
    // Everything is measured in screen pixels (the page's text size and the pane's own zoom scale the stylesheet's lengths) and
    // the result is divided by the stage's own zoom. The picture's place is counted from the top of the scrolling content, so
    // where the pane happens to be scrolled does not change the answer.
    const box = viewport();
    const view = box ? box.getBoundingClientRect() : {top: 0, height: innerHeight};
    const scrolled = box ? box.scrollTop * (box.currentCSSZoom || 1) : scrollY * (document.documentElement.currentCSSZoom || 1);
    const room = (view.height - (stage.getBoundingClientRect().top - view.top + scrolled)) / (stage.currentCSSZoom || 1) - SG_LIVE_GAP;
    const value = `${Math.max(SG_LIVE_MIN_HEIGHT, Math.floor(room))}px`;
    if (value !== last) { last = value; host.style.setProperty('--sg-live-max-height', value); }
  };
  // One measure per frame, after layout: a resize report that changes the layout it observes would otherwise loop.
  const refit = () => { if (!frame) frame = requestAnimationFrame(fit); };
  const resized = typeof ResizeObserver === 'function' ? new ResizeObserver(refit) : null;
  resized?.observe(host);
  const box = viewport();
  if (box) resized?.observe(box);
  addEventListener('resize', refit);
  refit();
  return {refit, stop() { resized?.disconnect(); removeEventListener('resize', refit); cancelAnimationFrame(frame); frame = -1; }};
}

// The whole-screen view of a tab: a header with the page's label and a minimize button, and the live view under it, drawn as large
// as the window allows. `alive()` says whether the Signoff it belongs to is still showing it; `onClose(repaint)` is told once, with
// repaint true when the owner closed it (the card then shows its own view again). Returns {close(repaint)}.
const SG_LIVE_SHRINK = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/></svg>';
function sgLiveFull(tab, {alive = () => true, onClose = () => {}} = {}) {
  const returnFocus = document.activeElement;
  const label = typeof tab.label === 'string' && tab.label ? tab.label : 'Browser';
  // The class `overlay` is what the Focus pane's Escape handler looks for before it closes the Signoff behind this.
  const overlay = document.createElement('div');
  overlay.className = 'overlay sg-live-full'; overlay.tabIndex = -1;
  overlay.setAttribute('role', 'dialog'); overlay.setAttribute('aria-modal', 'true'); overlay.setAttribute('aria-label', label);
  const head = document.createElement('header'); head.className = 'sg-live-full-head';
  const name = document.createElement('strong'); name.className = 'sg-live-full-title'; name.textContent = label; name.title = label;
  const min = document.createElement('button'); min.type = 'button'; min.className = 'sg-live-full-min'; min.innerHTML = SG_LIVE_SHRINK;
  min.setAttribute('aria-label', 'Exit full screen'); min.title = 'Exit full screen';
  head.append(name, min);
  const body = document.createElement('div'); body.className = 'sg-live-full-body';
  overlay.append(head, body);
  const stops = []; let done = false;
  const close = repaint => {
    if (done) return; done = true;
    for (const stop of stops.splice(0)) stop();
    overlay.remove();
    if (returnFocus?.isConnected && returnFocus !== document.body) { try { returnFocus.focus({preventScroll: true}); } catch (_) { /* gone */ } }
    onClose(!!repaint);
  };
  min.onclick = () => close(true);
  // In the picture the first Escape belongs to the page; the second one (which is what leaves the picture) closes this. Anywhere
  // else one Escape does.
  overlay.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.isComposing) return;
    const screen = event.target.closest?.('[data-live-screen]');
    if (screen && document.activeElement === screen) return;
    event.preventDefault(); event.stopPropagation(); close(true);
  });
  document.body.append(overlay);
  overlay.focus({preventScroll: true});
  stops.push(sgFitLive(body, () => body).stop);
  // A stream is closed with the view: the Signoff that is answered or replaced takes the card away, and the next picture notices.
  const current = () => { if (!done && !alive()) close(false); return !done; };
  void agliveMount(tab.agent_id, body, {current, onDispose: stop => { if (done) stop(); else stops.push(stop); }, tab: tab.tab_id});
  return {close};
}
