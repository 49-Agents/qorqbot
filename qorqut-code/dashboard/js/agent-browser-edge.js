function agedgeButton(p, host, ctx) {
  if (!p.windowsEdgeSupported) return;
  const section = host.matches('.agbrowser') ? host : host.querySelector('.agbrowser');
  if (!section) return;
  let bar = section.querySelector('.agbrowser-bar');
  if (!bar) { bar = document.createElement('div'); bar.className = 'agbrowser-bar'; section.prepend(bar); }
  const button = document.createElement('button');
  button.type = 'button'; button.className = 'quiet'; button.textContent = 'Use my Edge';
  button.onclick = () => { p.edgeMode = true; agbrowserMount(p, true, ctx); };
  bar.append(button);
}

async function agedgeMount(p, body, ctx, current, onDispose) {
  const agent = p.agentId, path = aglivePath(agent, '/edge');
  body.innerHTML = '<section class="agfocus-desktop-view agbrowser"><div class="agbrowser-bar" data-edge-bar></div>' +
    '<p role="status" data-edge-message></p><div class="aglive-stage" data-edge-live></div></section>';
  const bar = body.querySelector('[data-edge-bar]'), message = body.querySelector('[data-edge-message]');
  const liveHost = body.querySelector('[data-edge-live]');
  let state, picker;
  const report = error => {
    if (!current()) return;
    message.hidden = false;
    message.textContent = error.serverMessage || error.message;
  };
  const reload = () => { if (current()) agbrowserMount(p, true, ctx); };
  const button = (name, run) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'quiet'; b.textContent = name;
    b.onclick = async () => {
      b.disabled = true;
      try { await run(); } catch (error) { report(error); } finally { b.disabled = false; }
    };
    bar.append(b);
    return b;
  };
  async function change(action, tab) {
    try {
      coreData(await post(path, {action, expected:state?.handle || null, ...(tab ? {tab} : {})}));
    } catch (error) {
      if (error.code === 'revision_conflict') { reload(); return; }
      throw error;
    }
    if (!current()) return;
    if (action === 'disconnect' || action === 'shared') p.edgeMode = false;
    reload();
  }
  async function chooseTab() {
    const {tabs} = coreData(await api(path + '/tabs'));
    if (!current()) return;
    if (!picker) {
      picker = document.createElement('select'); picker.className = 'aglive-tabs';
      picker.setAttribute('aria-label', 'Windows Edge tab'); bar.prepend(picker);
      picker.onchange = async () => {
        if (!picker.value) return;
        picker.disabled = true;
        try { await change('select', picker.value); } catch (error) { report(error); picker.disabled = false; }
      };
    }
    const choices = tabs.map(tab => {
      const url = new URL(tab.url);
      return new Option(agliveTabLabel(tab) + ' — ' + url.host + url.pathname, tab.id);
    });
    picker.replaceChildren(new Option('Choose an Edge tab…',''), ...choices);
    message.hidden = false;
    message.textContent = tabs.length ? 'Choose the tab to share with this agent.' : 'Open a web page in Windows Edge, then refresh the tab list.';
  }
  try {
    const settings = coreData(await api(path));
    state = settings.selection;
    if (!current()) return;
    let disposeView;
    if (settings.browser_wide) {
      let timer, disposed = false;
      const watch = async () => {
        if (disposed || !current()) return;
        try {
          const next = coreData(await api(path));
          if (current() && (next.selection?.handle !== state?.handle || next.selection?.tab.id !== state?.tab.id
              || next.preferred !== settings.preferred)) { reload(); return; }
        } catch (_) { /* A transient status failure does not end the live view. */ }
        if (!disposed && current()) timer = setTimeout(watch, 2000);
      };
      timer = setTimeout(watch, 2000);
      onDispose(() => { disposed = true; clearTimeout(timer); disposeView?.(); });
    }
    if (state) {
      button(state.paused ? 'Resume agent' : 'Take over', () => change(state.paused ? 'resume' : 'pause'));
      if (!state.whole) button('Change tab', chooseTab);
      button('Disconnect Edge', () => change('disconnect'));
      message.textContent = state.whole ? (state.paused ? 'You control Windows Edge.' : 'The agent can navigate and switch Edge tabs.')
        : (state.paused ? 'You control this tab.' : 'The agent controls this tab.');
      await agliveMount(agent, liveHost, {current, onDispose:settings.browser_wide ? fn => { disposeView = fn; } : onDispose, edgeBinding:state.handle,
        interactive:state.paused, tab:state.tab.id, bar:'<span>' + esc(agliveTabLabel(state.tab)) + '</span>'});
    } else {
      button('Shared browser', () => change('shared'));
      if (settings.browser_wide) {
        button('Connect Edge', () => change('connect'));
        message.textContent = settings.preferred ? 'The agent will connect to Windows Edge when it starts browsing.' : 'Connect to give the agent control of Windows Edge.';
      } else {
        button('Refresh tabs', chooseTab);
        await chooseTab();
      }
    }
  } catch (error) {
    if (!bar.childElementCount) button('Reconnect', reload);
    report(error);
  }
}
