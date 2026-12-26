// Environment defaults belong to Global; a project saves only its explicit overrides.
let envView = null;
const ENV_KEY_JS = /^[A-Za-z_][A-Za-z0-9_]*$/;
const envScope = () => state.scope === "global" ? "global" : state.project;
const envCurrent = p => envView === p && p.pane.isConnected && envScope() === p.scope;

// Settings: a section list on the left, one section on the right, and search across every setting. Global settings
// have every section; a project has only its environment overrides.
const SETTINGS_SECTIONS = [
  {id: 'connections', title: 'Connections', icon: 'M9 2v5M15 2v5M6 7h12v4a6 6 0 0 1-12 0ZM12 17v5'},
  {id: 'agents', title: 'Agents', icon: 'M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6'},
  {id: 'appearance', title: 'Appearance', icon: 'M12 3a9 9 0 1 0 0 18ZM12 3a9 9 0 0 1 0 18'},
  {id: 'notifications', title: 'Notifications', icon: 'M8 15v-3c0-2 1-2 1-5a3 3 0 1 1 6 0c0 3 1 3 1 5v3M5 15h14l2 4H3ZM5 22h14'},
  {id: 'environment', title: 'Environment', icon: 'm8 6-6 6 6 6m8-12 6 6-6 6'},
  {id: 'projects', title: 'Projects', icon: 'M3 7V5h6l2 2h10v12H3Z'},
  {id: 'about', title: 'About & privacy', icon: 'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20ZM12 16v-5M12 8h.01'},
];
const SETTINGS_SECTION_KEY = 'qorqbot:settings-section';
let settingsShowSection = () => {};

function settingsRow({label, help = '', control = '', keywords = '', attrs = ''}) {
  return `<div class="st-row" data-search="${esc((label + ' ' + help + ' ' + keywords).toLowerCase())}" ${attrs}>
    <div class="st-row-text"><div class="st-label">${label}</div>${help ? `<div class="st-help">${help}</div>` : ''}</div>
    <div class="st-control">${control}</div></div>`;
}
const settingsChoice = (name, options, current) => `<div class="seg" role="radiogroup" aria-label="${esc(name)}">${options.map(([value, label]) =>
  `<button type="button" role="radio" aria-checked="${value === current}" data-choice="${esc(name)}" data-value="${esc(value)}">${esc(label)}</button>`).join('')}</div>`;
const settingsSwitch = (name, on, label) => `<label class="set-switch"><input type="checkbox" role="switch" data-switch="${esc(name)}" aria-label="${esc(label)}"${on ? ' checked' : ''}><span class="set-switch-track" aria-hidden="true"></span></label>`;
// One headed group of a section: the record panels' section head, then its rows.
const settingsGroup = (title, inner, search = '') => `<div class="record-section"${search ? ` data-search="${esc(search)}"` : ''}><div class="record-section-head"><h4>${title}</h4></div>${inner}</div>`;

// Where this computer keeps its notification settings. In a browser tab the browser decides, not the computer.
function notificationSettingsPlace(platform = navigator.platform || '', agent = navigator.userAgent || '') {
  if (!/Electron/i.test(agent)) return 'your browser’s settings for this page';
  if (/mac/i.test(platform)) return 'System Settings > Notifications';
  if (/win/i.test(platform)) return 'Settings > System > Notifications';
  return 'your computer’s notification settings';
}

async function renderSettings(c) {
  envView?.testing?.unsubscribe?.();
  const scope = envScope(), global = state.scope === "global";
  const pane = document.createElement("div");
  pane.className = "pane settingspane" + (global ? " st-global" : "");
  const p = envView = { pane, scope, global, url: global ? "/root/env" : "/project/" + encodeURIComponent(state.project) + "/env",
    rows: [], inherited: [], shownInherited: new Set(), loaded: false, saving: false, dirty: false, saveRun: null, leaving: null, testing: null };
  const sections = global ? SETTINGS_SECTIONS : SETTINGS_SECTIONS.filter(section => section.id === 'environment');
  const environment = `
    <p class="st-help">${global ? "Shared defaults for all projects and Global agents. Projects can override individual values." : "Global values are inherited automatically. Override a value for this project, or use Global again."}</p>
    <div class="envrows" id="envrows"></div>
    <div class="envactions"><button type="button" class="btn-line btn-sm" id="envadd" disabled>Add variable</button>
      <button type="button" class="btn-main btn-sm" id="envsave" disabled>Save</button></div>
    <div class="set-note muted small" id="envnote" role="status"></div>
    <p class="st-help">Changes apply to new agent sessions and later jobs. Agents already running keep their current environment.</p>`;
  const look = appearance.get(), alerts = desktopNotify.prefs();
  const body = {
    connections: `<div class="st-block" data-search="connections browser websites extensions openrouter voice input microphone treg whatsapp imessage google gmail slack" data-connectors-slot></div>`,
    agents: `${global ? settingsGroup('Agent sessions', '<div class="st-rows" data-agent-mode></div>') : ''}
      ${settingsGroup('Claude Code and Codex', `<div class="st-rows" data-agent-clients></div>${global ? '<div class="st-rows" data-agent-extras></div>' : ''}`)}
      <div class="record-section" data-search="agents model provider account switch client effort claude codex"><div class="record-section-head"><h4>Each agent</h4></div>
        <p class="st-help">The client, model and effort each agent runs on. Leave a field empty to use the default.</p><div data-agent-options></div>
        <div class="ao-list" data-context-filing></div><p class="ao-foot">${esc(agentOptions.NOTE)}</p></div>
      ${global ? settingsGroup('Experimental', settingsRow({label: 'Testing mode', keywords: 'testing overseer global agent roster chat workspace experimental',
        help: 'Show Overseer in the Global agent roster and enable its chat and workspace. Also shows the Timeline, Journal, Files, Explorer, Expert agents and Agentic layer views in Ordubashy’s pane. Off by default.<span class="set-testing-note" id="set-testing-note" role="status"></span>',
        control: `<label class="set-switch" for="set-testing-toggle"><input type="checkbox" id="set-testing-toggle" role="switch" aria-label="Testing mode" disabled><span class="set-switch-track" aria-hidden="true"></span><span class="set-switch-label" id="set-testing-state">Loading…</span></label>`,
        attrs: 'data-testing-mode'}), 'experimental testing mode') : ''}`,
    appearance: (global ? settingsGroup('Timezone', settingsRow({label: 'Timezone', keywords: 'time zone clock calendar reminders utc offset',
        help: 'The one clock for the whole installation: calendar, Focus, reminders and the times agents are told. <span id="set-timezone-note" role="status"></span>',
        control: `<input class="inp" id="set-timezone" list="set-timezone-list" value="${esc(SJ_ZONE)}" autocomplete="off" spellcheck="false" aria-label="Timezone"><datalist id="set-timezone-list">${ownerTimezoneZones().map(zone => `<option value="${esc(zone)}">${esc(ownerTimezoneOffset(zone))}</option>`).join('')}</datalist>`}), 'timezone clock') : '') + settingsGroup('Display', `${settingsRow({label: 'Theme', keywords: 'dark light system mode color colour', help: 'System follows your computer’s light or dark setting.',
        control: settingsChoice('theme', [['dark', 'Dark'], ['light', 'Light'], ['system', 'System']], look.theme)})}
      ${settingsRow({label: 'Text size', keywords: 'font zoom bigger smaller scale', help: 'Scales the whole dashboard.',
        control: settingsChoice('textSize', [['small', 'Small'], ['default', 'Default'], ['large', 'Large']], look.textSize)})}
      <p class="st-help">Saved for this browser only.</p>`),
    notifications: settingsGroup('Desktop alerts', `${settingsRow({label: 'Agent replies', keywords: 'notify alert message reply desktop',
        help: 'When an agent answers you while the dashboard is in the background.', control: settingsSwitch('replies', alerts.replies, 'Desktop notifications for agent replies')})}
      ${settingsRow({label: 'Signoffs waiting on you', keywords: 'notify alert approval signoff decision desktop',
        help: 'When an approval or decision needs you.', control: settingsSwitch('signoffs', alerts.signoffs, 'Desktop notifications for Signoffs')})}
      ${settingsRow({label: 'Reminders', keywords: 'notify alert reminder due desktop',
        help: 'When one of your reminders is due.', control: settingsSwitch('reminders', alerts.reminders, 'Desktop notifications for due reminders')})}
      ${settingsRow({label: 'Failed routines', keywords: 'notify alert routine failed failure error desktop',
        help: 'When a routine run fails.', control: settingsSwitch('routines', alerts.routines, 'Desktop notifications for failed routines')})}
      ${settingsRow({label: 'Test', keywords: 'notification permission test', help: '<span data-notify-status></span>',
        control: '<button type="button" class="btn-line btn-sm" data-notify-test>Send a test</button>'})}`),
    environment: settingsGroup('Environment variables', environment, 'environment variables api keys env secrets token'),
    projects: settingsGroup('Archived projects', `<p class="st-help">An archived project keeps its saved work here until you restore it.</p><div class="st-rows" data-project-restore></div>`,
      'archived projects archive restore bring back deleted project'),
    about: settingsGroup('About', `<div class="st-rows"><div data-about><p class="st-help">Loading…</p></div>
      ${settingsRow({label: 'Take the walkthrough again', keywords: 'tour onboarding help guide tutorial walkthrough',
        help: 'Three short cards about your workspace.', control: '<button type="button" class="btn-line btn-sm" data-onboarding-replay>Start</button>'})}</div>`) +
      settingsGroup('Privacy', `<p class="st-label">Private by design. Your work stays on this computer.</p>
        <p class="st-help">Qorqbot’s servers know only your sign-in email, whether you use it for personal or work, and a daily check that it is running. Never your conversations, files, records or what your agents do.</p>
        <ul class="st-help"><li>You sign in on each service’s own page, or give Ordubashy the password when it asks so it can sign in for you. Qorqbot has no password store and its servers never see your passwords; website sessions stay in your agents’ private browsers on this computer.</li>
          <li>Every connection is optional, and you can turn it off at any time.</li>
          <li>What you ask your agents goes to Claude or Codex under your own account, the same as when you use them directly.</li></ul>`,
        'privacy data collect tracking passwords private local'),
  };
  const icon = path => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
  pane.innerHTML = `
    <header class="agfiles-head"><div><strong>${global ? 'Settings' : 'Project settings'}</strong></div>
      ${global ? `${searchField({placeholder: "Search settings", attrs: {"data-settings-search": true}})}` : ''}</header>
    <div class="agfiles-layout">
      ${global ? `<nav class="agfiles agfiles-tree" aria-label="Settings sections">${sections.map(section =>
        `<div class="agfiles-row" style="--depth:0"><button type="button" class="agfiles-name" data-section-link="${section.id}">${icon(section.icon)}<span>${section.title}</span></button></div>`).join('')}</nav>` : ''}
      <div class="agfiles-detail"><div class="st-column">${sections.map(section => `<section class="st-section" data-section="${section.id}" data-title="${esc(section.title)}" aria-label="${esc(section.title)}">${body[section.id]}</section>`).join('')}
        <p class="st-help" data-settings-empty hidden>No settings match your search.</p></div></div>
    </div>`;
  c.appendChild(pane);
  if (global) agentSplitMount(pane.querySelector('.agfiles-layout'), 'qorqut.settings.listWidth');
  if (global) {
    const testing = p.testing = {
      toggle: pane.querySelector("#set-testing-toggle"), state: pane.querySelector("#set-testing-state"),
      note: pane.querySelector("#set-testing-note"), loaded: false, saving: false,
    };
    testing.toggle.onchange = () => saveTestingMode(p);
    testing.unsubscribe = testingModeSubscribe(() => {
      if (p.pane.isConnected && p.testing === testing && !testing.saving) paintTestingMode(p);
    });
    void loadTestingMode(p);
  }
  // Sections: one at a time, remembered; search shows every matching setting across sections.
  let current = 'connections';
  try { current = localStorage.getItem(SETTINGS_SECTION_KEY) || current; } catch (_) { /* First section. */ }
  if (!sections.some(section => section.id === current)) current = sections[0].id;
  const search = pane.querySelector('[data-settings-search]');
  function show(id) {
    current = id;
    try { localStorage.setItem(SETTINGS_SECTION_KEY, id); } catch (_) { /* Not remembered. */ }
    if (search && search.value) { search.value = ''; filter(); }
    paintSections();
  }
  function paintSections() {
    const query = (search?.value || '').trim().toLowerCase();
    pane.classList.toggle('st-searching', !!query);
    pane.querySelectorAll('[data-section-link]').forEach(link => {
      const on = !query && link.dataset.sectionLink === current;
      link.setAttribute('aria-current', String(on));
      link.closest('.agfiles-row').classList.toggle('selected', on);
    });
    pane.querySelectorAll('.st-section').forEach(section => { section.hidden = query ? section.dataset.matches === '0' : section.dataset.section !== current; });
  }
  function filter() {
    const query = (search?.value || '').trim().toLowerCase();
    let any = false;
    pane.querySelectorAll('.st-section').forEach(section => {
      let matches = 0;
      section.querySelectorAll('[data-search]').forEach(item => {
        const hit = !query || item.dataset.search.includes(query) || section.dataset.title.toLowerCase().includes(query);
        item.classList.toggle('st-miss', !hit);
        if (hit) matches++;
      });
      section.dataset.matches = String(matches);
      if (matches) any = true;
    });
    pane.querySelector('[data-settings-empty]').hidden = !query || any;
    paintSections();
  }
  settingsShowSection = id => { if (pane.isConnected && sections.some(section => section.id === id)) show(id); };
  pane.querySelectorAll('[data-section-link]').forEach(link => link.addEventListener('click', () => show(link.dataset.sectionLink)));
  search?.addEventListener('input', filter);
  // Rows that arrive later (connectors, CLI status, About) join the current search.
  pane.addEventListener('connectors-painted', filter);
  pane.addEventListener('settings-painted', filter);
  search?.addEventListener('keydown', event => { if (event.key === 'Escape' && search.value) { event.stopPropagation(); search.value = ''; filter(); } });
  paintSections();
  // Walkthrough: it leaves this page, so unsaved environment changes are asked about first.
  pane.querySelector('[data-onboarding-replay]')?.addEventListener('click', async () => { if (await settingsCanLeave()) onboarding.start(); });
  // Appearance
  pane.querySelectorAll('[data-choice]').forEach(button => button.addEventListener('click', () => {
    appearance.set({[button.dataset.choice]: button.dataset.value});
    button.parentElement.querySelectorAll('[role="radio"]').forEach(other => other.setAttribute('aria-checked', String(other === button)));
  }));
  // Timezone: saved when the field changes to an installed zone; applies here at once.
  const zoneInput = pane.querySelector('#set-timezone'), zoneNote = pane.querySelector('#set-timezone-note');
  if (zoneInput) {
    const paintZone = (saved = false) => {
      const offset = ownerTimezoneOffset(SJ_ZONE);
      zoneNote.textContent = [saved ? 'Saved.' : '', offset ? `(${offset} now)` : ''].filter(Boolean).join(' '); zoneNote.classList.remove('error');
    };
    paintZone();
    zoneInput.addEventListener('change', async () => {
      const zone = zoneInput.value.trim();
      if (zone === SJ_ZONE) return;
      zoneInput.disabled = true;
      try { await ownerTimezoneSave(zone); paintZone(true); }
      catch (error) { zoneInput.value = SJ_ZONE; zoneNote.textContent = uiFailure(error); zoneNote.classList.add('error'); }
      zoneInput.disabled = false;
    });
  }
  // Notifications
  const notifyStatus = () => {
    const el = pane.querySelector('[data-notify-status]'); if (!el) return;
    const permission = desktopNotify.permission();
    el.textContent = permission === 'granted' ? 'Allowed by your computer.' : permission === 'denied'
      ? `Blocked. Allow notifications for Qorqbot in ${notificationSettingsPlace()}.` : permission === 'unsupported'
      ? 'This browser can’t show desktop notifications.' : 'Your computer asks once when you turn one on.';
  };
  notifyStatus();
  pane.querySelectorAll('[data-switch]').forEach(box => box.addEventListener('change', async () => {
    box.disabled = true;
    const next = await desktopNotify.enable(box.dataset.switch, box.checked);
    box.checked = !!next[box.dataset.switch];
    box.disabled = false; notifyStatus();
  }));
  pane.querySelector('[data-notify-test]')?.addEventListener('click', async () => {
    if (desktopNotify.permission() === 'default' && desktopNotify.supported()) await Notification.requestPermission();
    notifyStatus();
    const sent = desktopNotify.send({kind: 'test', title: 'Qorqbot', body: 'Notifications are working.', force: true});
    if (sent) pane.querySelector('[data-notify-status]').textContent = `Sent. If nothing appeared, look in ${notificationSettingsPlace()}.`;
  });
  if (global) {
    connectorsPanel.mount(pane.querySelector('[data-connectors-slot]'));
    paintAgentMode(pane); paintAgentClients(pane); void paintAgentOptions(pane); paintContextFiling(pane); void paintAbout(pane);
    void projectRestoreMount(pane.querySelector('[data-project-restore]'), {painted: () => pane.dispatchEvent(new Event('settings-painted'))});
  }
  pane.querySelector("#envsave").onclick = () => saveEnv(p);
  pane.querySelector("#envadd").onclick = () => {
    p.rows.push({ key: "", value: "", shown: true }); envDirty(p); paintEnv(p);
    pane.querySelector(".envrow:last-child .ek")?.focus();
  };
  await loadEnv(p);
}

function testingModeNote(p, message, {error = false, retry = false} = {}) {
  const testing = p.testing;
  if (!testing) return;
  testing.note.textContent = message;
  testing.note.classList.toggle("error", error && !!message);
  if (retry) {
    const button = document.createElement("button");
    button.type = "button"; button.className = "btn-line btn-sm set-testing-retry"; button.textContent = "Try again";
    button.onclick = () => loadTestingMode(p);
    testing.note.append(" ", button);
  }
}
function paintTestingMode(p) {
  const testing = p.testing;
  if (!testing) return;
  testing.toggle.checked = testingModeEnabled();
  testing.state.textContent = testingModeEnabled() ? "On" : "Off";
  testing.toggle.disabled = testing.saving || !testing.loaded;
}
async function loadTestingMode(p) {
  const testing = p.testing;
  if (!testing || testing.saving) return;
  testing.loaded = false;
  testing.toggle.disabled = true;
  testing.state.textContent = "Loading…";
  testingModeNote(p, "Loading Testing mode…");
  await testingModeLoad(true);
  if (!p.pane.isConnected || p.testing !== testing) return;
  if (testingModeFailed()) {
    testing.toggle.checked = false;
    testing.state.textContent = "Off";
    testingModeNote(p, testingModeMessage(), {error: true, retry: true});
    return;
  }
  testing.loaded = true;
  testingModeNote(p, "");
  paintTestingMode(p);
}
async function saveTestingMode(p) {
  const testing = p.testing;
  if (!testing || testing.saving || !testing.loaded) return;
  const wanted = testing.toggle.checked;
  testing.saving = true;
  testing.toggle.disabled = true;
  testing.state.textContent = wanted ? "On" : "Off";
  testingModeNote(p, "Saving Testing mode…");
  try {
    const enabled = await testingModeSet(wanted);
    if (!p.pane.isConnected || p.testing !== testing) return;
    testing.toggle.checked = enabled;
    testing.state.textContent = enabled ? "On" : "Off";
    testingModeNote(p, enabled ? "Testing mode on. Overseer is available." : "Testing mode off. Overseer is available in testing mode only.");
  } catch (error) {
    if (!p.pane.isConnected || p.testing !== testing) return;
    testing.toggle.checked = testingModeEnabled();
    testing.state.textContent = testingModeEnabled() ? "On" : "Off";
    testingModeNote(p, error?.message || "Testing mode could not be saved.", {error: true});
  } finally {
    testing.saving = false;
    if (p.pane.isConnected && p.testing === testing) paintTestingMode(p);
  }
}

// Agents section: how agents run (js/agent-mode.js) comes first because it changes what the rows below mean; the extra rows
// (the extra-rows script) appear only when agents run the legacy way.
function paintAgentMode(pane) {
  const host = pane.querySelector('[data-agent-mode]'); if (!host) return;
  const panel = agentMode.mount(host);
  panel.root.addEventListener('agent-mode-painted', () => pane.dispatchEvent(new Event('settings-painted')));
  const extras = pane.querySelector('[data-agent-extras]'); if (!extras) return;
  agentTrustRow.mount(extras, {onChange: () => pane.dispatchEvent(new Event('settings-painted'))});
}

// Agents section: Claude Code and Codex, downloaded and signed in from here (js/agent-clients.js).
function paintAgentClients(pane) {
  const host = pane.querySelector('[data-agent-clients]'); if (!host) return;
  const panel = agentClients.mount(host);
  panel.root.addEventListener('agent-clients-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

// One row per agent: client, model and effort (js/agent-options.js). The agent list is the one the agents menu shows, with
// Ordubashy first and Learning Applier last, so the Context filing row (js/context-filing.js) sits right under Learning Applier's.
const agentOptionsRank = role => role === 'ordubashy' ? 0 : role === 'learning-applier' ? 2 : role === 'watcher' ? 3 : 1;
async function paintAgentOptions(pane) {
  const host = pane.querySelector('[data-agent-options]'); if (!host) return;
  host.innerHTML = '<div class="st-rows"><p class="ao-empty">Reading your agents…</p></div>';
  let agents;
  try { agents = (await loadGlobalAgentProfiles()).filter(globalRosterAgent).map(a => ({agent_id: a.agent_id, name: a.display_name || a.name || a.agent_id, role: a.role?.id || a.role_id}))
    .sort((a, b) => agentOptionsRank(a.role) - agentOptionsRank(b.role)); }
  catch (_) { host.innerHTML = '<div class="st-rows"><p class="ao-empty">Your agents couldn’t be read. Reload the page to try again.</p></div>'; return; }
  if (!host.isConnected) return;
  const panel = agentOptions.mount(host, agents, {foot: false});
  panel.root.classList.add('st-rows');
  panel.root.addEventListener('agent-options-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

// Which client and model file into shared Context (js/context-filing.js): one row under the agents' rows.
function paintContextFiling(pane) {
  const host = pane.querySelector('[data-context-filing]'); if (!host) return;
  const panel = contextFiling.mount(host);
  panel.root.addEventListener('context-filing-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

// The Qorqbot account row in About (qorqut/account.py): who is signed in, personal or work use, and sign out.
function settingsAccountRow(account) {
  if (!account.signed_in) {
    return settingsRow({label: 'Qorqbot account', keywords: 'account sign in email login license',
      help: 'Not signed in.', control: '<button type="button" class="btn-line btn-sm" data-account-signin>Sign in</button>'});
  }
  const info = account.account || {};
  const license = accountGate.licenseMessage(account);
  const note = license && license.text ? ` ${esc(license.text)}` : '';
  const link = `<a href="${accountGate.LICENSE_URL}" target="_blank" rel="noopener noreferrer">License</a>`;
  const use = info.use === 'work'
    ? `For work${info.company ? ` at ${esc(info.company)}` : ''}.${note} ${link}`
    : `Personal use.${note}`;
  return settingsRow({label: 'Qorqbot account', keywords: 'account sign in email login license commercial paid plan',
    help: `${esc(info.email || '')} · ${use}
      <div class="cx-key st-ask" data-account-ask hidden><p class="cx-note" data-tone="info">Sign out of Qorqbot? You’ll need a new code from your email to sign in again.</p>
        <div class="cx-key-actions"><button type="button" class="btn-main btn-sm" data-account-signout>Sign out</button>
          <button type="button" class="btn-line btn-sm" data-account-stay>Stay signed in</button></div>
        <p class="cx-note" data-account-failed role="alert" hidden></p></div>`,
    control: '<button type="button" class="btn-line btn-sm" data-account-leave>Sign out</button>'});
}
function settingsAccountRefresh() {
  const pane = document.querySelector('.settingspane');
  if (pane) paintAbout(pane);
}

// About section: version and folders (owner_settings.about_view).
async function paintAbout(pane) {
  const host = pane.querySelector('[data-about]'); if (!host) return;
  let view, account = null;
  try { view = coreData(await api('/root/about')); } catch (error) { host.innerHTML = `<p class="st-help">${esc(error.message || 'Could not read version details.')}</p>`; return; }
  try { account = await accountGate.read(); } catch (_) { /* Shown without the account row. */ }
  const appView = typeof appUpdate === 'undefined' ? null : await appUpdate.refresh();
  if (!host.isConnected) return;
  const copy = value => value ? `<button type="button" class="btn-line btn-sm" data-copy="${esc(value)}">Copy path</button>` : '';
  const update = !appView?.supported && account && account.update
    ? ` · <a href="${esc(account.update.url)}" target="_blank" rel="noopener noreferrer">Qorqbot ${esc(account.update.version)} is available</a>` : '';
  host.innerHTML = settingsRow({label: 'Version', keywords: 'version update release', help: esc(view.version || 'Development server') + update}) +
    '<div data-app-update></div>' +
    (account ? settingsAccountRow(account) : '') +
    (view.install_folder ? settingsRow({label: 'Program folder', keywords: 'install folder path', help: `<code>${esc(view.install_folder)}</code>`, control: copy(view.install_folder)}) : '') +
    (view.data_folder ? settingsRow({label: 'Your data', keywords: 'data folder records backup path', help: `<code>${esc(view.data_folder)}</code> All records, chats and history. Back up this folder to keep them.`, control: copy(view.data_folder)}) : '') +
    (view.logs_folder ? settingsRow({label: 'Logs', keywords: 'logs debug troubleshoot path', help: `<code>${esc(view.logs_folder)}</code>`, control: copy(view.logs_folder)}) : '');
  if (typeof appUpdate !== 'undefined') appUpdate.mount(host.querySelector('[data-app-update]'), {onPaint: () => pane.dispatchEvent(new Event('settings-painted'))});
  pane.dispatchEvent(new Event('settings-painted'));
  // Signing out asks once more in the row; a sign-out that fails says so there and nothing else changes.
  const ask = host.querySelector('[data-account-ask]'), leave = host.querySelector('[data-account-leave]');
  const askSignOut = open => { ask.hidden = !open; leave.hidden = open; (open ? ask.querySelector('[data-account-stay]') : leave).focus(); };
  leave?.addEventListener('click', () => askSignOut(true));
  ask?.querySelector('[data-account-stay]').addEventListener('click', () => askSignOut(false));
  host.querySelector('[data-account-signout]')?.addEventListener('click', async event => {
    const button = event.currentTarget, failed = ask.querySelector('[data-account-failed]');
    button.disabled = true; failed.hidden = true;
    try { await accountGate.send('logout', {}); }
    catch (error) {
      button.disabled = false;
      failed.textContent = error.message || 'The sign-out did not work. Try again.'; failed.hidden = false;
      return;
    }
    if (typeof attentionQueue !== 'undefined') attentionQueue.forgetSignoffs?.();
    paintAbout(pane);
    accountGate.enforce();
  });
  host.querySelector('[data-account-signin]')?.addEventListener('click', () => accountGate.signIn());
  host.querySelectorAll('[data-copy]').forEach(button => button.addEventListener('click', () => copyFrom(button, button.dataset.copy)));
}

function envError(p, message, retry = false) {
  const note = p.pane.querySelector("#envnote");
  note.textContent = message;
  if (retry) {
    const button = document.createElement("button");
    button.type = "button"; button.className = "btn-line btn-sm"; button.id = "envretry"; button.textContent = "Try again";
    button.onclick = () => loadEnv(p); note.append(" ", button);
  }
}
async function loadEnv(p) {
  envError(p, "Loading environment…");
  try {
    const r = await api(p.url);
    if (!envCurrent(p)) return;
    if (r.error || !Array.isArray(r.pairs)) throw new Error(r.error || "Environment response is unavailable.");
    p.rows = r.pairs.map(row => ({ ...row }));
    p.inherited = (r.inherited || []).map(row => ({ ...row }));
    p.loaded = true; p.dirty = false;
    envError(p, ""); paintEnv(p);
  } catch (error) {
    if (envCurrent(p)) envError(p, error.message || "Could not load environment.", true);
  }
}
function envDirty(p) {
  p.dirty = true;
  p.pane.querySelector("#envsave").disabled = p.saving || !p.loaded;
  envError(p, "");
}
function paintEnv(p) {
  const inherited = new Map(p.inherited.map(row => [row.key, row.value]));
  const local = new Set(p.rows.map(row => row.key.trim()));
  const shown = [
    ...p.inherited.filter(row => !local.has(row.key)).map(row => ({ ...row, inherited: true, shown: p.shownInherited.has(row.key) })),
    ...p.rows.map((row, index) => ({ ...row, index })),
  ];
  p.pane.querySelector("#envrows").innerHTML = shown.map(row => {
    const override = !p.global && inherited.has(row.key.trim()) && !row.inherited;
    const source = row.inherited ? "Global" : override ? "Project override" : p.global ? "Global" : "Project";
    return `<div class="envrow" data-index="${row.index ?? ""}">
      <div class="envkey"><input class="ek mono ef-control" aria-label="Variable name" placeholder="KEY" value="${esc(row.key)}" ${row.inherited ? "disabled" : override ? "readonly" : ""} spellcheck="false"><span class="envsource">${source}</span></div>
      <div class="envvalue"><input type="${row.shown ? 'text' : 'password'}" class="ev mono ef-control" aria-label="Value for ${esc(row.key || "new variable")}" placeholder="value" value="${esc(row.value)}" ${row.inherited ? "disabled" : ""} autocomplete="off" spellcheck="false">
        <button type="button" class="envshow" aria-pressed="${!!row.shown}" aria-label="${row.shown ? 'Hide' : 'Show'} the value of ${esc(row.key || "new variable")}">${row.shown ? 'Hide' : 'Show'}</button></div>
      <button class="envdel" type="button" data-key="${esc(row.key)}" data-action="${row.inherited ? "override" : "remove"}" aria-label="${row.inherited ? "Override " : override ? "Use Global for " : "Remove "}${esc(row.key || "variable")}">${row.inherited ? "Override" : override ? "Use Global" : "×"}</button>
    </div>`;
  }).join("") || '<p class="muted small">No environment variables yet.</p>';
  p.pane.querySelectorAll(".envrow").forEach(row => {
    const button = row.querySelector(".envdel"), show = row.querySelector(".envshow"), field = row.querySelector(".ev");
    // Saved values are often API keys: each stays covered until the owner presses its Show.
    show.onclick = () => {
      const shown = field.type === "password", name = row.querySelector(".ek").value || "new variable";
      field.type = shown ? "text" : "password";
      if (row.dataset.index) p.rows[Number(row.dataset.index)].shown = shown;
      else if (shown) p.shownInherited.add(button.dataset.key); else p.shownInherited.delete(button.dataset.key);
      show.textContent = shown ? "Hide" : "Show"; show.setAttribute("aria-pressed", String(shown));
      show.setAttribute("aria-label", `${shown ? "Hide" : "Show"} the value of ${name}`);
    };
    if (button.dataset.action === "override") {
      button.onclick = () => {
        p.rows.push({ key: button.dataset.key, value: inherited.get(button.dataset.key) });
        envDirty(p); paintEnv(p);
        p.pane.querySelector(".envrow:last-child .ev")?.focus();
      };
      return;
    }
    const index = Number(row.dataset.index), key = row.querySelector(".ek");
    key.oninput = () => { p.rows[index].key = key.value; key.classList.toggle("bad", !!key.value.trim() && !ENV_KEY_JS.test(key.value.trim())); envDirty(p); };
    field.oninput = e => { p.rows[index].value = e.target.value; envDirty(p); };
    button.onclick = () => { p.rows.splice(index, 1); envDirty(p); paintEnv(p); };
  });
  p.pane.querySelector("#envsave").disabled = !p.loaded || p.saving || !p.dirty;
  p.pane.querySelector("#envadd").disabled = !p.loaded || p.saving;
  if (p.saving) p.pane.querySelectorAll("#envrows input, #envrows button").forEach(el => el.disabled = true);
}

// Resolves true when the rows are saved.
function saveEnv(p = envView) {
  if (!p || !envCurrent(p) || !p.loaded || p.saving) return Promise.resolve(false);
  const pairs = p.rows.map(row => ({ key: row.key.trim(), value: row.value })).filter(row => row.key);
  // A value without a name cannot be saved, and dropping it would lose what was typed.
  if (p.rows.some(row => !row.key.trim() && row.value)) { envError(p, "Give the new variable a name."); return Promise.resolve(false); }
  if (pairs.some(row => !ENV_KEY_JS.test(row.key))) { envError(p, "Use letters, digits and underscores for keys; do not start with a digit."); return Promise.resolve(false); }
  if (new Set(pairs.map(row => row.key)).size !== pairs.length) { envError(p, "Each variable name must be unique."); return Promise.resolve(false); }
  p.saving = true; paintEnv(p);
  p.saveRun = (async () => {
    try {
      const r = await post(p.url, { pairs });
      if (!envCurrent(p)) return true;
      if (r.error || !Array.isArray(r.pairs)) throw new Error(r.error || "Could not save environment.");
      p.rows = r.pairs.map(row => ({ ...row })); p.inherited = (r.inherited || []).map(row => ({ ...row }));
      p.dirty = false; envError(p, ""); say("Environment saved.", {at: p.pane});
      return true;
    } catch (error) {
      if (envCurrent(p)) envError(p, error.message || "Could not save environment.");
      return false;
    } finally {
      p.saving = false;
      if (envCurrent(p)) paintEnv(p);
    }
  })();
  return p.saveRun;
}

// ---- leaving with unsaved environment changes
// Every way out of Settings asks here (js/agent-workspace.js `agentWorkspaceCanLeave`). Resolves true when the page may go.
// One question at a time: Back fires more than one event, and each waits for the same answer.
function settingsCanLeave() {
  const p = envView;
  if (!p || !p.pane.isConnected || !(p.dirty || p.saving)) return Promise.resolve(true);
  if (!p.leaving) p.leaving = askEnvLeave(p).finally(() => { p.leaving = null; });
  return p.leaving;
}
async function askEnvLeave(p) {
  if (p.saving) await p.saveRun;
  if (!p.dirty) return true;
  const answer = await new Promise(resolve => {
    const choose = value => close => { resolve(value); close(); };
    modal({title: 'Save your environment variables?', width: 460, body: '<p>You changed environment variables and haven’t saved them.</p>',
      actions: [{label: 'Stay', quiet: true, onClick: choose('stay')}, {label: 'Discard', quiet: true, onClick: choose('discard')},
        {label: 'Save', primary: true, onClick: choose('save')}],
      onOpen: el => el.querySelector('.mfoot .primary').focus(), onClose: () => resolve('stay')});
  });
  if (answer === 'discard') { p.dirty = false; return true; }
  if (answer === 'save' && await saveEnv(p)) return true;
  // The page stays: the address follows it back (the Back button had changed it already), and the variables are in view.
  const home = p.global ? '#/global/settings' : '#' + p.scope;
  if (location.hash !== home) { history.replaceState(null, '', home); ls('workspace-route', home); }
  if (p.global) settingsShowSection('environment');
  return false;
}
window.addEventListener('beforeunload', event => {
  if (envView?.pane.isConnected && (envView.dirty || envView.saving)) { event.preventDefault(); event.returnValue = ''; }
});
