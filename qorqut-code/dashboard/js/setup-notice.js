const setupNotice = (() => {
  const create = () => {
    const host = document.createElement('div');
    host.className = 'setup-notices';
    document.body.append(host);
    // The corner toasts (css/app.css) stand above the stack by --notices-h.
    const paint = () => document.documentElement.style.setProperty('--notices-h',
      host.offsetHeight ? `${host.offsetHeight + 8}px` : '0px');
    if (typeof ResizeObserver === 'function') new ResizeObserver(paint).observe(host);
    paint();
    return host;
  };
  const stack = () => document.querySelector('.setup-notices') || create();
  const gather = () => {
    if (typeof MutationObserver !== 'function' || !document.body) return;
    const move = () => { for (const bar of document.querySelectorAll('body > .setup-notice')) stack().append(bar); };
    new MutationObserver(move).observe(document.body, {childList: true});
    move();
  };
  return {gather};
})();
if (document.readyState !== 'loading') setupNotice.gather();
else document.addEventListener('DOMContentLoaded', setupNotice.gather);
