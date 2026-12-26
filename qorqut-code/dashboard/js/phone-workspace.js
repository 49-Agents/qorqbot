function mountPhoneWorkspace(root) {
  const media = matchMedia('(max-width:700px), (max-width:960px) and (max-height:500px) and (pointer:coarse)');
  const viewport = window.visualViewport, bar = document.createElement('div');
  bar.className = 'phone-switch';
  bar.innerHTML = '<button type="button" class="phone-work-nav" data-phone-work-nav aria-haspopup="true" aria-expanded="false" aria-label="Screens"><span class="phone-work-nav-icon"></span><svg class="phone-work-nav-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></button><strong></strong><button type="button" data-phone-chat aria-controls="global-agent-chat">Chat</button><button type="button" data-phone-work aria-controls="agpad">Screens</button>';
  root.prepend(bar);
  const [chat, work, views] = ['chat', 'work', 'work-nav'].map(name => bar.querySelector(`[data-phone-${name}]`));
  const pane = root.querySelector('.agpad'), session = root.querySelector('.global-agent-session');
  const agent = () => root.dataset.workspaceAgent || '';
  const onWork = () => history.state?.phoneWork === agent();
  const paintReplies = () => { if (typeof replyNotifications !== 'undefined') replyNotifications.paint(); };
  const unstyle = (...names) => names.forEach(name => root.style.removeProperty(`--phone-${name}`));
  let active = onWork(), frame, head, shownView;
  const size = () => {
    if (!media.matches || !viewport || viewport.scale !== 1) return unstyle('height', 'top');
    const zoom = Number(document.documentElement.style.zoom) || 1;
    const feed = session.querySelector('.gchat-scroll');
    const follow = feed?.clientHeight && feed.scrollHeight - feed.scrollTop - feed.clientHeight < 48;
    root.style.setProperty('--phone-height', viewport.height / zoom + 'px');
    root.style.setProperty('--phone-top', viewport.offsetTop / zoom + 'px');
    if (follow) feed.scrollTop = feed.scrollHeight;
  };
  const render = () => {
    const compact = media.matches, available = !root.matches('.pad-off,.overseer-gated') && !pane.hidden;
    const showWork = compact && available && active;
    root.classList.toggle('phone-compact', compact);
    root.classList.toggle('phone-show-work', showWork);
    bar.hidden = !compact || !available;
    chat.setAttribute('aria-pressed', String(!showWork));
    work.setAttribute('aria-pressed', String(showWork));
    if (!showWork) openViews(false);
    size();
  };
  const tabsSeen = new MutationObserver(paintViews);
  function listLine(name, label, run) {
    const line = document.createElement('button');
    line.type = 'button';
    line.className = 'phone-list-line';
    line.setAttribute(`data-phone-${name}`, '');
    line.textContent = label;
    line.onclick = () => { openViews(false); run(); };
    return line;
  }
  function paintViews() {
    const next = pane.querySelector(':scope > .thead');
    if (next !== head) {
      head = next;
      tabsSeen.disconnect();
      tabsSeen.observe(pane, {childList: true});
      if (head) tabsSeen.observe(head, {subtree: true, attributes: true, attributeFilter: ['class', 'data-attention']});
    }
    if (head && !head.querySelector('[data-phone-settings]')) {
      head.append(listLine('watcher', 'Watcher', () => { root.phoneOpenChat(); void root.openWatcher(); }),
        listLine('settings', 'Settings', () => goGlobalTab('settings')));
    }
    const watcher = head?.querySelector('[data-phone-watcher]');
    if (watcher) watcher.hidden = !globalWatcher();
    const tabs = head ? [...head.querySelectorAll('.ttab')] : [];
    const on = tabs.find(tab => tab.classList.contains('on')) || tabs[0];
    views.hidden = !tabs.length;
    if (!tabs.length) openViews(false);
    if (tabs.some(tab => tab.dataset.attention === 'true')) views.dataset.attention = 'true';
    else delete views.dataset.attention;
    const label = on?.getAttribute('aria-label') || '';
    const key = on ? `${on.dataset.v}|${label}` : '';
    if (key === shownView) return;
    shownView = key;
    views.querySelector('.phone-work-nav-icon').innerHTML = on?.querySelector('svg')?.outerHTML || '';
    views.setAttribute('aria-label', label ? `Screens, ${label} selected` : 'Screens');
  }
  const menuOpen = () => root.classList.contains('phone-work-nav-open');
  const focus = node => node?.focus({preventScroll: true});
  function openViews(value) {
    if (value === menuOpen()) return;
    if (value) {
      paintViews();
      root.style.setProperty('--phone-work-nav-top', bar.offsetTop + bar.offsetHeight + 'px');
    } else if (head?.contains(document.activeElement)) focus(views);
    root.classList.toggle('phone-work-nav-open', value);
    views.setAttribute('aria-expanded', String(value));
    const toggle = value ? 'addEventListener' : 'removeEventListener';
    document[toggle]('pointerdown', outside, true);
    document[toggle]('keydown', escape, true);
    if (value) focus(head?.querySelector('.ttab.on, .ttab'));
  }
  const outside = event => { if (!views.contains(event.target) && !head?.contains(event.target)) openViews(false); };
  const escape = event => {
    if (event.key !== 'Escape') return;
    event.stopPropagation();
    openViews(false);
    focus(views);
  };
  const picked = event => { if (head?.contains(event.target) && event.target.closest('.ttab')) openViews(false); };
  views.onclick = () => openViews(!menuOpen());
  pane.addEventListener('click', picked, true);
  const choose = value => {
    if (value === active) return;
    if ((value ? session : pane).contains(document.activeElement) || value && document.activeElement?.matches('.agents-settings, .agents-terminal')) focus(value ? work : chat);
    active = value;
    render();
    paintReplies();
  };
  work.onclick = () => {
    if (!active) history.pushState({...history.state, phoneWork: agent()}, '');
    choose(true);
  };
  chat.onclick = () => {
    if (active && onWork()) history.back();
    choose(false);
  };
  const restore = () => choose(onWork());
  const resize = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(size); };
  root.phoneSelect = (name, showWork) => {
    bar.querySelector('strong').textContent = name;
    choose(!!showWork);
    paintReplies();
  };
  root.phoneReveal = choose;
  root.phoneOpenWork = () => {
    if (!root.matches('.phone-compact:not(.phone-show-work)') || bar.hidden) return null;
    work.onclick();
    return () => { if (active) chat.onclick(); };
  };
  root.phoneOpenChat = () => {
    if (!root.matches('.phone-compact.phone-show-work') || bar.hidden) return;
    if (!onWork()) history.replaceState({...history.state, phoneWork: agent()}, '');
    history.pushState({...history.state, phoneWork: null}, '');
    choose(false);
  };
  const observer = new MutationObserver(() => root.isConnected ? render() : dispose());
  observer.observe(root.parentElement, {childList: true});
  for (const [node, name] of [[root, 'class'], [pane, 'hidden'], [document.documentElement, 'style']]) observer.observe(node, {attributes: true, attributeFilter: [name]});
  const listeners = [[media, 'change', render], [viewport, 'resize', resize], [viewport, 'scroll', resize], [window, 'popstate', restore]];
  for (const [target, type, listener] of listeners) target?.addEventListener(type, listener);
  paintViews();
  render();
  function dispose() {
    observer.disconnect();
    cancelAnimationFrame(frame);
    for (const [target, type, listener] of listeners) target?.removeEventListener(type, listener);
    openViews(false);
    tabsSeen.disconnect();
    pane.removeEventListener('click', picked, true);
    bar.remove();
    root.classList.remove('phone-compact', 'phone-show-work');
    unstyle('height', 'top', 'work-nav-top');
    for (const name of ['phoneSelect', 'phoneReveal', 'phoneOpenWork', 'phoneOpenChat']) delete root[name];
  }
  return dispose;
}
