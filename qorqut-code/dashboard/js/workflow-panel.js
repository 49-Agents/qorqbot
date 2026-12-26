// The working dots always belong to the chat's native session.
const WORKFLOW_PANEL_ICON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';

function sessionStartTime(createdAt) {
  if (!createdAt) return '';
  const when = new Date(createdAt);
  if (!Number.isFinite(when.getTime())) return '';
  const time = when.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  if (when.toDateString() === new Date().toDateString()) return time;
  return `${when.toLocaleDateString([], {month: 'short', day: 'numeric'})}, ${time}`;
}

function sessionStartMs(item) {
  const raw = item?.started_at || item?.created_at;
  return raw ? Date.parse(raw) : NaN;
}

function sessionDuration(startMs, now = Date.now()) {
  if (!Number.isFinite(startMs)) return '';
  const minutes = Math.floor(Math.max(0, now - startMs) / 60000);
  if (minutes < 1) return '<1 min';
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rem = minutes % 60;
  return rem ? `${hours} h ${rem} min` : `${hours} h`;
}

const ENDED_SESSION_STATES = new Set(['ended', 'crashed']);
const SESSION_WORKING_DOTS = '<span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span>';

// The `watcher` key of GET /api/root/sessions (app/qorqut/sessions/view.py) in the strip's words.
function watcherStateText(watcher) {
  if (watcher.state === 'queued') return 'starting soon';
  if (watcher.state === 'off') return 'off';
  const next = sessionStartTime(watcher.next_run_at);
  return next ? `next ${next}` : 'waiting';
}
function watcherLastRunText(run) {
  if (!run) return '';
  const what = run.state !== 'done' ? 'did not finish' : run.items ? `${run.items} item${run.items === 1 ? '' : 's'} sent` : 'nothing found';
  const when = sessionStartTime(run.finished_at);
  return `Last run${when ? ` ${when}` : ''}: ${what}`;
}

// The session list replaces the focus projection in the existing composer strip.
function chatSessionsPanelMount(composer, {agent, visible, onChange, workingTag, openSession}) {
  const panel = document.createElement('section');
  panel.className = 'wfpanel'; panel.setAttribute('aria-label', 'Sessions');
  panel.innerHTML = '<div class="wfpanel-context-row"><div class="gchat-context" tabindex="0" aria-label="Sessions"><dl><dt class="wfpanel-focus-icon" aria-label="Ordubashy"></dt><dd class="gchat-focus-label">Sessions</dd></dl></div></div>';
  const contextRow = panel.querySelector('.wfpanel-context-row');
  const head = document.createElement('button');
  head.type = 'button'; head.className = 'quiet wfpanel-head';
  const chevron = document.createElement('span'); chevron.className = 'wfpanel-chevron'; chevron.innerHTML = WORKFLOW_PANEL_ICON;
  head.append(chevron); contextRow.append(head);
  const expanded = document.createElement('div'); expanded.className = 'wfpanel-expanded'; expanded.tabIndex = 0;
  const sessions = document.createElement('section'); sessions.className = 'wfpanel-agents'; sessions.setAttribute('aria-label', 'Sessions');
  expanded.append(sessions); panel.append(expanded);
  composer.prepend(panel);

  const mobile = matchMedia('(max-width: 700px)');
  const workingHost = workingTag.parentElement;
  const primary = (agent?.role?.id || agent?.role_id) === 'ordubashy';
  const identity = primary ? agent : {display_name: 'Ordubashy', role: {id: 'ordubashy'}};
  panel.querySelector('.wfpanel-focus-icon').innerHTML = identityAvatar('agent', identity.display_name || identity.name || 'Ordubashy', identity);
  let open = true, disposed = false, last = 0, version = 0, pending = false;
  let activityLine = null, activityHome = null;
  const active = () => !disposed && !mobile.matches && !document.hidden && visible();
  const placeActivity = () => {
    if (!activityLine) return;
    const here = !mobile.matches && primary;
    if (here && activityLine.parentNode !== panel) panel.insertBefore(activityLine, expanded);
    else if (!here && activityLine.parentNode !== activityHome) activityHome.append(activityLine);
  };
  const placeWorkingTag = () => {
    if (mobile.matches || !primary) workingHost.prepend(workingTag);
    else contextRow.insertBefore(workingTag, head);
    placeActivity();
  };
  const meter = document.createElement('span');
  meter.className = 'wfpanel-usage';
  const thousands = count => Math.round(count / 1000).toLocaleString('en-US') + 'k';
  const paintUsage = usage => {
    if (!primary || !Number.isSafeInteger(usage?.tokens) || usage.tokens <= 0
        || !Number.isSafeInteger(usage.window) || usage.window <= 0) {
      meter.remove(); return;
    }
    const dots = activityLine && !activityLine.hidden && activityLine.querySelector('.mchat-dots');
    const anchor = dots || (!mobile.matches && workingTag);
    if (!anchor) { meter.remove(); return; }
    meter.textContent = thousands(usage.tokens) + ' / ' + thousands(usage.window);
    meter.title = 'Context used / model window (tokens)';
    if (anchor.nextElementSibling !== meter) anchor.after(meter);
  };
  const paintDurations = () => {
    if (!active() || !open) return;
    const now = Date.now();
    for (const el of sessions.querySelectorAll('.wfpanel-session-duration')) {
      const startMs = Number(el.dataset.startedMs);
      if (Number.isFinite(startMs)) el.textContent = sessionDuration(startMs, now);
    }
  };
  const paint = () => {
    head.setAttribute('aria-expanded', String(open));
    head.setAttribute('aria-label', (open ? 'Collapse' : 'Expand') + ' sessions');
    panel.classList.toggle('wfpanel-collapsed', !open);
    expanded.hidden = !open;
    panel.hidden = false;
    if (open) paintDurations();
    onChange();
  };
  const sep = () => {
    const dot = document.createElement('span');
    dot.className = 'wfpanel-session-sep'; dot.setAttribute('aria-hidden', 'true'); dot.textContent = ' · ';
    return dot;
  };
  // A row's mark and name; the name opens the conversation read-only.
  const rowStart = (item, meta) => {
    const row = document.createElement('div'); row.className = 'wfpanel-agent'; row.dataset.sessionId = item.id;
    const avatar = document.createElement('span'); avatar.className = 'wfpanel-agent-mark';
    avatar.innerHTML = identityAvatar('agent', item.title, meta, item.title);
    const title = document.createElement('button'); title.type = 'button'; title.className = 'quiet wfpanel-session-title';
    title.textContent = item.title; title.addEventListener('click', event => { event.stopPropagation(); openSession(item); });
    row.append(avatar, title, sep());
    return {row, title};
  };
  const stateMark = running => {
    const state = document.createElement('span');
    state.className = 'wfpanel-session-state';
    if (running) {
      state.setAttribute('aria-label', 'running');
      state.title = 'running';
      state.innerHTML = SESSION_WORKING_DOTS;
    }
    return state;
  };
  // The Watcher's fixed row, above the sessions; its name's tooltip tells the last run.
  const watcherRow = watcher => {
    const {row, title} = rowStart({id: watcher.id, title: 'Watcher', watcher: true}, {agent_id: watcher.id, role: {id: 'watcher'}});
    title.title = watcherLastRunText(watcher.last_run);
    const state = stateMark(watcher.state === 'running');
    if (watcher.state !== 'running') state.textContent = watcherStateText(watcher);
    row.append(state);
    return row;
  };
  const sessionRow = (item, now) => {
    const name = item.title || 'Session';
    const {row, title} = rowStart({...item, title: name}, {agent_id: item.id, seed: item.id});
    title.title = name;
    const started = sessionStartTime(item.created_at);
    const state = stateMark(item.state === 'running');
    if (item.state !== 'running') {
      state.textContent = item.state.replaceAll('_', ' ');
      if (item.reason) state.title = item.reason;
    }
    if (started) {
      const time = document.createElement('span'); time.className = 'wfpanel-session-time'; time.textContent = started;
      row.append(time, sep());
    }
    row.append(state);
    const startMs = sessionStartMs(item);
    const durationText = sessionDuration(startMs, now);
    if (durationText) {
      const duration = document.createElement('span');
      duration.className = 'wfpanel-session-duration';
      duration.dataset.startedMs = String(startMs);
      duration.textContent = durationText;
      row.append(duration);
    }
    return row;
  };
  const paintSessions = (items, watcher) => {
    const scrollTop = expanded.scrollTop;
    const date = item => Date.parse(item.created_at) || 0;
    const ordered = items.filter(item => !ENDED_SESSION_STATES.has(item.state)).sort((a, b) => date(b) - date(a));
    const now = Date.now();
    const rows = ordered.map(item => sessionRow(item, now));
    if (watcher) rows.unshift(watcherRow(watcher));
    if (!ordered.length) {
      const none = document.createElement('div'); none.className = 'wfpanel-none';
      none.textContent = watcher ? 'No other sessions' : 'No active sessions';
      rows.push(none);
    }
    // A repaint keeps the keyboard on the row it was on.
    const held = sessions.contains(document.activeElement) && document.activeElement.closest('.wfpanel-agent')?.dataset.sessionId;
    sessions.replaceChildren(...rows);
    if (held) sessions.querySelector(`[data-session-id="${CSS.escape(held)}"] .wfpanel-session-title`)?.focus({preventScroll: true});
    expanded.scrollTop = scrollTop;
    onChange();
  };
  const refresh = (force = false) => {
    if (!active() || !open || pending || (!force && Date.now() - last < 12000)) return Promise.resolve();
    last = Date.now(); pending = true;
    const mine = ++version;
    return api('/root/sessions?state=active').then(response => {
      if (mine !== version || !active() || !open) return;
      const {sessions: items, watcher} = coreData(response) || {};
      if (!Array.isArray(items)) throw Error('Invalid sessions response');
      paintSessions(items, watcher);
    }).catch(() => {
      if (mine === version && active() && open) { sessions.textContent = 'Sessions unavailable'; onChange(); }
    }).finally(() => { if (mine === version) pending = false; });
  };
  placeWorkingTag(); paint();
  panel.onclick = event => {
    const selection = window.getSelection();
    if (event.target.closest('.mchat-activity, .wfpanel-session-title')) return;
    if (!event.target.closest('.wfpanel-head') && selection && !selection.isCollapsed && panel.contains(selection.anchorNode)) return;
    open = !open; version++; pending = false; paint(); if (open) void refresh(true);
  };
  queueMicrotask(() => { void refresh(); });
  const timer = setInterval(() => { void refresh(); }, 12000);
  const durationTimer = setInterval(paintDurations, 15000);
  const onVisible = () => { if (!document.hidden) { paintDurations(); void refresh(); } };
  const onResize = () => { placeWorkingTag(); onChange(); if (!mobile.matches) void refresh(true); };
  document.addEventListener('visibilitychange', onVisible);
  mobile.addEventListener('change', onResize);
  return {
    refresh, show() { panel.hidden = false; },
    hostActivity(line) { if (disposed || activityLine === line) return; activityLine = line; activityHome = line.parentNode; placeActivity(); },
    paintActivity(usage) { if (!disposed) paintUsage(usage); },
    dispose() {
      disposed = true; version++; meter.remove();
      if (activityLine && activityLine.parentNode === panel) activityHome.append(activityLine);
      clearInterval(timer); clearInterval(durationTimer); document.removeEventListener('visibilitychange', onVisible); mobile.removeEventListener('change', onResize);
      workingHost.prepend(workingTag); panel.remove();
    },
  };
}
