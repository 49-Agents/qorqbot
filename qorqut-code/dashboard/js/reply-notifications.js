const replyNotifications = (() => {
  const SEEN_KEY = 'reply-notifications:seen';
  let cursor = null, brought = false, loaded = false, inflight = null, trailing = false, items = [], signature = '', seen = new Set(), timer;
  try { seen = new Set(JSON.parse(sessionStorage.getItem(SEEN_KEY) || '[]')); } catch (_) {}
  // null until the first read succeeds.
  const unread = agentId => loaded
    ? items.some(item => (item.chat === true || item.kind === 'thread') && item.unread && item.agent_id === agentId) : null;
  const eligible = id => primaryAgent(globalAgentProfile(id));

  // The phone's Chat button gets a dot while the Screens side hides that agent's reply.
  function paintDots() {
    const chat = document.querySelectorAll('[data-phone-chat]')[0];
    if (!chat) return;
    const agent = chat.closest('.agsplit.phone-show-work')?.dataset.workspaceAgent;
    let dot = chat.querySelector(':scope > .chat-unread-dot');
    if (!agent || !eligible(agent) || !unread(agent)) {
      dot?.remove();
      chat.removeAttribute('aria-description');
      return;
    }
    if (!dot) {
      dot = document.createElement('span');
      dot.className = 'chat-unread-dot';
      chat.appendChild(dot);
    }
    dot.setAttribute('role', 'img');
    dot.setAttribute('aria-label', 'Unread reply');
    chat.setAttribute('aria-description', 'Unread reply');
  }

  async function open(item) {
    const {agent_id: agentId} = item;
    if (item.kind === 'global') return void await agentsOpen(agentId, {chat: true});
    await loadGlobalAgentProfiles().catch(() => {});
    // Record threads exist only with Ordubashy; anything else is an old peer link with nothing to write to.
    if (globalAgentProfile(agentId)?.role?.id !== 'ordubashy') {
      await window.focusExpansion.open({title: 'Thread unavailable', agentId, mount(host) {
        const message = document.createElement('p');
        message.className = 'reply-notification-retired';
        message.setAttribute('role', 'status');
        message.textContent = 'This agent thread on a record is no longer available. Record conversations are with Ordubashy only.';
        host.append(message);
        return () => { message.remove(); void refresh(); };
      }});
      return;
    }
    await window.focusExpansion.open({title: `${item.agent_name} · ${item.source.type} thread`, agentId, mount(host, session) {
      const {type, id, project_id} = item.source;
      const conversation = conversationMount(host, {type, id, project: item.project, project_id});
      session.setBeforeLeave(async () => !conversation.state.sending);
      conversation.expand();
      return () => { conversation.dispose(); void refresh(); };
    }});
  }

  // Key order must not count as a change.
  const canonical = value => JSON.stringify(value, (_, v) => v && typeof v === 'object' && !Array.isArray(v)
    ? Object.fromEntries(Object.keys(v).sort().map(key => [key, v[key]])) : v);
  // The first read is only a baseline; a chat already on screen needs no desktop alert.
  function announce(item, first) {
    if (first || !eligible(item.agent_id)) return;
    if (item.chat === true && typeof globalChatReadable === 'function' && globalChatReadable(item.agent_id)) return;
    if (typeof desktopNotify !== 'undefined')
      desktopNotify.send({kind: 'replies', title: item.agent_name, body: item.text, tag: 'reply:' + item.id, onClick: () => open(item)});
  }
  async function load() {
    // what the change stream brought is the answer without the cursor
    const whole = cursor === null || brought;
    brought = false;
    try {
      const [response] = await Promise.all([api('/root/reply-notifications' + (whole ? '' : '?communications_after=' + cursor)),
        loadGlobalAgentProfiles()]);
      const data = coreData(response);
      const first = !loaded, next = data.items || [], nextSignature = canonical(next);
      const changed = first || nextSignature !== signature;
      items = next; signature = nextSignature; loaded = true;
      for (const item of items) {
        if (seen.has(item.id)) continue;
        seen.add(item.id);
        announce(item, first);
      }
      // Agent-to-agent traffic is never shown; the cursor advances only to keep the feed paged.
      const feed = data.communications;
      if (feed && Number.isSafeInteger(feed.next_cursor)) {
        cursor = Math.max(cursor ?? 0, feed.next_cursor);
        if (feed.has_more) trailing = true;
      }
      seen = new Set([...seen].slice(-1000));
      try { sessionStorage.setItem(SEEN_KEY, JSON.stringify([...seen])); } catch (_) {}
      if (changed) {
        paintDots();
        document.dispatchEvent(new Event('reply-notifications-changed'));
      }
    } catch (_) {}
  }
  // One read at a time; a refresh() during it queues exactly one more, timer ticks none.
  function run() {
    inflight = (async () => {
      try {
        do { trailing = false; await load(); } while (trailing);
      } finally {
        inflight = null;
        clearTimeout(timer);
        timer = setTimeout(poll, document.hidden ? 30000 : 10000);
      }
    })();
    return inflight;
  }
  function poll() {
    if (inflight) return inflight;
    if (!tabHiddenFor('replies')) return run();
    clearTimeout(timer);
    timer = setTimeout(poll, 30000);
  }
  function refresh() {
    if (!inflight) return run();
    trailing = true;
    return inflight;
  }
  onTabBack(() => void refresh(), {focus: false});
  const live = typeof liveViews !== 'undefined';
  if (typeof onChange === 'function') onChange(['attention'], null, () => { if (!live || !liveViews.fed('reply-notifications')) void refresh(); });
  // a hidden tab keeps to its own pace
  if (live) liveViews.on('reply-notifications', () => { if (!document.hidden) { brought = true; void refresh(); } });
  return {start: poll, refresh, paint: paintDots, open};
})();
