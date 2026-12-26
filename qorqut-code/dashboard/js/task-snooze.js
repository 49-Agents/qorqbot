// Putting something off. `laterMenu` is the one menu for it: a waiting Signoff, a reminder and a task all open it. Its times are in the
// installation's time zone, and the first tap on a time is the choice.
// Below it, a task's own part: one `snoozed_until` timestamp (UTC) hides a task until then, and never changes its state, due date or archive flag.
const LATER_HOURS = [8, 10, 12, 14, 16, 18, 20, 22];
function laterTime(choice, now = new Date()) {
  if (choice === '1h') return new Date(now.getTime() + 3600000);
  if (choice === 'evening') return sjInstant(sjToday(now), 18);
  return sjInstant(sjAddDays(sjToday(now), choice === 'week' ? 7 : 1), 9);
}
// The ready times, each with the moment it means: this evening is there only while it is still over an hour away.
function laterChoices(now = new Date()) {
  const day = date => sjDayLabel(sjDate(date), {weekday: 'short'}), clock = date => sjDateTime(date, {timeStyle: 'short'});
  const rows = [['1h', 'In 1 hour'], ['evening', 'This evening'], ['tomorrow', 'Tomorrow'], ['week', 'Next week']];
  return rows.map(([choice, label]) => ({label, date: laterTime(choice, now), choice}))
    .filter(({choice, date}) => choice !== 'evening' || date - now > 3600000)
    .map(row => ({...row, when: row.choice === 'week' ? day(row.date) + ', ' + clock(row.date) : clock(row.date)}));
}
// An instant as datetime-local text, and back (an invalid Date when it names no time there).
function laterLocal(value) {
  const parts = value ? sjParts(value) : null;
  return parts ? `${parts.date}T${parts.time}` : '';
}
function laterInstant(local) {
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/.exec(String(local || ''));
  return match ? sjInstant(match[1], Number(match[2]), Number(match[3])) : new Date(NaN);
}
let _later = null;   // the open menu: {anchor, close}
// laterMenu(button, date => ..., {days, note, clear}): `days` is the longest wait allowed (0: any), `note` a line under the times,
// `clear` what "Not later" does for something that is put off now.
function laterMenu(anchor, choose, {days = 0, note = '', clear = null} = {}) {
  const same = _later?.anchor === anchor;
  _later?.close();
  if (same) return;
  const menu = elt('div', 'menu later-menu');
  menu.setAttribute('role', 'dialog'); menu.setAttribute('aria-label', 'Later');
  const add = (label, run) => { const b = elt('button', 'mi', label); b.type = 'button'; b.onclick = run; menu.append(b); return b; };
  const done = date => { close(); choose(date); };
  const now = new Date(), allowed = date => date - Date.now() > 0 && (!days || date - Date.now() <= days * 86400000);
  for (const {label, when, date, choice} of laterChoices(now)) {
    add(label, () => done(choice === '1h' ? laterTime('1h') : date)).append(elt('span', 'later-when', when));
  }
  // Any other time is two taps: the day, then the hour, and the hour is the choice.
  const strip = elt('div', 'later-days'), hours = elt('div', 'later-hours');
  strip.setAttribute('role', 'group'); strip.setAttribute('aria-label', 'Day');
  hours.setAttribute('role', 'group');
  const free = day => LATER_HOURS.map(hour => ({hour, date: sjInstant(day, hour)})).filter(({date}) => allowed(date));
  function showDay(day) {
    for (const button of strip.children) button.setAttribute('aria-pressed', String(button.dataset.day === day));
    hours.setAttribute('aria-label', 'Time on ' + sjDayLabel(day, {weekday: 'long'}));
    hours.replaceChildren(...free(day).map(({date}) => {
      const button = elt('button', '', sjDateTime(date, {timeStyle: 'short'}));
      button.type = 'button'; button.onclick = () => done(date); return button;
    }));
  }
  const today = sjToday(now), shown = Array.from({length: (days || 30) + 1}, (_, n) => sjAddDays(today, n)).filter(day => free(day).length);
  for (const day of shown) {
    const button = elt('button'); button.type = 'button'; button.dataset.day = day;
    button.setAttribute('aria-label', sjDayLabel(day, {weekday: 'long', month: 'long'}));
    button.append(elt('span', '', day === today ? 'Today' : sjDayLabel(day, {weekday: 'short', month: undefined, day: undefined})), elt('b', '', String(Number(day.slice(8)))));
    button.onclick = () => showDay(day);
    strip.append(button);
  }
  menu.append(strip, hours);
  showDay(shown.find(day => day !== today) || shown[0]);
  add('Exact time…', pick);
  if (clear) add('Not later', () => { close(); clear(); });
  if (note) menu.append(elt('p', 'later-note', note));
  function pick() {
    const form = elt('form', 'later-pick'), label = elt('label', '', `Until (${SJ_LABEL})`), input = elt('input');
    const problem = elt('p', 'later-note'), set = elt('button', 'btn-main btn-sm', 'Set');
    form.noValidate = true; problem.setAttribute('role', 'alert'); set.type = 'submit';
    input.type = 'datetime-local'; input.value = laterLocal(laterTime('tomorrow')); label.append(input);
    form.append(label, problem, set);
    form.onsubmit = event => {
      event.preventDefault();
      const date = laterInstant(input.value);
      if (!(date - Date.now() > 0)) { problem.textContent = 'Choose a time in the future.'; input.focus(); return; }
      if (!allowed(date)) { problem.textContent = `Choose a time in the next ${days} days.`; input.focus(); return; }
      done(date);
    };
    menu.replaceChildren(form); place(); input.focus();
  }
  function place() {
    // The text size setting zooms the root: the button is measured on screen, `left` and `top` are scaled by it.
    const zoom = Number(document.documentElement.style.zoom) || 1;
    const at = anchor.getBoundingClientRect(), height = menu.offsetHeight, below = at.bottom / zoom + 6;
    menu.style.left = `${Math.max(8, Math.min(at.left / zoom, innerWidth / zoom - menu.offsetWidth - 8))}px`;
    menu.style.top = `${Math.max(8, below + height > innerHeight / zoom - 8 ? at.top / zoom - height - 6 : below)}px`;
  }
  const away = event => { if (!menu.contains(event.target) && !anchor.contains(event.target)) close(); };
  const key = event => {
    if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); anchor.focus?.({preventScroll: true}); return; }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const rows = [...menu.querySelectorAll('.mi')], at = rows.indexOf(document.activeElement);
    if (at < 0) return;
    event.preventDefault(); rows[(at + (event.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length].focus();
  };
  function close() {
    if (_later?.close !== close) return;
    _later = null;
    document.removeEventListener('pointerdown', away, true); document.removeEventListener('keydown', key, true);
    window.removeEventListener('resize', close);
    anchor.setAttribute('aria-expanded', 'false'); menu.remove();
  }
  _later = {anchor, close};
  document.addEventListener('pointerdown', away, true); document.addEventListener('keydown', key, true);
  window.addEventListener('resize', close);
  anchor.setAttribute('aria-haspopup', 'dialog'); anchor.setAttribute('aria-expanded', 'true');
  // The top layer keeps it above a dialog and outside the pane's own zoom and clipping.
  menu.popover = 'manual'; document.body.append(menu); menu.showPopover?.(); place();
  menu.querySelector('.mi').focus({preventScroll: true});
}

// ---- tasks
function taskSnoozed(task, now = Date.now()) {
  return Boolean(task.snoozed_until && Date.parse(task.snoozed_until) > now);
}
function taskSnoozeLabel(task) {
  return taskSnoozed(task) ? 'Snoozed until ' + sjDateTime(task.snoozed_until) : '';
}
// The Later button of a form that saves everything at once: the choice waits in the field until the form is saved.
function taskSnoozePicker(task = {}) {
  const until = taskSnoozed(task) ? task.snoozed_until : '';
  return `<div class="task-snooze-picker" data-snooze="${esc(until)}" data-initial="${esc(until)}"><button type="button" class="btn-line btn-sm" data-snooze-later>Later</button><span data-snooze-label>${esc(taskSnoozeLabel(task))}</span></div>`;
}
function taskSnoozeWire(host) {
  const field = host.querySelector('[data-snooze]'), button = field.querySelector('[data-snooze-later]');
  const set = until => { field.dataset.snooze = until; field.querySelector('[data-snooze-label]').textContent = taskSnoozeLabel({snoozed_until: until}); };
  button.onclick = () => laterMenu(button, date => set(date.toISOString()), {clear: field.dataset.snooze ? () => set('') : null});
}
// Return undefined when unchanged: ordinary edits must not resubmit an expired timestamp,
// or silently alter its precision. Null is an explicit unsnooze; otherwise the new `snoozed_until`.
function taskSnoozeChange(host) {
  const {snooze, initial} = host.querySelector('[data-snooze]').dataset;
  if (snooze === initial) return undefined;
  if (!snooze) return null;
  if (Date.parse(snooze) <= Date.now()) throw new Error('The time for Later has passed. Choose another one.');
  return snooze;
}
