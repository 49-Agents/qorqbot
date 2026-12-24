// Keeps the dashboard's own files in this browser between loads (see /sw.js). Loaded early in index.html so the worker is
// registered while the rest of the page arrives; the update check waits until the page is loaded and idle.
//
// The way back from a bad copy: set `qorqbot.noShellCache` to "1" in this site's localStorage. This script then removes the
// worker and its caches instead of registering, and the next load is served by the server alone.
(() => {
  if (!('serviceWorker' in navigator) || !window.isSecureContext) return;

  let disabled = false;
  try { disabled = localStorage.getItem('qorqbot.noShellCache') === '1'; } catch (_) { /* storage can be blocked */ }
  if (disabled) {
    const unregister = navigator.serviceWorker.getRegistrations()
      .then(registrations => Promise.all(registrations.map(registration => registration.unregister())))
      .catch(() => {});
    const clear = typeof caches === 'undefined' ? Promise.resolve()
      : caches.keys()
        .then(names => Promise.all(names.filter(name => name.startsWith('qorqbot-shell-')).map(name => caches.delete(name))))
        .catch(() => {});
    void Promise.all([unregister, clear]);
    return;
  }

  let shown = false;
  navigator.serviceWorker.addEventListener('message', event => {
    if (!event.data || event.data.type !== 'shell-updated') return;
    // The app's one remaining notification card, shown once: later checks in this page have nothing new to say.
    if (shown || typeof notify !== 'function') return;
    shown = true;
    notify({update: true, text: 'A new version of the app is ready', sub: 'Update', actions: [
      {label: 'Reload', run: () => location.reload()},
      {label: 'Later', run: () => {}},
    ]});
  });

  navigator.serviceWorker.register('/sw.js', {scope: '/', updateViaCache: 'none'}).catch(() => {});

  let checked = false;
  const check = () => {
    if (checked) return;
    checked = true;
    navigator.serviceWorker.ready
      .then(async registration => {
        // Pick up a replaced sw.js, notably the retiring worker, before asking for the shell update check.
        try { await registration.update(); } catch (_) { /* a failed update leaves the installed worker in place */ }
        registration.active?.postMessage({type: 'check'});
      })
      .catch(() => {});
  };
  // Idle after the load: the app's own requests have settled, so the check's revalidation does not compete with them.
  if (document.readyState === 'complete') window.setTimeout(check, 2000);
  else window.addEventListener('load', () => window.setTimeout(check, 2000), {once: true});
})();