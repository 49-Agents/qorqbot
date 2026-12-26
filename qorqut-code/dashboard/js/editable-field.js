'use strict';
// Click-to-edit fields (css/editable-field.css): readonly and auto-height at rest, with a Save / Discard pair while
// the value differs from the saved one. `live` fields (create forms) stay editable and own no buttons.
function efGrow(el) {
  if (el.tagName !== 'TEXTAREA') return;
  el.style.height = 'auto';
  const {scrollHeight} = el;
  if (!scrollHeight) return; // not laid out
  const style = getComputedStyle(el), border = side => parseFloat(style[`border${side}Width`]) || 0;
  el.style.height = `${Math.ceil(scrollHeight + border('Top') + border('Bottom'))}px`;
}
// Options {live, onChange(el), onEscape(el), onEnter(el)} are read at event time; wiring again only merges them.
function efField(el, opts = {}) {
  if (el._ef) {
    Object.assign(el._ef.opts, opts);
    return el._ef;
  }
  el.classList.add('editable-field');
  const focused = () => el.ownerDocument.activeElement === el;
  const editing = on => {
    if (field.opts.live) return;
    el.readOnly = !on;
    el.classList[on ? 'add' : 'remove']('ef-editing');
  };
  const field = el._ef = {
    opts: {...opts},
    saved: el.value,
    dirty: () => el.value !== field.saved,
    grow: () => efGrow(el),
    edit: () => editing(true),
    rest: () => editing(false),
    // `keepTyped` takes the new saved value without replacing what the owner typed.
    set(value, {keepTyped = false} = {}) {
      field.saved = value;
      if (!keepTyped) el.value = value;
      if (!field.dirty() && !focused()) field.rest();
      field.grow();
    },
    reset() {
      el.value = field.saved;
      if (focused()) el.blur();
      field.rest();
      field.grow();
    },
  };
  if (!field.opts.live) el.readOnly = true;
  const on = (type, handler) => el.addEventListener(type, handler);
  on('focus', field.edit);
  on('click', field.edit);
  on('blur', () => field.dirty() || field.rest());
  on('input', () => {
    field.grow();
    field.opts.onChange?.(el);
  });
  on('keydown', event => {
    const {opts} = field;
    if (event.key === 'Escape' && !opts.live) {
      event.stopPropagation();
      if (field.dirty() && opts.onEscape) return opts.onEscape(el);
      el.blur();
      field.rest();
    } else if (event.key === 'Enter' && el.hasAttribute('data-ef-single')) {
      event.preventDefault();
      opts.onEnter?.(el);
    }
  });
  if (el.tagName !== 'TEXTAREA') return field;
  field.grow();
  if (typeof ResizeObserver === 'function') {
    let width = -1;
    new ResizeObserver(() => {
      if (el.offsetWidth === width) return;
      width = el.offsetWidth;
      field.grow();
    }).observe(el);
  }
  return field;
}
function efMount(root, opts = {}) {
  for (const el of root.querySelectorAll('.editable-field')) efField(el, opts);
}
// For values set from code: they become the saved ones.
function efSettle(root) {
  for (const el of root.querySelectorAll('.editable-field')) {
    const field = el._ef;
    if (!field) continue;
    field.saved = el.value;
    field.rest();
    field.grow();
  }
}
function efActionsHtml({save = 'data-ef-save', discard = 'data-ef-discard'} = {}) {
  const button = (classes, data, text) => `<button type="button" class="${classes}" ${data}>${text}</button>`;
  return `<div class="ef-actions" hidden>${button('btn-sm ef-btn ef-discard', discard, 'Discard')}${button('btn-main btn-sm ef-btn ef-save', save, 'Save')}</div>`;
}
function efActions(el, {isDirty, onSave, onDiscard}) {
  if (el._efActions) return el._efActions;
  const [discard, save] = el.querySelectorAll('button');
  if (onSave) save.onclick = onSave;
  if (onDiscard) discard.onclick = onDiscard;
  return el._efActions = {
    el, save, discard,
    sync: () => { el.hidden = !isDirty(); },
    busy: on => {
      save.disabled = on;
      discard.disabled = on;
    },
  };
}
