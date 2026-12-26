'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const conversationMenu = require('../js/chat-conversation-menu.js');

class FakeElement {
  constructor(tag, doc) {
    this.tag = tag; this.doc = doc; this.attrs = {}; this.children = []; this.parentNode = null; this.listeners = {};
    this.hidden = false; this.disabled = false; this.title = '';
  }
  set className(value) { this.attrs.class = value; } get className() { return this.attrs.class || ''; }
  set innerHTML(value) {
    this._html = String(value); this.children = [];
    for (const match of this._html.matchAll(/<([a-z][a-z0-9-]*)([^>]*)>/gi)) {
      const child = new FakeElement(match[1].toLowerCase(), this.doc);
      for (const attr of match[2].matchAll(/([a-z][a-z0-9-]*)(?:="([^"]*)")?/gi)) child.setAttribute(attr[1], attr[2] ?? '');
      child.parentNode = this; this.children.push(child);
    }
  }
  get innerHTML() { return this._html || ''; }
  setAttribute(name, value) { this.attrs[name] = String(value); if (name === 'disabled') this.disabled = true; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  hasAttribute(name) { return name in this.attrs; }
  removeAttribute(name) { delete this.attrs[name]; if (name === 'disabled') this.disabled = false; }
  matches(selector) {
    return selector.split(',').some(one => {
      one = one.trim();
      if (one.startsWith('.')) return this.className.split(/\s+/).includes(one.slice(1));
      const attr = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(one);
      return !!attr && attr[1] in this.attrs && (attr[2] === undefined || this.attrs[attr[1]] === attr[2]);
    });
  }
  querySelectorAll(selector) {
    const out = [];
    const visit = node => { for (const child of node.children) { if (child.matches(selector)) out.push(child); visit(child); } };
    visit(this); return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { for (let node = this; node; node = node.parentNode) if (node.matches?.(selector)) return node; return null; }
  contains(other) { for (let node = other; node; node = node.parentNode) if (node === this) return true; return false; }
  append(...nodes) { for (const node of nodes) { node.parentNode?.removeChild?.(node); node.parentNode = this; this.children.push(node); } }
  removeChild(node) { this.children = this.children.filter(child => child !== node); node.parentNode = null; }
  remove() { this.parentNode?.removeChild(this); }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  removeEventListener(type, handler) { this.listeners[type] = (this.listeners[type] || []).filter(fn => fn !== handler); }
  dispatchEvent(event) {
    event.target ||= this;
    event.preventDefault ||= function() { this.defaultPrevented = true; };
    event.stopPropagation ||= function() { this.stopped = true; };
    for (let node = this; node; node = event.stopped ? null : node.parentNode) {
      for (const handler of [...(node.listeners[event.type] || [])]) handler(event);
      if (node === this.doc) break;
    }
    return !event.defaultPrevented;
  }
  focus() { if (!this.disabled) this.doc.activeElement = this; }
}
class FakeDocument {
  constructor() { this.listeners = {}; this.body = new FakeElement('body', this); this.body.parentNode = this; this.activeElement = this.body; }
  createElement(tag) { return new FakeElement(tag, this); }
  addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); }
  removeEventListener(type, handler) { this.listeners[type] = (this.listeners[type] || []).filter(fn => fn !== handler); }
  dispatchEvent(event) {
    event.target ||= this;
    for (const handler of [...(this.listeners[event.type] || [])]) handler(event);
  }
}
const click = element => element.dispatchEvent({type: 'click'});
const key = (element, value) => element.dispatchEvent({type: 'keydown', key: value});
const flush = () => new Promise(resolve => setImmediate(resolve));

test('the pure menu state covers opening, close, keyboard movement and clear confirmation', () => {
  let state = {open: false, mode: 'items', active: 0, origin: 'button'};
  state = conversationMenu.transition(state, {type: 'toggle'}).state;
  assert.deepEqual([state.open, state.mode, state.active], [true, 'items', 0]);
  state = conversationMenu.transition(state, {type: 'move', delta: 1}).state;
  assert.equal(state.active, 1);
  state = conversationMenu.transition(state, {type: 'activate'}).state;
  assert.deepEqual([state.open, state.mode], [true, 'confirm']);
  state = conversationMenu.transition(state, {type: 'cancel'}).state;
  assert.equal(state.open, false);
  state = conversationMenu.transition(state, {type: 'open', mode: 'confirm', origin: 'composer'}).state;
  const clear = conversationMenu.transition(state, {type: 'confirm'});
  assert.equal(clear.action, 'clear');
  assert.equal(clear.state.open, false);
  assert.equal(conversationMenu.transition(clear.state, {type: 'escape'}).state.open, false);
});

test('availability disables during compaction or an owned request, and hides terminal sessions', () => {
  assert.deepEqual(conversationMenu.availability({compaction: {id: 'c'}}, false, false), {
    hidden: false, disabled: true, title: 'This conversation is being shortened',
  });
  assert.equal(conversationMenu.availability({}, true, false).disabled, true);
  assert.deepEqual(conversationMenu.availability({}, false, true), {hidden: true, disabled: false, title: 'Conversation options'});
});

test('the mounted menu opens on the first item, moves by arrow keys, and opens the clear confirm', () => {
  const doc = new FakeDocument();
  const input = doc.createElement('textarea'); input.focus();
  const ui = conversationMenu.mount({label: 'Ada', compact() {}, clear() {}, input, doc});
  doc.body.append(ui.el);
  const button = ui.el.querySelector('.gchat-convo'), menu = ui.el.querySelector('.gchat-convo-menu');
  click(button);
  assert.equal(menu.hidden, false);
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  assert.equal(doc.activeElement.getAttribute('data-convo-index'), '0');
  key(doc.activeElement, 'ArrowDown');
  assert.equal(doc.activeElement.getAttribute('data-convo-index'), '1');
  key(doc.activeElement, 'Enter');
  assert.equal(menu.innerHTML.includes('Start over? Ada forgets this chat.'), true);
  assert.equal(doc.activeElement.getAttribute('data-convo-action'), 'cancel');
  key(doc.activeElement, 'Escape');
  assert.equal(menu.hidden, true);
  assert.equal(doc.activeElement, button);
  click(button);
  doc.dispatchEvent({type: 'pointerdown', target: doc.body});
  assert.equal(menu.hidden, true);
  assert.equal(doc.activeElement, button);
  ui.dispose();
});

test('Enter activates the menu item that has focus', () => {
  const doc = new FakeDocument();
  let compacted = 0;
  const ui = conversationMenu.mount({label: 'Ada', compact() { compacted++; }, clear() {}, doc});
  doc.body.append(ui.el);
  click(ui.el.querySelector('.gchat-convo'));
  const clearItem = ui.el.querySelectorAll('[data-convo-index]')[1];
  clearItem.focus();
  key(clearItem, 'Enter');
  assert.match(ui.el.querySelector('.gchat-convo-menu').innerHTML, /Start over\? Ada forgets this chat\./);
  assert.equal(compacted, 0);
  ui.dispose();
});

test('confirmClear is anchored to the menu, returns focus to the composer, and calls clear after confirmation', async () => {
  const doc = new FakeDocument(), calls = [];
  const input = doc.createElement('textarea'); input.focus();
  const ui = conversationMenu.mount({label: 'Ada', compact() {}, async clear() { calls.push('clear'); }, input, doc});
  doc.body.append(ui.el);
  const pending = ui.confirmClear();
  const menu = ui.el.querySelector('.gchat-convo-menu');
  assert.equal(menu.hidden, false);
  assert.equal(doc.activeElement.getAttribute('data-convo-action'), 'cancel');
  click(menu.querySelector('[data-convo-action="cancel"]'));
  assert.equal(await pending, false);
  assert.equal(doc.activeElement, input);

  const confirmed = ui.confirmClear();
  key(menu.querySelector('[data-convo-action="clear"]'), ' ');
  assert.equal(ui.el.querySelector('.gchat-convo').getAttribute('aria-busy'), 'true');
  assert.equal(await confirmed, true);
  assert.deepEqual(calls, ['clear']);
  assert.equal(ui.el.querySelector('.gchat-convo').getAttribute('aria-expanded'), 'false');
  assert.equal(doc.activeElement, input);
  ui.dispose();
});

test('update disables during a staged compaction and hides terminal sessions', () => {
  const old = global.agentTerminalView;
  global.agentTerminalView = {isTerminal: session => session?.execution === 'terminal'};
  try {
    const doc = new FakeDocument(), ui = conversationMenu.mount({label: 'Ada', compact() {}, clear() {}, doc});
    const button = ui.el.querySelector('.gchat-convo');
    ui.update({compaction: {id: 'c'}});
    assert.equal(button.disabled, true);
    assert.equal(button.title, 'This conversation is being shortened');
    ui.update({execution: 'terminal'});
    assert.equal(ui.el.hidden, true);
    ui.dispose();
  } finally {
    if (old === undefined) delete global.agentTerminalView; else global.agentTerminalView = old;
  }
});
