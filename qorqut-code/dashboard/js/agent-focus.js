const AGFOCUS_POLL_MS = 60000;
function agfocusPath(p) { return `/me/agents/${encodeURIComponent(p.agentId)}/focus`; }
function agfocusText(el, value) { if (el && el.textContent !== value) el.textContent = value; }
const agfocusNotes = () => typeof focusJournal !== 'undefined' ? focusJournal : null;

// Mounts the launcher row (or the plain attention queue) and the signoff queue; returns their disposer.
function agfocusQueueMount(p, queue) {
  const strip = p.focusSurfaces = agpadFocusSurfaces(p) && typeof agfocusSurfacesMount === 'function' ? agfocusSurfacesMount(p, queue) : null;
  const disposeAttention = strip ? () => { strip.dispose(); if (p.focusSurfaces === strip) p.focusSurfaces = null; }
    : typeof attentionQueue !== 'undefined' ? attentionQueue.mount(queue) : () => {};
  const signoffs = strip?.signoffHost || document.createElement('section');
  if (!strip) {
    signoffs.className = 'focus-signoff-queue';
    signoffs.setAttribute('aria-label', 'Signoff queue');
    signoffs.hidden = true;
    queue.after(signoffs);
  }
  const disposeSignoffs = typeof attentionQueue !== 'undefined' ? attentionQueue.mountSignoffs(signoffs) : () => {};
  return () => {
    disposeAttention();
    disposeSignoffs();
    if (!strip) signoffs.remove();
  };
}

function agfocusMount(p) {
  const body = $('#agpad-body', p.el);
  body.innerHTML = `<div class="agfocus"><p class="agfocus-error" role="alert" hidden></p><section class="attention-queue" aria-label="New attention"></section><section class="agfocus-surface" aria-label="Browser, Desktop or Calendar" hidden><div class="agfocus-surface-bar"><button type="button" class="agfocus-close" data-surface-close aria-label="Close"><svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg><span>Close</span></button><span class="agfocus-surface-title"></span></div><div class="agfocus-surface-body"></div></section><div class="agfocus-layout"><div class="agfocus-notes"></div><aside class="agfocus-dock" aria-label="Selected record" hidden><div class="agfocus-dock-content"></div></aside></div></div>`;
  const board = p.focusMount = $('.agfocus', body);
  const disposeQueue = agfocusQueueMount(p, board.querySelector('.attention-queue'));
  p.focusWorkspacePaired = false;
  p.focusWorkspace = recordWorkspaceMount($('.agfocus-dock-content', board), agfocusWorkspaceOptions(p));
  const hooks = {agentWorkspacePairedUnavailable: source => p.focusWorkspace?.invalidate?.(source) ?? false,
    agentWorkspacePairedReference: ref => agfocusOpenPairedReference(p, ref), agentWorkspacePairedClose: () => p.focusWorkspace?.close?.()};
  Object.assign(window, hooks);
  const disposeNotes = agfocusNotes()?.mount(p, board) || (() => {});
  $('[data-surface-close]', board).onclick = () => agpadSurfaceClose(p);
  const escape=event=>{
    if (event.key !== 'Escape' || document.querySelector('.overlay')) return;
    const expansion = p.surface?.kind === 'expansion';
    if (!expansion && (p.surface || !p.focusWorkspace?.isOpen?.())) return;
    event.preventDefault();
    event.stopPropagation();
    void (expansion ? agpadSurfaceClose(p) : p.focusWorkspace?.close());
  };
  document.addEventListener('keydown',escape);
  p.workspaceDispose = () => {
    disposeQueue();
    document.removeEventListener('keydown', escape);
    disposeNotes();
    p.focusWorkspace?.dispose();
    p.focusWorkspace = null;
    for (const [name, hook] of Object.entries(hooks)) if (window[name] === hook) delete window[name];
    p.focusMount = null;
  };
  p.nextFocus = Date.now() + AGFOCUS_POLL_MS;
  agfocusPaint(p);
  agfocusOpenLinkedItem(p);
}

function agfocusTick(p) {
  if (p.view === 'focus' && Date.now() >= (p.nextFocus || 0)) agfocusRefresh(p);
}
function agfocusRefresh(p) {
  if (!agpadActive(p) || !p.focusMount?.isConnected) return;
  p.nextFocus = Date.now() + AGFOCUS_POLL_MS;
  p.focusWorkspace?.refresh?.();
  void agfocusNotes()?.load(p);
  agfocusPaint(p);
}
function agfocusPaint(p) {
  if (typeof attentionQueue !== 'undefined') attentionQueue.paintSignoffs();
  const tab = $('[data-v="focus"]', p.el);
  tab?.classList.toggle('agfocus-attention', p.focus?.browser?.state === 'pending');
  tab?.removeAttribute('title');
  agfocusDesktopTab(p);
  const host = p.view === 'focus' && $('.agfocus', p.el);
  if (!host) return;
  const error = $('.agfocus-error', host);
  agfocusText(error, p.focusError || '');
  error.hidden = !p.focusError;
}

function agfocusLeftChatReady() {
  if (window.parent !== window) return typeof window.parent.agentWorkspacePairedRecord === 'function';
  return typeof globalAgentViewActive !== 'undefined' && typeof globalAgentViewActive?.selectPairedSource === 'function';
}
async function agfocusWorkspaceMode(p, paired) {
  paired = !!paired && p.workspaceRole === 'ordubashy';
  if (p.focusWorkspacePaired === paired && p.focusWorkspace?.alive?.()) return true;
  const previous = p.focusWorkspace;
  if (previous?.alive?.() && previous.isOpen?.()) {
    await previous.close();
    if (previous.isOpen?.()) return false;
  }
  previous?.dispose?.();
  const board = p.focusMount;
  if (!board?.isConnected) return false;
  p.focusWorkspacePaired = paired;
  p.focusWorkspace = recordWorkspaceMount($('.agfocus-dock-content', board), agfocusWorkspaceOptions(p));
  return true;
}
function agfocusShowDock(p) {
  const board = p.focusMount;
  if (!board?.isConnected) return null;
  if (!p.focusWorkspace?.alive?.()) p.focusWorkspace = recordWorkspaceMount($('.agfocus-dock-content', board), agfocusWorkspaceOptions(p));
  const dock = $('.agfocus-dock', board), layout = $('.agfocus-layout', board);
  if (dock.hidden) p.focusLayoutScroll = layout?.scrollTop || 0;
  dock.hidden = false;
  layout.classList.add('agfocus-record-open');
  board.classList.add('agfocus-record-open');
  return dock;
}
function agfocusClearSelection(p) {
  const board = p.focusMount;
  p.focusWorkspacePaired = false;
  if (!board?.isConnected) return;
  const layout = $('.agfocus-layout', board);
  $('.agfocus-dock', board).hidden = true;
  board.classList.remove('agfocus-record-open');
  layout.classList.remove('agfocus-record-open');
  if (p.focusLayoutScroll != null && !p.surface) layout.scrollTop = p.focusLayoutScroll;
  p.focusLayoutScroll = null;
}
function agfocusWorkspaceOptions(p) {
  const replies = () => { if (typeof replyNotifications !== 'undefined') void replyNotifications.refresh?.(); };
  return {entry: 'focus', paired: !!p.focusWorkspacePaired && p.workspaceRole === 'ordubashy', independentChat: true,
    onPairedSource: (record, parentTable) => agfocusPairedSource(record, parentTable),
    visible: () => agpadActive(p) && p.view === 'focus' && p.focusMount && !p.focusMount.hidden,
    onClose: () => agfocusClearSelection(p),
    onRead: replies, onUnread: replies};
}
function agfocusPairedSource(record, parentTable) {
  const source = record?.source;
  if (!source) return window.parent?.agentWorkspacePairedRecord?.(window, null, null) ?? true;
  const table = parentTable ? {type: 'table', id: parentTable.id, project_id: parentTable.project_id ?? null} : null;
  const chosen = {type: source.type, id: source.id, project_id: source.project_id ?? null, label: record.label || source.label || null};
  if (window.parent !== window && typeof window.parent.agentWorkspacePairedRecord === 'function') return window.parent.agentWorkspacePairedRecord(window, chosen, table);
  return window.agentWorkspacePairedRecord?.(window, chosen, table) ?? true;
}
async function agfocusOpenPairedReference(p, ref) {
  return ref?.type === 'task' ? agentOpenRecordReference(ref) : agfocusOpenRecord(p, ref);
}
async function agfocusOpenRecord(p, ref) {
  if (p.surface) { await agpadSurfaceClose(p); if (p.surface || _agpad !== p) return false; }
  if (!ref?.type || !ref.id) return false;
  const {type, id, project_slug, project_name, label, resource_type, task_type, revision} = ref;
  const target = rwRecordFromItem({source: {type, id, project_id: ref.project_id ?? null, project_slug, project_name, label, state: ref.state, resource_type, task_type, revision}},
    {can_thread: ref.can_thread});
  if (!target) return false;
  if (target.scopeMissing) { say('This project is not available to you.', {at: document.querySelector('.agpad'), error: true}); return false; }
  const above = ref.parent_table || ref.crm_parent;
  const parentTable = target.source.type === 'task' && above?.type === 'table' && above.id
    ? {type: 'table', id: above.id, project_id: above.project_id ?? null, label: above.label || above.title || 'CRM'} : null;
  if (!await agfocusWorkspaceMode(p, true)) return false;
  agfocusShowDock(p);
  if (!p.focusWorkspace?.alive?.()) return false;
  return p.focusWorkspace.navigate(target, {parentTable});
}
// A one-time canonical Task link: validated whole, then consumed; it never falls back to another scope or record.
async function agfocusOpenTaskLink(p, url) {
  const route = openTaskRoute(url.search);
  const consume = () => { url.search = ''; history.replaceState(null, '', url); };
  const fail = message => { if (agpadActive(p)) { p.focusError = p.focusLinkError = message; agfocusPaint(p); } };
  const refuse = message => { consume(); fail(message); };
  if (route.invalid || url.searchParams.has('focus_item')) return refuse('This record link is not valid.');
  const located = route.projectId === undefined, slugOf = id => (state.projects || []).find(b => b.id === id || b.project_id === id)?.slug || null;
  let slug = null;
  if (!located && route.projectId !== null) {
    slug = slugOf(route.projectId);
    if (!slug) return refuse('This project is unavailable.');
  }
  consume();
  try {
    const data = located ? coreData(await post('/root/operations/tasks_get', {task_id: route.taskId})) : await crmCall(slug, 'tasks_get', {task_id: route.taskId});
    if (!agpadActive(p) || p.view !== 'focus' || !p.focusMount?.isConnected) return;
    const {task} = data;
    if (!task) throw new Error('missing');
    const projectId = located ? task.project_id ?? null : route.projectId;
    if (located && projectId !== null) {
      slug = slugOf(projectId);
      if (!slug) throw new Error('missing');
    }
    const record = rwRecordFromItem({source: {type: 'task', id: task.id, project_id: projectId, project_slug: slug, label: task.title, task_type: task.task_type, state: task.status}}, {can_thread: true});
    if (!record || record.scopeMissing) throw new Error('missing');
    if (!await agfocusWorkspaceMode(p, false)) return;
    agfocusShowDock(p);
    await p.focusWorkspace?.open(record, {root: true});
  } catch (_) {
    fail('This record is unavailable.');
  }
}
async function agfocusOpenLinkedItem(p) {
  const url = new URL(location.href), has = name => url.searchParams.has(name);
  if (typeof openTaskRoute === 'function' && has('open_task')) return agfocusOpenTaskLink(p, url);
  if (has('table_id')) {
    const route = tableViewRoute(url.search);
    url.search = '';
    history.replaceState(null, '', url);
    if (!route) { p.focusError = p.focusLinkError = 'This table link is not valid.'; agfocusPaint(p); return; }
    return agfocusOpenRecord(p, {type: 'table', id: route.tableId, project_id: route.projectId ?? null, resource_type: 'data_tables'});
  }
  if (has('focus_item')) { url.searchParams.delete('focus_item'); history.replaceState(null, '', url); }
}

function agfocusDesktopTab(p) {
  const chip = $('[data-focus-surface="desktop"]:not([aria-disabled="true"])', p.el);
  const target = chip || (p.workspaceRole === 'ordubashy' ? $('[data-v="browser"]', p.el) : null);
  if (!target) return;
  const pending = p.focus?.browser?.state === 'pending';
  target.dataset.attention = pending ? 'true' : 'false';
  target.setAttribute('aria-label', chip ? (pending ? 'Desktop, input requested' : 'Desktop') : pending ? 'Browser, desktop input requested' : 'Browser');
  if (!chip) target.removeAttribute('title');
}

async function agfocusDone(p, requestId, host, draft) {
  if (draft.sending) return;
  draft.sending = true;
  const button = $('.agfocus-done', host), input = $('.agfocus-note', host), error = $('.agfocus-done-error', host);
  button.disabled = input.disabled = true;
  error.hidden = true;
  try {
    if (!draft.submission) {
      const current = coreData(await api(agfocusPath(p)));
      if (current.browser?.request_id !== requestId || current.browser.state !== 'pending') throw new Error('This input request changed. Refresh Focus.');
      draft.submission = {request_id: requestId, note: draft.note};
    }
    coreData(await post(agfocusPath(p) + '/done', draft.submission));
    p.nextFocus = 0;
    await agfocusRefresh(p);
    const completion = host.isConnected && host.querySelector('.agfocus-desktop-completion');
    if (completion) completion.innerHTML = '<p class="muted agfocus-desktop-success">Input sent to Ordubashy.</p>';
  } catch (e) {
    if (host.isConnected) { error.hidden = false; error.textContent = e.message; button.textContent = 'Retry same response'; }
    p.nextFocus = 0;
  } finally {
    draft.sending = false;
    if (button.isConnected) button.disabled = false;
    if (input.isConnected) input.disabled = !!draft.submission;
  }
}

function agfocusURL(value) {
  try {
    if (!value || /\s/.test(value)) return null;
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch (_) { return null; }
}
function agfocusDisplayDimension(value) {
  const size = /^\d+$/.test(value || '') ? Number(value) : 0;
  return Number.isSafeInteger(size) && size > 0 && size <= 32768 ? size : null;
}
function agfocusDesktopURL(value) {
  const safe = agfocusURL(value);
  if (!safe) return null;
  const url = new URL(safe);
  const [width, height] = ['qorqut_width', 'qorqut_height'].map(name => {
    const size = agfocusDisplayDimension(url.searchParams.get(name));
    url.searchParams.delete(name);
    return size;
  });
  return {url: url.href, width: width && height ? width : null, height: width && height ? height : null};
}

// The largest box of the display's aspect ratio in the room given; all the room when that size is unknown.
function agfocusDesktopFit(availableWidth, availableHeight, displayWidth, displayHeight) {
  let width = Math.max(0, availableWidth), height = Math.max(0, availableHeight);
  if (displayWidth && displayHeight) {
    const scale = Math.min(width / displayWidth, height / displayHeight);
    width = displayWidth * scale;
    height = displayHeight * scale;
  }
  return {width, height};
}
// Sizes the desktop frame to the room left in its pane, at display's aspect ratio. detail: {host, minHeight, onDispose}.
function agfocusDesktopFrameFit(detail, display) {
  const frame = $('.agfocus-desktop-frame', detail.host);
  if (!frame) return;
  const body = detail.host.closest('.tbody') || detail.host.parentElement;
  let request = 0;
  const fit = () => {
    request = 0;
    if (!frame.isConnected) return;
    const box = frame.getBoundingClientRect(), bodyBox = body?.getBoundingClientRect() || box;
    const style = getComputedStyle(detail.host), px = value => parseFloat(value) || 0;
    const completion = $('.agfocus-desktop-completion', detail.host);
    const bottom = px(body && getComputedStyle(body).paddingBottom) + px(style.paddingBottom);
    const footer = completion?.getBoundingClientRect().height || 0;
    const {width, height} = agfocusDesktopFit(Math.max(0, detail.host.clientWidth - px(style.paddingLeft) - px(style.paddingRight)),
      Math.max(detail.minHeight || 0, bodyBox.bottom - bottom - box.top - (body?.scrollTop || 0) - footer - (completion ? 10 : 0)), display.width, display.height);
    frame.style.width = `${width}px`;
    frame.style.height = `${height}px`;
  };
  const schedule = () => { request ||= requestAnimationFrame(fit); };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(schedule) : null;
  observer?.observe(detail.host);
  if (body && body !== detail.host) observer?.observe(body);
  for (const element of detail.host.querySelectorAll('.agfocus-desktop-help,.agfocus-desktop-completion')) observer?.observe(element);
  window.addEventListener('resize', schedule);
  detail.onDispose(() => {
    if (request) cancelAnimationFrame(request);
    observer?.disconnect();
    window.removeEventListener('resize', schedule);
  });
  schedule();
}

function agfocusDesktopBar(p, ctx) {
  return ctx ? '' : `<div class="agbrowser-bar">${agbrowserModeToggle(p, 'desktop')}<span class="agbrowser-actions">${agbrowserReconnectButton('data-desktop-retry')}</span></div>`;
}
function agfocusDesktopError(p, body, message, ctx = null) {
  body.innerHTML = `<section class="agfocus-desktop-view">${agfocusDesktopBar(p, ctx)}<p class="ferr" role="alert">${esc(message)}</p></section>`;
  const retry = $('[data-desktop-retry]', body);
  if (retry) retry.onclick = () => agfocusDesktop(p, true, ctx);
  agbrowserWireMode(p, body);
}

// ctx is a Focus surface's mount context; without one the pane body is the host.
async function agfocusDesktop(p, reconnect = false, ctx = null) {
  const body = ctx ? ctx.host : $('#agpad-body', p.el);
  const live = () => ctx ? ctx.current() : agpadActive(p) && p.view === 'desktop';
  if (!body || !live()) return;
  if (ctx) ctx.reset(); else { p.workspaceDispose?.(); p.workspaceDispose = null; }
  const request = p.desktopRequest = (p.desktopRequest || 0) + 1;
  ctx?.onDispose(() => { p.desktopRequest++; });
  const note = text => { body.innerHTML = `<section class="agfocus-desktop-view">${agfocusDesktopBar(p, ctx)}<p class="muted" role="status">${text}</p></section>`; };
  const wire = root => {
    const retry = $('[data-desktop-retry]', root);
    if (retry) retry.onclick = () => agfocusDesktop(p, true, ctx);
    agbrowserWireMode(p, root);
  };
  note('Connecting to Ordubashy’s desktop…');
  agbrowserWireMode(p, body);
  const current = () => live() && p.desktopRequest === request && body.isConnected;
  let data, surfaces;
  try {
    [data, surfaces] = await Promise.all([api(agfocusPath(p)).then(coreData), agbrowserSurfaces(p, reconnect)]);
    if (!current()) return;
    p.focus = data;
    agfocusDesktopTab(p);
  } catch (error) {
    if (current()) agfocusDesktopError(p, body, error.message, ctx);
    return;
  }
  const surface = surfaces.desktop, desktop = surface && agfocusDesktopURL(surface.url);
  if (!desktop) {
    note('No desktop is set up. Add its address as DESKTOP_CONTROL_URL in Settings, under Environment.');
    return wire(body);
  }
  if (surface.width && surface.height) { desktop.width = surface.width; desktop.height = surface.height; }
  p.focusDrafts ||= new Map();
  const {browser} = data, pending = browser?.state === 'pending', requestId = browser?.request_id;
  let draft = requestId ? p.focusDrafts.get(requestId) : null;
  if (requestId && !draft) p.focusDrafts.set(requestId, draft = {note: ''});
  body.innerHTML = `<section class="agfocus-desktop-view">${agfocusDesktopBar(p, ctx)}<div class="agfocus-desktop-help agfocus-desktop-notes"></div><iframe class="agfocus-reference-frame agfocus-desktop-frame" aria-label="Desktop control" referrerpolicy="no-referrer" allow="clipboard-read; clipboard-write; fullscreen"></iframe>${
    pending ? '<div class="agfocus-desktop-completion"><label>Note for Ordubashy <span class="muted">(optional)</span><textarea class="inp agfocus-note" rows="2" maxlength="4000"></textarea></label><button class="btn agfocus-done" type="button">I’m done</button><p class="agfocus-done-error" role="alert" hidden></p><p class="muted">Input completion only. This does not approve a signoff.</p></div>' : ''}</section>`;
  const host = $('.agfocus-desktop-view', body), help = $('.agfocus-desktop-notes', host);
  const line = (tag, text) => { const node = document.createElement(tag); node.textContent = text; help.appendChild(node); };
  line('strong', browser?.prompt || 'Desktop control');
  if (browser?.app || browser?.tab) line('p', [browser.app, browser.tab].filter(Boolean).join(' · '));
  line('p', pending ? 'Complete the input in the desktop, then click “I’m done”.' : (browser?.note || 'No browser input is currently pending.'));
  wire(host);
  const frame = $('.agfocus-desktop-frame', host), disposers = [];
  frame.dataset.surface = surface.id;
  frame.src = desktop.url;
  const dispose = () => { disposers.splice(0).forEach(fn => fn()); frame.src = 'about:blank'; frame.remove(); };
  if (ctx) ctx.onDispose(dispose); else p.workspaceDispose = dispose;
  agfocusDesktopFrameFit({host, minHeight: ctx?.minHeight, onDispose: fn => disposers.push(fn)}, desktop);
  if (!pending) return;
  const input = $('.agfocus-note', host);
  input.value = draft.note;
  input.disabled = !!draft.submission;
  input.oninput = () => { draft.note = input.value; };
  $('.agfocus-done', host).onclick = () => agfocusDone(p, requestId, host, draft);
}

function agfocusDesktopMount(p, ctx = null) {
  p.focusDrafts ||= new Map();
  agfocusDesktop(p, false, ctx).catch(error => {
    const body = ctx ? ctx.host : $('#agpad-body', p.el);
    if (body && (ctx ? ctx.current() : p.view === 'desktop')) agfocusDesktopError(p, body, error.message, ctx);
  });
}
