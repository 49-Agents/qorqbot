// What the screen says back: the result of something the owner just did, a copied text, and empty, loading or failed places.
// None of this is a pop-up card (js/core.js notify still shows only update cards and urgent notes). The rule for `say` is:
// only the result of the owner's own last action, never news. When the words can stand beside the control, put them there instead.

// An element with a class and a text, for the many places that build their own nodes.
function elt(tag, className = '', text = '') {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== '' && text != null) node.textContent = String(text);
  return node;
}

// ---- one quiet line at the bottom of a pane
// say('Could not dismiss the reminder.', {at: button, error: true, action: {label: 'Try again', run}})
// `at` is any element of the pane the owner is looking at; without it the line stands at the bottom of the page. One line at a
// time: a newer one replaces it. It goes after a few seconds, waits while pointed at or focused, and is read out by screen readers.
// Returns a function that takes the line away.
const SAY_MS = 5000, SAY_ERROR_MS = 9000;
const SAY_PANES = '[data-say-pane],.agpad,.global-agent-session,.agentchat,[role="dialog"]';
let _say = null;
function sayRegion(error) {
  const id = error ? 'say-alert' : 'say-status';
  let region = document.getElementById(id);
  if (!region) {
    region = elt('div', 'say-region'); region.id = id;
    region.setAttribute('role', error ? 'alert' : 'status');
    document.body.append(region);
  }
  return region;
}
function sayClear() { _say?.close(); }
function say(text, {at = null, error = false, action = null, ms = 0} = {}) {
  const words = String(text || '').trim();
  if (!words) return () => {};
  sayClear();
  const line = elt('div', 'say'); line.dataset.kind = error ? 'error' : 'info';
  line.append(elt('span', 'say-text', words));
  let timer = null, gone = false;
  const close = () => {
    if (gone) return;
    gone = true; clearTimeout(timer); window.removeEventListener('resize', place); line.remove();
    if (_say?.line === line) _say = null;
  };
  const wait = () => { clearTimeout(timer); timer = setTimeout(close, ms || (error ? SAY_ERROR_MS : SAY_MS)); };
  if (action && action.label && typeof action.run === 'function') {
    const button = elt('button', 'btn-line btn-sm', action.label); button.type = 'button';
    button.onclick = () => { close(); Promise.resolve().then(() => action.run()).catch(failure => say(failure?.message || 'That did not work.', {at, error: true})); };
    line.append(button);
  }
  const shut = elt('button', 'say-close', '×'); shut.type = 'button';
  shut.setAttribute('aria-label', 'Close message'); shut.onclick = close; line.append(shut);
  // The pane is found once, so a control that is redrawn or removed by the same action does not move the line.
  const pane = at?.closest?.(SAY_PANES) || null;
  function place() {
    const box = pane?.isConnected ? pane.getBoundingClientRect() : null;
    const left = box && box.width ? Math.max(0, box.left) : 0, right = box && box.width ? Math.min(innerWidth, box.right) : innerWidth;
    let bottom = box && box.height ? Math.max(0, innerHeight - box.bottom) : 0;
    line.style.maxWidth = `${Math.max(200, Math.min(560, right - left - 24))}px`;
    const middle = (left + right) / 2, half = line.offsetWidth / 2;
    // A message box at the bottom stays free to type in: the line stands above it.
    for (const composer of document.querySelectorAll('.gchat-composer')) {
      const area = composer.getBoundingClientRect();
      if (area.height && area.left < middle + half && area.right > middle - half && area.bottom > innerHeight - bottom - 80) bottom = Math.max(bottom, innerHeight - area.top - 8);
    }
    line.style.left = `${middle}px`; line.style.bottom = `${bottom + 16}px`;
  }
  line.addEventListener('mouseenter', () => clearTimeout(timer)); line.addEventListener('mouseleave', wait);
  line.addEventListener('focusin', () => clearTimeout(timer)); line.addEventListener('focusout', wait);
  line.addEventListener('keydown', event => { if (event.key === 'Escape') { event.stopPropagation(); close(); } });
  window.addEventListener('resize', place);
  _say = {line, close};
  sayRegion(error).append(line); place(); wait();
  return close;
}

// ---- copying, also over plain http, where the clipboard API is missing
async function copyText(text) {
  try { if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(text); return; } } catch (_) { /* the selection below */ }
  const active = document.activeElement, selection = window.getSelection();
  const ranges = selection ? Array.from({length: selection.rangeCount}, (_, i) => selection.getRangeAt(i).cloneRange()) : [];
  const input = document.createElement('textarea');
  input.value = text; input.readOnly = true;
  input.style.cssText = 'position:fixed;left:0;top:0;opacity:0;pointer-events:none';
  document.body.append(input);
  try {
    input.select();
    if (!document.execCommand('copy')) throw new Error('Copy failed');
  } finally {
    input.remove(); active?.focus({preventScroll: true});
    if (selection && ranges.length) { selection.removeAllRanges(); ranges.forEach(range => selection.addRange(range)); }
  }
}
// Copy, and let the pressed button itself say so for two seconds: a tick, and "Copied" as its name.
const COPIED_TICK = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3.5 8.5 3 3 6-7"/></svg>';
async function copyFrom(button, text) {
  try { await copyText(text); }
  catch (_) { say('Could not copy. Select the text and copy it yourself.', {at: button, error: true}); return false; }
  if (!button?.isConnected || button.dataset.copied) return true;
  const before = [...button.childNodes], label = button.getAttribute('aria-label'), words = button.textContent.trim();
  button.dataset.copied = 'true';
  const tick = elt('span', 'copied-tick'); tick.innerHTML = COPIED_TICK;
  button.replaceChildren(tick, ...(words ? [document.createTextNode('Copied')] : [])); button.setAttribute('aria-label', 'Copied');
  setTimeout(() => {
    delete button.dataset.copied;
    button.replaceChildren(...before);
    if (label === null) button.removeAttribute('aria-label'); else button.setAttribute('aria-label', label);
  }, 2000);
  return true;
}

// ---- an empty, loading or failed place
// stateBlock('empty', 'No tasks yet.', {label: 'New task', run}) | stateBlock('loading') | stateBlock('failed', 'Could not load tasks.', {run})
// 'failed' names its button "Try again" by itself. The node replaces the list it stands for.
function stateBlock(kind, text = '', action = null) {
  const block = elt('div', 'state-block'); block.dataset.kind = kind;
  if (kind === 'failed') block.setAttribute('role', 'alert');
  if (kind === 'loading') block.setAttribute('role', 'status');
  block.append(elt('p', '', text || (kind === 'loading' ? 'Loading…' : kind === 'failed' ? 'Could not load this.' : 'Nothing here yet.')));
  if (action && typeof action.run === 'function') {
    const button = elt('button', 'btn-line btn-sm', action.label || (kind === 'failed' ? 'Try again' : 'Open')); button.type = 'button';
    button.onclick = () => action.run(button); block.append(button);
  }
  return block;
}

// ---- unsent text, kept in this browser until it is sent
// const drafts = draftStore('qorqut.draft.chat.'); drafts.read(id); drafts.save(id, text); drafts.clear(id)
// A page without storage keeps it in memory only. Call `clear` on every path that sends or discards the text.
function draftStore(prefix) {
  const memory = new Map(), key = id => prefix + String(id || '');
  const save = (id, text) => {
    const name = key(id), value = String(text || '');
    if (value.trim()) memory.set(name, value); else memory.delete(name);
    try { if (value.trim()) localStorage.setItem(name, value); else localStorage.removeItem(name); } catch (_) { /* memory only */ }
  };
  return {
    read(id) {
      const name = key(id);
      if (memory.has(name)) return memory.get(name);
      try { return localStorage.getItem(name) || ''; } catch (_) { return ''; }
    },
    save, clear: id => save(id, ''),
  };
}
if (typeof module !== 'undefined') module.exports = {draftStore};
