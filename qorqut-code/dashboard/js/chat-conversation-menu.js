// The conversation actions beside the model picker. Pure state helpers are kept small so the menu's keyboard and confirmation
// flow can be tested without a browser; mount supplies the same behavior in the composer.
const chatConversationMenu = (() => {
  const ROWS = [
    {title: 'Compact conversation', detail: 'Files a handoff, then continues fresh'},
    {title: 'Clear conversation', detail: 'Starts over; nothing is carried over'},
  ];
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  function availability(session, ownRequest = false, terminal = false) {
    const disabled = session?.compaction != null || ownRequest;
    return {hidden: terminal, disabled, title: disabled ? 'A compaction is under way' : 'Conversation'};
  }

  function transition(state, event) {
    const closed = {open: false, mode: 'items', active: 0, origin: state.origin || 'button'};
    if (event.type === 'open') return {state: {open: true, mode: event.mode || 'items', active: 0, origin: event.origin || 'button'}};
    if (event.type === 'toggle') return state.open ? {state: closed} : {state: {...closed, open: true, origin: 'button'}};
    if (event.type === 'close' || event.type === 'escape' || event.type === 'outside' || event.type === 'cancel') return {state: closed};
    if (!state.open) return {state};
    if (event.type === 'move' && state.mode === 'items') {
      const active = (state.active + event.delta + ROWS.length) % ROWS.length;
      return {state: {...state, active}};
    }
    if (event.type === 'activate' && state.mode === 'items') {
      const active = Number.isInteger(event.index) ? event.index : state.active;
      if (active === 0) return {state: closed, action: 'compact'};
      if (active === 1) return {state: {...state, mode: 'confirm', active: 0}};
    }
    if (event.type === 'confirm' && state.mode === 'confirm') return {state: closed, action: 'clear'};
    return {state};
  }

  const STACK_ICON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="15" height="13" rx="2"/><rect x="6" y="8" width="15" height="13" rx="2"/></svg>';

  function mount({label, compact, clear, onError = () => {}, input = null, doc = globalThis.document}) {
    const el = doc.createElement('div');
    el.className = 'gchat-convo-wrap';
    el.innerHTML = `<button type="button" class="gchat-convo quiet" aria-label="Conversation" title="Conversation" aria-haspopup="menu" aria-expanded="false">${STACK_ICON}</button><div class="gchat-convo-menu" role="menu" aria-label="Conversation actions" hidden></div>`;
    const button = el.querySelector('.gchat-convo'), menu = el.querySelector('.gchat-convo-menu');
    let state = {open: false, mode: 'items', active: 0, origin: 'button'};
    let session = null, ownRequest = false, confirmationResolve = null, disposed = false;

    const isTerminal = value => typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(value);
    const escapeText = escapeHtml;
    const focusTarget = () => state.origin === 'composer' ? input : button;
    function paint() {
      if (disposed) return;
      const view = availability(session, ownRequest, isTerminal(session));
      el.hidden = view.hidden;
      button.disabled = view.disabled;
      button.title = view.title;
      button.setAttribute('aria-expanded', String(state.open));
      if (ownRequest) button.setAttribute('aria-busy', 'true'); else button.removeAttribute('aria-busy');
      menu.hidden = !state.open;
      if (!state.open) return;
      if (state.mode === 'confirm') {
        menu.innerHTML = `<p class="gchat-convo-confirm">Clear ${escapeText(label)}’s conversation? Nothing from it is carried over.</p><div class="gchat-convo-actions"><button type="button" class="quiet" role="menuitem" data-convo-action="cancel">Cancel</button><button type="button" class="primary" role="menuitem" data-convo-action="clear">Clear</button></div>`;
        for (const action of menu.querySelectorAll('[data-convo-action]')) action.disabled = ownRequest;
        return;
      }
      menu.innerHTML = ROWS.map((row, index) => `<button type="button" class="gchat-convo-item" role="menuitem" data-convo-index="${index}"><span>${row.title}</span><small>${row.detail}</small></button>`).join('');
      for (const item of menu.querySelectorAll('[role="menuitem"]')) item.disabled = ownRequest;
    }
    function focusActive() { menu.querySelectorAll('[role="menuitem"]')[state.active]?.focus(); }
    function finishConfirmation(value) {
      if (!confirmationResolve) return;
      const resolve = confirmationResolve;
      confirmationResolve = null;
      resolve(value);
    }
    function close(restore = true, reason = 'close', force = false) {
      if (ownRequest && !force) return;
      const target = focusTarget();
      state = transition(state, {type: reason}).state;
      finishConfirmation(false);
      paint();
      if (restore) target?.focus?.();
    }
    function openConfirm(origin = 'button') {
      state = transition(state, {type: 'open', mode: 'confirm', origin}).state;
      paint();
      menu.querySelector('[data-convo-action="cancel"]')?.focus();
    }
    async function perform(action, fromConfirm = false) {
      if (ownRequest || (button.disabled && !(action === 'clear' && fromConfirm && state.origin === 'composer'))) return;
      ownRequest = true;
      paint();
      let succeeded = false;
      try {
        await (action === 'compact' ? compact() : clear());
        if (action === 'clear') finishConfirmation(true);
        succeeded = true;
      } catch (error) {
        onError(error);
        if (fromConfirm && !disposed) {
          state = {open: true, mode: 'confirm', active: 0, origin: state.origin};
        }
      } finally {
        ownRequest = false;
        if (succeeded || !fromConfirm) close(true, 'close', true);
        else { paint(); menu.querySelector('[data-convo-action="clear"]')?.focus(); }
      }
    }
    function activateItem(index) {
      const next = transition({...state, active: index}, {type: 'activate', index});
      state = next.state;
      if (next.action) { paint(); void perform(next.action); return; }
      paint();
      menu.querySelector('[data-convo-action="cancel"]')?.focus();
    }
    button.addEventListener('click', () => {
      if (button.disabled) return;
      if (state.open) { close(); return; }
      state = transition(state, {type: 'toggle'}).state;
      paint();
      focusActive();
    });
    menu.addEventListener('click', event => {
      const target = event.target.closest('[data-convo-action], [data-convo-index]');
      if (!target || target.disabled) return;
      const action = target.getAttribute('data-convo-action');
      if (action === 'cancel') { close(); return; }
      if (action === 'clear') {
        const next = transition(state, {type: 'confirm'});
        state = next.state;
        if (next.action) void perform(next.action, true);
        return;
      }
      if (target.hasAttribute('data-convo-index')) activateItem(Number(target.getAttribute('data-convo-index')));
    });
    menu.addEventListener('keydown', event => {
      if (!state.open) return;
      if (state.mode === 'items' && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
        event.preventDefault();
        state = transition(state, {type: 'move', delta: event.key === 'ArrowDown' ? 1 : -1}).state;
        paint(); focusActive(); return;
      }
      if (event.key !== 'Enter' && event.key !== ' ') return;
      if (state.mode === 'items') {
        const focused = event.target.closest?.('[data-convo-index]');
        const index = focused ? Number(focused.getAttribute('data-convo-index')) : state.active;
        event.preventDefault(); activateItem(index); return;
      }
      const action = event.target.closest('[data-convo-action]')?.getAttribute('data-convo-action');
      if (action === 'cancel') { event.preventDefault(); close(); }
      else if (action === 'clear') {
        event.preventDefault();
        const next = transition(state, {type: 'confirm'});
        state = next.state;
        if (next.action) void perform(next.action, true);
      }
    });
    const outside = event => { if (state.open && !el.contains(event.target)) close(true, 'outside'); };
    const escape = event => {
      if (state.open && event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(true, 'escape'); }
    };
    doc.addEventListener('pointerdown', outside);
    doc.addEventListener('keydown', escape);
    paint();

    return {
      el,
      update(value) {
        session = value;
        const view = availability(session, ownRequest, isTerminal(session));
        if (state.open && (view.hidden || (view.disabled && !ownRequest))) close(!view.hidden);
        else paint();
      },
      confirmClear() {
        if (disposed) return Promise.resolve(false);
        finishConfirmation(false);
        const result = new Promise(resolve => { confirmationResolve = resolve; });
        openConfirm('composer');
        return result;
      },
      dispose() {
        disposed = true;
        finishConfirmation(false);
        doc.removeEventListener('pointerdown', outside);
        doc.removeEventListener('keydown', escape);
        el.remove();
      },
    };
  }

  return {availability, transition, mount, ROWS};
})();
if (typeof module !== 'undefined') module.exports = chatConversationMenu;
