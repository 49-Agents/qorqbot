// ---------------------------------------------------------------- how fast a press is answered
// For measuring only, in this page's memory: nothing here is sent, stored or shown. A pointer or key press that leads to a click
// on a control, or to a new address, is timed to the next painted frame and, when the view that opens calls
// `uiSpeed.ready(name)`, to its usable content. `uiSpeed.report()` in the console gives the medians and the slow tenth.
// `what` is the name of a view or a route, never an id, a title or any text.
const uiSpeed = (() => {
  const MAX = 200, CONTROL = 'a,button,input,select,textarea,summary,label,[role="button"],[role="tab"],[role="link"],[role="option"],[role^="menuitem"],[tabindex]';
  const entries = [];
  let press = 0, current = [];   // when the last press began, until it is used; the entries of the last press that was timed
  function route() {
    const [, scope, page] = location.hash.split('/');
    if (scope !== 'global') return location.hash ? 'project' : 'start';
    return typeof GLOBAL_PAGES !== 'undefined' && Object.hasOwn(GLOBAL_PAGES, page) ? page : 'global';
  }
  function add(entry) { current.push(entry); entries.push(entry); if (entries.length > MAX) entries.shift(); }
  function begin() {
    const opened = current = [];
    add({what: route(), start: press, paint: null, ready: null});
    press = 0;
    requestAnimationFrame(() => requestAnimationFrame(() => { for (const entry of opened) entry.paint = performance.now() - entry.start; }));
  }
  const pressed = event => { if (event.isTrusted && !event.repeat) press = event.timeStamp; };
  const passive = {capture: true, passive: true};
  document.addEventListener('pointerdown', pressed, passive);
  document.addEventListener('keydown', pressed, passive);
  document.addEventListener('click', event => { if (press && event.target.closest?.(CONTROL)) begin(); }, passive);
  // The address follows the click that changed it; a key press can change it without a click.
  window.addEventListener('hashchange', () => {
    if (press && performance.now() - press < 1000) begin();
    else if (current[0]?.ready === null) current[0].what = route();
  });
  // Called by a view when its real data is painted for the first time after it opens.
  // One press can open two views, such as an agent's Focus and its Chat: each has its own entry.
  function ready(name) {
    if (typeof pageStart !== 'undefined' && name !== 'agents') pageStart.shown();   // 'agents' is the empty frame of the page
    const [first] = current;
    if (!first || current.some(entry => entry.ready !== null && entry.what === name)) return;
    const time = performance.now() - first.start;
    if (first.ready === null) Object.assign(first, {what: name, ready: time});
    else add({what: name, start: first.start, paint: first.paint, ready: time});
  }
  const at = (values, part) => values.length ? Math.round(values[Math.min(values.length - 1, Math.floor(values.length * part))]) : null;
  function summary(list, field) {
    const values = list.map(entry => entry[field]).filter(value => value !== null).sort((a, b) => a - b);
    return {count: values.length, median: at(values, .5), p90: at(values, .9)};
  }
  function report() {
    const names = [...new Set(entries.map(entry => entry.what))].sort();
    return Object.fromEntries(names.map(name => {
      const list = entries.filter(entry => entry.what === name);
      return [name, {paint: summary(list, 'paint'), ready: summary(list, 'ready')}];
    }));
  }
  return {ready, report};
})();
