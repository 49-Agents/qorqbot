let _cmenuEl = null; // the open menu's teardown
function closeCmenu() {
  const close = _cmenuEl;
  _cmenuEl = null;
  close?.();
}
function ctxMenu(x, y, items) {
  closeCmenu();
  const menu = document.createElement('div');
  menu.className = 'cmenu';
  menu.innerHTML = items.map((item, i) => `<button type="button" class="ci ${item.danger ? 'danger' : ''}" data-i="${i}">${item.icon}<span>${esc(item.label)}</span></button>`).join('');
  document.body.appendChild(menu);
  menu.querySelectorAll('.ci').forEach((button, i) => { button.onclick = event => { event.stopPropagation(); closeCmenu(); items[i].onClick(); }; });
  const {width, height} = menu.getBoundingClientRect();
  menu.style.left = Math.max(6, Math.min(x, window.innerWidth - width - 6)) + 'px';
  menu.style.top = Math.max(6, Math.min(y, window.innerHeight - height - 6)) + 'px';
  const outside = event => { if (!menu.contains(event.target)) closeCmenu(); };
  const listeners = [[document, 'mousedown', outside], [document, 'contextmenu', outside],
    [document, 'keydown', event => { if (event.key === 'Escape') closeCmenu(); }], [window, 'scroll', closeCmenu], [window, 'resize', closeCmenu]];
  for (const [on, type, listener] of listeners) on.addEventListener(type, listener, true);
  _cmenuEl = () => {
    for (const [on, type, listener] of listeners) on.removeEventListener(type, listener, true);
    menu.remove();
  };
  return menu;
}
const [ICO_PIN, ICO_PENCIL, ICO_PLUS] = [
  ['', '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>'],
  ['', '<path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/><path d="m15 5 4 4"/>'],
  [' class="ico-plus"', '<path d="M5 12h14"/><path d="M12 5v14"/>'],
].map(([attrs, paths]) => `<svg${attrs} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`);
