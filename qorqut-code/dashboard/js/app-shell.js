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

  const AUTO_RELOAD_WINDOW_MS = 15 * 1000;
  const VISIBILITY_CHECK_AFTER_MS = 60 * 1000;
  const RELOAD_GENERATION_KEY = 'qorqbot.shellReloadedGeneration';
  const INTERACTION_EVENTS = ['keydown', 'pointerdown', 'input'];

  let loadedAt = Date.now();
  let interacted = false;
  const markInteracted = () => {
    interacted = true;
    for (const type of INTERACTION_EVENTS) {
      document.removeEventListener(type, markInteracted, true);
    }
  };
  for (const type of INTERACTION_EVENTS) {
    document.addEventListener(type, markInteracted, {capture: true, passive: true, once: true});
  }

  const claimAutoReload = generation => {
    if (typeof generation !== 'string' || !generation) return false;
    try {
      if (sessionStorage.getItem(RELOAD_GENERATION_KEY) === generation) return false;
      sessionStorage.setItem(RELOAD_GENERATION_KEY, generation);
      return sessionStorage.getItem(RELOAD_GENERATION_KEY) === generation;
    } catch (_) {
      return false;
    }
  };

  let shown = false;
  const showUpdateCard = () => {
    // The app's one remaining notification card, shown once: later checks in this page have nothing new to say.
    if (shown || typeof notify !== 'function') return;
    shown = true;
    notify({update: true, text: 'A new version of the app is ready', sub: 'Update', actions: [
      {label: 'Reload', run: () => location.reload()},
      {label: 'Later', run: () => {}},
    ]});
  };

  navigator.serviceWorker.addEventListener('message', event => {
    if (!event.data || event.data.type !== 'shell-updated') return;
    if (Date.now() - loadedAt < AUTO_RELOAD_WINDOW_MS && !interacted && claimAutoReload(event.data.generation)) {
      location.reload();
      return;
    }
    showUpdateCard();
  });

  navigator.serviceWorker.register('/sw.js', {scope: '/', updateViaCache: 'none'}).catch(() => {});

  const check = () => {
    if (shown) return;
    navigator.serviceWorker.ready
      .then(async registration => {
        // Pick up a replaced sw.js, notably the retiring worker, before asking for the shell update check.
        try { await registration.update(); } catch (_) { /* a failed update leaves the installed worker in place */ }
        registration.active?.postMessage({type: 'check'});
      })
      .catch(() => {});
  };

  let initialScheduled = false;
  const scheduleInitialCheck = () => {
    if (initialScheduled) return;
    initialScheduled = true;
    window.setTimeout(check, 2000);
  };

  // Idle after the load: the app's own requests have settled, so the check's revalidation does not compete with them.
  if (document.readyState === 'complete') {
    scheduleInitialCheck();
  } else {
    window.addEventListener('load', () => {
      loadedAt = Date.now();
      scheduleInitialCheck();
    }, {once: true});
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && Date.now() - loadedAt > VISIBILITY_CHECK_AFTER_MS) check();
  });
})();