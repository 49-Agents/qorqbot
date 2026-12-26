// The corner stack of the notices about this installation. They share one stack so they never cover each other or the page's
// controls; any `.setup-notice` added straight to the body (js/backup-notice.js) is moved into it. It stands above the welcome
// tour and the first-run screens, which leave it usable.
const setupNotice = (() => {
  function stack() {
    let host = document.querySelector('.setup-notices');
    if (!host) { host = document.createElement('div'); host.className = 'setup-notices'; document.body.append(host); watchHeight(host); }
    return host;
  }
  // The corner cards (css/app.css `.toasts`) sit in the same corner: they stand above the notices by this much.
  function watchHeight(host) {
    const root = document.documentElement;
    const paint = () => root.style.setProperty('--notices-h', host.offsetHeight ? `${host.offsetHeight + 8}px` : '0px');
    if (typeof ResizeObserver === 'function') new ResizeObserver(paint).observe(host);
    paint();
  }
  function gather() {
    if (typeof MutationObserver !== 'function' || !document.body) return;
    const move = () => document.querySelectorAll('body > .setup-notice').forEach(bar => stack().append(bar));
    new MutationObserver(move).observe(document.body, {childList: true});
    move();
  }
  return {gather};
})();
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setupNotice.gather);
else setupNotice.gather();
