// The owner's live view of an agent's built-in browser: the page as a stream of pictures, with the owner's
// pointer and keys sent back to it. The agent is not paused; both can use the page at the same time.
// Server: qorqut/browser/live.py, routes under /api/root/agents/<id>/browser-live.
function aglivePath(agentId, tail = '') { return `/root/agents/${encodeURIComponent(agentId)}/browser-live${tail}`; }

const AGLIVE_BUTTONS = ['left', 'middle', 'right'];
const AGLIVE_SEND_MS = 40;
const AGLIVE_LEAVE_MS = 600;
// A view that broke off is opened again by itself after the first of these, once. One that then stays up for the second may do so again.
const AGLIVE_AGAIN_MS = 1000, AGLIVE_STEADY_MS = 10000;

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

// A phone opens its keyboard only for a text field, which the picture is not. The Keyboard button (touch screens only) focuses a field
// nobody sees, and what the keyboard does to that field's text is repeated on the page: a phone keyboard mostly names no keys, it
// composes, corrects and replaces words. The field always starts with some text of its own, so Backspace has something to take away;
// it is in short lines, because a held Backspace goes on to take whole words.
const AGLIVE_PAD = '_\n'.repeat(100), AGLIVE_TYPED_MAX = 500;
function agliveKeyPress(key, code, text, keyCode) {
  return ['down', 'up'].map(action => ({type: 'key', action, key, code, text: action === 'down' ? text : '', keyCode, modifiers: 0}));
}
function agliveTypedText(text) {
  if (text === '\n') return agliveKeyPress('Enter', 'Enter', '\r', 13);
  if (!/^[ -~]$/.test(text)) return [{type: 'text', text: text.slice(0, 10000)}];
  const code = /[a-z]/i.test(text) ? 'Key' + text.toUpperCase() : /\d/.test(text) ? 'Digit' + text : text === ' ' ? 'Space' : '';
  return agliveKeyPress(text, code, text, code ? text.toUpperCase().charCodeAt(0) : 0);
}
// What to send the page when the field's text went from `before` to `after`: Backspace for what is gone from its end, then what is new.
// One Backspace takes a whole emoji, and any other character one code point at a time.
function agliveTyped(before, after) {
  const parts = text => typeof Intl.Segmenter === 'function' ? [...new Intl.Segmenter().segment(text)].map(item => item.segment) : [...text];
  const old = parts(before), now = parts(after);
  let same = 0;
  while (same < old.length && same < now.length && old[same] === now[same]) same++;
  const gone = old.slice(same).reduce((count, part) => count + (/\p{Extended_Pictographic}|\p{Regional_Indicator}/u.test(part) ? 1 : [...part].length), 0);
  return [...Array.from({length: gone}, () => agliveKeyPress('Backspace', 'Backspace', '', 8)).flat(),
    ...now.slice(same).join('').split(/(\n)/).filter(Boolean).flatMap(agliveTypedText)];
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

// Mounts the view in `body`. `current()` says whether this mount is still the one on screen; `onDispose(fn)`
// registers its teardown; `bar` is the caller's own controls, wired by `wire(host)`; `expand()`, when given, adds a button at the bar's
// right end that the caller answers (a full-screen view). `again` marks a view opened by itself after one broke off.
// Returns nothing: every state, including failure, is drawn in `body`.
const AGLIVE_ICON_EXPAND = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>';
const AGLIVE_ICON_KEYBOARD = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="5.5" width="19" height="13" rx="2"/><path d="M6.5 9.5h.01M10.2 9.5h.01M13.8 9.5h.01M17.5 9.5h.01M6.5 12.5h.01M10.2 12.5h.01M13.8 12.5h.01M17.5 12.5h.01M8.5 15.5h7"/></svg>';
async function agliveMount(agentId, body, options) {
  const {current, onDispose, tab = null, bar = '', wire = () => {}, expand = null, again = false} = options;
  let source = null, sender = null, disposed = false, resized = null, resizeTimer = 0, againTimer = 0;
  const ended = new AbortController(), waiting = new AbortController();
  // Closes the open view: the server allows only a few at once, so this comes before another one is opened.
  const stop = () => { ended.abort(); source?.close(); source = null; sender?.stop(); sender = null; resized?.disconnect(); resized = null; clearTimeout(resizeTimer); };
  const dispose = () => { disposed = true; stop(); waiting.abort(); clearTimeout(againTimer); };
  onDispose(dispose);
  const alive = () => !disposed && current();
  const remount = (next, byItself = false) => { dispose(); agliveMount(agentId, body, {...options, tab: next, again: byItself}); };
  // One line in place of the picture, with Reconnect beside it unless something is on its way already.
  const status = (message, role = 'status', busy = false) => {
    body.innerHTML = `<section class="agfocus-desktop-view agbrowser aglive"><div class="agbrowser-bar">${bar}</div>` +
      `<p class="aglive-status ${role === 'alert' ? 'ferr' : 'muted'}" role="${role}"><span>${esc(message)}</span>${busy ? '' : '<button type="button" class="btn-line btn-sm" data-live-reconnect>Reconnect</button>'}</p></section>`;
    if (!busy) body.querySelector('[data-live-reconnect]').onclick = () => remount(null);
    wire(body);
  };
  // Tries again when the owner comes back to this tab or the network does.
  const tryOnReturn = next => {
    const back = () => { if (!document.hidden && alive()) remount(next, true); };
    document.addEventListener('visibilitychange', back, {signal: waiting.signal});
    window.addEventListener('online', back, {signal: waiting.signal});
  };
  status(again ? 'Connection lost. Reconnecting…' : 'Loading browser…', 'status', true);
  let tabs;
  try { tabs = coreData(await api(aglivePath(agentId))).tabs; } catch (error) {
    if (!alive()) return;
    status(error.message || 'The browser could not be loaded.', 'alert');
    if (again || navigator.onLine === false) tryOnReturn(tab);
    return;
  }
  if (!alive()) return;
  if (!Array.isArray(tabs) || !tabs.length) { status('This browser has no open page yet. It appears here when the agent opens one.'); return; }
  const watched = tabs.find(item => item.id === tab) || tabs[0];
  body.innerHTML = `<section class="agfocus-desktop-view agbrowser aglive"><div class="agbrowser-bar">${bar}` +
    `<select class="aglive-tabs" data-live-tabs aria-label="Browser tab"></select>` +
    `<span class="agbrowser-actions"><span class="aglive-leave" aria-hidden="true">Press Esc twice to leave</span><button type="button" class="quiet agbrowser-keyboard" data-live-keyboard aria-label="Keyboard" title="Keyboard">${AGLIVE_ICON_KEYBOARD}</button>${typeof expand === 'function' ? `<button type="button" class="quiet agbrowser-expand" data-live-expand aria-label="View full screen" title="View full screen">${AGLIVE_ICON_EXPAND}</button>` : ''}` +
    `<button type="button" class="quiet agbrowser-reconnect" data-live-reconnect aria-label="Reconnect">${typeof AGBROWSER_ICON_RECONNECT === 'string' ? AGBROWSER_ICON_RECONNECT : 'Reconnect'}</button></span></div>` +
    `<div class="agbrowser-stage aglive-stage"><img class="aglive-screen" data-live-screen tabindex="0" alt="" aria-label="${esc(agliveTabLabel(watched))}" aria-description="Press Escape twice to leave" draggable="false">` +
    `<textarea class="aglive-typer" data-live-typer tabindex="-1" aria-label="Type into the page" autocapitalize="off" autocorrect="off" autocomplete="off" spellcheck="false"></textarea><p class="aglive-first" role="status" data-live-first>Waiting for the first picture…</p></div></section>`;
  const screen = body.querySelector('[data-live-screen]'), picker = body.querySelector('[data-live-tabs]'), stage = body.querySelector('.aglive-stage'), typer = body.querySelector('[data-live-typer]');
  let typed = '';
  const freshTyper = () => { typed = typer.value = AGLIVE_PAD; typer.setSelectionRange(typed.length, typed.length); };
  wire(body);
  const paintTabs = list => {
    picker.innerHTML = list.map(item => `<option value="${esc(item.id)}"${item.id === watched.id ? ' selected' : ''}>${esc(agliveTabLabel(item))}</option>`).join('');
    picker.hidden = list.length < 2;
  };
  paintTabs(tabs);
  picker.onchange = () => remount(picker.value);
  body.querySelector('[data-live-reconnect]').onclick = () => remount(watched.id);
  const expander = body.querySelector('[data-live-expand]');
  if (expander) expander.onclick = () => expand(watched.id);

  const size = {width: 0, height: 0};
  let view = null, shownAt = 0;
  sender = agliveSender((events, order) => post(aglivePath(agentId, '/input'), {view, events, order}));
  const push = event => { if (view && size.width) sender.push(event); };
  let width = agliveWidth(stage), newest = 0;
  source = new EventSource(evUrl(aglivePath(agentId, `/stream?tab=${encodeURIComponent(watched.id)}${width ? `&width=${width}` : ''}`)));
  const data = event => { try { return JSON.parse(event.data); } catch (_) { return null; } };
  // The server sends the next picture only when it knows this one arrived, so a slow connection gets fewer pictures, each of
  // them current, instead of all of them late. A report that fails is made up for by the next one (the server also stops waiting).
  const received = extra => { if (view) post(aglivePath(agentId, '/received'), {view, picture: newest, ...extra}).catch(() => {}); };
  source.addEventListener('open', event => { view = data(event)?.view || null; });
  source.addEventListener('frame', event => {
    const picture = data(event);
    if (!picture?.data || !alive()) return;
    size.width = picture.width; size.height = picture.height;
    // Laid out at the page's size, whatever size the picture was sent at (the stylesheet still fits it to the stage).
    if (picture.width > 0 && picture.height > 0 && screen.getAttribute('width') !== String(picture.width)) { screen.width = picture.width; screen.height = picture.height; }
    // The page's shape, width over height, for a host that holds the picture to a height (a Signoff's card does, in signoffs.css).
    if (picture.width > 0 && picture.height > 0) { const shape = String(picture.width / picture.height); if (stage.dataset.shape !== shape) { stage.dataset.shape = shape; stage.style.setProperty('--aglive-ratio', shape); } }
    screen.src = 'data:image/jpeg;base64,' + picture.data;
    if (!shownAt) { shownAt = Date.now(); body.querySelector('[data-live-first]')?.remove(); }
    if (Number.isInteger(picture.n)) { newest = picture.n; received(); }
  });
  // The stage changed size (a pane dragged wider, the window resized): once it has settled, the server is told the new width.
  if (typeof ResizeObserver === 'function') {
    resized = new ResizeObserver(() => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        const next = agliveWidth(stage);
        if (!alive() || !view || !next || Math.abs(next - width) < AGLIVE_RESIZE_PX) return;
        width = next;
        received({width});
      }, AGLIVE_RESIZE_MS);
    });
    resized.observe(stage);
  }
  // The server could not open the view (too many open, the browser stopped); it says why in plain words.
  source.addEventListener('refused', event => { if (alive()) { const message = data(event)?.message; stop(); status(message || 'The live view could not be opened.', 'alert'); } });
  source.addEventListener('tabs', event => { const list = data(event); if (Array.isArray(list) && alive()) paintTabs(list); });
  source.addEventListener('closed', () => { if (alive()) { stop(); status('This tab was closed. Reconnect to see the browser’s other pages.'); } });
  // EventSource would retry by itself and open a second view, so a failure always closes this one first. It is then opened again
  // once; if that breaks off too, the owner's Reconnect, or their return to this tab or the network's, opens the next.
  source.onerror = () => {
    if (!alive()) return;
    stop();
    if (again && !(shownAt && Date.now() - shownAt >= AGLIVE_STEADY_MS)) {
      status('The live view stopped.', 'alert');
      tryOnReturn(watched.id);
      return;
    }
    status('Connection lost. Reconnecting…', 'status', true);
    againTimer = setTimeout(() => { if (alive()) remount(watched.id, true); }, AGLIVE_AGAIN_MS);
  };

  const mouse = (event, action, extra = {}) => push({type: 'mouse', action, ...aglivePoint(event, screen.getBoundingClientRect(), size),
    buttons: event.buttons & 31, modifiers: agliveModifiers(event), ...extra});
  screen.addEventListener('pointermove', event => mouse(event, 'move'));
  const countClick = agliveClickCounter();
  let clicks = 1;
  screen.addEventListener('pointerdown', event => {
    if (event.button > 2) return;
    event.preventDefault();
    // The field sits where the owner last tapped, so the phone keeps that part of the picture above its keyboard. An open keyboard
    // stays open, and starts afresh: what was typed before belongs to another place on the page.
    const at = stage.getBoundingClientRect();
    typer.style.left = `${(event.clientX - at.left) / at.width * 100}%`; typer.style.top = `${(event.clientY - at.top) / at.height * 100}%`;
    if (document.activeElement === typer) freshTyper(); else screen.focus({preventScroll: true});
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
  const keyDown = event => {
    if (event.key === 'Escape' && !event.repeat) {
      const leave = event.timeStamp - escapedAt <= AGLIVE_LEAVE_MS;
      escapedAt = leave ? -Infinity : event.timeStamp;
      if (leave) { event.preventDefault(); event.currentTarget.blur(); return; }
    }
    event.preventDefault();
    push(agliveKey(event, 'down'));
  };
  screen.addEventListener('keydown', event => { if (!event.isComposing && !pasteKey(event)) keyDown(event); });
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

  // The phone's keyboard. Leaving the field first makes a phone that hid its keyboard by itself show it again.
  body.querySelector('[data-live-keyboard]').onclick = () => { typer.blur(); typer.focus(); };
  typer.addEventListener('focus', freshTyper);
  let composing = false;
  typer.addEventListener('compositionstart', () => { composing = true; });
  const typedNow = () => {
    for (const event of agliveTyped(typed, typer.value)) push(event);
    typed = typer.value;
    if (!composing && (typed.length < AGLIVE_PAD.length / 2 || typed.length > AGLIVE_PAD.length + AGLIVE_TYPED_MAX)) freshTyper();
  };
  typer.addEventListener('input', typedNow);
  typer.addEventListener('compositionend', () => { composing = false; typedNow(); });
  // The page's own caret is the one that counts, so the field's stays at its end.
  document.addEventListener('selectionchange', () => {
    if (document.activeElement === typer && !composing && typer.selectionStart !== typer.value.length) typer.setSelectionRange(typer.value.length, typer.value.length);
  }, {signal: ended.signal});
  // Characters and Backspace show in the field's text; the other keys a keyboard does name (Enter, Tab, arrows, shortcuts) go to the
  // page as they do from the picture.
  const held = new Set();
  typer.addEventListener('keydown', event => {
    event.stopPropagation();
    const shortcut = (event.ctrlKey || event.metaKey) && !event.getModifierState?.('AltGraph');
    if (event.isComposing || event.keyCode === 229 || pasteKey(event) || ['Unidentified', 'Dead', ''].includes(event.key)) return;
    if (!shortcut && (event.key.length === 1 || event.key === 'Backspace')) return;
    held.add(event.key); keyDown(event);
  });
  typer.addEventListener('keyup', event => { if (held.delete(event.key)) { event.preventDefault(); push(agliveKey(event, 'up')); } });
}
