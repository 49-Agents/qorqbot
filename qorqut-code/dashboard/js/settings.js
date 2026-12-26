let envView = null;
const ENV_KEY_JS = /^[A-Za-z_][A-Za-z0-9_]*$/;
const envScope = () => state.scope === 'global' ? 'global' : state.project;
const envCurrent = p => envView === p && p.pane.isConnected && envScope() === p.scope;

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
  return `<div class="st-row" data-search="${esc(`${label} ${help} ${keywords}`.toLowerCase())}" ${attrs}>
    <div class="st-row-text"><div class="st-label">${label}</div>${help ? `<div class="st-help">${help}</div>` : ''}</div>
    <div class="st-control">${control}</div></div>`;
}
const settingsChoice = (name, options, current) => `<div class="seg" role="radiogroup" aria-label="${esc(name)}">${options.map(([value, label]) =>
  `<button type="button" role="radio" aria-checked="${value === current}" data-choice="${esc(name)}" data-value="${esc(value)}">${esc(label)}</button>`).join('')}</div>`;
const settingsSwitch = (name, on, label) => `<label class="set-switch"><input type="checkbox" role="switch" data-switch="${esc(name)}" aria-label="${esc(label)}"${on ? ' checked' : ''}><span class="set-switch-track" aria-hidden="true"></span></label>`;
const settingsGroup = (title, inner, search = '') => `<div class="record-section"${search ? ` data-search="${esc(search)}"` : ''}><div class="record-section-head"><h4>${title}</h4></div>${inner}</div>`;

function notificationSettingsPlace(platform = navigator.platform || '', agent = navigator.userAgent || '') {
  if (!/Electron/i.test(agent)) return 'your browser’s settings for this page';
  if (/mac/i.test(platform)) return 'System Settings > Notifications';
  return /win/i.test(platform) ? 'Settings > System > Notifications' : 'your computer’s notification settings';
}

async function renderSettings(c) {
  envView?.testing?.unsubscribe?.();
  const global = state.scope === 'global';
  const pane = document.createElement('div');
  pane.className = `pane settingspane${global ? ' st-global' : ''}`;
  const p = envView = {pane, scope: envScope(), global, url: global ? '/root/env' : `/project/${encodeURIComponent(state.project)}/env`,
    rows: [], inherited: [], shownInherited: new Set(), loaded: false, saving: false, dirty: false, saveRun: null, leaving: null, testing: null};
  const sections = global ? SETTINGS_SECTIONS : SETTINGS_SECTIONS.filter(section => section.id === 'environment');
  const environment = `
    <p class="st-help">${global ? 'Shared defaults for all projects and Global agents. Projects can override individual values.' : 'Global values are inherited automatically. Override a value for this project, or use Global again.'}</p>
    <div class="envrows" id="envrows"></div>
    <div class="envactions"><button type="button" class="btn-line btn-sm" id="envadd" disabled>Add variable</button>
      <button type="button" class="btn-main btn-sm" id="envsave" disabled>Save</button></div>
    <div class="set-note muted small" id="envnote" role="status"></div>
    <p class="st-help">Changes apply to new agent sessions and later jobs. Agents already running keep their current environment.</p>`;
  const look = appearance.get(), alerts = desktopNotify.prefs();
  const alertRow = (key, label, words, help, about) => settingsRow({label, keywords: `notify alert ${words} desktop`, help,
    control: settingsSwitch(key, alerts[key], `Desktop notifications for ${about}`)});
  const body = {
    connections: `<div class="st-block" data-search="connections browser websites extensions openrouter voice input microphone treg whatsapp imessage google gmail slack" data-connectors-slot></div>`,
    agents: `${global ? settingsGroup('Agent sessions', '<div class="st-rows" data-agent-mode></div>') : ''}
      ${settingsGroup('Claude Code and Codex', `<div class="st-rows" data-agent-clients></div>${global ? '<div class="st-rows" data-agent-extras></div>' : ''}`)}
      <div class="record-section" data-search="agents model provider account switch client effort claude codex"><div class="record-section-head"><h4>Each agent</h4></div>
        <p class="st-help">The client, model and effort each agent runs on. Leave a field empty to use the default.</p><div data-agent-options></div>
        <div class="ao-list" data-context-filing></div><p class="ao-foot">${esc(agentOptions.NOTE)}</p></div>
      ${global ? settingsGroup('Experimental', settingsRow({label: 'Testing mode', keywords: 'testing overseer chat workspace experimental',
        help: 'Enables Overseer’s chat and workspace. Also shows the Timeline, Journal, Files, Explorer, Expert agents and Agentic layer views in Ordubashy’s pane. Off by default.<span class="set-testing-note" id="set-testing-note" role="status"></span>',
        control: `<label class="set-switch" for="set-testing-toggle"><input type="checkbox" id="set-testing-toggle" role="switch" aria-label="Testing mode" disabled><span class="set-switch-track" aria-hidden="true"></span><span class="set-switch-label" id="set-testing-state">Loading…</span></label>`,
        attrs: 'data-testing-mode'}), 'experimental testing mode') : ''}`,
    appearance: (global ? settingsGroup('Timezone', settingsRow({label: 'Timezone', keywords: 'time zone clock calendar reminders utc offset',
      help: 'The one clock for the whole installation: calendar, Focus, reminders and the times agents are told. <span id="set-timezone-note" role="status"></span>',
      control: `<input class="inp" id="set-timezone" list="set-timezone-list" value="${esc(SJ_ZONE)}" autocomplete="off" spellcheck="false" aria-label="Timezone"><datalist id="set-timezone-list">${ownerTimezoneZones().map(zone => `<option value="${esc(zone)}">${esc(ownerTimezoneOffset(zone))}</option>`).join('')}</datalist>`}), 'timezone clock') : '')
      + settingsGroup('Display', `${settingsRow({label: 'Theme', keywords: 'dark light system mode color colour', help: 'System follows your computer’s light or dark setting.',
        control: settingsChoice('theme', [['dark', 'Dark'], ['light', 'Light'], ['system', 'System']], look.theme)})}
      ${settingsRow({label: 'Text size', keywords: 'font zoom bigger smaller scale', help: 'Scales the whole dashboard.',
        control: settingsChoice('textSize', [['small', 'Small'], ['default', 'Default'], ['large', 'Large']], look.textSize)})}
      <p class="st-help">Saved for this browser only.</p>`),
    notifications: settingsGroup('Desktop alerts', [
      alertRow('replies', 'Agent replies', 'message reply', 'When an agent answers you while the dashboard is in the background.', 'agent replies'),
      alertRow('signoffs', 'Signoffs waiting on you', 'approval signoff decision', 'When an approval or decision needs you.', 'Signoffs'),
      alertRow('reminders', 'Reminders', 'reminder due', 'When one of your reminders is due.', 'due reminders'),
      alertRow('routines', 'Failed routines', 'routine failed failure error', 'When a routine run fails.', 'failed routines'),
      settingsRow({label: 'Test', keywords: 'notification permission test', help: '<span data-notify-status></span>',
        control: '<button type="button" class="btn-line btn-sm" data-notify-test>Send a test</button>'}),
    ].join('\n      ')),
    environment: settingsGroup('Environment variables', environment, 'environment variables api keys env secrets token'),
    projects: settingsGroup('Archived projects', '<p class="st-help">An archived project keeps its saved work here until you restore it.</p><div class="st-rows" data-project-restore></div>',
      'archived projects archive restore bring back deleted project'),
    about: settingsGroup('About', `<div class="st-rows"><div data-about><p class="st-help">Loading…</p></div>
      ${settingsRow({label: 'Take the walkthrough again', keywords: 'tour onboarding help guide tutorial walkthrough',
        help: 'Three short cards about your workspace.', control: '<button type="button" class="btn-line btn-sm" data-onboarding-replay>Start</button>'})}</div>`)
      + settingsGroup('Privacy', `<p class="st-label">Private by design. Your work stays on this computer.</p>
        <p class="st-help">Qorqbot’s servers know only your sign-in email, whether you use it for personal or work, and a daily check that it is running. Never your conversations, files, records or what your agents do.</p>
        <ul class="st-help"><li>You sign in on each service’s own page, or give Ordubashy the password when it asks so it can sign in for you. Qorqbot has no password store and its servers never see your passwords; website sessions stay in your agents’ private browsers on this computer.</li>
          <li>Every connection is optional, and you can turn it off at any time.</li>
          <li>What you ask your agents goes to Claude or Codex under your own account, the same as when you use them directly.</li></ul>`,
        'privacy data collect tracking passwords private local'),
  };
  pane.innerHTML = `
    <header class="agfiles-head"><div><strong>${global ? 'Settings' : 'Project settings'}</strong></div>
      ${global ? searchField({placeholder: 'Search settings', attrs: {'data-settings-search': true}}) : ''}</header>
    <div class="agfiles-layout">
      ${global ? `<nav class="agfiles agfiles-tree" aria-label="Settings sections">${sections.map(({id, title, icon}) =>
        `<div class="agfiles-row" style="--depth:0"><button type="button" class="agfiles-name" data-section-link="${id}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icon}"/></svg><span>${title}</span></button></div>`).join('')}</nav>` : ''}
      <div class="agfiles-detail"><div class="st-column">${sections.map(({id, title}) => `<section class="st-section" data-section="${id}" data-title="${esc(title)}" aria-label="${esc(title)}">${body[id]}</section>`).join('')}
        <p class="st-help" data-settings-empty hidden>No settings match your search.</p></div></div>
    </div>`;
  c.appendChild(pane);
  const $p = selector => pane.querySelector(selector);
  const each = (selector, run) => pane.querySelectorAll(selector).forEach(run);

  if (global) {
    agentSplitMount($p('.agfiles-layout'), 'qorqut.settings.listWidth');
    const testing = p.testing = {toggle: $p('#set-testing-toggle'), state: $p('#set-testing-state'), note: $p('#set-testing-note'),
      loaded: false, saving: false};
    testing.toggle.onchange = () => saveTestingMode(p);
    testing.unsubscribe = testingModeSubscribe(() => {
      if (pane.isConnected && p.testing === testing && !testing.saving) paintTestingMode(p);
    });
    loadTestingMode(p);
  }

  // One section at a time, remembered; a search shows every match across sections.
  const known = id => sections.some(section => section.id === id);
  let current = 'connections';
  try { current = localStorage.getItem(SETTINGS_SECTION_KEY) || current; } catch {}
  if (!known(current)) current = sections[0].id;
  const search = $p('[data-settings-search]');
  const query = () => (search?.value || '').trim().toLowerCase();
  const paintSections = () => {
    const text = query();
    pane.classList.toggle('st-searching', !!text);
    each('[data-section-link]', link => {
      const on = !text && link.dataset.sectionLink === current;
      link.setAttribute('aria-current', String(on));
      link.closest('.agfiles-row').classList.toggle('selected', on);
    });
    each('.st-section', section => { section.hidden = text ? section.dataset.matches === '0' : section.dataset.section !== current; });
  };
  const filter = () => {
    const text = query();
    let any = false;
    each('.st-section', section => {
      let matches = 0;
      section.querySelectorAll('[data-search]').forEach(item => {
        const hit = !text || item.dataset.search.includes(text) || section.dataset.title.toLowerCase().includes(text);
        item.classList.toggle('st-miss', !hit);
        if (hit) matches++;
      });
      section.dataset.matches = String(matches);
      any ||= matches > 0;
    });
    $p('[data-settings-empty]').hidden = !text || any;
    paintSections();
  };
  const clear = () => { search.value = ''; filter(); };
  const show = id => {
    current = id;
    try { localStorage.setItem(SETTINGS_SECTION_KEY, id); } catch {}
    if (search?.value) clear();
    paintSections();
  };
  settingsShowSection = id => { if (pane.isConnected && known(id)) show(id); };
  each('[data-section-link]', link => link.addEventListener('click', () => show(link.dataset.sectionLink)));
  search?.addEventListener('input', filter);
  // Rows that arrive later join the current search.
  pane.addEventListener('connectors-painted', filter);
  pane.addEventListener('settings-painted', filter);
  search?.addEventListener('keydown', event => {
    if (event.key === 'Escape' && search.value) { event.stopPropagation(); clear(); }
  });
  paintSections();

  $p('[data-onboarding-replay]')?.addEventListener('click', async () => { if (await settingsCanLeave()) onboarding.start(); });
  each('[data-choice]', button => button.addEventListener('click', () => {
    appearance.set({[button.dataset.choice]: button.dataset.value});
    button.parentElement.querySelectorAll('[role="radio"]').forEach(other => other.setAttribute('aria-checked', String(other === button)));
  }));
  const zone = $p('#set-timezone'), zoneNote = $p('#set-timezone-note');
  if (zone) {
    const paintZone = (saved = false) => {
      const offset = ownerTimezoneOffset(SJ_ZONE);
      zoneNote.textContent = [saved && 'Saved.', offset && `(${offset} now)`].filter(Boolean).join(' ');
      zoneNote.classList.remove('error');
    };
    paintZone();
    zone.addEventListener('change', async () => {
      const value = zone.value.trim();
      if (value === SJ_ZONE) return;
      zone.disabled = true;
      try { await ownerTimezoneSave(value); paintZone(true); }
      catch (error) { zone.value = SJ_ZONE; zoneNote.textContent = uiFailure(error); zoneNote.classList.add('error'); }
      zone.disabled = false;
    });
  }
  const notifyStatus = () => {
    const status = $p('[data-notify-status]');
    if (!status) return;
    const permission = desktopNotify.permission();
    status.textContent = permission === 'granted' ? 'Allowed by your computer.'
      : permission === 'denied' ? `Blocked. Allow notifications for Qorqbot in ${notificationSettingsPlace()}.`
      : permission === 'unsupported' ? 'This browser can’t show desktop notifications.' : 'Your computer asks once when you turn one on.';
  };
  notifyStatus();
  each('[data-switch]', box => box.addEventListener('change', async () => {
    box.disabled = true;
    const next = await desktopNotify.enable(box.dataset.switch, box.checked);
    box.checked = !!next[box.dataset.switch];
    box.disabled = false;
    notifyStatus();
  }));
  $p('[data-notify-test]')?.addEventListener('click', async () => {
    if (desktopNotify.permission() === 'default' && desktopNotify.supported()) await Notification.requestPermission();
    notifyStatus();
    if (desktopNotify.send({kind: 'test', title: 'Qorqbot', body: 'Notifications are working.', force: true})) {
      $p('[data-notify-status]').textContent = `Sent. If nothing appeared, look in ${notificationSettingsPlace()}.`;
    }
  });
  if (global) {
    connectorsPanel.mount($p('[data-connectors-slot]'));
    paintAgentMode(pane); paintAgentClients(pane); paintAgentOptions(pane); paintContextFiling(pane); paintAbout(pane);
    projectRestoreMount($p('[data-project-restore]'), {painted: () => pane.dispatchEvent(new Event('settings-painted'))});
  }
  $p('#envsave').onclick = () => saveEnv(p);
  $p('#envadd').onclick = () => {
    p.rows.push({key: '', value: '', shown: true});
    envDirty(p); paintEnv(p);
    $p('.envrow:last-child .ek')?.focus();
  };
  await loadEnv(p);
}

function testingModeNote(p, message, {error = false, retry = false} = {}) {
  if (!p.testing) return;
  const {note} = p.testing;
  note.textContent = message;
  note.classList.toggle('error', error && !!message);
  if (retry) {
    note.append(' ', Object.assign(document.createElement('button'),
      {type: 'button', className: 'btn-line btn-sm set-testing-retry', textContent: 'Try again', onclick: () => loadTestingMode(p)}));
  }
}
function paintTestingMode(p) {
  const testing = p.testing; if (!testing) return;
  testing.toggle.checked = testingModeEnabled();
  testing.state.textContent = testingModeEnabled() ? 'On' : 'Off';
  testing.toggle.disabled = testing.saving || !testing.loaded;
}
async function loadTestingMode(p) {
  const testing = p.testing; if (!testing || testing.saving) return;
  const {toggle, state: word} = testing;
  testing.loaded = false;
  toggle.disabled = true;
  word.textContent = 'Loading…';
  testingModeNote(p, 'Loading Testing mode…');
  await testingModeLoad(true);
  if (!p.pane.isConnected || p.testing !== testing) return;
  if (testingModeFailed()) {
    toggle.checked = false;
    word.textContent = 'Off';
    testingModeNote(p, testingModeMessage(), {error: true, retry: true});
    return;
  }
  testing.loaded = true;
  testingModeNote(p, '');
  paintTestingMode(p);
}
async function saveTestingMode(p) {
  const testing = p.testing; if (!testing || testing.saving || !testing.loaded) return;
  const {toggle, state: word} = testing, wanted = toggle.checked;
  const current = () => p.pane.isConnected && p.testing === testing;
  const set = on => { toggle.checked = on; word.textContent = on ? 'On' : 'Off'; };
  testing.saving = true;
  toggle.disabled = true;
  set(wanted);
  testingModeNote(p, 'Saving Testing mode…');
  try {
    const enabled = await testingModeSet(wanted);
    if (!current()) return;
    set(enabled);
    testingModeNote(p, enabled ? 'Testing mode on. Overseer is available.' : 'Testing mode off. Overseer is available in testing mode only.');
  } catch (error) {
    if (!current()) return;
    toggle.checked = testingModeEnabled();
    word.textContent = testingModeEnabled() ? 'On' : 'Off';
    testingModeNote(p, error?.message || 'Testing mode could not be saved.', {error: true});
  } finally {
    testing.saving = false;
    if (current()) paintTestingMode(p);
  }
}

function paintAgentMode(pane) {
  const host = pane.querySelector('[data-agent-mode]'); if (!host) return;
  const painted = () => pane.dispatchEvent(new Event('settings-painted'));
  agentMode.mount(host).root.addEventListener('agent-mode-painted', () => painted());
  // The extra rows show only when agents run the legacy way.
  const extras = pane.querySelector('[data-agent-extras]');
  if (extras) agentTrustRow.mount(extras, {onChange: () => painted()});
}

function paintAgentClients(pane) {
  const host = pane.querySelector('[data-agent-clients]');
  if (host) agentClients.mount(host).root.addEventListener('agent-clients-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

// Learning Applier sorts last but for watchers, so the Context filing row sits right under it.
const agentOptionsRank = role => role === 'ordubashy' ? 0 : role === 'learning-applier' ? 2 : role === 'watcher' ? 3 : 1;
async function paintAgentOptions(pane) {
  const host = pane.querySelector('[data-agent-options]'); if (!host) return;
  const tell = text => { host.innerHTML = `<div class="st-rows"><p class="ao-empty">${text}</p></div>`; };
  tell('Reading your agents…');
  let agents;
  try {
    agents = (await loadGlobalAgentProfiles()).filter(globalRosterAgent)
      .map(a => ({agent_id: a.agent_id, name: a.display_name || a.name || a.agent_id, role: a.role?.id || a.role_id}))
      .sort((a, b) => agentOptionsRank(a.role) - agentOptionsRank(b.role));
  } catch {
    tell('Your agents couldn’t be read. Reload the page to try again.');
    return;
  }
  if (!host.isConnected) return;
  const panel = agentOptions.mount(host, agents, {foot: false});
  panel.root.classList.add('st-rows');
  panel.root.addEventListener('agent-options-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

function paintContextFiling(pane) {
  const host = pane.querySelector('[data-context-filing]');
  if (host) contextFiling.mount(host).root.addEventListener('context-filing-painted', () => pane.dispatchEvent(new Event('settings-painted')));
}

function settingsAccountRow(account) {
  if (!account.signed_in) {
    return settingsRow({label: 'Qorqbot account', keywords: 'account sign in email login license',
      help: 'Not signed in.', control: '<button type="button" class="btn-line btn-sm" data-account-signin>Sign in</button>'});
  }
  const info = account.account || {};
  const license = accountGate.licenseMessage(account);
  const note = license?.text ? ` ${esc(license.text)}` : '';
  const use = info.use === 'work'
    ? `For work${info.company ? ` at ${esc(info.company)}` : ''}.${note} <a href="${accountGate.LICENSE_URL}" target="_blank" rel="noopener noreferrer">License</a>`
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

async function paintAbout(pane) {
  const host = pane.querySelector('[data-about]'); if (!host) return;
  let view, account = null;
  try { view = coreData(await api('/root/about')); }
  catch (error) { host.innerHTML = `<p class="st-help">${esc(error.message || 'Could not read version details.')}</p>`; return; }
  try { account = await accountGate.read(); } catch {}
  const appView = typeof appUpdate === 'undefined' ? null : await appUpdate.refresh();
  if (!host.isConnected) return;
  // An in-app updater, where supported, replaces the account's download link.
  const update = !appView?.supported && account?.update
    ? ` · <a href="${esc(account.update.url)}" target="_blank" rel="noopener noreferrer">Qorqbot ${esc(account.update.version)} is available</a>` : '';
  const folder = (path, label, keywords, more = '') => path ? settingsRow({label, keywords, help: `<code>${esc(path)}</code>${more}`,
    control: `<button type="button" class="btn-line btn-sm" data-copy="${esc(path)}">Copy path</button>`}) : '';
  host.innerHTML = settingsRow({label: 'Version', keywords: 'version update release', help: esc(view.version || 'Development server') + update})
    + '<div data-app-update></div>'
    + (account ? settingsAccountRow(account) : '')
    + folder(view.install_folder, 'Program folder', 'install folder path')
    + folder(view.data_folder, 'Your data', 'data folder records backup path', ' All records, chats and history. Back up this folder to keep them.')
    + folder(view.logs_folder, 'Logs', 'logs debug troubleshoot path');
  const painted = () => pane.dispatchEvent(new Event('settings-painted'));
  if (typeof appUpdate !== 'undefined') appUpdate.mount(host.querySelector('[data-app-update]'), {onPaint: () => painted()});
  painted();
  const ask = host.querySelector('[data-account-ask]'), leave = host.querySelector('[data-account-leave]');
  const confirming = open => {
    ask.hidden = !open;
    leave.hidden = open;
    (open ? ask.querySelector('[data-account-stay]') : leave).focus();
  };
  leave?.addEventListener('click', () => confirming(true));
  ask?.querySelector('[data-account-stay]').addEventListener('click', () => confirming(false));
  host.querySelector('[data-account-signout]')?.addEventListener('click', async event => {
    const button = event.currentTarget, failed = ask.querySelector('[data-account-failed]');
    button.disabled = true; failed.hidden = true;
    try { await accountGate.send('logout', {}); }
    catch (error) {
      button.disabled = false;
      failed.textContent = error.message || 'The sign-out did not work. Try again.';
      failed.hidden = false;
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
  const note = p.pane.querySelector('#envnote');
  note.textContent = message;
  if (retry) {
    note.append(' ', Object.assign(document.createElement('button'),
      {type: 'button', className: 'btn-line btn-sm', id: 'envretry', textContent: 'Try again', onclick: () => loadEnv(p)}));
  }
}
async function loadEnv(p) {
  envError(p, 'Loading environment…');
  try {
    const r = await api(p.url);
    if (!envCurrent(p)) return;
    if (r.error || !Array.isArray(r.pairs)) throw new Error(r.error || 'Environment response is unavailable.');
    p.rows = r.pairs.map(row => ({...row}));
    p.inherited = (r.inherited || []).map(row => ({...row}));
    p.loaded = true; p.dirty = false;
    envError(p, ''); paintEnv(p);
  } catch (error) {
    if (envCurrent(p)) envError(p, error.message || 'Could not load environment.', true);
  }
}
function envDirty(p) {
  p.dirty = true;
  p.pane.querySelector('#envsave').disabled = p.saving || !p.loaded;
  envError(p, '');
}
function paintEnv(p) {
  const $p = selector => p.pane.querySelector(selector);
  const inherited = new Map(p.inherited.map(row => [row.key, row.value]));
  const own = new Set(p.rows.map(row => row.key.trim()));
  const shown = [
    ...p.inherited.filter(row => !own.has(row.key)).map(row => ({...row, inherited: true, shown: p.shownInherited.has(row.key)})),
    ...p.rows.map((row, index) => ({...row, index})),
  ];
  $p('#envrows').innerHTML = shown.map(row => {
    const override = !p.global && inherited.has(row.key.trim()) && !row.inherited;
    const source = row.inherited || p.global ? 'Global' : override ? 'Project override' : 'Project';
    const name = () => esc(row.key || 'new variable'), word = row.shown ? 'Hide' : 'Show';
    const [action, text, verb] = row.inherited ? ['override', 'Override', 'Override ']
      : override ? ['remove', 'Use Global', 'Use Global for '] : ['remove', '×', 'Remove '];
    return `<div class="envrow" data-index="${row.index ?? ''}">
      <div class="envkey"><input class="ek mono ef-control" aria-label="Variable name" placeholder="KEY" value="${esc(row.key)}" ${row.inherited ? 'disabled' : override ? 'readonly' : ''} spellcheck="false"><span class="envsource">${source}</span></div>
      <div class="envvalue"><input type="${row.shown ? 'text' : 'password'}" class="ev mono ef-control" aria-label="Value for ${name()}" placeholder="value" value="${esc(row.value)}" ${row.inherited ? 'disabled' : ''} autocomplete="off" spellcheck="false">
        <button type="button" class="envshow" aria-pressed="${!!row.shown}" aria-label="${word} the value of ${name()}">${word}</button></div>
      <button class="envdel" type="button" data-key="${esc(row.key)}" data-action="${action}" aria-label="${verb}${esc(row.key || 'variable')}">${text}</button>
    </div>`;
  }).join('') || '<p class="muted small">No environment variables yet.</p>';
  p.pane.querySelectorAll('.envrow').forEach(row => {
    const button = row.querySelector('.envdel'), show = row.querySelector('.envshow'), field = row.querySelector('.ev');
    // Values are often API keys: each stays covered until its Show is pressed.
    show.onclick = () => {
      const open = field.type === 'password', word = open ? 'Hide' : 'Show';
      field.type = open ? 'text' : 'password';
      if (row.dataset.index) p.rows[row.dataset.index].shown = open;
      else p.shownInherited[open ? 'add' : 'delete'](button.dataset.key);
      show.textContent = word;
      show.setAttribute('aria-pressed', String(open));
      show.setAttribute('aria-label', `${word} the value of ${row.querySelector('.ek').value || 'new variable'}`);
    };
    if (button.dataset.action === 'override') {
      button.onclick = () => {
        p.rows.push({key: button.dataset.key, value: inherited.get(button.dataset.key)});
        envDirty(p); paintEnv(p);
        $p('.envrow:last-child .ev')?.focus();
      };
      return;
    }
    const index = Number(row.dataset.index), key = row.querySelector('.ek');
    key.oninput = () => {
      p.rows[index].key = key.value;
      key.classList.toggle('bad', !!key.value.trim() && !ENV_KEY_JS.test(key.value.trim()));
      envDirty(p);
    };
    field.oninput = event => { p.rows[index].value = event.target.value; envDirty(p); };
    button.onclick = () => { p.rows.splice(index, 1); envDirty(p); paintEnv(p); };
  });
  $p('#envsave').disabled = !p.loaded || p.saving || !p.dirty;
  $p('#envadd').disabled = !p.loaded || p.saving;
  if (p.saving) p.pane.querySelectorAll('#envrows input, #envrows button').forEach(el => el.disabled = true);
}

// Resolves true when the rows are saved.
function saveEnv(p = envView) {
  if (!p || !envCurrent(p) || !p.loaded || p.saving) return Promise.resolve(false);
  const pairs = p.rows.map(row => ({key: row.key.trim(), value: row.value})).filter(row => row.key);
  // A nameless value is refused: dropping it would lose what was typed.
  const problem = p.rows.some(row => !row.key.trim() && row.value) ? 'Give the new variable a name.'
    : pairs.some(row => !ENV_KEY_JS.test(row.key)) ? 'Use letters, digits and underscores for keys; do not start with a digit.'
    : new Set(pairs.map(row => row.key)).size !== pairs.length ? 'Each variable name must be unique.' : '';
  if (problem) { envError(p, problem); return Promise.resolve(false); }
  p.saving = true; paintEnv(p);
  p.saveRun = (async () => {
    try {
      const r = await post(p.url, {pairs});
      if (!envCurrent(p)) return true;
      if (r.error || !Array.isArray(r.pairs)) throw new Error(r.error || 'Could not save environment.');
      p.rows = r.pairs.map(row => ({...row}));
      p.inherited = (r.inherited || []).map(row => ({...row}));
      p.dirty = false; envError(p, ''); say('Environment saved.', {at: p.pane});
      return true;
    } catch (error) {
      if (envCurrent(p)) envError(p, error.message || 'Could not save environment.');
      return false;
    } finally {
      p.saving = false;
      if (envCurrent(p)) paintEnv(p);
    }
  })();
  return p.saveRun;
}

// Every way out of Settings asks here; resolves true when the page may go. Back fires several events: all share one question.
function settingsCanLeave() {
  const p = envView;
  if (!p?.pane.isConnected || !(p.dirty || p.saving)) return Promise.resolve(true);
  return p.leaving ||= askEnvLeave(p).finally(() => { p.leaving = null; });
}
async function askEnvLeave(p) {
  if (p.saving) await p.saveRun;
  if (!p.dirty) return true;
  const answer = await new Promise(resolve => {
    const action = (label, style) => ({label, ...style, onClick: close => { resolve(label); close(); }});
    modal({title: 'Save your environment variables?', width: 460, body: '<p>You changed environment variables and haven’t saved them.</p>',
      actions: [action('Stay', {quiet: true}), action('Discard', {quiet: true}), action('Save', {primary: true})],
      onOpen: el => el.querySelector('.mfoot .primary').focus(), onClose: () => resolve('Stay')});
  });
  if (answer === 'Discard') { p.dirty = false; return true; }
  if (answer === 'Save' && await saveEnv(p)) return true;
  // Back has already changed the address: put it back.
  const home = p.global ? '#/global/settings' : '#' + p.scope;
  if (location.hash !== home) { history.replaceState(null, '', home); ls('workspace-route', home); }
  if (p.global) settingsShowSection('environment');
  return false;
}
window.addEventListener('beforeunload', event => {
  if (envView?.pane.isConnected && (envView.dirty || envView.saving)) { event.preventDefault(); event.returnValue = ''; }
});
