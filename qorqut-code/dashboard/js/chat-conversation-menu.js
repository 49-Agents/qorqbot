const chatConversationMenu = (() => {
  const ROWS = [
    {title: 'Shorten conversation', detail: label => `${label} writes a summary and carries on from it. Use it when a long chat gets slow.`},
    {title: 'Start over', detail: label => `${label} forgets this chat.`},
  ];
  const ENTITIES = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ENTITIES[c]);

  function availability(session, ownRequest = false, terminal = false) {
    const disabled = session?.compaction != null || ownRequest;
    return {hidden: terminal, disabled, title: disabled ? 'This conversation is being shortened' : 'Conversation options'};
  }

  // Pure: returns {state} and, when the event runs something, `action` 'compact' or 'clear'.
  function transition(state, event) {
    const {type} = event, items = state.mode === 'items';
    const closed = {open: false, mode: 'items', active: 0, origin: state.origin || 'button'};
    if (type === 'open') return {state: {open: true, mode: event.mode || 'items', active: 0, origin: event.origin || 'button'}};
    if (type === 'toggle') return {state: state.open ? closed : {...closed, open: true, origin: 'button'}};
    if (['close', 'escape', 'outside', 'cancel'].includes(type)) return {state: closed};
    if (state.open && items && type === 'move')
      return {state: {...state, active: (state.active + event.delta + ROWS.length) % ROWS.length}};
    if (state.open && items && type === 'activate') {
      const row = Number.isInteger(event.index) ? event.index : state.active;
      if (row === 0) return {state: closed, action: 'compact'};
      if (row === 1) return {state: {...state, mode: 'confirm', active: 0}};
    }
    if (state.open && state.mode === 'confirm' && type === 'confirm') return {state: closed, action: 'clear'};
    return {state};
  }

  const MORE_ICON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';

  function mount({label, compact, clear, onError = () => {}, input = null, doc = globalThis.document}) {
    const el = doc.createElement('div'); el.className = 'gchat-convo-wrap';
    el.innerHTML = `<button type="button" class="gchat-convo quiet" aria-label="Conversation options" title="Conversation options" aria-haspopup="menu" aria-expanded="false">${MORE_ICON}</button><div class="gchat-convo-menu" role="menu" aria-label="Conversation options" hidden></div>`;
    // `doc` may be a partial DOM: query and read attributes by exactly these calls and selectors (no dataset, firstElementChild).
    const button = el.querySelector('.gchat-convo'), menu = el.querySelector('.gchat-convo-menu');
    let state = {open: false, mode: 'items', active: 0, origin: 'button'};
    let session = null, ownRequest = false, answer = null, disposed = false;

    const view = () => availability(session, ownRequest,
      typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session));
    const step = event => { const next = transition(state, event); state = next.state; return next.action; };
    const focusOn = selector => menu.querySelector(`[data-convo-action="${selector}"]`)?.focus();
    const focusActive = () => menu.querySelectorAll('[role="menuitem"]')[state.active]?.focus();
    function paint() {
      if (disposed) return;
      const shown = view(); el.hidden = shown.hidden; button.disabled = shown.disabled;
      button.title = shown.title; button.setAttribute('aria-expanded', String(state.open));
      if (ownRequest) button.setAttribute('aria-busy', 'true');
      else button.removeAttribute('aria-busy');
      menu.hidden = !state.open; if (!state.open) return;
      const confirming = state.mode === 'confirm';
      menu.innerHTML = confirming
        ? `<p class="gchat-convo-confirm">Start over? ${escapeHtml(label)} forgets this chat.</p><div class="gchat-convo-actions"><button type="button" class="quiet" role="menuitem" data-convo-action="cancel">Cancel</button><button type="button" class="primary" role="menuitem" data-convo-action="clear">Start over</button></div>`
        : ROWS.map((row, i) => `<button type="button" class="gchat-convo-item" role="menuitem" data-convo-index="${i}"><span>${row.title}</span><small>${escapeHtml(row.detail(label))}</small></button>`).join('');
      for (const item of menu.querySelectorAll(confirming ? '[data-convo-action]' : '[role="menuitem"]')) item.disabled = ownRequest;
    }
    function settle(value) { answer?.(value); answer = null; }
    function close(restore = true, type = 'close', force = false) {
      if (ownRequest && !force) return;
      const target = state.origin === 'composer' ? input : button; step({type}); settle(false);
      paint(); if (restore) target?.focus?.();
    }
    async function perform(action, confirmed = false) {
      if (ownRequest || (button.disabled && !(action === 'clear' && confirmed && state.origin === 'composer'))) return;
      ownRequest = true; paint(); let succeeded = false;
      try {
        await (action === 'compact' ? compact() : clear()); if (action === 'clear') settle(true);
        succeeded = true;
      } catch (error) {
        onError(error); if (confirmed && !disposed) state = {open: true, mode: 'confirm', active: 0, origin: state.origin};
      } finally {
        ownRequest = false; if (succeeded || !confirmed) close(true, 'close', true);
        else { paint(); focusOn('clear'); }
      }
    }
    function activate(index) {
      state = {...state, active: index}; const action = step({type: 'activate', index}); paint(); if (action) void perform(action);
      else focusOn('cancel');
    }
    function choose(action) {
      if (action === 'cancel') return close();
      const run = step({type: 'confirm'}); if (run) void perform(run, true);
    }
    button.addEventListener('click', () => {
      if (button.disabled) return;
      if (state.open) return close(); step({type: 'toggle'}); paint(); focusActive();
    });
    menu.addEventListener('click', event => {
      const target = event.target.closest('[data-convo-action], [data-convo-index]'); if (!target || target.disabled) return;
      const action = target.getAttribute('data-convo-action');
      if (action === 'cancel' || action === 'clear') choose(action);
      else if (target.hasAttribute('data-convo-index')) activate(Number(target.getAttribute('data-convo-index')));
    });
    menu.addEventListener('keydown', event => {
      if (!state.open) return;
      const items = state.mode === 'items';
      const delta = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0;
      if (items && delta) { event.preventDefault(); step({type: 'move', delta}); paint(); focusActive(); return; }
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (items) {
        const focused = event.target.closest?.('[data-convo-index]'); event.preventDefault();
        activate(focused ? Number(focused.getAttribute('data-convo-index')) : state.active); return;
      }
      const action = event.target.closest('[data-convo-action]')?.getAttribute('data-convo-action');
      if (action !== 'cancel' && action !== 'clear') return;
      event.preventDefault(); choose(action);
    });
    const outside = event => { if (state.open && !el.contains(event.target)) close(true, 'outside'); };
    const escape = event => {
      if (!state.open || event.key !== 'Escape') return;
      event.preventDefault(); event.stopPropagation(); close(true, 'escape');
    };
    doc.addEventListener('pointerdown', outside); doc.addEventListener('keydown', escape); paint();

    return {
      el,
      update(value) {
        session = value; const {hidden, disabled} = view(); if (state.open && (hidden || (disabled && !ownRequest))) close(!hidden);
        else paint();
      },
      // Opens the confirmation from the composer; resolves whether the chat was cleared.
      confirmClear() {
        if (disposed) return Promise.resolve(false);
        settle(false);
        const result = new Promise(resolve => { answer = resolve; }); step({type: 'open', mode: 'confirm', origin: 'composer'});
        paint(); focusOn('cancel'); return result;
      },
      dispose() {
        disposed = true; settle(false); doc.removeEventListener('pointerdown', outside); doc.removeEventListener('keydown', escape);
        el.remove();
      },
    };
  }

  return {availability, transition, mount, ROWS};
})();
if (typeof module !== 'undefined') module.exports = chatConversationMenu;
