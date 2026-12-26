(() => {
  const eligible = el => el instanceof HTMLSelectElement && !el.disabled && !el.multiple && el.size <= 1;
  const hideTips = () => { if (typeof writingTipHide === 'function') writingTipHide(); };
  function open(event) {
    const select = event.target;
    event.preventDefault();
    _tipHide();
    hideTips();
    select.focus({preventScroll: true});
    const options = Array.from(select.options, (option, value) => {
      const group = option.parentElement;
      return {value, label: group instanceof HTMLOptGroupElement ? `${group.label} — ${option.label}` : option.label,
        disabled: option.disabled || option.hidden || group.disabled};
    });
    let observer;
    const closed = () => { select.setAttribute('aria-expanded', 'false'); observer?.disconnect(); };
    const menu = dropdown(select, options, index => {
      if (!select.isConnected || select.disabled || options[index].disabled || select.selectedIndex === index) return;
      select.selectedIndex = index;
      for (const type of ['input', 'change']) select.dispatchEvent(new Event(type, {bubbles: true}));
    }, select.selectedIndex, {className: 'select-menu', onClose: closed});
    select.setAttribute('aria-expanded', 'true');
    observer = new MutationObserver(records => {
      if (select.isConnected && !select.disabled && menu.el.isConnected && !records.some(record => select.contains(record.target))) return;
      menu.close();
      closed();
    });
    observer.observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['disabled']});
  }
  document.addEventListener('pointerdown', event => { if (eligible(event.target) && event.button === 0) open(event); });
  document.addEventListener('click', event => { if (eligible(event.target)) event.preventDefault(); });
  document.addEventListener('keydown', event => { if (eligible(event.target) && ['Enter', ' ', 'ArrowDown', 'ArrowUp'].includes(event.key)) open(event); });

  // The title is blanked only while hovered or focus-visible, so callers can still read and update it.
  let titled = null;
  const restore = () => {
    if (!titled) return;
    const el = titled;
    titled = null;
    if (!el.getAttribute('title')) el.setAttribute('title', el._appTitle || '');
    _tipHide();
  };
  const enter = event => {
    if (event.type === 'focusin' && !event.target.matches?.(':focus-visible')) return;
    const el = event.target.closest?.('[title]');
    if (!el || el === titled || !el.getAttribute('title')) return;
    restore();
    titled = el;
    el._appTitle = el.getAttribute('title');
    el.setAttribute('title', '');
    const quiet = _tipQuietControl(el);
    if (quiet) {
      if (!quiet.hasAttribute('aria-label') && !quiet.hasAttribute('aria-labelledby') && !quiet.textContent.trim())
        quiet.setAttribute('aria-label', quiet._appTitle || quiet.title || el._appTitle);
      return;
    }
    let owner = el;
    while (owner && !owner._tipBound && !owner.hasAttribute?.('data-tip')) owner = owner.parentElement;
    if (!owner) tip(el, () => esc(el._appTitle).replaceAll('\n', '<br>'));
    if (!owner || owner === el) el._tipShow?.();
  };
  document.addEventListener('pointerover', enter);
  document.addEventListener('focusin', enter);
  document.addEventListener('pointerout', event => { if (titled?.contains(event.target) && !titled.contains(event.relatedTarget)) restore(); });
  document.addEventListener('focusout', event => { if (titled?.contains(event.target)) restore(); });
  new MutationObserver(() => {
    if (!titled) return;
    if (!titled.isConnected) return restore();
    const next = titled.getAttribute('title');
    if (!next) return;
    titled._appTitle = next;
    titled.setAttribute('title', '');
    titled._tipShow?.();
  }).observe(document.body, {attributes: true, attributeFilter: ['title'], subtree: true, childList: true});
  document.addEventListener('keydown', event => { if (event.key === 'Escape') { restore(); hideTips(); } });
  window.addEventListener('scroll', restore, true);
  window.addEventListener('resize', restore);
})();
