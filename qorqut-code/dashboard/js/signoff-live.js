'use strict';
const SG_LIVE_MIN_HEIGHT = 300, SG_LIVE_GAP = 12;

// null when the page itself scrolls.
function sgLiveScroller(element) {
  let node = element.parentElement;
  for (; node && node !== document.documentElement; node = node.parentElement)
    if (/^(auto|scroll)$/.test(getComputedStyle(node).overflowY)) return node;
  return null;
}

// Writes the room below the picture's top as --sg-live-max-height (signoffs.css derives the width from it).
function sgFitLive(host, viewport) {
  let last = '', frame = 0;
  // screen pixels, divided by the stage's own zoom; the top is counted from the scrolled content's start
  function measure() {
    frame = 0;
    const stage = host.querySelector('.aglive-stage');
    if (!stage || !host.isConnected) return;
    const box = viewport();
    const view = box ? box.getBoundingClientRect() : {top: 0, height: innerHeight};
    const scrolled = box ? box.scrollTop * (box.currentCSSZoom || 1) : scrollY * (document.documentElement.currentCSSZoom || 1);
    const room = view.height - (stage.getBoundingClientRect().top - view.top + scrolled);
    const value = `${Math.max(SG_LIVE_MIN_HEIGHT, Math.floor(room / (stage.currentCSSZoom || 1) - SG_LIVE_GAP))}px`;
    if (value === last) return;
    last = value;
    host.style.setProperty('--sg-live-max-height', value);
  }
  // one measure per frame, after layout, or a resize report that changes what it observes loops
  const refit = () => { frame ||= requestAnimationFrame(measure); };
  const resized = typeof ResizeObserver === 'function' ? new ResizeObserver(refit) : null;
  const box = viewport();
  resized?.observe(host);
  if (box) resized?.observe(box);
  addEventListener('resize', refit);
  refit();
  const stop = () => {
    resized?.disconnect();
    removeEventListener('resize', refit);
    cancelAnimationFrame(frame);
    frame = -1;
  };
  return {refit, stop};
}

const SG_LIVE_SHRINK = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/></svg>';
// onClose(repaint) runs once; repaint is true when the owner closed the view.
function sgLiveFull(tab, {alive = () => true, onClose = () => {}} = {}) {
  const returnFocus = document.activeElement;
  const label = typeof tab.label === 'string' && tab.label ? tab.label : 'Browser';
  const make = (tag, className) => Object.assign(document.createElement(tag), {className});
  // the Focus pane's Escape handler looks for `.overlay` before closing the Signoff behind
  const overlay = make('div', 'overlay sg-live-full');
  overlay.tabIndex = -1;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', label);
  const head = make('header', 'sg-live-full-head'), name = make('strong', 'sg-live-full-title');
  name.textContent = name.title = label;
  const shrink = make('button', 'sg-live-full-min');
  shrink.type = 'button';
  shrink.innerHTML = SG_LIVE_SHRINK;
  shrink.setAttribute('aria-label', 'Exit full screen');
  shrink.title = 'Exit full screen';
  head.append(name, shrink);
  const body = make('div', 'sg-live-full-body');
  overlay.append(head, body);
  const stops = [];
  let done = false;
  function close(repaint) {
    if (done) return;
    done = true;
    stops.splice(0).forEach(stop => stop());
    overlay.remove();
    if (returnFocus?.isConnected && returnFocus !== document.body)
      try { returnFocus.focus({preventScroll: true}); } catch (_) { /* gone */ }
    onClose(!!repaint);
  }
  shrink.onclick = () => close(true);
  // on the focused picture the first Escape belongs to the remote page
  overlay.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.isComposing) return;
    const screen = event.target.closest?.('[data-live-screen]');
    if (screen && document.activeElement === screen) return;
    event.preventDefault();
    event.stopPropagation();
    close(true);
  });
  document.body.append(overlay);
  overlay.focus({preventScroll: true});
  stops.push(sgFitLive(body, () => body).stop);
  // checked at every picture, so a Signoff that went away takes the stream with it
  const current = () => { if (!done && !alive()) close(false); return !done; };
  const onDispose = stop => { if (done) stop(); else stops.push(stop); };
  void agliveMount(tab.agent_id, body, {current, onDispose, tab: tab.tab_id});
  return {close};
}
