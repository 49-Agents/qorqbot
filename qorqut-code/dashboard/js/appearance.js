// Theme and text size for this device. Loaded in <head> so the first paint already uses them. Stored per browser
// (localStorage): a choice made on one computer or browser does not change another.
const appearance = (() => {
  const KEY = 'qorqbot:appearance';
  const THEMES = ['dark', 'light', 'system'], SIZES = {small: 0.92, default: 1, large: 1.1};
  const DEFAULTS = {theme: 'dark', textSize: 'default'};
  function read() {
    try {
      const saved = JSON.parse(localStorage.getItem(KEY) || '{}');
      return {theme: THEMES.includes(saved.theme) ? saved.theme : DEFAULTS.theme,
        textSize: Object.hasOwn(SIZES, saved.textSize) ? saved.textSize : DEFAULTS.textSize};
    } catch (_) { return {...DEFAULTS}; }
  }
  const media = typeof matchMedia === 'function' ? matchMedia('(prefers-color-scheme: light)') : null;
  function apply(prefs = read()) {
    const light = prefs.theme === 'light' || (prefs.theme === 'system' && !!media?.matches);
    document.documentElement.dataset.theme = light ? 'light' : 'dark';
    document.documentElement.style.colorScheme = light ? 'light' : 'dark';
    document.documentElement.style.zoom = SIZES[prefs.textSize] === 1 ? '' : String(SIZES[prefs.textSize]);
    document.documentElement.style.setProperty('--dashboard-text-zoom', String(SIZES[prefs.textSize]));
  }
  function set(change) {
    const next = {...read(), ...change};
    try { localStorage.setItem(KEY, JSON.stringify(next)); } catch (_) { /* Applies for this page only. */ }
    apply(next);
    return next;
  }
  // Safari on an iPhone or iPad zooms the page in on a text field that is tapped. The limit stops only that: two fingers still zoom
  // there. On Android it would stop those too, so it is not set for other devices.
  function keepScaleOnFocus() {
    if (typeof navigator === 'undefined') return;
    const apple = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const viewport = apple && document.querySelector?.('meta[name="viewport"]');
    if (viewport) viewport.content = 'width=device-width, initial-scale=1, maximum-scale=1';
  }
  keepScaleOnFocus();
  media?.addEventListener?.('change', () => { if (read().theme === 'system') apply(); });
  apply();
  return {get: read, set, THEMES, SIZES};
})();
if (typeof module !== 'undefined') module.exports = appearance;
