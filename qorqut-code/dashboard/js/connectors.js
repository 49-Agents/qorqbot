const connectorsPanel = (() => {
  const CHAT_BOX = '#global-agent-chat .gchat-composer textarea:not(:disabled)';
  const SIGN_IN_STATUS = {true: ['Session saved', 'ok'], false: ['No session', 'warn'], null: ['Status unavailable while the browser is off', '']};
  const isContract = item => item.kind === 'contract';
  const unreached = failure => !failure?.code || ['network_unavailable', 'invalid_response'].includes(failure.code) || failure.httpStatus >= 500;
  const enable = (buttons, on) => { buttons.forEach(button => { button.disabled = !on; }); };

  function mount(container) {
    const root = document.createElement('div');
    root.className = 'cx-panel';
    root.innerHTML = `
      <div class="cx-browser-area" data-cx-browser-area><div class="record-section-head"><h4>Agent browser</h4></div><div class="cx-browser" data-cx-browser aria-live="polite"><div class="cx-browser-copy">
        <h3>Agent browser <span class="cx-status" data-cx-browser-status>Checking…</span></h3>
        <p>Included with Qorqbot. Your agents share one private browser to work on websites for you: they share its website sign-ins and each works in its own tabs. It sets itself up.</p>
        <p class="cx-browser-detail" data-cx-browser-detail>Checking browser readiness…</p></div>
        <button type="button" class="btn-line btn-sm" data-cx-browser-retry hidden>Retry setup</button></div>
      <section class="cx-accounts" data-cx-accounts hidden>
        <div class="record-section-head"><h4>Websites your agents can use as you</h4></div>
        <p>Ordubashy opens the website’s sign-in page in the agent browser, and you sign in yourself through the agent’s Browser tab: your password goes only to that website, and your agent keeps just the signed-in session.</p>
        <div class="cx-connect"><button type="button" class="btn-line btn-sm" data-cx-connect aria-expanded="false">Connect a website</button>
          <form class="cx-key" data-cx-connect-form hidden><label><span>Which website?</span>
            <input type="text" name="site" placeholder="Slack" autocomplete="off" maxlength="120" required></label>
            <p class="cx-note" data-tone="info">Chat with Ordubashy opens with the request written for you. You send it.</p>
            <div class="cx-key-actions"><button type="submit" class="btn-main btn-sm">Open Chat</button><button type="button" class="btn-line btn-sm" data-cx-connect-cancel>Close</button></div>
            <p class="cx-note" data-cx-connect-error role="alert" hidden></p></form></div>
        <p class="cx-accounts-empty" data-cx-accounts-empty hidden>No websites connected yet.</p>
        <p class="cx-error" data-cx-accounts-error role="alert" hidden></p>
        <div class="cx-rows" data-cx-accounts-list hidden></div>
        <p class="cx-accounts-limit">A signed-in agent can act on that website as you, including sending messages. Only its instructions tell it to ask you first, and Qorqbot can’t block those actions in code.</p>
      </section></div>
      <p class="cx-error" data-cx-error role="alert" hidden></p>
      <section class="cx-extensions" data-cx-extensions>
        <div class="record-section-head"><h4>Extensions</h4></div>
        <p>Extra tools that run inside Qorqbot, so they work the same for agents in Claude Code and Codex.</p>
        <div class="cx-rows" data-cx-list><p class="muted small">Loading extensions…</p></div>
      </section>`;
    container.appendChild(root);
    const find = selector => root.querySelector(selector);
    const live = () => root.isConnected;
    let view = null, browserView = null, accountsView = null, askedSite = null, accountsShown = '', accountsOnScreen = false;
    let browserTimer = 0, browserChecks = 0, accountsTimer = 0, restartTimer = 0, loadTimer = 0;
    const accountsArea = find('[data-cx-browser-area]');   // the accounts section itself is hidden until its first answer
    // Only the answer to the newest read of a list is painted.
    let listRead = 0, accountsRead = 0;
    const pairRuns = new Map(), pairImages = new Map();   // id -> {timer}; id -> object URL of the code image
    const openPanels = new Map();   // id -> node; kept across repaints so its content survives and mount runs once
    const savingForms = new Set();
    const alertLine = (name, text) => { const el = find(`[data-${name}]`); el.textContent = text || ''; el.hidden = !text; };
    const error = text => alertLine('cx-error', text);
    const accountsError = text => alertLine('cx-accounts-error', text);
    const panelBox = id => find(`[data-ext-panel="${CSS.escape(id)}"]`);
    const questionBox = (name, id) => find(`[data-ext-ask="${name}"][data-cx-id="${CSS.escape(id)}"]`);
    const actionButton = (action, id) => find(`[data-ext-action="${action}"][data-cx-id="${CSS.escape(id)}"]`);
    const panelExpanded = (id, open) => actionButton('panel', id)?.setAttribute('aria-expanded', String(open));
    const fieldsFormOf = id => find(`[data-ext-form="${CSS.escape(id)}"]`);
    const paintSaving = id => fieldsFormOf(id)?.querySelectorAll('button').forEach(button => { button.disabled = savingForms.has(id); });

    function accountRow(item) {
      const [label, tone] = SIGN_IN_STATUS[item.session_saved ?? null], site = esc(item.site), saved = item.session_saved !== false;
      const word = saved ? 'Sign out' : 'Remove', open = askedSite === item.site;
      const question = saved ? `Sign out of ${site}? Your agents can’t use it until you sign in again.`
        : `Remove ${site} from this list? Your agents have no session there.`;
      return `<div class="cx-row cx-account-row" data-cx-site="${site}"><div class="cx-row-main"><div class="cx-row-title"><h3>${site}</h3><span class="cx-status" data-tone="${tone}">${label}</span></div>
          <div class="cx-key" data-cx-site-ask ${open ? '' : 'hidden'}><p class="cx-note" data-tone="info">${question}</p>
            <div class="cx-key-actions"><button type="button" class="btn-main btn-sm" data-cx-site-action="sign_out" data-cx-site-name="${site}">${word}</button>
            <button type="button" class="btn-line btn-sm" data-cx-site-keep>Keep it</button></div>
            <p class="cx-note" data-cx-site-error role="alert" hidden></p></div></div>
          <div class="cx-row-action"><button type="button" class="btn-line btn-sm" data-cx-site-choose="${site}" aria-expanded="${open}">${word}</button></div></div>`;
    }
    const siteRow = site => find(`[data-cx-site="${CSS.escape(site)}"]`);
    const siteButtons = node => [...(node?.closest('[data-cx-site]')?.querySelectorAll('button') || [])];
    function paintAccounts() {
      const section = find('[data-cx-accounts]'), sites = accountsView?.sites;
      section.hidden = !sites;
      if (!sites) return;
      // Chat starts sign-ins too, so the list polls.
      armAccounts();
      const next = JSON.stringify(sites);
      if (next === accountsShown) return;   // unchanged: focus and an open question stay
      accountsShown = next;
      const list = find('[data-cx-accounts-list]');
      if (!sites.some(item => item.site === askedSite)) askedSite = null;
      const held = list.contains?.(document.activeElement) ? document.activeElement : null;
      const heldSite = held?.closest('[data-cx-site]')?.dataset.cxSite, heldAt = held ? siteButtons(held).indexOf(held) : -1;
      list.hidden = !sites.length;
      find('[data-cx-accounts-empty]').hidden = !!sites.length;
      list.innerHTML = sites.map(accountRow).join('');
      if (heldSite) siteButtons(siteRow(heldSite))[heldAt]?.focus();
      root.dispatchEvent(new CustomEvent('connectors-painted', {bubbles: true}));
    }
    function askSite(site) {
      askedSite = site;
      for (const row of root.querySelectorAll('[data-cx-site]')) {
        const open = row.dataset.cxSite === site;
        row.querySelector('[data-cx-site-ask]').hidden = !open;
        row.querySelector('[data-cx-site-choose]').setAttribute('aria-expanded', String(open));
        if (!open) row.querySelector('[data-cx-site-error]').hidden = true;
      }
    }
    // The list is asked for only while it is on the screen: not in a hidden tab, nor while Settings shows another section.
    const accountsVisible = () => live() && !document.hidden && (accountsArea.checkVisibility ? accountsArea.checkVisibility() : accountsArea.offsetParent !== null);
    function armAccounts() {
      clearTimeout(accountsTimer);
      if (accountsVisible()) accountsTimer = setTimeout(() => { if (accountsVisible()) void loadAccounts(); }, 5000);
    }
    // Shown (again): read at once, and the five seconds count from that answer. Hidden: the timer stops.
    function accountsSeen() {
      const visible = accountsVisible();
      if (visible === accountsOnScreen) return;
      accountsOnScreen = visible;
      clearTimeout(accountsTimer);
      if (visible) void loadAccounts();
    }
    // With `change` a failure is thrown to the caller, which says it in that website's row.
    async function loadAccounts(change) {
      const mine = ++accountsRead;
      try {
        const next = coreData(change ? await post('/root/browser-accounts', change) : await api('/root/browser-accounts'));
        if (!live() || mine !== accountsRead) return;
        accountsView = next; accountsError(''); paintAccounts();
      } catch (failure) {
        if (change) throw failure;
        if (!live() || mine !== accountsRead) return;
        accountsError(failure.message || 'Website sign-ins could not be loaded.');
        if (unreached(failure)) armAccounts();
      }
    }
    async function signOutSite(button) {
      const {cxSiteName: site, cxSiteAction: action} = button.dataset;
      enable(siteButtons(button), false);
      try {
        await loadAccounts({action, site});
        if (live()) askSite(null);
      } catch (failure) {
        if (!live()) return;
        const line = siteRow(site)?.querySelector('[data-cx-site-error]');
        if (line) { line.textContent = failure.message || 'The sign-out did not work. Try again.'; line.hidden = false; }
        armAccounts();
      } finally { enable(siteButtons(siteRow(site)), true); }
    }
    async function writeInChat(text) {
      let input = null;
      for (let tries = 0; tries < 100 && !input; tries++) {
        input = document.querySelector(CHAT_BOX);
        if (!input) await new Promise(done => setTimeout(done, 100));
      }
      if (!input) throw new Error(`Chat didn’t open in time. Write “${text}” to Ordubashy there.`);
      input.value = input.value.trim() ? `${input.value.trimEnd()}\n${text}` : text;
      input.dispatchEvent(new Event('input', {bubbles: true}));
      input.focus({preventScroll: true});
    }
    async function connectWebsite(form) {
      const site = form.elements.site.value.trim(), problem = form.querySelector('[data-cx-connect-error]'), buttons = form.querySelectorAll('button');
      if (!site) return;
      problem.hidden = true; enable(buttons, false);
      try {
        if (typeof settingsCanLeave === 'function' && !await settingsCanLeave()) return;
        const lead = (await loadGlobalAgentProfiles()).find(agent => (agent.role?.id || agent.role_id) === 'ordubashy' && globalRosterAgent(agent));
        if (!lead) throw new Error('Ordubashy isn’t available right now.');
        if (!document.querySelector('.global-agents')) await selectGlobal('agents');
        if (!await globalAgentsNavigate(lead.agent_id, {chat: true})) throw new Error('Chat could not be opened. Open it yourself and ask Ordubashy to connect the website.');
        await writeInChat(`connect my ${site}`);
      } catch (failure) {
        const text = failure.message || 'Chat could not be opened.';
        if (live()) { problem.textContent = text; problem.hidden = false; }
        else say(text, {error: true});
      } finally { enable(buttons, true); }
    }
    function openConnect(open) {
      const form = find('[data-cx-connect-form]'), button = find('[data-cx-connect]');
      form.hidden = !open; button.hidden = open; button.setAttribute('aria-expanded', String(open));
      (open ? form.elements.site : button).focus();
    }

    const chromeDownloading = () => !!browserView && !browserView.chrome_installed
      && ['waiting', 'downloading'].includes(browserView.managed_chrome?.state);
    function paintBrowser() {
      const status = find('[data-cx-browser-status]'), detail = find('[data-cx-browser-detail]'), retry = find('[data-cx-browser-retry]');
      if (!browserView) return;
      const {ready, tool_installed: tool, chrome_installed: chrome, agents, explanation} = browserView;
      const own = browserView.managed_chrome || {}, downloading = chromeDownloading();
      status.textContent = ready ? 'Ready' : !tool ? 'Tool missing' : downloading ? 'Downloading'
        : !chrome ? (own.state === 'failed' ? 'Download failed' : 'Chrome needed') : 'Setup needed';
      status.dataset.tone = ready ? 'ok' : 'warn';
      detail.textContent = ready ? `Ready for ${(agents || []).map(agent => agent.name).join(', ')}.`
        : !tool ? 'The tool agents use to control their browser isn’t installed. Quit and reopen Qorqbot to install it again.'
        : !chrome ? own.explanation || 'Qorqbot needs Google Chrome so your agents can work on the web, and it isn’t installed on this computer. Install it from google.com/chrome. Qorqbot carries on by itself once it is installed.'
        : explanation || 'Preparing the agent browser…';
      retry.hidden = ready || !tool;
      retry.disabled = downloading || (!chrome && !own.state);
    }
    async function loadBrowser(retry = false) {
      const button = find('[data-cx-browser-retry]');
      button.disabled = true;
      try {
        const next = coreData(retry ? await post('/root/browser-setup', {action: 'retry'}) : await api('/root/browser-setup'));
        if (live()) { browserView = next; paintBrowser(); }
      } catch (failure) {
        if (live()) find('[data-cx-browser-detail]').textContent = failure.message || 'Could not check browser setup.';
      } finally {
        if (live()) button.disabled = false;
        clearTimeout(browserTimer);
        // Keeps checking while Chrome is missing, then up to a minute while the browser sets itself up.
        const awaited = !!browserView && !browserView.chrome_installed;
        if (awaited) browserChecks = 0;
        if (live() && !browserView?.ready && (awaited || browserChecks++ < 12)) browserTimer = setTimeout(() => loadBrowser(), 5000);
      }
    }

    const update = (id, change) => { view.connectors = view.connectors.map(item => isContract(item) && item.id === id ? change(item) : item); };
    const entry = id => view?.connectors.find(item => item.id === id);
    function paint() {
      if (!view) return;
      const panels = [...openPanels], focused = document.activeElement;
      const asked = [...root.querySelectorAll('[data-ext-ask]:not([hidden])')].map(box => [box.dataset.extAsk, box.dataset.cxId]);
      const open = find('[data-ext-form]:not([hidden])');
      const problem = open?.querySelector('[data-ext-error]:not([hidden])')?.textContent;
      const typed = open && {id: open.dataset.extForm, focused: open.contains(document.activeElement) ? document.activeElement.name : '',
        values: [...open.querySelectorAll('input')].map(input => [input.name, input.value])};
      find('[data-cx-list]').innerHTML = view.connectors.map(item => isContract(item) && typeof extensionCards !== 'undefined'
        ? extensionCards.render(item, {esc, image: pairImages.get(item.id)}) : '').join('');
      const form = typed && fieldsFormOf(typed.id);
      if (form) {
        form.hidden = false;
        for (const [name, value] of typed.values) { const input = form.elements[name]; if (input) input.value = value; }
        if (problem) { const line = form.querySelector('[data-ext-error]'); line.textContent = problem; line.hidden = false; }
        paintSaving(typed.id);
        if (typed.focused) form.elements[typed.focused]?.focus();
      }
      for (const [name, id] of asked) { const box = questionBox(name, id); if (box) box.hidden = false; }
      for (const [id, box] of panels) {
        const fresh = panelBox(id);
        if (!fresh) { openPanels.delete(id); continue; }
        if (fresh !== box) fresh.replaceWith(box);
        box.hidden = false; panelExpanded(id, true);
      }
      if (typeof focused?.focus === 'function' && panels.some(([, box]) => box.contains?.(focused))) focused.focus();
      root.dispatchEvent(new CustomEvent('connectors-painted', {bubbles: true}));
      watchPairing();
      watchRestart();
    }
    function watchRestart() {
      clearTimeout(restartTimer);
      if (!view?.connectors.some(item => isContract(item) && (item.restarting || item.unreached)) || !live()) return;
      restartTimer = setTimeout(async () => {
        if (!live()) return;
        const mine = ++listRead;
        try {
          const next = coreData(await api('/root/connectors'));
          if (live() && mine === listRead) { view = next; error(''); paint(); }
        } catch { if (mine === listRead) watchRestart(); }
      }, 3000);
    }
    function cardFailure(id, failure, fallback) {
      if (!live() || !view) return;
      const none = unreached(failure);
      const result = none ? extensionCards.UNREACHED : failure.message || fallback;
      update(id, item => ({...item, result, failed: true, unreached: none}));
      paint();
    }
    function togglePanel(id) {
      let box = openPanels.get(id);
      if (box) {
        openPanels.delete(id);
        box.hidden = true; box.replaceChildren(); panelExpanded(id, false);
        return;
      }
      box = panelBox(id);
      const panel = typeof extensionCards === 'undefined' ? null : extensionCards.connectionPanel(id);
      if (!box || !panel) return;
      box.hidden = false; panelExpanded(id, true);
      box.replaceChildren();
      try { panel.mount(box, {post, coreData, esc}); }
      catch (failure) { box.textContent = failure?.message || 'This panel could not be opened.'; }
      openPanels.set(id, box);
    }

    function forgetCode(id) {
      const url = pairImages.get(id);
      pairImages.delete(id);
      if (url) URL.revokeObjectURL(url);
    }
    function watchPairing() {
      const wanted = live() && document.visibilityState === 'visible'
        ? (view?.connectors || []).filter(item => isContract(item) && extensionCards.pairingPolls(item)).map(item => item.id) : [];
      for (const [id, run] of pairRuns) if (!wanted.includes(id)) { clearTimeout(run.timer); pairRuns.delete(id); }
      for (const id of [...pairImages.keys()]) if (!wanted.includes(id)) forgetCode(id);
      for (const id of wanted) {
        if (pairRuns.has(id)) continue;
        const run = {timer: 0};
        pairRuns.set(id, run);
        run.timer = setTimeout(() => pairTick(id, run), 0);
      }
    }
    async function pairTick(id, run) {
      if (pairRuns.get(id) !== run) return;
      const item = entry(id);
      if (!live() || document.visibilityState !== 'visible' || !item || !extensionCards.pairingPolls(item)) { pairRuns.delete(id); return; }
      await Promise.all([pairImage(id), pairRefresh(id)]);
      if (pairRuns.get(id) === run) run.timer = setTimeout(() => pairTick(id, run), extensionCards.PAIRING_EVERY);
    }
    async function pairRefresh(id) {
      try {
        const next = coreData(await post(extensionCards.path(id), extensionCards.request.refresh()));
        if (!live() || !view) return;
        // An unchanged answer repaints nothing, so the code does not flicker.
        if (JSON.stringify(view.connectors.find(item => isContract(item) && item.id === id)) === JSON.stringify(next)) return;
        update(id, () => next);
        error(''); paint();
      } catch (failure) { cardFailure(id, failure, 'The card could not be refreshed.'); }
    }
    // A missing or failed image shows none, never the previous one.
    async function pairImage(id) {
      let url = null;
      try {
        const response = await fetch(`/api${extensionCards.path(id)}/image`, {cache: 'no-store'});
        if (response.ok) url = URL.createObjectURL(await response.blob());
      } catch (_) {}
      const item = entry(id);
      if (!live() || !item || !extensionCards.pairingPolls(item)) { if (url) URL.revokeObjectURL(url); return; }
      const before = pairImages.get(id);
      if (url) pairImages.set(id, url); else pairImages.delete(id);
      const shown = find(`[data-ext-pair-image="${CSS.escape(id)}"]`);
      if (url && shown) shown.src = url;
      else if (!!url !== !!before) paint();
      if (before) URL.revokeObjectURL(before);
    }

    function signInResult() {
      const result = typeof extensionCards === 'undefined' ? null : extensionCards.takeSignInResult();
      if (result?.failure && view) update(result.id, item => ({...item, result: result.failure, failed: true}));
    }
    async function load() {
      if (!live()) return;
      const mine = ++listRead;
      try {
        const next = coreData(await api('/root/connectors'));
        if (!live() || mine !== listRead) return;
        view = next; error(''); signInResult(); paint();
      } catch (failure) {
        if (!live() || mine !== listRead) return;
        error(failure.message || 'Extensions could not be loaded.');
        if (unreached(failure)) { clearTimeout(loadTimer); loadTimer = setTimeout(load, 3000); }
      }
    }
    async function connection(id, body, taken) {
      const next = coreData(await post(extensionCards.path(id), body));
      if (!live() || !view) return;
      taken?.(next);
      update(id, () => next);
      error(''); paint();
    }
    async function extensionAction(extAction) {
      const {cxId: id, extAction: action} = extAction.dataset;
      if (action === 'key') {
        const form = fieldsFormOf(id);
        form.hidden = !form.hidden;
        if (!form.hidden) form.querySelector('input')?.focus();
        return;
      }
      if (extAction.dataset.extAction === 'sign-in') {
        extAction.disabled = true;
        try { await extensionCards.startSignIn(id); }
        catch (failure) { cardFailure(id, failure, 'Signing in could not be started.'); }
        return;
      }
      const asks = {'remove-choose': 'remove', 'disconnect-choose': 'disconnect'}[action];
      if (asks) {
        const box = questionBox(asks, id);
        box.hidden = !box.hidden;
        if (!box.hidden) box.querySelector('[data-ext-ask-cancel]')?.focus();
        return;
      }
      if (action === 'panel') return togglePanel(id);
      const question = extAction.closest('[data-ext-ask]');
      enable(question ? [...question.querySelectorAll('[data-ext-action]')] : [extAction], false);
      try { await connection(id, extensionCards.request[action](extAction.dataset.extVersion)); }
      catch (failure) { cardFailure(id, failure, 'The extension could not be changed.'); }
    }

    // Extensions can be set up elsewhere (Chat) or register their panel late, so these read the list again.
    const signedIn = () => { if (live()) load(); };
    const panelRegistered = () => { if (live()) load(); };
    document.addEventListener('extension-sign-in-finished', signedIn);
    document.addEventListener('extension-panel-registered', panelRegistered);

    root.addEventListener('click', async event => {
      const closest = selector => event.target.closest(selector);
      const fieldsForm = closest('[data-ext-form]');
      if (fieldsForm && closest('[data-ext-form-cancel]')) { fieldsForm.reset(); fieldsForm.hidden = true; return; }
      const question = closest('[data-ext-ask]');
      if (question && closest('[data-ext-ask-cancel]')) {
        const {extAsk, cxId} = question.dataset;
        question.hidden = true;
        actionButton(`${extAsk}-choose`, cxId)?.focus();
        return;
      }
      const extension = closest('[data-ext-action]');
      if (extension) return extensionAction(extension);
      const choose = closest('[data-cx-site-choose]');
      if (choose) {
        const site = choose.dataset.cxSiteChoose;
        askSite(askedSite === site ? null : site);
        if (askedSite) siteRow(site).querySelector('[data-cx-site-keep]').focus();
      } else if (closest('[data-cx-site-keep]')) {
        const site = askedSite;
        askSite(null);
        siteRow(site)?.querySelector('[data-cx-site-choose]').focus();
      } else if (closest('[data-cx-site-action]')) await signOutSite(closest('[data-cx-site-action]'));
      else if (closest('[data-cx-connect]')) openConnect(true);
      else if (closest('[data-cx-connect-cancel]')) openConnect(false);
      else if (closest('[data-cx-browser-retry]')) await loadBrowser(true);
    });
    root.addEventListener('change', async event => {
      const toggle = event.target.closest('[data-ext-switch]');
      if (!toggle) return;
      const {cxId: id, agentId} = toggle.dataset;
      toggle.disabled = true;
      try { await connection(id, extensionCards.request.switch(agentId, toggle.checked)); }
      catch (failure) { cardFailure(id, failure, 'The extension could not be switched.'); }
    });
    root.addEventListener('submit', async event => {
      const connectForm = event.target.closest('[data-cx-connect-form]');
      const fieldsForm = !connectForm && event.target.closest('[data-ext-form]');
      if (!connectForm && !fieldsForm) return;
      event.preventDefault();
      if (connectForm) return connectWebsite(connectForm);
      const id = fieldsForm.dataset.extForm;
      if (savingForms.has(id)) return;
      const values = Object.fromEntries([...fieldsForm.querySelectorAll('input')].map(input => [input.name, input.value.trim()]));
      fieldsForm.querySelector('[data-ext-error]').hidden = true;
      savingForms.add(id); paintSaving(id);
      const taken = next => {
        const form = fieldsFormOf(id);
        if (form && next.status !== 'needs_attention') { form.reset(); form.hidden = true; }
      };
      try { await connection(id, extensionCards.request.accept(values), taken); }
      catch (failure) {
        const form = live() && fieldsFormOf(id);
        if (!form) return;
        const line = form.querySelector('[data-ext-error]');
        form.hidden = false; line.textContent = failure.message || 'The values could not be saved.'; line.hidden = false;
      } finally { savingForms.delete(id); paintSaving(id); }
    });

    const focus = () => { if (live() && document.visibilityState === 'visible') load(); };
    window.addEventListener('focus', focus);
    document.addEventListener('visibilitychange', focus);
    document.addEventListener('visibilitychange', accountsSeen);
    // The area gets a size when its section of Settings opens, and loses it when that closes.
    const accountsResize = typeof ResizeObserver === 'function' ? new ResizeObserver(accountsSeen) : null;
    accountsResize?.observe(accountsArea);
    const watch = new MutationObserver(() => {
      if (live()) return;
      for (const timer of [browserTimer, accountsTimer, restartTimer, loadTimer]) clearTimeout(timer);
      watch.disconnect();
      pairRuns.forEach(run => clearTimeout(run.timer)); pairRuns.clear();
      [...pairImages.keys()].forEach(forgetCode);
      window.removeEventListener('focus', focus);
      document.removeEventListener('visibilitychange', focus);
      document.removeEventListener('visibilitychange', accountsSeen);
      accountsResize?.disconnect();
      document.removeEventListener('extension-sign-in-finished', signedIn);
      document.removeEventListener('extension-panel-registered', panelRegistered);
    });
    watch.observe(container.ownerDocument.body, {childList: true, subtree: true});
    load(); loadBrowser(); accountsSeen();
  }
  return {mount};
})();
