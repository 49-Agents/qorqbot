/* Keep both controllers mounted so drafts, pending uploads and pane edits survive a switch. */
function mountPhoneWorkspace(root) {
  const media = matchMedia('(max-width:700px), (max-width:960px) and (max-height:500px) and (pointer:coarse)');
  const viewport = window.visualViewport;
  const host = root.parentElement;
  const bar = document.createElement('div');
  bar.className = 'phone-switch';
  // In Work, the work views' menu takes the place of the agent menu and name.
  bar.innerHTML = '<button type="button" class="phone-work-nav" data-phone-work-nav aria-haspopup="true" aria-expanded="false" aria-label="Work views"><span class="phone-work-nav-icon"></span><svg class="phone-work-nav-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></button><strong></strong><button type="button" data-phone-chat aria-controls="global-agent-chat">Chat</button><button type="button" data-phone-work aria-controls="agpad">Work</button>';
  root.prepend(bar);
  const chat = bar.querySelector('[data-phone-chat]');
  const work = bar.querySelector('[data-phone-work]');
  const views = bar.querySelector('[data-phone-work-nav]');
  const pane = root.querySelector('.agpad');
  const session = root.querySelector('.global-agent-session');
  const trigger = root.querySelector('[data-agent-nav-trigger]');
  const agent = () => trigger?.dataset.selectedAgent || '';
  let active = history.state?.phoneWork === agent();
  let frame, head, shownView;
  function size() {
    // Leave pinch zoom under browser control.
    if (!media.matches || !viewport || viewport.scale !== 1) {
      root.style.removeProperty('--phone-height');
      root.style.removeProperty('--phone-top');
      return;
    }
    const zoom = Number(document.documentElement.style.zoom) || 1;
    // Rotation can reflow the feed before the visual viewport reports its new
    // height. Preserve the bottom across that second layout, but leave readers
    // who scrolled up in control of their position.
    const feed = session.querySelector('.gchat-scroll');
    const follow = feed?.clientHeight && feed.scrollHeight - feed.scrollTop - feed.clientHeight < 48;
    root.style.setProperty('--phone-height', viewport.height / zoom + 'px');
    root.style.setProperty('--phone-top', viewport.offsetTop / zoom + 'px');
    if (follow) feed.scrollTop = feed.scrollHeight;
  }
  function render() {
    const compact = media.matches;
    const available = !root.matches('.pad-off,.overseer-gated') && !pane.hidden;
    const showWork = compact && available && active;
    root.classList.toggle('phone-compact', compact);
    root.classList.toggle('phone-show-work', showWork);
    bar.hidden = !compact || !available;
    chat.setAttribute('aria-pressed', String(!showWork));
    work.setAttribute('aria-pressed', String(showWork));
    if (!showWork) openViews(false);
    size();
  }
  // The pane's own tabs stay the controls: on a phone they are shown as this menu's list.
  const tabsSeen = new MutationObserver(paintViews);
  function paintViews() {
    const next = pane.querySelector(':scope > .thead');
    if (next !== head) {
      head = next;
      tabsSeen.disconnect();
      tabsSeen.observe(pane, {childList:true});
      if (head) tabsSeen.observe(head, {subtree:true, attributes:true, attributeFilter:['class', 'data-attention']});
    }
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
    views.setAttribute('aria-label', label ? `Work views, ${label} selected` : 'Work views');
  }
  function openViews(value) {
    if (value === root.classList.contains('phone-work-nav-open')) return;
    if (value) root.style.setProperty('--phone-work-nav-top', bar.offsetTop + bar.offsetHeight + 'px');
    else if (head?.contains(document.activeElement)) views.focus({preventScroll:true});
    root.classList.toggle('phone-work-nav-open', value);
    views.setAttribute('aria-expanded', String(value));
    document[value ? 'addEventListener' : 'removeEventListener']('pointerdown', outside, true);
    document[value ? 'addEventListener' : 'removeEventListener']('keydown', escape, true);
    if (value) head?.querySelector('.ttab.on, .ttab')?.focus({preventScroll:true});
  }
  function outside(event) { if (!views.contains(event.target) && !head?.contains(event.target)) openViews(false); }
  function escape(event) {
    if (event.key !== 'Escape') return;
    event.stopPropagation();
    openViews(false);
    views.focus({preventScroll:true});
  }
  function picked(event) { if (head?.contains(event.target) && event.target.closest('.ttab')) openViews(false); }
  views.onclick = () => openViews(!root.classList.contains('phone-work-nav-open'));
  pane.addEventListener('click', picked, true);
  function choose(value) {
    if (value === active) return;
    const hidden = value ? session : pane;
    if (hidden.contains(document.activeElement) || value && trigger?.contains(document.activeElement)) (value ? work : chat).focus({preventScroll:true});
    active = value;
    render();
  }
  work.onclick = () => {
    if (!active) history.pushState({...history.state, phoneWork:agent()}, '');
    choose(true);
  };
  chat.onclick = () => {
    if (active && history.state?.phoneWork === agent()) history.back();
    choose(false);
  };
  function restore() { choose(history.state?.phoneWork === agent()); }
  function resize() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(size);
  }
  root.phoneSelect = (name, showWork) => {
    bar.querySelector('strong').textContent = name;
    choose(!!showWork);
  };
  root.phoneReveal = choose;
  // For something opened from Chat that shows in Work: goes there and returns the way back, or null when Work is already on screen.
  root.phoneOpenWork = () => {
    if (!root.matches('.phone-compact:not(.phone-show-work)') || bar.hidden) return null;
    work.onclick();
    return () => { if (active) chat.onclick(); };
  };
  const observer = new MutationObserver(() => {
    if (!root.isConnected) dispose();
    else render();
  });
  observer.observe(host, {childList:true});
  observer.observe(root, {attributes:true, attributeFilter:['class']});
  observer.observe(pane, {attributes:true, attributeFilter:['hidden']});
  observer.observe(document.documentElement, {attributes:true, attributeFilter:['style']});
  media.addEventListener('change', render);
  viewport?.addEventListener('resize', resize);
  viewport?.addEventListener('scroll', resize);
  window.addEventListener('popstate', restore);
  paintViews();
  render();
  function dispose() {
    observer.disconnect();
    cancelAnimationFrame(frame);
    media.removeEventListener('change', render);
    viewport?.removeEventListener('resize', resize);
    viewport?.removeEventListener('scroll', resize);
    window.removeEventListener('popstate', restore);
    openViews(false);
    tabsSeen.disconnect();
    pane.removeEventListener('click', picked, true);
    bar.remove();
    root.classList.remove('phone-compact', 'phone-show-work');
    root.style.removeProperty('--phone-height');
    root.style.removeProperty('--phone-top');
    root.style.removeProperty('--phone-work-nav-top');
    delete root.phoneSelect;
    delete root.phoneReveal;
    delete root.phoneOpenWork;
  }
  return dispose;
}
