const slashCommands = (() => {
  const MAX_SHOWN = 8; const ENTITIES = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
  const esc = value => String(value).replace(/[&<>"']/g, c => ENTITIES[c]);
  // Names starting with what is typed first, then names containing it (3+ characters typed), in catalog order.
  function match(commands, value) {
    if (!/^\/\S*$/.test(value)) return [];
    const query = value.toLowerCase(), starts = [], contains = [];
    for (const item of commands) {
      const name = item.name.toLowerCase(); if (name.startsWith(query)) starts.push(item);
      else if (query.length > 2 && name.includes(query.slice(1))) contains.push(item);
    }
    return [...starts, ...contains].slice(0, MAX_SHOWN);
  }
  const firstWord = text => /^\/\S+/.exec(String(text ?? '').trim())?.[0].toLowerCase();
  function command(commands, text) {
    const name = firstWord(text); return name ? commands.find(item => item.name.toLowerCase() === name) || null : null;
  }
  // A client menu with no screen to show it cannot run; the backend refuses it too.
  const unavailableRefusal = (item, label) =>
    item?.where === 'unavailable' ? `${item.name} isn’t available when Qorqbot runs ${label}.` : null;
  // These two built-ins run through Qorqbot's conversation endpoints, not the agent's client.
  const builtin = name => name === '/compact' ? 'compact' : name === '/clear' ? 'clear' : null;
  const sessionCommand = item => item?.where === 'qorqbot' && typeof item.name === 'string' ? builtin(item.name.toLowerCase()) : null;
  const sessionCommandByName = text => builtin(firstWord(text));

  const tag = (text, title) => `<span class="slash-tag"${title ? ` title="${title}"` : ''}>${text}</span>`;
  const WHERE = {
    qorqbot: tag('Qorqbot', 'Qorqbot runs this itself'),
    unavailable: tag('Not available', 'Not available when Qorqbot runs the agent'),
    terminal: tag('Terminal', 'Opens a menu you finish in the agent’s Terminal'),
  };

  // `commands()` returns the current catalog, or null while unknown.
  function attach({input, form, commands}) {
    const menu = document.createElement('div'); menu.className = 'slash-menu';
    menu.hidden = true; menu.setAttribute('role', 'listbox');
    menu.id = 'slash-' + Math.random().toString(36).slice(2); menu.setAttribute('aria-label', 'Commands');
    form.prepend(menu); input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', menu.id); let shown = [], active = 0, dismissed = null;
    function close() {
      menu.hidden = true; shown = []; input.removeAttribute('aria-activedescendant'); input.setAttribute('aria-expanded', 'false');
    }
    function paint() {
      const list = commands() || []; shown = input.value === dismissed ? [] : match(list, input.value);
      if (!shown.length) return close();
      active = Math.min(active, shown.length - 1);
      menu.innerHTML = shown.map((item, i) => `<div class="slash-item" role="option" id="${menu.id}-${i}" aria-selected="${i === active}" data-index="${i}">
        <span class="slash-name">${esc(item.name)}</span><span class="slash-desc">${esc(item.description)}</span>
        ${WHERE.hasOwnProperty(item.where) ? WHERE[item.where] : item.source !== 'built-in' ? tag(item.source === 'skill' ? 'Skill' : 'Yours') : ''}</div>`).join('');
      menu.hidden = false; input.setAttribute('aria-expanded', 'true');
      input.setAttribute('aria-activedescendant', `${menu.id}-${active}`);
      menu.querySelector('[aria-selected="true"]')?.scrollIntoView({block: 'nearest'});
    }
    function dismiss() { dismissed = input.value; close(); }
    function choose(index) {
      const item = shown[index]; if (!item) return;
      input.value = item.name + ' '; input.dispatchEvent(new Event('input', {bubbles: true})); dismiss(); input.focus();
    }
    const onInput = () => { if (input.value !== dismissed) dismissed = null; active = 0; paint(); };
    const onKey = event => {
      if (menu.hidden || event.isComposing) return;
      const move = event.key === 'ArrowDown' ? 1 : event.key === 'ArrowUp' ? -1 : 0;
      if (move) { event.preventDefault(); active = (active + move + shown.length) % shown.length; return paint(); }
      const exact = shown[active] && input.value.trim().toLowerCase() === shown[active].name.toLowerCase();
      if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && !exact)) {
        event.preventDefault(); event.stopImmediatePropagation(); choose(active);
      } else if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); dismiss(); }
    };
    const onBlur = () => setTimeout(() => { if (document.activeElement !== input) close(); }, 120);
    input.addEventListener('input', onInput);
    input.addEventListener('keydown', onKey, true);
    input.addEventListener('blur', onBlur);
    menu.addEventListener('mousedown', event => {
      const row = event.target.closest('.slash-item'); if (!row) return;
      event.preventDefault(); choose(Number(row.dataset.index));
    });
    return {
      refresh() { if (document.activeElement === input) paint(); }, // for a catalog that arrives after typing began
      dispose() {
        input.removeEventListener('input', onInput); input.removeEventListener('keydown', onKey, true);
        input.removeEventListener('blur', onBlur); menu.remove();
      },
    };
  }
  return {match, command, unavailableRefusal, sessionCommand, sessionCommandByName, attach, MAX_SHOWN};
})();
if (typeof module !== 'undefined') module.exports = slashCommands;
