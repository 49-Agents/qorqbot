// "Later": one menu for Signoffs, reminders and tasks, with times in the installation's time zone. A task's
// `snoozed_until` (UTC) only hides it; state, due date and archive flag stay.
function laterTime(choice, now = new Date()) {
  if (choice === '1h') return new Date(now.getTime() + 3600000);
  const today = sjToday(now);
  if (choice === 'evening') return sjInstant(today, 18);
  return sjInstant(sjAddDays(today, choice === 'week' ? 7 : 1), 9);
}
// "This evening" is offered only while it is more than an hour away.
function laterChoices(now = new Date()) {
  const labels = {'1h': 'In 1 hour', evening: 'This evening', tomorrow: 'Tomorrow', week: 'Next week'};
  return Object.entries(labels).flatMap(([choice, label]) => {
    const date = laterTime(choice, now);
    if (choice === 'evening' && !(date - now > 3600000)) return [];
    let when = sjDateTime(date, {timeStyle: 'short'});
    if (choice === 'week') when = `${sjDayLabel(sjDate(date), {weekday: 'short'})}, ${when}`;
    return [{label, date, choice, when}];
  });
}
let _later = null; // the open menu: {anchor, close}
// `days` is the longest wait allowed (0: any), `note` a line under the times, `clear` what "Not later" does.
function laterMenu(anchor, choose, {days = 0, note = '', clear = null} = {}) {
  const reopened = _later?.anchor === anchor;
  _later?.close();
  if (reopened) return;
  const menu = elt('div', 'menu later-menu'), now = new Date();
  const role = (node, kind, label) => {
    node.setAttribute('role', kind);
    if (label) node.setAttribute('aria-label', label);
  };
  const button = (className, text, onclick) => Object.assign(elt('button', className, text), {type: 'button', onclick});
  const item = (label, run) => menu.appendChild(button('mi', label, run));
  const done = date => {
    close();
    choose(date);
  };
  const allowed = date => date - Date.now() > 0 && (!days || date - Date.now() <= days * 86400000);
  role(menu, 'dialog', 'Later');
  for (const {label, when, date, choice} of laterChoices(now)) {
    item(label, () => done(choice === '1h' ? laterTime('1h') : date)).append(elt('span', 'later-when', when));
  }
  // Any other time is two taps: the day, then the hour.
  const strip = elt('div', 'later-days'), hours = elt('div', 'later-hours');
  role(strip, 'group', 'Day');
  role(hours, 'group');
  const free = day => [8, 10, 12, 14, 16, 18, 20, 22].map(hour => sjInstant(day, hour)).filter(allowed);
  const showDay = day => {
    for (const tab of strip.children) tab.setAttribute('aria-pressed', String(tab.dataset.day === day));
    hours.setAttribute('aria-label', 'Time on ' + sjDayLabel(day, {weekday: 'long'}));
    hours.replaceChildren(...free(day).map(date => button('', sjDateTime(date, {timeStyle: 'short'}), () => done(date))));
  };
  const today = sjToday(now);
  const open = Array.from({length: (days || 30) + 1}, (_, n) => sjAddDays(today, n)).filter(day => free(day).length);
  for (const day of open) {
    const tab = button('', undefined, () => showDay(day));
    tab.dataset.day = day;
    tab.setAttribute('aria-label', sjDayLabel(day, {weekday: 'long', month: 'long'}));
    const name = day === today ? 'Today' : sjDayLabel(day, {weekday: 'short', month: undefined, day: undefined});
    tab.append(elt('span', '', name), elt('b', '', String(+day.slice(8))));
    strip.append(tab);
  }
  menu.append(strip, hours);
  showDay(open.find(day => day !== today) || open[0]);
  item('Exact time…', exact);
  if (clear) item('Not later', () => {
    close();
    clear();
  });
  if (note) menu.append(elt('p', 'later-note', note));

  function exact() {
    const form = elt('form', 'later-pick'), label = elt('label', '', `Until (${SJ_LABEL})`), input = elt('input');
    const problem = elt('p', 'later-note'), set = elt('button', 'btn-main btn-sm', 'Set');
    const tomorrow = sjParts(laterTime('tomorrow'));
    form.noValidate = true;
    role(problem, 'alert');
    set.type = 'submit';
    input.type = 'datetime-local';
    input.value = tomorrow ? `${tomorrow.date}T${tomorrow.time}` : '';
    label.append(input);
    form.append(label, problem, set);
    form.onsubmit = event => {
      event.preventDefault();
      const wall = /^(\d{4}-\d\d-\d\d)T(\d\d):(\d\d)/.exec(String(input.value || ''));
      const date = wall ? sjInstant(wall[1], +wall[2], +wall[3]) : new Date(NaN);
      const problemText = !(date - Date.now() > 0) ? 'Choose a time in the future.' : !allowed(date) && `Choose a time in the next ${days} days.`;
      if (!problemText) return done(date);
      problem.textContent = problemText;
      input.focus();
    };
    menu.replaceChildren(form);
    place();
    input.focus();
  }
  // The text-size setting zooms the root: the anchor is measured on screen, `left` and `top` are scaled by the zoom.
  function place() {
    const zoom = Number(document.documentElement.style.zoom) || 1;
    const box = anchor.getBoundingClientRect(), height = menu.offsetHeight, below = box.bottom / zoom + 6;
    const fits = below + height <= innerHeight / zoom - 8;
    menu.style.left = `${Math.max(8, Math.min(box.left / zoom, innerWidth / zoom - menu.offsetWidth - 8))}px`;
    menu.style.top = `${Math.max(8, fits ? below : box.top / zoom - height - 6)}px`;
  }
  const listeners = [
    [document, 'pointerdown', event => { if (!menu.contains(event.target) && !anchor.contains(event.target)) close(); }],
    [document, 'keydown', event => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        close();
        anchor.focus?.({preventScroll: true});
        return;
      }
      const step = {ArrowDown: 1, ArrowUp: -1}[event.key];
      if (!step) return;
      const rows = [...menu.querySelectorAll('.mi')], at = rows.indexOf(document.activeElement);
      if (at < 0) return;
      event.preventDefault();
      rows[(at + step + rows.length) % rows.length].focus();
    }],
    [window, 'resize', () => close()],
  ];
  function close() {
    if (_later?.close !== close) return;
    _later = null;
    for (const [target, type, listener] of listeners) target.removeEventListener(type, listener, target === document);
    anchor.setAttribute('aria-expanded', 'false');
    menu.remove();
  }
  _later = {anchor, close};
  for (const [target, type, listener] of listeners) target.addEventListener(type, listener, target === document);
  anchor.setAttribute('aria-haspopup', 'dialog');
  anchor.setAttribute('aria-expanded', 'true');
  menu.popover = 'manual'; // the top layer stays above dialogs and outside pane zoom and clipping
  document.body.append(menu);
  menu.showPopover?.();
  place();
  menu.querySelector('.mi').focus({preventScroll: true});
}
function taskSnoozed(task, now = Date.now()) {
  return !!task.snoozed_until && Date.parse(task.snoozed_until) > now;
}
function taskSnoozeLabel(task) {
  return taskSnoozed(task) ? `Snoozed until ${sjDateTime(task.snoozed_until)}` : '';
}
// For a form saved as a whole: the choice waits in data-snooze until then.
function taskSnoozePicker(task = {}) {
  const until = esc(taskSnoozed(task) ? task.snoozed_until : '');
  return `<div class="task-snooze-picker" data-snooze="${until}" data-initial="${until}"><button type="button" class="btn-line btn-sm" data-snooze-later>Later</button><span data-snooze-label>${esc(taskSnoozeLabel(task))}</span></div>`;
}
function taskSnoozeWire(host) {
  const field = host.querySelector('[data-snooze]'), button = field.querySelector('[data-snooze-later]');
  const set = until => {
    field.dataset.snooze = until;
    field.querySelector('[data-snooze-label]').textContent = taskSnoozeLabel({snoozed_until: until});
  };
  button.onclick = () => laterMenu(button, date => set(date.toISOString()), {clear: field.dataset.snooze ? () => set('') : null});
}
// undefined: unchanged (an old timestamp is never resent); null: unsnooze; else the new `snoozed_until`.
function taskSnoozeChange(host) {
  const {snooze, initial} = host.querySelector('[data-snooze]').dataset;
  if (snooze === initial) return undefined;
  if (!snooze) return null;
  if (Date.parse(snooze) <= Date.now()) throw new Error('The time for Later has passed. Choose another one.');
  return snooze;
}
