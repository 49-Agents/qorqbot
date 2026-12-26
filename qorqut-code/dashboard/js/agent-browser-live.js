function aglivePath(agentId, tail = '') { return `/root/agents/${encodeURIComponent(agentId)}/browser-live${tail}`; }
const AGLIVE_SEND_MS = 40;

function agliveModifiers(event) {
  return (event.altKey ? 1 : 0) | (event.ctrlKey ? 2 : 0) | (event.metaKey ? 4 : 0) | (event.shiftKey ? 8 : 0);
}

// Windows reports AltGr as Ctrl+Alt: with AltGraph down the key types its character and is no shortcut.
function agliveKey(event, action) {
  const altGraph = !!event.getModifierState?.('AltGraph');
  const types = event.key.length === 1 && ((!event.ctrlKey && !event.metaKey) || altGraph);
  return {type: 'key', action, key: event.key.slice(0, 64), code: (event.code || '').slice(0, 64),
    text: action !== 'down' ? '' : event.key === 'Enter' ? '\r' : types ? event.key : '',
    keyCode: event.keyCode > 0 && event.keyCode < 256 ? event.keyCode : 0, modifiers: agliveModifiers(event) & (altGraph ? ~3 : -1)};
}

function agliveTyped(before, after) {
  const press = (key, code, text, keyCode) => ['down', 'up'].map(action => ({type: 'key', action, key, code, text: action === 'down' ? text : '', keyCode, modifiers: 0}));
  const type = text => {
    if (text === '\n') return press('Enter', 'Enter', '\r', 13);
    if (!/^[ -~]$/.test(text)) return [{type: 'text', text: text.slice(0, 10000)}];
    const code = /[a-z]/i.test(text) ? 'Key' + text.toUpperCase() : /\d/.test(text) ? 'Digit' + text : text === ' ' ? 'Space' : '';
    return press(text, code, text, code ? text.toUpperCase().charCodeAt(0) : 0);
  };
  const split = text => typeof Intl.Segmenter === 'function' ? [...new Intl.Segmenter().segment(text)].map(item => item.segment) : [...text];
  const old = split(before), now = split(after);
  let same = 0;
  while (same < old.length && same < now.length && old[same] === now[same]) same++;
  // One Backspace takes a whole emoji, any other character one code point at a time.
  const gone = old.slice(same).reduce((sum, part) => sum + (/\p{Extended_Pictographic}|\p{Regional_Indicator}/u.test(part) ? 1 : [...part].length), 0);
  return [...Array.from({length: gone}, () => press('Backspace', 'Backspace', '', 8)).flat(),
    ...now.slice(same).join('').split(/(\n)/).filter(Boolean).flatMap(type)];
}

// Pointer events carry no click count: returns 1, 2, 3 for quick presses of one button at one place, then starts over.
function agliveClickCounter() {
  let last = null;
  return event => {
    const {button, clientX: x, clientY: y, timeStamp: time} = event;
    const again = last && last.button === button && time - last.time <= 500 && Math.abs(x - last.x) <= 5 && Math.abs(y - last.y) <= 5;
    last = {button, time, x, y, count: again ? (last.count % 3) + 1 : 1};
    return last.count;
  };
}

function aglivePoint(event, rect, size) {
  const map = (offset, drawn, limit) => Math.round(Math.min(Math.max(offset * limit / drawn, 0), limit));
  return {x: map(event.clientX - rect.left, rect.width, size.width), y: map(event.clientY - rect.top, rect.height, size.height)};
}

// Ordered, unawaited sending, at most 4 batches on the way. Lone pointer moves wait until none is and collapse to the latest.
function agliveSender(send) {
  let queue = [], sending = 0, timer = 0, slow = false, stopped = false, order = 0;
  const move = event => event.type === 'mouse' && event.action === 'move';
  const plan = delay => { clearTimeout(timer); slow = delay > 0; timer = setTimeout(flush, delay); };
  function flush() {
    timer = 0;
    if (stopped || !queue.length || sending >= 4 || (sending && queue.every(move))) return;
    const events = queue.splice(0, 64), place = ++order;
    sending++;
    Promise.resolve().then(() => send(events, place)).catch(() => {}).then(() => { sending--; if (queue.length && !stopped && !timer) plan(0); });
    if (queue.length) plan(0);
  }
  return {
    push(event) {
      if (stopped) return;
      if (move(event) && queue.length && move(queue.at(-1))) queue[queue.length - 1] = event;
      else queue.push(event);
      if (!move(event)) { if (!timer || slow) plan(0); }
      else if (!timer) plan(queue.every(move) ? AGLIVE_SEND_MS : 0);
    },
    stop() { stopped = true; clearTimeout(timer); queue = []; },
  };
}

async function agliveMount(agentId, body, options) {
  const {current, onDispose, tab = null, bar = '', wire = () => {}, expand = null, again = false} = options;
  let source = null, sender = null, disposed = false, resized = null, resizeTimer = 0, againTimer = 0;
  const ended = new AbortController(), waiting = new AbortController();
  const stop = () => { ended.abort(); source?.close(); source = null; sender?.stop(); sender = null; resized?.disconnect(); resized = null; clearTimeout(resizeTimer); };
  const dispose = () => { disposed = true; stop(); waiting.abort(); clearTimeout(againTimer); };
  onDispose(dispose);
  const alive = () => !disposed && current();
  const remount = (next, byItself = false) => { dispose(); agliveMount(agentId, body, {...options, tab: next, again: byItself}); };
  const shell = `<section class="agfocus-desktop-view agbrowser aglive"><div class="agbrowser-bar">${bar}`;
  const status = (message, role = 'status', busy = false) => {
    body.innerHTML = `${shell}</div><p class="aglive-status ${role === 'alert' ? 'ferr' : 'muted'}" role="${role}"><span>${esc(message)}</span>${busy ? '' : '<button type="button" class="btn-line btn-sm" data-live-reconnect>Reconnect</button>'}</p></section>`;
    if (!busy) body.querySelector('[data-live-reconnect]').onclick = () => remount(null);
    wire(body);
  };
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
  if (!Array.isArray(tabs) || !tabs.length) return status('This browser has no open page yet. It appears here when the agent opens one.');
  const watched = tabs.find(item => item.id === tab) || tabs[0];
  const tabLabel = item => {
    let host = '';
    try { host = new URL(item.url).host; } catch (_) {}
    return (item.title || host || item.url || 'New tab').slice(0, 80);
  };
  const tool = (kind, text, paths) => `<button type="button" class="quiet agbrowser-${kind}" data-live-${kind} aria-label="${text}" title="${text}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg></button>`;
  body.innerHTML = `${shell}<select class="aglive-tabs" data-live-tabs aria-label="Browser tab"></select><span class="agbrowser-actions"><span class="aglive-leave" aria-hidden="true">Press Esc twice to leave</span>${
    tool('keyboard', 'Keyboard', '<rect x="2.5" y="5.5" width="19" height="13" rx="2"/><path d="M6.5 9.5h.01M10.2 9.5h.01M13.8 9.5h.01M17.5 9.5h.01M6.5 12.5h.01M10.2 12.5h.01M13.8 12.5h.01M17.5 12.5h.01M8.5 15.5h7"/>')}${
    typeof expand === 'function' ? tool('expand', 'View full screen', '<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>') : ''
  }<button type="button" class="quiet agbrowser-reconnect" data-live-reconnect aria-label="Reconnect">${typeof AGBROWSER_ICON_RECONNECT === 'string' ? AGBROWSER_ICON_RECONNECT : 'Reconnect'}</button></span></div>
    <div class="agbrowser-stage aglive-stage"><img class="aglive-screen" data-live-screen tabindex="0" alt="" aria-label="${esc(tabLabel(watched))}" aria-description="Press Escape twice to leave" draggable="false"><textarea class="aglive-typer" data-live-typer tabindex="-1" aria-label="Type into the page" autocapitalize="off" autocorrect="off" autocomplete="off" spellcheck="false"></textarea><p class="aglive-first" role="status" data-live-first>Waiting for the first picture…</p></div></section>`;
  const part = name => body.querySelector(`[data-live-${name}]`);
  const screen = part('screen'), picker = part('tabs'), typer = part('typer'), stage = body.querySelector('.aglive-stage');
  // A phone keyboard needs a field with text to delete, in short lines since a held Backspace takes whole words.
  const pad = '_\n'.repeat(100);
  let typed = '';
  const freshTyper = () => { typed = typer.value = pad; typer.setSelectionRange(typed.length, typed.length); };
  wire(body);
  const paintTabs = list => {
    picker.innerHTML = list.map(item => `<option value="${esc(item.id)}"${item.id === watched.id ? ' selected' : ''}>${esc(tabLabel(item))}</option>`).join('');
    picker.hidden = list.length < 2;
  };
  paintTabs(tabs);
  picker.onchange = () => remount(picker.value);
  part('reconnect').onclick = () => remount(watched.id);
  const expander = part('expand');
  if (expander) expander.onclick = () => expand(watched.id);

  const size = {width: 0, height: 0};
  let view = null, shownAt = 0, newest = 0;
  const wanted = () => {
    const pixels = Math.round((stage?.clientWidth || 0) * (window.devicePixelRatio || 1));
    return pixels && Math.min(Math.max(pixels, 200), 8192);
  };
  sender = agliveSender((events, order) => post(aglivePath(agentId, '/input'), {view, events, order}));
  const push = event => { if (view && size.width) sender.push(event); };
  let width = wanted();
  source = new EventSource(evUrl(aglivePath(agentId, `/stream?tab=${encodeURIComponent(watched.id)}${width ? `&width=${width}` : ''}`)));
  const data = event => { try { return JSON.parse(event.data); } catch (_) { return null; } };
  const received = extra => { if (view) post(aglivePath(agentId, '/received'), {view, picture: newest, ...extra}).catch(() => {}); };
  source.addEventListener('open', event => { view = data(event)?.view || null; });
  source.addEventListener('frame', event => {
    const picture = data(event);
    if (!picture?.data || !alive()) return;
    size.width = picture.width;
    size.height = picture.height;
    if (picture.width > 0 && picture.height > 0) {
      if (screen.getAttribute('width') !== String(picture.width)) { screen.width = picture.width; screen.height = picture.height; }
      const shape = String(picture.width / picture.height); // signoffs.css holds a card's picture to this ratio
      if (stage.dataset.shape !== shape) { stage.dataset.shape = shape; stage.style.setProperty('--aglive-ratio', shape); }
    }
    screen.src = 'data:image/jpeg;base64,' + picture.data;
    if (!shownAt) { shownAt = Date.now(); part('first')?.remove(); }
    if (Number.isInteger(picture.n)) { newest = picture.n; received(); }
  });
  if (typeof ResizeObserver === 'function') {
    resized = new ResizeObserver(() => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        const next = wanted();
        if (!alive() || !view || !next || Math.abs(next - width) < 16) return;
        width = next;
        received({width});
      }, 300);
    });
    resized.observe(stage);
  }
  source.addEventListener('refused', event => {
    if (!alive()) return;
    const message = data(event)?.message;
    stop();
    status(message || 'The live view could not be opened.', 'alert');
  });
  source.addEventListener('tabs', event => { const list = data(event); if (Array.isArray(list) && alive()) paintTabs(list); });
  source.addEventListener('closed', () => { if (alive()) { stop(); status('This tab was closed. Reconnect to see the browser’s other pages.'); } });
  // EventSource's own retry would open a second view. Reopen once, and again only after a view that stayed up 10 s.
  source.onerror = () => {
    if (!alive()) return;
    stop();
    if (again && !(shownAt && Date.now() - shownAt >= 10000)) {
      status('The live view stopped.', 'alert');
      tryOnReturn(watched.id);
      return;
    }
    status('Connection lost. Reconnecting…', 'status', true);
    againTimer = setTimeout(() => { if (alive()) remount(watched.id, true); }, 1000);
  };

  const point = event => aglivePoint(event, screen.getBoundingClientRect(), size);
  const mouse = (event, action, extra) => push({type: 'mouse', action, ...point(event), buttons: event.buttons & 31, modifiers: agliveModifiers(event), ...extra});
  const countClick = agliveClickCounter();
  let clicks = 1;
  const button = (event, action) => mouse(event, action, {button: ['left', 'middle', 'right'][event.button], clicks});
  const on = (type, listener, how) => screen.addEventListener(type, listener, how);
  on('pointermove', event => mouse(event, 'move'));
  on('pointerdown', event => {
    if (event.button > 2) return;
    event.preventDefault();
    const box = stage.getBoundingClientRect();
    typer.style.left = `${(event.clientX - box.left) / box.width * 100}%`;
    typer.style.top = `${(event.clientY - box.top) / box.height * 100}%`;
    if (document.activeElement === typer) freshTyper(); else screen.focus({preventScroll: true});
    clicks = countClick(event);
    try { screen.setPointerCapture(event.pointerId); } catch (_) {}
    button(event, 'down');
  });
  on('pointerup', event => { if (event.button > 2) return; event.preventDefault(); button(event, 'up'); });
  on('contextmenu', event => event.preventDefault());
  on('wheel', event => {
    if (!view || !size.width) return;
    event.preventDefault();
    const scale = event.deltaMode === 1 ? 40 : event.deltaMode === 2 ? 800 : 1;
    const bound = value => Math.min(Math.max(Math.round(value * scale), -10000), 10000);
    push({type: 'wheel', ...point(event), dx: bound(event.deltaX), dy: bound(event.deltaY), modifiers: agliveModifiers(event)});
  }, {passive: false});
  const pasteKey = event => (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'v';
  let escapedAt = -Infinity;
  const keyDown = event => {
    if (event.key === 'Escape' && !event.repeat) {
      const leave = event.timeStamp - escapedAt <= 600;
      escapedAt = leave ? -Infinity : event.timeStamp;
      if (leave) { event.preventDefault(); event.currentTarget.blur(); return; }
    }
    event.preventDefault();
    push(agliveKey(event, 'down'));
  };
  const keyUp = event => { event.preventDefault(); push(agliveKey(event, 'up')); };
  const pushText = text => { if (text) push({type: 'text', text: text.slice(0, 10000)}); };
  on('keydown', event => { if (!event.isComposing && !pasteKey(event)) keyDown(event); });
  on('keyup', event => { if (!event.isComposing && !pasteKey(event)) keyUp(event); });
  on('paste', event => { event.preventDefault(); pushText(event.clipboardData?.getData('text/plain')); });
  on('compositionend', event => pushText(event.data));

  part('keyboard').onclick = () => { typer.blur(); typer.focus(); };
  let composing = false;
  const typedNow = () => {
    for (const event of agliveTyped(typed, typer.value)) push(event);
    typed = typer.value;
    if (!composing && (typed.length < pad.length / 2 || typed.length > pad.length + 500)) freshTyper();
  };
  typer.addEventListener('focus', freshTyper);
  typer.addEventListener('compositionstart', () => { composing = true; });
  typer.addEventListener('input', typedNow);
  typer.addEventListener('compositionend', () => { composing = false; typedNow(); });
  document.addEventListener('selectionchange', () => {
    const end = typer.value.length;
    if (document.activeElement === typer && !composing && typer.selectionStart !== end) typer.setSelectionRange(end, end);
  }, {signal: ended.signal});
  const held = new Set();
  typer.addEventListener('keydown', event => {
    event.stopPropagation();
    const shortcut = (event.ctrlKey || event.metaKey) && !event.getModifierState?.('AltGraph');
    if (event.isComposing || event.keyCode === 229 || pasteKey(event) || ['Unidentified', 'Dead', ''].includes(event.key)) return;
    if (!shortcut && (event.key.length === 1 || event.key === 'Backspace')) return;
    held.add(event.key);
    keyDown(event);
  });
  typer.addEventListener('keyup', event => { if (held.delete(event.key)) keyUp(event); });
}
