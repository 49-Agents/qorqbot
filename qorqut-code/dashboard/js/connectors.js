// Connections: the agent browser, the websites agents use as the owner, and Qorqbot's extensions (all of them follow the
// contract: treg, OpenRouter, Slack, WhatsApp and Google). `connectorsPanel` renders the panel shown in Settings.
// Extension status comes from /root/connectors (qorqut.connectors). Every extension is an entry of `kind` `contract`: it is
// drawn and set up by js/extension-cards.js, and a card that pairs by a code (such as WhatsApp) reads its code image and its
// status again from here while it is setting up. An entry of any other kind draws nothing.
const connectorsPanel = (() => {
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
    let view = null, browserView = null, browserTimer = 0, browserChecks = 0;
    let accountsView = null, accountsTimer = 0, accountsOnScreen = false, restartTimer = 0, loadTimer = 0;
    const accountsArea = root.querySelector('[data-cx-browser-area]');   // the accounts section itself is hidden until its first answer
    // A pairing card that is setting up: its run ({timer}, the timer of its next round), and the code image
    // it last read as an object URL.
    const pairRuns = new Map(), pairImages = new Map();
    // Each read of a list is numbered: only the answer to the newest one is painted, so an older answer that comes later
    // (a read started by focus beside the timer's) never paints over a newer one.
    let listRead = 0, accountsRead = 0;
    // The panels an extension draws on its own card (js/extension-cards.js `registerConnectionPanel`) that are open now:
    // the extension's id and the node its mount drew into. The node is kept across a repaint of the list, so the panel's
    // content, the text typed in it and a request it has on its way all survive, and `mount` runs only when the owner
    // opens the panel.
    const openPanels = new Map();
    const panelBox = id => root.querySelector(`[data-ext-panel="${CSS.escape(id)}"]`);
    const questionBox = (name, id) => root.querySelector(`[data-ext-ask="${name}"][data-cx-id="${CSS.escape(id)}"]`);
    const panelExpanded = (id, open) => {
      const button = root.querySelector(`[data-ext-action="panel"][data-cx-id="${CSS.escape(id)}"]`);
      if (button) button.setAttribute('aria-expanded', String(open));
    };
    // The fields forms whose values are on their way: their buttons stay off, also in a card drawn again meanwhile.
    const savingForms = new Set();
    const fieldsFormOf = id => root.querySelector(`[data-ext-form="${CSS.escape(id)}"]`);
    const paintSaving = id => fieldsFormOf(id)?.querySelectorAll('button').forEach(button => { button.disabled = savingForms.has(id); });
    // A request that got no answer from Qorqbot at all, as opposed to one it answered with a refusal.
    const unreached = failure => !failure?.code || failure.code === 'network_unavailable' || failure.code === 'invalid_response'
      || failure.httpStatus >= 500;
    const SIGN_IN_STATUS = {true: ['Session saved', 'ok'], false: ['No session', 'warn'], null: ['Status unavailable while the browser is off', '']};
    // The site whose sign-out question is open, and what the list last showed: a read that brings the same list draws
    // nothing, so the keyboard focus and an open question stay where they are.
    let askedSite = null, accountsShown = '';
    function accountRow(item) {
      const [label, tone] = SIGN_IN_STATUS[item.session_saved ?? null], site = esc(item.site), saved = item.session_saved !== false;
      const word = saved ? 'Sign out' : 'Remove', open = askedSite === item.site;
      return `<div class="cx-row cx-account-row" data-cx-site="${site}"><div class="cx-row-main"><div class="cx-row-title"><h3>${site}</h3><span class="cx-status" data-tone="${tone}">${label}</span></div>
          <div class="cx-key" data-cx-site-ask ${open ? '' : 'hidden'}><p class="cx-note" data-tone="info">${saved ? `Sign out of ${site}? Your agents can’t use it until you sign in again.`
            : `Remove ${site} from this list? Your agents have no session there.`}</p>
            <div class="cx-key-actions"><button type="button" class="btn-main btn-sm" data-cx-site-action="sign_out" data-cx-site-name="${site}">${word}</button>
            <button type="button" class="btn-line btn-sm" data-cx-site-keep>Keep it</button></div>
            <p class="cx-note" data-cx-site-error role="alert" hidden></p></div></div>
          <div class="cx-row-action"><button type="button" class="btn-line btn-sm" data-cx-site-choose="${site}" aria-expanded="${open}">${word}</button></div></div>`;
    }
    function paintAccounts() {
      const section = root.querySelector('[data-cx-accounts]'), rows = accountsView?.sites;
      section.hidden = !rows;
      if (section.hidden) return;
      // Ordubashy starts sign-ins from Chat, so this list has to notice them on its own.
      armAccounts();
      const shown = JSON.stringify(rows);
      if (shown === accountsShown) return;
      accountsShown = shown;
      const list = root.querySelector('[data-cx-accounts-list]');
      if (!rows.some(item => item.site === askedSite)) askedSite = null;
      // A list that did change keeps the focus on the same button of the same website.
      const held = list.contains?.(document.activeElement) ? document.activeElement : null;
      const heldSite = held?.closest('[data-cx-site]')?.dataset.cxSite, heldAt = held ? siteButtons(held).indexOf(held) : -1;
      list.hidden = !rows.length;
      root.querySelector('[data-cx-accounts-empty]').hidden = !!rows.length;
      list.innerHTML = rows.map(accountRow).join('');
      if (heldSite) siteButtons(siteRow(heldSite))[heldAt]?.focus();
      root.dispatchEvent(new CustomEvent('connectors-painted', {bubbles: true}));
    }
    const siteRow = site => root.querySelector(`[data-cx-site="${CSS.escape(site)}"]`);
    const siteButtons = node => [...(node?.closest('[data-cx-site]')?.querySelectorAll('button') || [])];
    // The question under one website's row; opening one closes the other.
    function askSite(site) {
      askedSite = site;
      root.querySelectorAll('[data-cx-site]').forEach(row => {
        const open = row.dataset.cxSite === site;
        row.querySelector('[data-cx-site-ask]').hidden = !open;
        row.querySelector('[data-cx-site-choose]').setAttribute('aria-expanded', String(open));
        if (!open) row.querySelector('[data-cx-site-error]').hidden = true;
      });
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
    const accountsError = text => { const el = root.querySelector('[data-cx-accounts-error]'); el.textContent = text || ''; el.hidden = !text; };
    async function loadAccounts(change) {
      const mine = ++accountsRead;
      try {
        const next = coreData(change ? await post('/root/browser-accounts', change) : await api('/root/browser-accounts'));
        if (!live() || mine !== accountsRead) return true;   // a newer read was asked for meanwhile: its answer counts
        accountsView = next; accountsError(''); paintAccounts();
        return true;
      } catch (failure) {
        if (change) throw failure;   // said in the row of that website
        if (live() && mine === accountsRead) {
          accountsError(failure.message || 'Website sign-ins could not be loaded.');
          // While Qorqbot gives no answer the list keeps being read, so the sentence goes once it answers again.
          if (unreached(failure)) armAccounts();
        }
        return false;
      }
    }
    async function signOutSite(button) {
      const site = button.dataset.cxSiteName, buttons = siteButtons(button);
      buttons.forEach(other => { other.disabled = true; });
      try { await loadAccounts({action: button.dataset.cxSiteAction, site}); if (live()) askSite(null); }
      catch (failure) {
        if (!live()) return;
        const said = siteRow(site)?.querySelector('[data-cx-site-error]');
        if (said) { said.textContent = failure.message || 'The sign-out did not work. Try again.'; said.hidden = false; }
        armAccounts();
      } finally { siteButtons(siteRow(site)).forEach(other => { other.disabled = false; }); }
    }
    // "Connect a website": Ordubashy's chat opens with the request written in its box, and the owner sends it.
    async function connectWebsite(form) {
      const site = form.elements.site.value.trim(), problem = form.querySelector('[data-cx-connect-error]'), buttons = form.querySelectorAll('button');
      if (!site) return;
      problem.hidden = true; buttons.forEach(button => { button.disabled = true; });
      try {
        if (typeof settingsCanLeave === 'function' && !await settingsCanLeave()) return;
        const lead = (await loadGlobalAgentProfiles()).find(agent => (agent.role?.id || agent.role_id) === 'ordubashy' && globalRosterAgent(agent));
        if (!lead) throw new Error('Ordubashy isn’t available right now.');
        // The agents page carries Chat; it is opened first, then Ordubashy's chat on it.
        if (!document.querySelector('.global-agents')) await selectGlobal('agents');
        if (!await globalAgentsNavigate(lead.agent_id, {chat: true})) throw new Error('Chat could not be opened. Open it yourself and ask Ordubashy to connect the website.');
        await writeInChat(`connect my ${site}`);
      } catch (failure) {
        if (live()) { problem.textContent = failure.message || 'Chat could not be opened.'; problem.hidden = false; }
        else say(failure.message || 'Chat could not be opened.', {error: true});
      } finally { buttons.forEach(button => { button.disabled = false; }); }
    }
    // Text already waiting in the box stays: the request goes under it.
    async function writeInChat(text) {
      let input = null;
      for (let tries = 0; tries < 100 && !input; tries++) {
        input = document.querySelector('#global-agent-chat .gchat-composer textarea:not(:disabled)');
        if (!input) await new Promise(done => setTimeout(done, 100));
      }
      if (!input) throw new Error(`Chat didn’t open in time. Write “${text}” to Ordubashy there.`);
      input.value = input.value.trim() ? `${input.value.trimEnd()}\n${text}` : text;
      input.dispatchEvent(new Event('input', {bubbles: true}));
      input.focus({preventScroll: true});
    }
    const live = () => root.isConnected;
    const error = text => { const el = root.querySelector('[data-cx-error]'); el.textContent = text || ''; el.hidden = !text; };
    const chromeDownloading = () => !!browserView && !browserView.chrome_installed &&
      ['waiting', 'downloading'].includes(browserView.managed_chrome?.state);
    function paintBrowser() {
      const status = root.querySelector('[data-cx-browser-status]');
      const detail = root.querySelector('[data-cx-browser-detail]');
      const retry = root.querySelector('[data-cx-browser-retry]');
      if (!browserView) return;
      const ready = browserView.ready;
      // The agents' browser runs on the installed Google Chrome; without it the card says "Chrome needed" (the server's text
      // says Qorqbot carries on by itself once it is installed). "Downloading" is only for a browser that already runs on
      // Qorqbot's own build while that build is fetched again.
      const ownChrome = browserView.managed_chrome || {};
      const downloading = chromeDownloading();
      status.textContent = ready ? 'Ready' : !browserView.tool_installed ? 'Tool missing' :
        downloading ? 'Downloading' : !browserView.chrome_installed ? (ownChrome.state === 'failed' ? 'Download failed' : 'Chrome needed') : 'Setup needed';
      status.dataset.tone = ready ? 'ok' : 'warn';
      const agents = browserView.agents || [];
      detail.textContent = ready ? `Ready for ${agents.map(agent => agent.name).join(', ')}.` :
        !browserView.tool_installed ? 'The tool agents use to control their browser isn’t installed. Quit and reopen Qorqbot to install it again.' :
        !browserView.chrome_installed ? ownChrome.explanation || 'Qorqbot needs Google Chrome so your agents can work on the web, and it isn’t installed on this computer. Install it from google.com/chrome. Qorqbot carries on by itself once it is installed.' :
        browserView.explanation || 'Preparing the agent browser…';
      retry.hidden = ready || !browserView.tool_installed;
      retry.disabled = downloading || (!browserView.chrome_installed && !ownChrome.state);
    }
    async function loadBrowser(retry = false) {
      const button = root.querySelector('[data-cx-browser-retry]');
      button.disabled = true;
      try {
        const next = coreData(retry ? await post('/root/browser-setup', {action: 'retry'}) : await api('/root/browser-setup'));
        if (live()) { browserView = next; paintBrowser(); }
      } catch (failure) {
        if (live()) root.querySelector('[data-cx-browser-detail]').textContent = failure.message || 'Could not check browser setup.';
      } finally {
        if (live()) button.disabled = false;
        clearTimeout(browserTimer);
        // The card keeps checking while Chrome is awaited (the owner installing Google Chrome, or a download that takes
        // minutes on a slow connection), and for a minute after it is there, while the browser sets itself up.
        const awaited = !!browserView && !browserView.chrome_installed;
        if (awaited) browserChecks = 0;
        if (live() && !browserView?.ready && (awaited || browserChecks++ < 12))
          browserTimer = setTimeout(() => loadBrowser(), 5000);
      }
    }
    function paint() {
      if (!view) return;
      // A repaint must not close an open panel or draw it again: its node is put back into the card (see below).
      const keptPanels = [...openPanels];
      const focusedBefore = document.activeElement;
      // Nor an open question of a card (remove, disconnect).
      const asked = [...root.querySelectorAll('[data-ext-ask]:not([hidden])')].map(box => [box.dataset.extAsk, box.dataset.cxId]);
      // A repaint must not close the fields form of a contract extension the owner is typing in.
      const openFields = root.querySelector('[data-ext-form]:not([hidden])');
      const problem = openFields?.querySelector('[data-ext-error]:not([hidden])')?.textContent;
      const fields = openFields && {id: openFields.dataset.extForm, focused: openFields.contains(document.activeElement) ? document.activeElement.name : '',
        values: [...openFields.querySelectorAll('input')].map(input => [input.name, input.value])};
      root.querySelector('[data-cx-list]').innerHTML = view.connectors.map(item => item.kind === 'contract' && typeof extensionCards !== 'undefined'
        ? extensionCards.render(item, {esc, image: pairImages.get(item.id)}) : '').join('');
      const fieldsAgain = fields && fieldsFormOf(fields.id);
      if (fieldsAgain) {
        fieldsAgain.hidden = false;
        for (const [name, value] of fields.values) { const input = fieldsAgain.elements[name]; if (input) input.value = value; }
        if (problem) { const line = fieldsAgain.querySelector('[data-ext-error]'); line.textContent = problem; line.hidden = false; }
        paintSaving(fields.id);
        if (fields.focused && fieldsAgain.elements[fields.focused]) fieldsAgain.elements[fields.focused].focus();
      }
      for (const [name, id] of asked) { const box = questionBox(name, id); if (box) box.hidden = false; }
      for (const [id, box] of keptPanels) {
        const fresh = panelBox(id);
        if (!fresh) { openPanels.delete(id); continue; }   // the card is gone: the panel closes with it
        if (fresh !== box) fresh.replaceWith(box);
        box.hidden = false; panelExpanded(id, true);
      }
      // The panel kept its caret: put the focus back in it after its node was moved into the new card.
      if (focusedBefore && typeof focusedBefore.focus === 'function' && keptPanels.some(([, box]) => box.contains?.(focusedBefore)))
        focusedBefore.focus();
      root.dispatchEvent(new CustomEvent('connectors-painted', {bubbles: true}));
      watchPairing();
      watchRestart();
    }
    // While an extension's change waits for Qorqbot's restart, read the list again every few seconds; a read that
    // fails while Qorqbot restarts is tried again, and the card shows the result once Qorqbot is back.
    // The same after a card's request got no answer (Qorqbot may be restarting): until the list loads again.
    function watchRestart() {
      clearTimeout(restartTimer);
      if (!view?.connectors.some(item => item.kind === 'contract' && (item.restarting || item.unreached)) || !live()) return;
      restartTimer = setTimeout(async () => {
        if (!live()) return;
        const mine = ++listRead;
        try {
          const next = coreData(await api('/root/connectors'));
          if (live() && mine === listRead) { view = next; error(''); paint(); }
        } catch { if (mine === listRead) watchRestart(); }
      }, 3000);
    }
    // A request of a contract card that failed: its sentence on that card. With no answer at all (Qorqbot stopping or
    // restarting) the card says so and the list is read again until Qorqbot answers.
    function cardFailure(id, failure, fallback) {
      if (!live() || !view) return;
      const none = unreached(failure);
      const text = none ? extensionCards.UNREACHED : failure.message || fallback;
      view.connectors = view.connectors.map(item => item.kind === 'contract' && item.id === id
        ? {...item, result: text, failed: true, unreached: none} : item);
      paint();
    }
    // An extension's own panel on its card (js/extension-cards.js `registerConnectionPanel`): the button opens it inside
    // the card and closes it again. The extension's mount draws it there, once, when the owner opens it.
    function togglePanel(id) {
      const open = openPanels.get(id);
      if (!open) { openPanel(id); return; }
      openPanels.delete(id);
      open.hidden = true; open.replaceChildren(); panelExpanded(id, false);
    }
    // Draw the panel of an extension the owner just opened into its box on the card.
    function openPanel(id) {
      const box = panelBox(id);
      const panel = typeof extensionCards === 'undefined' ? null : extensionCards.connectionPanel(id);
      if (!box || !panel) return;
      box.hidden = false; panelExpanded(id, true);
      box.replaceChildren();
      try { panel.mount(box, {post, coreData, esc}); }
      catch (failure) { box.textContent = failure?.message || 'This panel could not be opened.'; }
      openPanels.set(id, box);
    }
    // A pairing card that is setting up (js/extension-cards.js `pairingPolls`) reads its code image and its status again every
    // few seconds, the first time at once, only while the page is visible. Its answer replaces the card's entry, so the card
    // turns ready, or back to not set up with its note, by itself. A card that stops setting up forgets its code.
    function watchPairing() {
      const wanted = live() && document.visibilityState === 'visible'
        ? (view?.connectors || []).filter(item => item.kind === 'contract' && extensionCards.pairingPolls(item)).map(item => item.id) : [];
      for (const [id, run] of [...pairRuns]) {
        if (wanted.includes(id)) continue;
        clearTimeout(run.timer); pairRuns.delete(id);
      }
      for (const id of [...pairImages.keys()]) if (!wanted.includes(id)) forgetCode(id);
      for (const id of wanted) {
        if (pairRuns.has(id)) continue;
        const run = {timer: 0};
        pairRuns.set(id, run);
        run.timer = setTimeout(() => pairTick(id, run), 0);
      }
    }
    function forgetCode(id) {
      const url = pairImages.get(id);
      pairImages.delete(id);
      if (url) URL.revokeObjectURL(url);
    }
    async function pairTick(id, run) {
      if (pairRuns.get(id) !== run) return;
      const item = view?.connectors.find(entry => entry.id === id);
      if (!live() || document.visibilityState !== 'visible' || !item || !extensionCards.pairingPolls(item)) { pairRuns.delete(id); return; }
      await Promise.all([pairImage(id), pairRefresh(id)]);
      // Painting the answer may have ended this run meanwhile (and another may have begun).
      if (pairRuns.get(id) === run) run.timer = setTimeout(() => pairTick(id, run), extensionCards.PAIRING_EVERY);
    }
    async function pairRefresh(id) {
      try {
        const next = coreData(await post(extensionCards.path(id), extensionCards.request.refresh()));
        if (!live() || !view) return;
        const before = view.connectors.find(item => item.kind === 'contract' && item.id === id);
        // An answer that says what the card already says repaints nothing, so the code does not flicker.
        if (JSON.stringify(before) === JSON.stringify(next)) return;
        view.connectors = view.connectors.map(item => item.kind === 'contract' && item.id === id ? next : item);
        error(''); paint();
      } catch (failure) { cardFailure(id, failure, 'The card could not be refreshed.'); }
    }
    // The code image of a card, read with the page's own session. No image (the route answers 404, or the read fails) shows
    // no image at all, never the one before.
    async function pairImage(id) {
      let url = null;
      try {
        const response = await fetch(`/api${extensionCards.path(id)}/image`, {cache: 'no-store'});
        if (response.ok) url = URL.createObjectURL(await response.blob());
      } catch (_) { /* No code right now. */ }
      const item = view?.connectors.find(entry => entry.id === id);
      if (!live() || !item || !extensionCards.pairingPolls(item)) { if (url) URL.revokeObjectURL(url); return; }
      const before = pairImages.get(id);
      if (url) pairImages.set(id, url); else pairImages.delete(id);
      const shown = root.querySelector(`[data-ext-pair-image="${CSS.escape(id)}"]`);
      if (url && shown) shown.src = url;
      else if (!!url !== !!before) paint();
      if (before) URL.revokeObjectURL(before);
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
        // No answer at all (Qorqbot stopping or restarting): read again until it answers, which clears the line.
        if (unreached(failure)) { clearTimeout(loadTimer); loadTimer = setTimeout(load, 3000); }
      }
    }
    // A sign-in that finished on the way back to this page (js/extension-cards.js): its refusal shows on the card of the
    // extension; success shows as the status the list now holds.
    function signInResult() {
      const shown = typeof extensionCards === 'undefined' ? null : extensionCards.takeSignInResult();
      if (!shown?.failure || !view) return;
      view.connectors = view.connectors.map(item => item.kind === 'contract' && item.id === shown.id
        ? {...item, result: shown.failure, failed: true} : item);
    }
    const signedIn = () => { if (live()) load(); };
    document.addEventListener('extension-sign-in-finished', signedIn);
    // An extension's asset registers its own card panel after this page was drawn (assets load after the dashboard), so
    // the list is read again to put the panel's button on the card.
    const panelRegistered = () => { if (live()) load(); };
    document.addEventListener('extension-panel-registered', panelRegistered);
    // A contract extension's action: one POST to its connection route, answered with its entry as it is then.
    // `taken` runs with that entry before the card is drawn again.
    async function connection(id, body, taken) {
      const next = coreData(await post(extensionCards.path(id), body));
      if (!live() || !view) return;
      taken?.(next);
      view.connectors = view.connectors.map(item => item.kind === 'contract' && item.id === id ? next : item);
      error(''); paint();
    }
    function openConnect(open) {
      const form = root.querySelector('[data-cx-connect-form]'), button = root.querySelector('[data-cx-connect]');
      form.hidden = !open; button.hidden = open; button.setAttribute('aria-expanded', String(open));
      (open ? form.elements.site : button).focus();
    }
    root.addEventListener('click', async event => {
      const fieldsForm = event.target.closest('[data-ext-form]');
      if (fieldsForm && event.target.closest('[data-ext-form-cancel]')) { fieldsForm.reset(); fieldsForm.hidden = true; return; }
      const question = event.target.closest('[data-ext-ask]');
      if (question && event.target.closest('[data-ext-ask-cancel]')) {
        const {extAsk, cxId} = question.dataset;
        question.hidden = true;
        root.querySelector(`[data-ext-action="${extAsk}-choose"][data-cx-id="${CSS.escape(cxId)}"]`)?.focus();
        return;
      }
      const extAction = event.target.closest('[data-ext-action]');
      if (extAction) {
        const id = extAction.dataset.cxId;
        if (extAction.dataset.extAction === 'key') {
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
        const asks = {'remove-choose': 'remove', 'disconnect-choose': 'disconnect'}[extAction.dataset.extAction];
        if (asks) {
          const box = questionBox(asks, id);
          box.hidden = !box.hidden;
          if (!box.hidden) box.querySelector('[data-ext-ask-cancel]')?.focus();
          return;
        }
        if (extAction.dataset.extAction === 'panel') { togglePanel(id); return; }
        // The choices of one question belong together: pressing any disables all until the answer is back.
        const asking = extAction.closest('[data-ext-ask]');
        const pressed = asking ? [...asking.querySelectorAll('[data-ext-action]')] : [extAction];
        pressed.forEach(button => { button.disabled = true; });
        try { await connection(id, extensionCards.request[extAction.dataset.extAction](extAction.dataset.extVersion)); }
        catch (failure) { cardFailure(id, failure, 'The extension could not be changed.'); }
        return;
      }
      const choose = event.target.closest('[data-cx-site-choose]');
      if (choose) {
        const site = choose.dataset.cxSiteChoose;
        askSite(askedSite === site ? null : site);
        if (askedSite) siteRow(site).querySelector('[data-cx-site-keep]').focus();
        return;
      }
      if (event.target.closest('[data-cx-site-keep]')) { const site = askedSite; askSite(null); siteRow(site)?.querySelector('[data-cx-site-choose]').focus(); return; }
      const siteAction = event.target.closest('[data-cx-site-action]');
      if (siteAction) { await signOutSite(siteAction); return; }
      if (event.target.closest('[data-cx-connect]')) { openConnect(true); return; }
      if (event.target.closest('[data-cx-connect-cancel]')) { openConnect(false); return; }
      if (event.target.closest('[data-cx-browser-retry]')) { await loadBrowser(true); return; }
    });
    root.addEventListener('change', async event => {
      const toggle = event.target.closest('[data-ext-switch]');
      if (!toggle) return;
      toggle.disabled = true;
      try { await connection(toggle.dataset.cxId, extensionCards.request.switch(toggle.dataset.agentId, toggle.checked)); }
      catch (failure) { cardFailure(toggle.dataset.cxId, failure, 'The extension could not be switched.'); }
    });
    root.addEventListener('submit', async event => {
      const connectForm = event.target.closest('[data-cx-connect-form]');
      if (connectForm) { event.preventDefault(); await connectWebsite(connectForm); return; }
      const fieldsForm = event.target.closest('[data-ext-form]');
      if (fieldsForm) {
        event.preventDefault();
        const id = fieldsForm.dataset.extForm;
        if (savingForms.has(id)) return;   // sent once, also when the card was drawn again meanwhile
        const values = Object.fromEntries([...fieldsForm.querySelectorAll('input')].map(input => [input.name, input.value.trim()]));
        fieldsForm.querySelector('[data-ext-error]').hidden = true;
        savingForms.add(id); paintSaving(id);
        // The typed values go only once they were taken: a refused key stays in the form, to be corrected.
        const taken = next => {
          const form = fieldsFormOf(id);
          if (form && next.status !== 'needs_attention') { form.reset(); form.hidden = true; }
        };
        try { await connection(id, extensionCards.request.accept(values), taken); }
        catch (failure) {
          const form = live() && fieldsFormOf(id);
          if (!form) return;
          const problem = form.querySelector('[data-ext-error]');
          form.hidden = false; problem.textContent = failure.message || 'The values could not be saved.'; problem.hidden = false;
        } finally { savingForms.delete(id); paintSaving(id); }
        return;
      }
    });
    // An extension can be set up outside this page (Ordubashy sets Google up from Chat), so returning here reads again.
    const focus = () => { if (live() && document.visibilityState === 'visible') load(); };
    window.addEventListener('focus', focus);
    document.addEventListener('visibilitychange', focus);
    document.addEventListener('visibilitychange', accountsSeen);
    // The area gets a size when its section of Settings opens, and loses it when that closes.
    const accountsResize = typeof ResizeObserver === 'function' ? new ResizeObserver(accountsSeen) : null;
    accountsResize?.observe(accountsArea);
    const watch = new MutationObserver(() => {
      if (live()) return;
      clearTimeout(browserTimer); clearTimeout(accountsTimer); clearTimeout(restartTimer); clearTimeout(loadTimer); watch.disconnect();
      pairRuns.forEach(run => clearTimeout(run.timer)); pairRuns.clear(); [...pairImages.keys()].forEach(forgetCode);
      window.removeEventListener('focus', focus); document.removeEventListener('visibilitychange', focus);
      document.removeEventListener('visibilitychange', accountsSeen); accountsResize?.disconnect();
      document.removeEventListener('extension-sign-in-finished', signedIn);
      document.removeEventListener('extension-panel-registered', panelRegistered);
    });
    watch.observe(container.ownerDocument.body, {childList: true, subtree: true});
    load(); loadBrowser(); accountsSeen();
  }
  return {mount};
})();
