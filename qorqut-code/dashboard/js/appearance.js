const appearance = (() => {
  const KEY = 'qorqbot:appearance';
  const THEMES = ['dark', 'light', 'system'], SIZES = {small: 0.92, default: 1, large: 1.1};
  const read = () => {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(KEY) || '{}') ?? {}; } catch (_) {}
    return {theme: THEMES.includes(saved.theme) ? saved.theme : 'dark',
      textSize: Object.hasOwn(SIZES, saved.textSize) ? saved.textSize : 'default'};
  };
  const media = typeof matchMedia === 'function' ? matchMedia('(prefers-color-scheme: light)') : null;
  const apply = (prefs = read()) => {
    const root = document.documentElement, zoom = SIZES[prefs.textSize];
    const look = prefs.theme === 'light' || (prefs.theme === 'system' && media?.matches) ? 'light' : 'dark';
    root.dataset.theme = look;
    root.style.colorScheme = look;
    root.style.zoom = zoom === 1 ? '' : String(zoom);
    root.style.setProperty('--dashboard-text-zoom', String(zoom));
  };
  const set = change => {
    const next = {...read(), ...change};
    try { localStorage.setItem(KEY, JSON.stringify(next)); } catch (_) {}
    apply(next);
    return next;
  };
  // iOS zooms into a tapped text field; capping the scale stops only that there, but would block pinch zoom on Android.
  if (typeof navigator !== 'undefined' && (/iPhone|iPad|iPod/.test(navigator.userAgent)
    || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1))) {
    const viewport = document.querySelector?.('meta[name="viewport"]');
    if (viewport) viewport.content = 'width=device-width, initial-scale=1, maximum-scale=1';
  }
  media?.addEventListener?.('change', () => { if (read().theme === 'system') apply(); });
  apply();
  return {get: read, set, THEMES, SIZES};
})();
if (typeof module !== 'undefined') module.exports = appearance;
