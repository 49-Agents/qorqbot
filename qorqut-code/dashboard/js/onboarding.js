const onboarding = (() => {
  const pane = () => document.querySelector('#agpad');
  const allSteps = [
    {id: 'assistant', title: 'meet ordubashy',
      body: 'Ordubashy is your lead agent. Give him a goal. He carries the work forward, hands parts to helpers and brings decisions back to you. Qorqbot runs him for you, and you talk to him in Chat.',
      hint: 'Settings is the gear at the top right, or top left on a phone. Take this walkthrough again in Settings > About & privacy.',
      target: () => document.querySelector('.global-agent-session'),
      // terminals-begin
      terminals: {
        body: 'Ordubashy is your lead agent. Give him a goal. He carries the work forward, hands parts to helpers and brings decisions back to you. You start him in his own Terminal, and you talk to him in Chat.',
        hint: 'Settings is the gear at the top right, or top left on a phone, and your own Terminal is the button beside it. Take this walkthrough again in Settings > About & privacy.'},
      // terminals-end
    },
    {id: 'focus', view: 'focus', title: 'focus',
      body: 'The right side is Ordubashy’s workspace. Focus keeps what needs you in one place: signoffs waiting for your answer, with your own notes below. The feather beside Browser brings you back to them.',
      hint: 'Only you see these notes; agents never read them.',
      target: pane},
    {id: 'chat', title: 'say hello', hello: true,
      body: 'Type “hi, help me get set up” and press send. Ordubashy asks a few quick questions about you, then connects the tools you want him to use.',
      hint: 'His replies appear here in Chat. He starts with your first message.',
      typed: '“hi, help me get set up” is typed in below. Press done to send it. Ordubashy asks a few quick questions about you, then connects the tools you want him to use.',
      target: () => document.querySelector('#global-agent-chat .gchat-composer'),
      // terminals-begin
      terminals: {
        body: 'Once Ordubashy is running, say “hi, help me get set up” in Chat. He asks a few quick questions about you, then connects the tools you want him to use.',
        hint: 'His replies appear here in Chat. He answers only while he is running in his Terminal.',
        offline: 'Start Ordubashy in his Terminal first, with the terminal icon above Chat, then say hello to him in Chat.'},
      // terminals-end
    },
  ];
  let steps = allSteps;
  // terminals-begin
  const terminalsOn = () => typeof agentMode !== 'undefined' && agentMode.terminals();
  // terminals-end
  const HELLO = 'hi, help me get set up';
  const FOCUSABLE = 'button:not(:disabled),a[href],input:not(:disabled),textarea:not(:disabled),select:not(:disabled),[tabindex="0"]';
  const HINT_CHIPS = '.focus-signoff-chip:is([data-signoff-key],[data-signoff-group])';
  let root = null, card = null, target = null, index = 0, generation = 0, busy = false;
  let saved = null, writes = Promise.resolve(), observer = null, resize = null, frame = 0, previousFocus = null;
  let targetDescription = null, welcome = false, booted = false, savedInert = false, stepTargetReady = false;
  let replay = false;   // a finished walkthrough taken again never changes saved progress
  let greet = null, unanswered = false;   // agent that "done" sends the typed hello to; nothing can answer yet
  let hint = null, hintKey = null;   // first-signoff pointer: saved 'armed'|'shown'; selector of the icon pointed at

  const find = selector => document.querySelector(selector);
  const part = name => card.querySelector(`[data-tour-${name}]`);
  const focusQuietly = el => el?.focus({preventScroll: true});
  const visible = el => !!el?.isConnected && !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const findAgent = role => globalAgentProfiles.find(a => globalRosterAgent(a) && (a.role?.id || a.role_id) === role);
  const appDialog = () => [...document.querySelectorAll('.overlay,.cmenu')].some(visible);
  const isCurrent = token => root && token === generation;

  function waitFor(resolve, timeout = 6000) {
    const existing = resolve();
    if (existing) return Promise.resolve(existing);
    return new Promise((done, reject) => {
      const stop = () => { clearTimeout(timer); watch.disconnect(); };
      const watch = new MutationObserver(() => { const value = resolve(); if (value) { stop(); done(value); } });
      const timer = setTimeout(() => { stop(); reject(new Error('This part of the workspace isn’t available yet.')); }, timeout);
      watch.observe(document.body, {childList: true, subtree: true});
    });
  }
  // Writes are serialized so an older one never lands last.
  function persist(status, step = steps[index].id) {
    if (replay) return Promise.resolve();
    saved = {status, step};
    writes = writes.catch(() => {}).then(() => post('/root/onboarding', {status, step})).then(coreData)
      .then(data => { if (data?.signoff_hint) hint = data.signoff_hint; return data; });
    writes.catch(() => { if (root) notice('Progress couldn’t be saved. You can still continue or skip.'); });
    return writes;
  }
  function notice(text) {
    const el = root?.querySelector('[data-tour-notice]');
    if (el) { el.textContent = text; schedule(); }
  }
  function describeTarget(next) {
    if (target === next) return;
    if (target) {
      if (targetDescription === null) target.removeAttribute('aria-describedby');
      else target.setAttribute('aria-describedby', targetDescription);
    }
    target = next;
    targetDescription = target?.getAttribute('aria-describedby') ?? null;
    target?.setAttribute('aria-describedby', [targetDescription, 'onboarding-description'].filter(Boolean).join(' '));
    resize?.disconnect();
    if (target) resize?.observe(target);
    if (card) resize?.observe(card);
  }
  function setWelcome(value) {
    welcome = value;
    root?.classList.toggle('is-welcome', value);
    const app = find('.app');
    if (app) app.inert = value || savedInert;
    if (!card) return;
    card.setAttribute('aria-modal', String(value));
    if (value) card.removeAttribute('aria-describedby');
    else card.setAttribute('aria-describedby', 'onboarding-description');
  }
  function listen(on) {
    const method = on ? 'addEventListener' : 'removeEventListener';
    window[method]('resize', schedule);
    window[method]('scroll', schedule, true);
    window.visualViewport?.[method]('resize', schedule);
    document[method]('keydown', keydown, true);
    document[method]('focusin', focusin, true);
  }
  function create() {
    stopWatching();
    if (root) return;
    previousFocus = document.activeElement;
    savedInert = !!find('.app')?.inert;
    replay = saved?.status === 'completed';
    // terminals-begin
    steps = onboardingPlan.stepsFor(allSteps, terminalsOn());
    // terminals-end
    root = document.createElement('div');
    root.className = 'onboarding';
    const shades = ['top', 'bottom', 'left', 'right'].map(side => `<div class="onboarding-shade" data-shade="${side}"></div>`).join('');
    root.innerHTML = `${shades}<div class="onboarding-outline" aria-hidden="true"></div><section class="onboarding-card" role="dialog" aria-labelledby="onboarding-title" aria-describedby="onboarding-description"></section>`;
    card = root.querySelector('.onboarding-card');
    document.body.appendChild(root);
    observer = new MutationObserver(records => { if (records.some(r => !root?.contains(r.target))) schedule(); });
    observer.observe(document.body, {childList: true, subtree: true});
    resize = new ResizeObserver(schedule);
    listen(true);
  }
  function dispose() {
    ++generation;
    cancelAnimationFrame(frame); frame = 0;
    observer?.disconnect(); describeTarget(null); resize?.disconnect();
    listen(false);
    const app = find('.app');
    if (app) app.inert = savedInert;
    document.removeEventListener('click', hintClick, true); hintKey = null;
    root?.remove(); root = card = null; busy = false;
    if (visible(previousFocus)) focusQuietly(previousFocus);
  }
  function exit(status = 'skipped') {
    const again = replay;
    persist(status).catch(() => {});
    dispose();
    if (status !== 'completed') {
      if (!again) say('Walkthrough skipped. Take it anytime in Settings > About & privacy.');
      return;
    }
    const assistant = findAgent('ordubashy');
    if (assistant) Promise.resolve(state.scope === 'global' && state.globalTab === 'agents' ? null : selectGlobal('agents'))
      .then(() => waitFor(() => find('.global-agents')?.openAgent))
      .then(() => globalAgentsNavigate(assistant.agent_id, {chat: true}))
      .then(() => sendHello(greet === assistant.agent_id))
      .catch(() => {});
    if (unanswered) say('Connect Claude Code or Codex under Settings > Agents, then say hello to Ordubashy in Chat.');
  }
  // Sends the hello only if the box still holds it (or nothing); otherwise just focuses the composer.
  async function sendHello(send) {
    // terminals-begin
    if (send && terminalsOn()) send = onboardingPlan.helloLive(await readChat(findAgent('ordubashy')?.agent_id));
    // terminals-end
    const input = await waitFor(() => document.querySelector('#global-agent-chat .gchat-composer textarea:not(:disabled)'), 10000);
    if (!send || ![HELLO, ''].includes(input.value.trim())) return input.focus({preventScroll: true});
    input.value = HELLO; input.dispatchEvent(new Event('input', {bubbles: true}));
    const button = await waitFor(() => { const b = input.form?.querySelector('.gchat-send'); return b && !b.disabled && b; }, 4000);
    if (input.value === HELLO) input.form.requestSubmit(button);
  }
  // Esc: a welcome or replay just closes; a first walkthrough keeps its place for next time.
  function pause() {
    if (welcome || replay) return dispose();
    persist('in_progress').catch(() => {});
    dispose();
    say('Walkthrough paused. It picks up here next time.');
  }
  function focusables() {
    const own = target?.matches(FOCUSABLE) ? [target] : [];
    return [...new Set([...own, ...(target?.querySelectorAll(FOCUSABLE) || []), ...card.querySelectorAll(FOCUSABLE)])].filter(visible);
  }
  function focusin(event) {
    if (!root || appDialog() || card.contains(event.target) || target?.contains(event.target)) return;
    focusQuietly(card.querySelector('[data-tour-next], [data-tour-start], button'));
  }
  function keydown(event) {
    if (!root || appDialog()) return;
    // The highlighted pane stays live: what the owner opened in it closes on Esc first.
    if (event.key === 'Escape' && !welcome) {
      const close = find('#agpad [data-surface-close]');
      if (visible(close) || visible(find('#agpad .focus-queue-back'))) {
        event.preventDefault(); event.stopImmediatePropagation();
        close.click(); notice('');
        focusQuietly(card?.querySelector('[data-tour-next]'));
        return;
      }
    }
    onboardingPlan.handleKey(event, {target, active: document.activeElement, focusables, exit: hintKey ? dispose : pause});
  }
  function schedule() { if (root && !frame) frame = requestAnimationFrame(() => { frame = 0; position(); }); }
  function position() {
    if (!root) return;
    root.classList.toggle('is-paused', appDialog());
    if (hintKey && !hintChip()) return dispose();
    if (!welcome) describeTarget(hintKey ? hintChip() : stepTargetReady && visible(steps[index].target()) ? steps[index].target() : null);
    // Text size zooms the whole page (appearance.js): measured in screen pixels, placed in the page's zoomed pixels.
    const layer = root.getBoundingClientRect(), scale = root.offsetWidth ? layer.width / root.offsetWidth : 1;
    const px = value => (value / scale) + 'px';
    const place = (el, left, top, width, height) => Object.assign(el.style, {left: px(left), top: px(top), width: px(width), height: px(height)});
    const w = layer.width, h = Math.min(layer.height, window.visualViewport?.height || innerHeight);
    const pad = 7, edge = 16, gap = 18, minWidth = 280;
    let box = welcome ? null : target?.getBoundingClientRect();
    let x = 0, y = 0, right = 0, bottom = 0;
    if (box) {
      x = Math.max(0, box.left - pad); y = Math.max(0, box.top - pad);
      right = Math.min(w, box.right + pad); bottom = Math.min(h, box.bottom + pad);
      if (right <= x || bottom <= y) { box = null; x = y = right = bottom = 0; }
    }
    const shades = {top: [0, 0, w, y], bottom: [0, bottom, w, h - bottom], left: [0, y, x, bottom - y], right: [right, y, w - right, bottom - y]};
    for (const [side, rect] of Object.entries(shades)) place(root.querySelector(`[data-shade="${side}"]`), ...rect);
    const outline = root.querySelector('.onboarding-outline');
    outline.classList.toggle('is-empty', !box);
    if (box) place(outline, x, y, right - x, bottom - y);
    else Object.assign(outline.style, {left: px(w / 2), top: px(h / 2), width: '0px', height: '0px'});
    Object.assign(card.style, {maxWidth: px(w - 2 * edge), maxHeight: px(h - 2 * edge)});
    card.style.width = '';
    let narrowed = null;
    if (box) {
      const natural = card.offsetWidth * scale, rightGap = w - right - gap - edge, leftGap = x - gap - edge;
      const room = Math.max(rightGap, leftGap);
      if (natural > room && room >= minWidth) {
        narrowed = rightGap >= leftGap ? 'right' : 'left';
        card.style.width = px(Math.floor(room));
      }
    }
    const cw = card.offsetWidth * scale, ch = card.offsetHeight * scale;
    let cx = (w - cw) / 2, cy = (h - ch) / 2;
    if (box) {
      if (narrowed) [cx, cy] = [narrowed === 'right' ? right + gap : x - gap - cw, y];
      else if (right + gap + cw <= w - edge) [cx, cy] = [right + gap, y];
      else if (x - gap - cw >= edge) [cx, cy] = [x - gap - cw, y];
      else if (bottom + gap + ch <= h - edge) [cx, cy] = [x, bottom + gap];
      else if (y - gap - ch >= edge) [cx, cy] = [x, y - gap - ch];
      else [cx, cy] = [right - cw, h - ch - edge];   // cover the end, so the start (a heading) stays readable
    }
    const clamp = (value, size, limit) => Math.max(edge, Math.min(value, limit - size - edge));
    Object.assign(card.style, {left: px(clamp(cx, cw, w)), top: px(clamp(cy, ch, h))});
  }
  function invitation(resume = 0, menu = false) {
    create(); setWelcome(true); describeTarget(null);
    const mascot = findAgent('ordubashy');
    const intro = resume ? `<p>You stopped at <b>${steps[resume].title}</b>, ${resume + 1} of ${steps.length}.</p>`
      : menu ? `<p>${steps.length} short cards: meet Ordubashy, see Focus, say hello.</p>`
      : `<p>Qorqbot runs AI agents for you on this computer. ${steps.length} short cards introduce Ordubashy, show you around and end with your first conversation. You can skip them, or take them again anytime.</p>`;
    const promise = `<p class="onboarding-private"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7.5 3v5.5c0 4.6-3.2 8.3-7.5 9.5-4.3-1.2-7.5-4.9-7.5-9.5V6z"/><path d="M8.8 12.2l2.2 2.2 4.3-4.6"/></svg><span><b>Private by design.</b> Your work stays on this computer. Qorqbot only knows your email and that it is in use.</span></p>`;
    card.innerHTML = `<button class="onboarding-close" type="button" aria-label="close walkthrough">×</button>
      <div class="onboarding-mark" aria-hidden="true">${mascot ? agentGlyph(mascot, 48) : ""}</div>
      <h2 id="onboarding-title">${menu ? 'walkthrough' : 'welcome to qorqbot'}</h2>
      <p class="onboarding-notice" data-tour-notice role="status"></p>
      ${intro}${menu ? '' : promise}
      <div class="onboarding-welcome-actions"><button type="button" data-tour-skip>${menu ? 'close' : 'skip'}</button>${resume ? '<button type="button" class="btn-line" data-tour-restart>start over</button>' : ''}<button type="button" class="btn-main" data-tour-start>${resume ? 'continue' : menu ? 'start' : 'next'}</button></div>`;
    const close = () => menu ? dispose() : exit();
    card.querySelector('.onboarding-close').onclick = close;
    part('skip').onclick = close;
    part('start').onclick = () => showStep(resume);
    part('restart')?.addEventListener('click', () => showStep(0));
    position(); focusQuietly(part('start'));
  }
  // terminals-begin
  const readChat = id => id ? api(`${globalChatBase(id)}?limit=20`, {signal: AbortSignal.timeout(4000)}).then(coreData).catch(() => null) : Promise.resolve(null);
  // With terminals no client check applies: only whether Ordubashy is live and can receive.
  async function terminalHello(step, assistant, token) {
    const chat = await readChat(assistant.agent_id);
    if (!isCurrent(token)) return;
    const description = card.querySelector('#onboarding-description');
    if (!onboardingPlan.helloLive(chat)) { description.textContent = step.offline; return; }
    const written = (chat.entries || []).some(entry => entry.speaker === 'user') || (chat.inputs || []).some(item => item.origin === 'owner');
    const input = step.target()?.querySelector('textarea');
    if (!replay && !written && input && !input.disabled && [HELLO, ''].includes(input.value.trim())) {
      greet = assistant.agent_id;
      input.value = HELLO; input.dispatchEvent(new Event('input', {bubbles: true}));
      description.innerHTML = step.typed;
    }
  }
  // terminals-end
  async function prepareStep(step, token) {
    if (state.scope !== 'global' || state.globalTab !== 'agents' || !document.querySelector('.global-agents')) await selectGlobal('agents');
    if (!isCurrent(token)) return;
    await waitFor(() => document.querySelector('.global-agents')?.openAgent);
    if (!isCurrent(token)) return;
    const assistant = findAgent('ordubashy');
    if (!assistant) throw new Error('This agent isn’t available yet. You can continue or skip.');
    const opened = await globalAgentsNavigate(assistant.agent_id, step.view ? {view: step.view} : {chat: true});
    if (!isCurrent(token)) return;
    if (!opened) throw new Error('This view could not open. Close the walkthrough, finish or close any open edit, then try again.');
    if (step.view && _agpad?.workspaceFrame) await _agpad.workspaceFrame.workspaceReady;
    if (!isCurrent(token)) return;
    await waitFor(() => visible(step.target()) && step.target());
    // A first walkthrough types the hello for an owner who never wrote; sending it also turns a sleeping agent on.
    if (step.hello) {
      // terminals-begin
      if (terminalsOn()) { await terminalHello(step, assistant, token); return; }
      // terminals-end
      const read = path => api(path, {signal: AbortSignal.timeout(4000)}).then(coreData).catch(() => null);
      const [chat, clients, options] = await Promise.all([read(`${globalChatBase(assistant.agent_id)}?limit=20`), read('/root/agent-clients'),
        read(`${globalChatBase(assistant.agent_id)}/options`)]);
      if (!isCurrent(token)) return;
      const ready = onboardingPlan.helloReadiness(clients, options);
      if (ready.state !== 'ready') {
        unanswered = true;
        const advice = card.querySelector('.onboarding-hint');
        card.querySelector('#onboarding-description').textContent = onboardingPlan.helloMissing(clients, ready);
        advice?.remove();
        const open = card.querySelector('[data-tour-settings]');
        if (open) open.hidden = false;
        return;
      }
      const written = !chat || (chat.entries || []).some(entry => entry.speaker === 'user')
        || (chat.inputs || []).some(item => item.origin === 'owner');
      const input = step.target()?.querySelector('textarea');
      if (!replay && !written && input && !input.disabled && [HELLO, ''].includes(input.value.trim())) {
        greet = assistant.agent_id;
        input.value = HELLO; input.dispatchEvent(new Event('input', {bubbles: true}));
        card.querySelector('#onboarding-description').innerHTML = step.typed;
      }
    }
  }
  // Leaves the tour for Settings > Agents; it returns to this step once Settings is left or a client is ready.
  let comeBack = 0;
  const stopWatching = () => { if (comeBack) { clearInterval(comeBack); comeBack = 0; } };
  async function openSettings() {
    if (!replay) persist('in_progress').catch(() => {});
    const last = steps.length - 1;
    dispose();
    try {
      await selectGlobal('settings');
      if (typeof settingsShowSection === 'function') settingsShowSection('agents');
    } catch (_) {}
    say('Connect Claude Code or Codex here. The walkthrough comes back when one is ready.', {at: document.querySelector('.settingspane')});
    stopWatching();
    comeBack = setInterval(async () => {
      if (root) return stopWatching();
      if (document.hidden || _modal) return;
      if (state.scope === 'global' && state.globalTab === 'settings') {
        const clients = await api('/root/agent-clients', {signal: AbortSignal.timeout(4000)}).then(coreData).catch(() => null);
        if (!clients || onboardingPlan.helloReadiness(clients).state !== 'ready') return;
      }
      stopWatching();
      if (root) return;
      index = last; create(); await showStep(last);
    }, 2500);
  }
  async function showStep(next) {
    if (busy) return;
    busy = true;
    const token = ++generation;
    const motion = !matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (motion && card.childElementCount) {
      await card.animate([{opacity: 1}, {opacity: 0}], {duration: 120, easing: 'ease-out'}).finished.catch(() => {});
      if (!isCurrent(token)) return;
    }
    index = Math.max(0, Math.min(next, steps.length - 1));
    const step = steps[index]; greet = null; unanswered = false;
    card.style.opacity = '0';
    stepTargetReady = false; setWelcome(false); describeTarget(null);
    persist('in_progress').catch(() => {});
    const place = `${index + 1} of ${steps.length}`, last = index === steps.length - 1;
    card.innerHTML = `<div class="onboarding-count">${place}</div>
      <div class="onboarding-progress" role="img" aria-label="Card ${place}">${steps.map((_, i) => `<i class="${i <= index ? 'done' : ''}"></i>`).join('')}</div>
      <h2 id="onboarding-title">${step.title}</h2><p id="onboarding-description">${step.body}</p><p class="onboarding-hint">${step.hint}</p>
      ${step.hello ? '<button type="button" class="btn-line onboarding-action" data-tour-settings hidden>open Settings &gt; Agents<span aria-hidden="true">→</span></button>' : ''}
      <p class="onboarding-notice" data-tour-notice role="status">Opening this part of your workspace…</p>
      <div class="onboarding-footer"><button type="button" class="onboarding-skip" data-tour-skip>skip</button><div>${index ? '<button type="button" class="btn-line" data-tour-back>back</button>' : ''}<button type="button" class="btn-main" data-tour-next disabled>${last ? 'done' : 'next'}</button></div></div>`;
    card.querySelector('[data-tour-skip]').onclick = () => exit();
    card.querySelector('[data-tour-back]')?.addEventListener('click', () => showStep(index - 1));
    card.querySelector('[data-tour-next]').onclick = () => index === steps.length - 1 ? exit('completed') : showStep(index + 1);
    card.querySelector('[data-tour-settings]')?.addEventListener('click', openSettings);
    try {
      await prepareStep(step, token);
      if (isCurrent(token)) { stepTargetReady = true; notice(''); }
    } catch (error) {
      if (isCurrent(token)) notice(error.message || 'This area is unavailable. You can still continue.');
    } finally {
      if (isCurrent(token)) {
        busy = false; card.querySelector('[data-tour-next]').disabled = false;
        position(); card.style.opacity = '1';
        if (motion) card.animate([{opacity: 0, transform: 'translateY(5px)'}, {opacity: 1, transform: 'translateY(0)'}], {duration: 260, easing: 'ease-out'});
        (card.querySelector('[data-tour-settings]:not([hidden])') || card.querySelector('[data-tour-next]')).focus({preventScroll: true});
      }
    }
  }
  // The first Signoff after a first walkthrough; the attention queue calls signoffHint when it paints Signoffs.
  const hintChip = () => hintKey ? [...document.querySelectorAll(hintKey)].find(visible) || null : null;
  function hintClick(event) { if (!card?.contains(event.target) && event.target.closest?.(HINT_CHIPS)) dispose(); }
  function signoffHint() {
    if (hint !== 'armed' || root || _modal || document.hidden || agentWorkspaceEmbedded()) return;
    const chip = [...document.querySelectorAll(HINT_CHIPS)].find(visible);
    if (!chip) return;
    hint = 'shown';
    post('/root/onboarding', {signoff_hint: 'shown'}).catch(() => {});
    create(); setWelcome(false); stepTargetReady = false;
    const {signoffGroup: group, signoffKey: key} = chip.dataset;
    hintKey = group ? `.focus-signoff-chip[data-signoff-group="${CSS.escape(group)}"]` : `.focus-signoff-chip[data-signoff-key="${CSS.escape(key)}"]`;
    card.innerHTML = `<button class="onboarding-close" type="button" aria-label="close">×</button>
      <h2 id="onboarding-title" class="onboarding-signoff-title">your first signoff</h2>
      <p id="onboarding-description">Ordubashy is asking for your answer. Click the highlighted signoff to open it. Nothing he asks for happens until you answer.</p>`;
    const close = card.querySelector('.onboarding-close');
    close.onclick = dispose;
    document.addEventListener('click', hintClick, true);
    position(); focusQuietly(close);
  }
  return {
    signoffHint,
    async boot() {
      if (booted || agentWorkspaceEmbedded()) return;
      booted = true;
      try {
        saved = coreData(await api('/root/onboarding'));
        hint = saved.signoff_hint || null;
        if (!['new', 'in_progress'].includes(saved.status) || root) return signoffHint();
        await waitFor(() => find('.global-agents,.settingspane'));
        if (root || _modal) return;
        invitation(onboardingPlan.resumeIndex(steps, saved));
      } catch (_) {}   // a walkthrough never blocks loading the app
    },
    async start() {
      if (agentWorkspaceEmbedded()) return;
      if (root) dispose();
      index = 0; create(); await showStep(0);
    },
    async open() {
      if (agentWorkspaceEmbedded()) return;
      try { saved = coreData(await api('/root/onboarding')); } catch (_) {}
      if (root) dispose();
      invitation(onboardingPlan.resumeIndex(steps, saved), true);
    },
  };
})();
