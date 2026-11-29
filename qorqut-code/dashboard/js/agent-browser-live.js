// The owner's live view of an agent's built-in browser: the page as a stream of pictures, with the owner's
// pointer and keys sent back to it. The agent is not paused; both can use the page at the same time.
// Server: qorqut/browser/live.py, routes under /api/root/agents/<id>/browser-live.
function aglivePath(agentId, tail = '') { return `/root/agents/${encodeURIComponent(agentId)}/browser-live${tail}`; }

const AGLIVE_BUTTONS = ['left', 'middle', 'right'];
const AGLIVE_SEND_MS = 40;
const AGLIVE_LEAVE_MS = 600;

function agliveModifiers(event) {
  return (event.altKey ? 1 : 0) | (event.ctrlKey ? 2 : 0) | (event.metaKey ? 4 : 0) | (event.shiftKey ? 8 : 0);
}

// A browser key event as the server's key input. Enter types a carriage return, as Chrome expects; other
// named keys (arrows, Tab, Backspace, shortcuts) carry no text. Windows reports AltGr as Ctrl+Alt: while AltGraph is
// down, the key types its character (@, €, {) and is neither "no text" nor a Ctrl+Alt shortcut.
function agliveKey(event, action) {
  const altGraph = !!event.getModifierState?.('AltGraph');
  const plain = (!event.ctrlKey && !event.metaKey) || altGraph;
  const text = action !== 'down' ? '' : event.key === 'Enter' ? '\r' : plain && event.key.length === 1 ? event.key : '';
  const modifiers = altGraph ? agliveModifiers(event) & ~3 : agliveModifiers(event);
  return {type: 'key', action, key: event.key.slice(0, 64), code: (event.code || '').slice(0, 64), text,
    keyCode: event.keyCode > 0 && event.keyCode < 256 ? event.keyCode : 0, modifiers};
}

// Pointer events report no click count (`event.detail` is 0), so the view counts: the same button again, soon and close
// by, is the next click of a double or triple click; a fourth starts over. Returns the count for a press.
const AGLIVE_CLICK_MS = 500, AGLIVE_CLICK_PX = 5;
function agliveClickCounter() {
  let last = null;
  return event => {
    const again = last && last.button === event.button && event.timeStamp - last.time <= AGLIVE_CLICK_MS &&
      Math.abs(event.clientX - last.x) <= AGLIVE_CLICK_PX && Math.abs(event.clientY - last.y) <= AGLIVE_CLICK_PX;
    const count = again ? (last.count % 3) + 1 : 1;
    last = {button: event.button, time: event.timeStamp, x: event.clientX, y: event.clientY, count};
    return count;
  };
}

// Where on the page (in the page's own CSS pixels) a pointer event on the scaled picture landed.
function aglivePoint(event, rect, size) {
  const clamp = (value, limit) => Math.min(Math.max(value, 0), limit);
  return {x: Math.round(clamp((event.clientX - rect.left) * size.width / rect.width, size.width)),
    y: Math.round(clamp((event.clientY - rect.top) * size.height / rect.height, size.height))};
}

// How wide the picture can be drawn here, in this screen's own pixels: the server sends it no wider, since a wider one only costs
// the connection. 0 while the stage has no width yet (the picture then comes at the page's own size).
const AGLIVE_MIN_WIDTH = 200, AGLIVE_MAX_WIDTH = 8192, AGLIVE_RESIZE_MS = 300, AGLIVE_RESIZE_PX = 16;
function agliveWidth(stage) {
  const width = Math.round((stage?.clientWidth || 0) * (window.devicePixelRatio || 1));
  return width ? Math.min(Math.max(width, AGLIVE_MIN_WIDTH), AGLIVE_MAX_WIDTH) : 0;
}

// Sends input in order without waiting for each answer: over a distant connection an answer takes a whole round trip, and a key that
// waited for the one before it showed that much later. `send(events, order)` gets each batch's place in the order, from 1, and the
// server applies the batches in it; at most AGLIVE_SENDING are on the way at once. Pointer moves alone do wait until none is: they
// collapse into the latest position meanwhile, so the connection carries as many as it can and no more.
const AGLIVE_SENDING = 4;
function agliveSender(send) {
  let queue = [], sending = 0, timer = 0, slow = false, stopped = false, order = 0;
  const move = event => event.type === 'mouse' && event.action === 'move';
  const plan = delay => { clearTimeout(timer); slow = delay > 0; timer = setTimeout(flush, delay); };
  function flush() {
    timer = 0;
    if (stopped || !queue.length || sending >= AGLIVE_SENDING || (sending && queue.every(move))) return;
    const events = queue.splice(0, 64), place = ++order;
    sending++;
    // The stream reports a closed tab; a lost event is not retried.
    Promise.resolve().then(() => send(events, place)).catch(() => {}).then(() => { sending--; if (queue.length && !stopped && !timer) plan(0); });
    if (queue.length) plan(0);
  }
  return {
    push(event) {
      if (stopped) return;
      const last = queue[queue.length - 1];
      if (move(event) && last && move(last)) queue[queue.length - 1] = event;
      else queue.push(event);
      // A key or a click never waits behind the short pause that gathers pointer moves.
      if (!move(event)) { if (!timer || slow) plan(0); }
      else if (!timer) plan(queue.every(move) ? AGLIVE_SEND_MS : 0);
    },
    stop() { stopped = true; clearTimeout(timer); queue = []; },
  };
}

function agliveTabLabel(tab) {
  let host = '';
  try { host = new URL(tab.url).host; } catch (_) { /* about:blank and the like */ }
  return (tab.title || host || tab.url || 'New tab').slice(0, 80);
}

// A tab as the tab picker names it: its page, and the agent whose browser session uses it when the server knows one.
function agliveTabOption(tab) {
  const agent = typeof tab.agent === 'string' && tab.agent ? tab.agent.slice(0, 60) : '';
  return agent ? `${agliveTabLabel(tab)} · ${agent}` : agliveTabLabel(tab);
}

// The stage's size in CSS pixels, [width, height], which the server gives the page itself (within its own bounds), or null while
// the stage has no size yet.
function agliveStageSize(stage) {
  const width = Math.floor(stage?.clientWidth || 0), height = Math.floor(stage?.clientHeight || 0);
  return width > 0 && height > 0 ? [width, height] : null;
}

// How large the picture of a `page`-sized page is drawn in a `box`: the whole page, never cut off and never enlarged (as
// object-fit: contain, at most 1:1). The picture's box is exactly the drawn page, so a pointer position maps straight back to it.
function agliveFit(box, page) {
  if (!(box?.width > 0 && box?.height > 0 && page?.width > 0 && page?.height > 0)) return null;
  const scale = Math.min(box.width / page.width, box.height / page.height, 1);
  return {width: Math.max(1, Math.floor(page.width * scale)), height: Math.max(1, Math.floor(page.height * scale))};
}

// The banner and button text for the owner's take-over (server: qorqut/browser/takeover.py), or null when the agents are free.
function agliveControlText(control) {
  if (!control || control.owner_control !== true) return null;
  const minutes = Number.isFinite(control.expires_in) ? Math.max(1, Math.ceil(control.expires_in / 60)) : 30;
  return `You have taken over the browser. Agents can look at its pages but cannot click, type or navigate until you hand it back. ` +
    `It is handed back by itself ${minutes} minute${minutes === 1 ? '' : 's'} after your last input here.`;
}

const AGLIVE_ICON = {
  back: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 12H5M11 6l-6 6 6 6"/></svg>',
  forward: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6"/></svg>',
  reload: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 12a8 8 0 1 1-2.34-5.66L20 8.5M20 3.5v5h-5"/></svg>',
  full: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>',
  exitFull: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5"/></svg>',
  closeTab: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m9.5 9.5 5 5M14.5 9.5l-5 5"/></svg>',
};
const AGLIVE_RECONNECT_LABEL = 'Reconnect the live view (does not reload the page)';
function agliveReconnectButton() {
  return `<button type="button" class="quiet agbrowser-reconnect" data-live-reconnect aria-label="${AGLIVE_RECONNECT_LABEL}" title="${AGLIVE_RECONNECT_LABEL}">` +
    `${typeof AGBROWSER_ICON_RECONNECT === 'string' ? AGBROWSER_ICON_RECONNECT : 'Reconnect'}</button>`;
}
function agliveIconButton(attr, label, icon) {
  return `<button type="button" class="quiet agbrowser-reconnect aglive-control" ${attr} aria-label="${esc(label)}" title="${esc(label)}">${icon}</button>`;
}

// Asks the owner before something that cannot be undone. The dashboard's own dialog where it is loaded, the browser's otherwise.
function agliveConfirm(title, message, confirmLabel) {
  if (typeof taskConfirm === 'function') return taskConfirm({title, message, confirmLabel});
  return Promise.resolve(typeof window.confirm === 'function' ? window.confirm(message) : false);
}

// Mounts the view in `body`. `current()` says whether this mount is still the one on screen; `onDispose(fn)`
// registers its teardown; `bar` is the caller's own controls, wired by `wire(host)`. Returns nothing: every state, including failure, is drawn in `body`.
async function agliveMount(agentId, body, options) {
  const {current, onDispose, tab = null, closed = null, bar = '', wire = () => {}} = options;
  let source = null, sender = null, disposed = false, resized = null, resizeTimer = 0, leaveFull = null;
  const dispose = () => {
    disposed = true; source?.close(); source = null; sender?.stop(); sender = null; resized?.disconnect(); resized = null; clearTimeout(resizeTimer);
    leaveFull?.();
  };
  onDispose(dispose);
  const alive = () => !disposed && current();
  const status = (message, role = 'status') => {
    body.innerHTML = `<section class="agfocus-desktop-view agbrowser aglive"><div class="agbrowser-bar">${bar}<span class="agbrowser-actions">` +
      `${agliveReconnectButton()}</span></div>` +
      `<p class="${role === 'alert' ? 'ferr' : 'muted'}" role="${role}">${esc(message)}</p></section>`;
    body.querySelector('[data-live-reconnect]').onclick = () => { dispose(); agliveMount(agentId, body, {...options, tab: null}); };
    wire(body);
  };
  status('Loading browser…');
  let tabs, control = null;
  // `closed`: a tab the owner just closed, which Chrome may still list for a moment.
  try { const listing = coreData(await api(aglivePath(agentId))); tabs = listing.tabs?.filter?.(item => item.id !== closed); control = listing.control || null; } catch (error) {
    if (alive()) status(error.message || 'The browser could not be loaded.', 'alert');
    return;
  }
  if (!alive()) return;
  if (!Array.isArray(tabs) || !tabs.length) { status('This browser has no open page yet. It appears here when the agent opens one.'); return; }
  const watched = tabs.find(item => item.id === tab) || tabs[0];
  body.innerHTML = `<section class="agfocus-desktop-view agbrowser aglive"><div class="agbrowser-bar">${bar}` +
    `<span class="aglive-nav" role="group" aria-label="Page">${agliveIconButton('data-live-nav="back"', 'Back', AGLIVE_ICON.back)}` +
    `${agliveIconButton('data-live-nav="forward"', 'Forward', AGLIVE_ICON.forward)}${agliveIconButton('data-live-nav="reload"', 'Reload page', AGLIVE_ICON.reload)}</span>` +
    `<select class="aglive-tabs" data-live-tabs aria-label="Browser tab"></select>` +
    `<span class="agbrowser-actions"><button type="button" class="quiet aglive-take" data-live-control aria-pressed="false"></button>` +
    `${agliveIconButton('data-live-full aria-pressed="false"', 'Full screen', AGLIVE_ICON.full)}` +
    `${agliveIconButton('data-live-close-tab', 'Close this tab', AGLIVE_ICON.closeTab)}${agliveReconnectButton()}</span></div>` +
    `<p class="aglive-banner" data-live-banner role="status" hidden></p><p class="ferr aglive-error" data-live-error role="alert" hidden></p>` +
    `<div class="agbrowser-stage aglive-stage"><img class="aglive-screen" data-live-screen tabindex="0" alt="${esc(agliveTabLabel(watched))}" draggable="false"></div></section>`;
  const section = body.querySelector('.aglive'), screen = body.querySelector('[data-live-screen]'), picker = body.querySelector('[data-live-tabs]');
  const stage = body.querySelector('.aglive-stage'), banner = body.querySelector('[data-live-banner]'), failure = body.querySelector('[data-live-error]');
  const take = body.querySelector('[data-live-control]'), full = body.querySelector('[data-live-full]');
  const remount = next => { dispose(); agliveMount(agentId, body, {...options, tab: next}); };
  wire(body);
  const paintTabs = list => {
    picker.innerHTML = list.map(item => `<option value="${esc(item.id)}"${item.id === watched.id ? ' selected' : ''}>${esc(agliveTabOption(item))}</option>`).join('');
    const own = list.find(item => item.id === watched.id);
    picker.title = own ? agliveTabOption(own) : '';
  };
  paintTabs(tabs);
  picker.onchange = () => remount(picker.value);
  body.querySelector('[data-live-reconnect]').onclick = () => remount(watched.id);
  let closing = false;
  const fail = message => { failure.textContent = message || ''; failure.hidden = !message; };
  const paintControl = next => {
    control = next && next.owner_control === true ? next : null;
    const text = agliveControlText(control);
    banner.textContent = text || ''; banner.hidden = !text;
    section.classList.toggle('aglive-taken', !!control);
    take.textContent = control ? 'Hand back' : 'Take over';
    take.setAttribute('aria-pressed', String(!!control));
    take.title = control ? 'Give the browser back to the agents' : 'Take over the browser: agents can only look at pages until you hand it back';
  };
  paintControl(control);
  take.onclick = async () => {
    take.disabled = true; fail('');
    try { paintControl(coreData(await post(aglivePath(agentId, '/control'), control ? {action: 'hand_back'} : {action: 'take', tab: watched.id})).control); }
    catch (error) { fail(error.message || 'The browser could not be taken over.'); }
    finally { take.disabled = false; }
  };
  for (const button of body.querySelectorAll('[data-live-nav]')) button.onclick = async () => {
    fail('');
    try { await post(aglivePath(agentId, '/navigate'), {tab: watched.id, action: button.dataset.liveNav}); }
    catch (error) { fail(error.message || 'The page did not answer.'); }
    screen.focus({preventScroll: true});
  };
  body.querySelector('[data-live-close-tab]').onclick = async () => {
    fail('');
    if (!await agliveConfirm('Close this tab?', `“${agliveTabLabel(watched)}” closes in the browser itself. An agent working in it has to open it again.`, 'Close tab')) return;
    if (!alive()) return;
    // The stream reports the closed tab too, possibly before this answer: while closing, that is this view's own doing.
    closing = true;
    try { await post(aglivePath(agentId, '/close-tab'), {tab: watched.id}); }
    catch (error) { closing = false; if (alive()) fail(error.message || 'The tab could not be closed.'); return; }
    if (alive()) { dispose(); agliveMount(agentId, body, {...options, tab: null, closed: watched.id}); }       // another open tab, or the empty state
  };

  const size = {width: 0, height: 0};
  // The picture is drawn as large as the stage allows and the page's shape keeps (agliveFit).
  const fit = () => {
    const drawn = agliveFit({width: stage.clientWidth, height: stage.clientHeight}, size);
    if (drawn) { screen.style.width = drawn.width + 'px'; screen.style.height = drawn.height + 'px'; }
  };
  // Full screen: the view covers the dashboard's window. It is moved to the end of the page while it does, so no pane's own
  // scale or clipping applies to it, and put back where it was after. The page is resized to the new stage like any other.
  const setFull = on => {
    if (on === !!leaveFull) return;
    if (on) {
      // A view inside a pop-up (a browser Signoff's) goes just above the pop-up's own layer, still under a dialog stacked on it.
      const over = section.closest('.overlay');
      const layer = over ? (parseInt(getComputedStyle(over).zIndex, 10) || 0) + 1 : 0;
      const mark = document.createComment('live view');
      section.replaceWith(mark); document.body.append(section); section.classList.add('aglive-full');
      if (layer) section.style.zIndex = String(layer);
      document.body.classList.add('aglive-full-open');           // the agents menu button goes under the view (agent-focus.css)
      // Escape leaves full screen before a pop-up's own Escape (on document, capturing) can close the pop-up; an Escape typed
      // into the picture stays the page's, and one in a dialog opened over the view stays the dialog's.
      const onKey = event => {
        if (event.key !== 'Escape' || event.target === screen || event.defaultPrevented || event.target?.closest?.('.overlay')) return;
        event.preventDefault(); event.stopPropagation(); setFull(false);
      };
      window.addEventListener('keydown', onKey, true);
      leaveFull = () => {
        leaveFull = null; window.removeEventListener('keydown', onKey, true); section.classList.remove('aglive-full'); section.style.zIndex = '';
        document.body.classList.remove('aglive-full-open');
        if (mark.isConnected) mark.replaceWith(section); else section.remove();
        full.innerHTML = AGLIVE_ICON.full; full.setAttribute('aria-pressed', 'false'); full.setAttribute('aria-label', 'Full screen'); full.title = 'Full screen';
      };
      full.innerHTML = AGLIVE_ICON.exitFull; full.setAttribute('aria-pressed', 'true'); full.setAttribute('aria-label', 'Exit full screen'); full.title = 'Exit full screen (Esc)';
    } else leaveFull();
    fit();
  };
  full.onclick = () => setFull(!leaveFull);

  let view = null;
  sender = agliveSender((events, order) => post(aglivePath(agentId, '/input'), {view, events, order}));
  const push = event => { if (view && size.width) sender.push(event); };
  let width = agliveWidth(stage), newest = 0, pageSize = agliveStageSize(stage);
  source = new EventSource(evUrl(aglivePath(agentId, `/stream?tab=${encodeURIComponent(watched.id)}${width ? `&width=${width}` : ''}` +
    `${pageSize ? `&page=${pageSize[0]}x${pageSize[1]}` : ''}`)));
  const data = event => { try { return JSON.parse(event.data); } catch (_) { return null; } };
  // The server sends the next picture only when it knows this one arrived, so a slow connection gets fewer pictures, each of
  // them current, instead of all of them late. A report that fails is made up for by the next one (the server also stops waiting).
  const received = extra => { if (view) post(aglivePath(agentId, '/received'), {view, picture: newest, ...extra}).catch(() => {}); };
  source.addEventListener('open', event => { view = data(event)?.view || null; });
  source.addEventListener('frame', event => {
    const picture = data(event);
    if (!picture?.data || !alive()) { if (!alive()) dispose(); return; }
    const changed = picture.width !== size.width || picture.height !== size.height;
    size.width = picture.width; size.height = picture.height;
    // Laid out at the page's size, whatever size the picture was sent at; drawn fitted to the stage.
    if (picture.width > 0 && picture.height > 0 && screen.getAttribute('width') !== String(picture.width)) { screen.width = picture.width; screen.height = picture.height; }
    if (changed) fit();
    screen.src = 'data:image/jpeg;base64,' + picture.data;
    if (Number.isInteger(picture.n)) { newest = picture.n; received(); }
  });
  source.addEventListener('control', event => { if (alive()) paintControl(data(event)); });
  // The stage changed size (a pane dragged wider, the window resized, full screen): the picture is fitted again at once, and once
  // the size has settled the server is told the new picture width and the page's new size.
  if (typeof ResizeObserver === 'function') {
    resized = new ResizeObserver(() => {
      fit();
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (!alive() || !view) return;
        const next = agliveWidth(stage), nextPage = agliveStageSize(stage), extra = {};
        if (next && Math.abs(next - width) >= AGLIVE_RESIZE_PX) { width = next; extra.width = width; }
        if (nextPage && (!pageSize || Math.abs(nextPage[0] - pageSize[0]) >= AGLIVE_RESIZE_PX || Math.abs(nextPage[1] - pageSize[1]) >= AGLIVE_RESIZE_PX)) {
          pageSize = nextPage; extra.page = pageSize;
        }
        if (Object.keys(extra).length) received(extra);
      }, AGLIVE_RESIZE_MS);
    });
    resized.observe(stage);
  }
  // The server could not open the view (too many open, the browser stopped); it says why in plain words.
  source.addEventListener('refused', event => { if (alive()) { const message = data(event)?.message; dispose(); status(message || 'The live view could not be opened.', 'alert'); } });
  source.addEventListener('tabs', event => { const list = data(event); if (Array.isArray(list) && alive()) paintTabs(list); });
  source.addEventListener('closed', () => { if (alive() && !closing) { dispose(); status('This tab was closed. Reconnect to see the browser’s other pages.'); } });
  // EventSource would retry by itself and open a second view; one failure ends this view and offers Reconnect.
  source.onerror = () => { if (alive() && !closing) { dispose(); status('The live view stopped. Reconnect to continue.', 'alert'); } };

  const mouse = (event, action, extra = {}) => push({type: 'mouse', action, ...aglivePoint(event, screen.getBoundingClientRect(), size),
    buttons: event.buttons & 31, modifiers: agliveModifiers(event), ...extra});
  screen.addEventListener('pointermove', event => mouse(event, 'move'));
  const countClick = agliveClickCounter();
  let clicks = 1;
  screen.addEventListener('pointerdown', event => {
    if (event.button > 2) return;
    event.preventDefault(); screen.focus({preventScroll: true});
    clicks = countClick(event);
    try { screen.setPointerCapture(event.pointerId); } catch (_) { /* a synthetic pointer has nothing to capture */ }
    mouse(event, 'down', {button: AGLIVE_BUTTONS[event.button], clicks});
  });
  screen.addEventListener('pointerup', event => {
    if (event.button > 2) return;
    event.preventDefault();
    mouse(event, 'up', {button: AGLIVE_BUTTONS[event.button], clicks});
  });
  screen.addEventListener('contextmenu', event => event.preventDefault());
  screen.addEventListener('wheel', event => {
    if (!view || !size.width) return;      // nothing to forward yet: the dashboard scrolls as usual
    event.preventDefault();
    const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? 800 : 1;
    const bound = value => Math.min(Math.max(Math.round(value * scale), -10000), 10000);
    push({type: 'wheel', ...aglivePoint(event, screen.getBoundingClientRect(), size), dx: bound(event.deltaX), dy: bound(event.deltaY), modifiers: agliveModifiers(event)});
  }, {passive: false});
  // Paste keeps its default so the paste event below delivers the owner's clipboard text; a composing key is the
  // input method's, and its result arrives as text at compositionend.
  const pasteKey = event => (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'v';
  // Every key goes to the page, Tab included, so the keyboard would never get out of the picture: Escape pressed twice within
  // AGLIVE_LEAVE_MS leaves it (the first still reaches the page; the second is the owner's).
  let escapedAt = -Infinity;
  screen.addEventListener('keydown', event => {
    if (event.isComposing || pasteKey(event)) return;
    if (event.key === 'Escape' && !event.repeat) {
      const leave = event.timeStamp - escapedAt <= AGLIVE_LEAVE_MS;
      escapedAt = leave ? -Infinity : event.timeStamp;
      if (leave) { event.preventDefault(); screen.blur(); return; }
    }
    event.preventDefault();
    push(agliveKey(event, 'down'));
  });
  screen.addEventListener('keyup', event => {
    if (event.isComposing || pasteKey(event)) return;
    event.preventDefault();
    push(agliveKey(event, 'up'));
  });
  screen.addEventListener('paste', event => {
    event.preventDefault();
    const text = (event.clipboardData?.getData('text/plain') || '').slice(0, 10000);
    if (text) push({type: 'text', text});
  });
  screen.addEventListener('compositionend', event => { if (event.data) push({type: 'text', text: event.data.slice(0, 10000)}); });
}
