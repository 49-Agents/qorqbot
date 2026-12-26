(() => {
  if (!('serviceWorker' in navigator) || !window.isSecureContext) return;
  const worker = navigator.serviceWorker;
  let disabled = false;
  try { disabled = localStorage.getItem('qorqbot.noShellCache') === '1'; } catch {}
  // The way back from a bad copy: without worker and caches the server answers alone.
  if (disabled) {
    worker.getRegistrations().then(all => Promise.all(all.map(one => one.unregister()))).catch(() => {});
    if (typeof caches !== 'undefined') {
      caches.keys()
        .then(names => Promise.all(names.filter(name => name.startsWith('qorqbot-shell-')).map(name => caches.delete(name))))
        .catch(() => {});
    }
    return;
  }

  const RELOADED_KEY = 'qorqbot.shellReloadedGeneration';
  const INPUTS = ['keydown', 'pointerdown', 'input'];
  let loadedAt = Date.now(), interacted = false, shown = false;
  const markInteracted = () => {
    interacted = true;
    for (const type of INPUTS) document.removeEventListener(type, markInteracted, true);
  };
  for (const type of INPUTS) document.addEventListener(type, markInteracted, {capture: true, passive: true, once: true});

  // At most one automatic reload per generation, so it cannot loop.
  const claimReload = generation => {
    if (typeof generation !== 'string' || !generation) return false;
    try {
      if (sessionStorage.getItem(RELOADED_KEY) === generation) return false;
      sessionStorage.setItem(RELOADED_KEY, generation);
      return sessionStorage.getItem(RELOADED_KEY) === generation;
    } catch { return false; }
  };

  worker.addEventListener('message', ({data}) => {
    if (data?.type !== 'shell-updated') return;
    if (Date.now() - loadedAt < 15000 && !interacted && claimReload(data.generation)) return location.reload();
    if (shown || typeof notify !== 'function') return;
    shown = true;
    notify({update: true, text: 'A new version of the app is ready', sub: 'Update',
      actions: [{label: 'Reload', run: () => location.reload()}, {label: 'Later', run: () => {}}]});
  });
  worker.register('/sw.js', {scope: '/', updateViaCache: 'none'}).catch(() => {});

  const check = () => {
    if (shown) return;
    worker.ready.then(async registration => {
      // Picks up a replaced sw.js (the retiring worker) before asking for the shell check.
      try { await registration.update(); } catch {}
      registration.active?.postMessage({type: 'check'});
    }).catch(() => {});
  };
  // Waits for an idle page so revalidation does not compete with the app's own requests.
  let scheduled = false;
  const schedule = () => {
    if (!scheduled) window.setTimeout(check, 2000);
    scheduled = true;
  };
  if (document.readyState === 'complete') schedule();
  else window.addEventListener('load', () => { loadedAt = Date.now(); schedule(); }, {once: true});
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && Date.now() - loadedAt > 60000) check();
  });
})();
