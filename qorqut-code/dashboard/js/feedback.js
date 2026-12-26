function elt(tag, className = '', text = '') {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== '' && text != null) node.textContent = String(text);
  return node;
}

let _say = null;
function sayClear() { _say?.close(); }
// One line at a time; returns a function that takes it away. `at` is any element of the pane it belongs to.
function say(text, {at = null, error = false, action = null, ms = 0} = {}) {
  const words = String(text || '').trim();
  if (!words) return () => {};
  sayClear();
  // found once: the action may redraw or remove `at`
  const pane = at?.closest?.('[data-say-pane],.agpad,.global-agent-session,.agentchat,[role="dialog"]');
  const line = elt('div', 'say'), id = error ? 'say-alert' : 'say-status';
  let timer;
  const hold = () => clearTimeout(timer);
  const resume = () => { hold(); timer = setTimeout(close, ms || (error ? 9000 : 5000)); };
  const place = () => {
    const box = pane?.isConnected ? pane.getBoundingClientRect() : {};
    const start = box.width ? Math.max(0, box.left) : 0, end = box.width ? Math.min(innerWidth, box.right) : innerWidth;
    line.style.maxWidth = `${Math.max(200, Math.min(560, end - start - 24))}px`;
    const centre = (start + end) / 2, reach = line.offsetWidth / 2;
    let lift = box.height ? Math.max(0, innerHeight - box.bottom) : 0;
    // stand above a message box that the line would cover
    for (const composer of document.querySelectorAll('.gchat-composer')) {
      const {height, left, right, top, bottom} = composer.getBoundingClientRect();
      if (height && left < centre + reach && right > centre - reach && bottom > innerHeight - lift - 80) lift = Math.max(lift, innerHeight - top - 8);
    }
    line.style.left = `${centre}px`;
    line.style.bottom = `${lift + 16}px`;
  };
  const close = () => {
    if (_say?.close !== close) return;
    _say = null;
    hold();
    window.removeEventListener('resize', place);
    line.remove();
  };
  const press = (className, label, onclick) => {
    const button = elt('button', className, label);
    button.type = 'button';
    button.onclick = onclick;
    line.append(button);
    return button;
  };
  line.dataset.kind = error ? 'error' : 'info';
  line.append(elt('span', 'say-text', words));
  if (action?.label && typeof action.run === 'function') press('btn-line btn-sm', action.label, () => {
    close();
    Promise.resolve().then(() => action.run()).catch(failure => say(failure?.message || 'That did not work.', {at, error: true}));
  });
  press('say-close', '×', close).setAttribute('aria-label', 'Close message');
  for (const [type, listener] of [['mouseenter', hold], ['mouseleave', resume], ['focusin', hold], ['focusout', resume]]) line.addEventListener(type, listener);
  line.addEventListener('keydown', event => { if (event.key === 'Escape') { event.stopPropagation(); close(); } });
  window.addEventListener('resize', place);
  _say = {line, close};
  let region = document.getElementById(id);
  if (!region) {
    region = elt('div', 'say-region');
    region.id = id;
    region.setAttribute('role', error ? 'alert' : 'status');
    document.body.append(region);
  }
  region.append(line);
  place();
  resume();
  return close;
}

// Falls back to a hidden textarea where the clipboard API is missing (plain http); throws when nothing copied.
async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) return void await navigator.clipboard.writeText(text);
  } catch {}
  const focused = document.activeElement, picked = window.getSelection();
  const ranges = Array.from({length: picked?.rangeCount || 0}, (_, index) => picked.getRangeAt(index).cloneRange());
  const area = elt('textarea');
  area.value = text;
  area.readOnly = true;
  area.style.cssText = 'position:fixed;left:0;top:0;opacity:0;pointer-events:none';
  document.body.append(area);
  try {
    area.select();
    if (!document.execCommand('copy')) throw new Error('Copy failed');
  } finally {
    area.remove();
    focused?.focus({preventScroll: true});
    if (ranges.length) picked.removeAllRanges();
    for (const range of ranges) picked.addRange(range);
  }
}

async function copyFrom(button, text) {
  try { await copyText(text); } catch {
    say('Could not copy. Select the text and copy it yourself.', {at: button, error: true});
    return false;
  }
  if (!button?.isConnected || button.dataset.copied) return true;
  const content = [...button.childNodes], name = button.getAttribute('aria-label'), worded = button.textContent.trim();
  const tick = elt('span', 'copied-tick');
  tick.innerHTML = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3.5 8.5 3 3 6-7"/></svg>';
  button.dataset.copied = 'true';
  button.replaceChildren(tick, ...(worded ? [document.createTextNode('Copied')] : []));
  button.setAttribute('aria-label', 'Copied');
  setTimeout(() => {
    delete button.dataset.copied;
    button.replaceChildren(...content);
    if (name === null) button.removeAttribute('aria-label');
    else button.setAttribute('aria-label', name);
  }, 2000);
  return true;
}

// kind: 'empty', 'loading' or 'failed'; action: {label, run(button)}
function stateBlock(kind, text = '', action = null) {
  const block = elt('div', 'state-block'), failed = kind === 'failed', loading = kind === 'loading';
  block.dataset.kind = kind;
  if (failed || loading) block.setAttribute('role', failed ? 'alert' : 'status');
  block.append(elt('p', '', text || (loading ? 'Loading…' : failed ? 'Could not load this.' : 'Nothing here yet.')));
  if (typeof action?.run === 'function') {
    const button = elt('button', 'btn-line btn-sm', action.label || (failed ? 'Try again' : 'Open'));
    button.type = 'button';
    button.onclick = () => action.run(button);
    block.append(button);
  }
  return block;
}

// Unsent text by id; blank text removes the entry. Memory covers a missing or failing localStorage.
function draftStore(prefix) {
  const memory = new Map(), keyOf = id => prefix + String(id || '');
  const save = (id, text) => {
    const key = keyOf(id), value = String(text || ''), keep = !!value.trim();
    if (keep) memory.set(key, value);
    else memory.delete(key);
    try {
      if (keep) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
    } catch {}
  };
  const read = id => {
    const key = keyOf(id);
    if (memory.has(key)) return memory.get(key);
    try { return localStorage.getItem(key) || ''; } catch { return ''; }
  };
  return {read, save, clear: id => save(id, '')};
}
if (typeof module !== 'undefined') module.exports = {draftStore};
