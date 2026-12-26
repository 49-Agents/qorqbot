function sessionStartTime(value) {
  const date = new Date(value || NaN);
  if (Number.isNaN(date.getTime())) return '';
  const time = date.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  return date.toDateString() === new Date().toDateString() ? time : `${date.toLocaleDateString([], {month: 'short', day: 'numeric'})}, ${time}`;
}

function sessionDuration(startMs, now = Date.now()) {
  if (!Number.isFinite(startMs)) return '';
  const minutes = Math.floor(Math.max(0, now - startMs) / 60000), rest = minutes % 60;
  if (minutes < 60) return minutes ? `${minutes} min` : '<1 min';
  return `${(minutes - rest) / 60} h${rest ? ` ${rest} min` : ''}`;
}

// The working dots (workingTag) always belong to the chat's native session.
function chatSessionsPanelMount(composer, {agent, visible, onChange, workingTag, openSession}) {
  const el = (tag, className, props) => Object.assign(document.createElement(tag), {className, ...props});
  const panel = el('section', 'wfpanel', {innerHTML: '<div class="wfpanel-context-row"><div class="gchat-context" tabindex="0" aria-label="Sessions"><dl><dt class="wfpanel-focus-icon" aria-label="Ordubashy"></dt><dd class="gchat-focus-label">Sessions</dd></dl></div></div>'});
  panel.setAttribute('aria-label', 'Sessions');
  const contextRow = panel.querySelector('.wfpanel-context-row');
  const head = el('button', 'quiet wfpanel-head', {type: 'button'});
  head.append(el('span', 'wfpanel-chevron', {innerHTML: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>'}));
  contextRow.append(head);
  const expanded = el('div', 'wfpanel-expanded', {tabIndex: 0});
  const list = el('section', 'wfpanel-agents');
  list.setAttribute('aria-label', 'Sessions');
  expanded.append(list); panel.append(expanded); composer.prepend(panel);

  const mobile = matchMedia('(max-width: 700px)');
  const workingHost = workingTag.parentElement;
  const primary = (agent?.role?.id || agent?.role_id) === 'ordubashy';
  const identity = primary ? agent : {display_name: 'Ordubashy', role: {id: 'ordubashy'}};
  panel.querySelector('.wfpanel-focus-icon').innerHTML = identityAvatar('agent', identity.display_name || identity.name || 'Ordubashy', identity);
  const meter = el('span', 'wfpanel-usage');
  let open = true, disposed = false, pending = false, last = 0, version = 0;
  let activity = null, activityHome = null;
  const active = () => !disposed && !mobile.matches && !document.hidden && visible();

  const placeActivity = () => {
    if (!activity) return;
    const inPanel = !mobile.matches && primary;
    if (inPanel && activity.parentNode !== panel) panel.insertBefore(activity, expanded);
    else if (!inPanel && activity.parentNode !== activityHome) activityHome.append(activity);
  };
  const placeWorkingTag = () => {
    if (mobile.matches || !primary) workingHost.prepend(workingTag);
    else contextRow.insertBefore(workingTag, head);
    placeActivity();
  };
  const paintDurations = () => {
    if (!open || !active()) return;
    const now = Date.now();
    list.querySelectorAll('.wfpanel-session-duration').forEach(node => node.textContent = sessionDuration(Number(node.dataset.startedMs), now));
  };
  const paint = () => {
    head.setAttribute('aria-expanded', String(open));
    head.setAttribute('aria-label', (open ? 'Collapse' : 'Expand') + ' sessions');
    panel.classList.toggle('wfpanel-collapsed', !open);
    expanded.hidden = !open;
    panel.hidden = false;
    paintDurations();
    onChange();
  };

  const separator = () => {
    const dot = el('span', 'wfpanel-session-sep', {textContent: ' · '});
    dot.setAttribute('aria-hidden', 'true');
    return dot;
  };
  // Returns the row and its state mark, which the caller fills and appends.
  const startRow = (item, meta, tip, running) => {
    const node = el('div', 'wfpanel-agent');
    node.dataset.sessionId = item.id;
    const name = el('button', 'quiet wfpanel-session-title', {type: 'button', textContent: item.title, title: tip});
    name.addEventListener('click', event => { event.stopPropagation(); openSession(item); });
    node.append(el('span', 'wfpanel-agent-mark', {innerHTML: identityAvatar('agent', item.title, meta, item.title)}), name, separator());
    const state = el('span', 'wfpanel-session-state');
    if (running) {
      state.setAttribute('aria-label', 'running'); state.title = 'running';
      state.innerHTML = '<span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
    }
    return {node, state};
  };
  // `watcher` is that key of GET /api/root/sessions.
  const watcherRow = watcher => {
    const run = watcher.last_run, running = watcher.state === 'running';
    let tip = '';
    if (run) {
      const when = sessionStartTime(run.finished_at);
      const outcome = run.state !== 'done' ? 'did not finish' : run.items ? `${run.items} item${run.items === 1 ? '' : 's'} sent` : 'nothing found';
      tip = `Last run${when && ' ' + when}: ${outcome}`;
    }
    const {node, state} = startRow({id: watcher.id, title: 'Watcher', watcher: true}, {agent_id: watcher.id, role: {id: 'watcher'}}, tip, running);
    if (!running) {
      const next = sessionStartTime(watcher.next_run_at);
      state.textContent = watcher.state === 'queued' ? 'starting soon' : watcher.state === 'no_client' ? 'waiting for Claude Code or Codex'
        : watcher.state === 'off' ? 'off' : next ? `next ${next}` : 'waiting';
    }
    node.append(state);
    return node;
  };
  const sessionRow = (item, now) => {
    const title = item.title || 'Session', running = item.state === 'running';
    const {node, state} = startRow({...item, title}, {agent_id: item.id, seed: item.id}, title, running);
    if (!running) {
      state.textContent = item.state.replaceAll('_', ' ');
      if (item.reason) state.title = item.reason;
    }
    const started = sessionStartTime(item.created_at);
    if (started) node.append(el('span', 'wfpanel-session-time', {textContent: started}), separator());
    node.append(state);
    const startMs = Date.parse(item.started_at || item.created_at || ''), duration = sessionDuration(startMs, now);
    if (duration) {
      const span = el('span', 'wfpanel-session-duration', {textContent: duration});
      span.dataset.startedMs = String(startMs);
      node.append(span);
    }
    return node;
  };
  const paintSessions = (items, watcher) => {
    const {scrollTop} = expanded, now = Date.now();
    const created = item => Date.parse(item.created_at) || 0;
    const rows = items.filter(item => item.state !== 'ended' && item.state !== 'crashed')
      .sort((a, b) => created(b) - created(a)).map(item => sessionRow(item, now));
    if (!rows.length) rows.push(el('div', 'wfpanel-none', {textContent: watcher ? 'No other sessions' : 'No active sessions'}));
    if (watcher) rows.unshift(watcherRow(watcher));
    // A repaint keeps the keyboard on the row it was on.
    const held = list.contains(document.activeElement) && document.activeElement.closest('.wfpanel-agent')?.dataset.sessionId;
    list.replaceChildren(...rows);
    if (held) list.querySelector(`[data-session-id="${CSS.escape(held)}"] .wfpanel-session-title`)?.focus({preventScroll: true});
    expanded.scrollTop = scrollTop;
    onChange();
  };
  const refresh = async (force = false) => {
    if (!active() || !open || pending || (!force && Date.now() - last < 12000)) return;
    last = Date.now(); pending = true;
    const mine = ++version, stale = () => mine !== version || !active() || !open;
    try {
      const response = await api('/root/sessions?state=active');
      if (stale()) return;
      const {sessions, watcher} = coreData(response) || {};
      if (!Array.isArray(sessions)) throw Error('Invalid sessions response');
      paintSessions(sessions, watcher);
    } catch {
      if (stale()) return;
      list.textContent = 'Sessions unavailable'; onChange();
    } finally {
      if (mine === version) pending = false;
    }
  };

  placeWorkingTag(); paint();
  panel.onclick = event => {
    if (event.target.closest('.mchat-activity, .wfpanel-session-title')) return;
    // Selecting text in the strip must not toggle it; the chevron button always does.
    const selection = window.getSelection();
    if (!event.target.closest('.wfpanel-head') && selection && !selection.isCollapsed && panel.contains(selection.anchorNode)) return;
    open = !open; version++; pending = false;
    paint(); refresh(true);
  };
  queueMicrotask(() => refresh());
  const timers = [setInterval(() => refresh(), 12000), setInterval(paintDurations, 15000)];
  const onVisible = () => { if (!document.hidden) { paintDurations(); refresh(); } };
  const onResize = () => { placeWorkingTag(); onChange(); refresh(true); };
  document.addEventListener('visibilitychange', onVisible);
  mobile.addEventListener('change', onResize);
  return {
    refresh,
    show() { panel.hidden = false; },
    hostActivity(line) {
      if (disposed || activity === line) return;
      activity = line; activityHome = line.parentNode; placeActivity();
    },
    // usage: {tokens, window}; only the primary chat shows the meter.
    paintActivity(usage) {
      if (disposed) return;
      const counts = [usage?.tokens, usage?.window];
      const dots = activity && !activity.hidden && activity.querySelector('.mchat-dots');
      const anchor = dots || (!mobile.matches && workingTag);
      if (!primary || !anchor || !counts.every(n => Number.isSafeInteger(n) && n > 0)) return meter.remove();
      meter.textContent = counts.map(n => Math.round(n / 1000).toLocaleString('en-US') + 'k').join(' / ');
      meter.title = 'Context used / model window (tokens)';
      if (anchor.nextElementSibling !== meter) anchor.after(meter);
    },
    dispose() {
      disposed = true; version++; meter.remove();
      if (activity?.parentNode === panel) activityHome.append(activity);
      timers.forEach(clearInterval);
      document.removeEventListener('visibilitychange', onVisible); mobile.removeEventListener('change', onResize);
      workingHost.prepend(workingTag); panel.remove();
    },
  };
}
