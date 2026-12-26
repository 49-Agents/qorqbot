const accountGate = (() => {
  const LICENSE_URL = 'https://qorqbot.com/license/';
  const PRIVACY_URL = 'https://qorqbot.com/privacy/';
  const UPDATE_DISMISSED = 'qorqbot:update-notice-dismissed';
  const RECHECK = 6 * 3600 * 1000, FIRST_RECHECK = 15000;
  const NEW_TAB = 'target="_blank" rel="noopener noreferrer"';
  const noAnswers = () => ({code: '', use: 'personal', company: ''});
  let root = null, email = '', marketing = false, resolveGate = null, optional = false, blocked = [];
  let answers = noAnswers(), freeUntil = '', shownUpdate = null;

  function updateMessage(view, appView = null) {
    const inApp = appView?.supported && appView.available;
    const update = inApp || view?.update;
    if (!update?.version) return null;
    return {text: `Qorqbot ${update.version} is available.`, action: inApp ? 'Update' : 'Download',
      url: update.url || 'https://qorqbot.com/downloads/', version: update.version};
  }
  // "March 15, 2027" for the calendar date an ISO string starts with, unshifted by time zones; else ''.
  function dateText(value) {
    const [, year, month, day] = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value || '')) || [];
    return year ? new Date(Date.UTC(+year, month - 1, +day))
      .toLocaleDateString('en-US', {year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC'}) : '';
  }
  function freeDate(view, today = new Date().toISOString().slice(0, 10)) {
    const day = String(view?.license?.commercial_free_until || '').slice(0, 10);
    return day >= today ? dateText(day) : '';
  }
  // Only an explicit boolean `paid` is known; a missing reply never reads as paid. Plain text, the caller escapes it.
  function licenseMessage(view) {
    const license = view?.license;
    if (!license) return null;
    const work = view.account?.use === 'work', free = dateText(license.commercial_free_until);
    const freeText = `Commercial license free until ${free}.`;
    if (license.paid === true) {
      const price = ['monthly', 'yearly'].includes(license.price) ? ` (${license.price})` : '';
      const until = dateText(license.paid_until);
      return {status: 'paid', text: `Paid license${price}${until ? ` through ${until}` : ''}.`};
    }
    if (license.paid === false) return {status: 'free', text: !work ? '' : free ? freeText : 'No paid license.'};
    return {status: 'unknown', text: `${work && free ? `${freeText} ` : ''}Paid status not known yet.`};
  }

  const UPDATE_ICON = '<svg viewBox="26 32 110 110" aria-hidden="true"><path fill="#fff" d="M31 86 C31 60 52 37 79 37 C106 36 129 59 130 86 C131 113 109 136 81 136 C54 137 31 115 31 86 Z"/><g style="fill:var(--elevated,#161616)" transform="rotate(-22 80 86)"><path transform="translate(90 73) rotate(-12)" d="M0 -12 C8 -7 8 7 0 12 C-8 7 -8 -7 0 -12 Z"/><path transform="translate(116.5 72) rotate(-12)" d="M0 -10.5 C6 -6 6 6 0 10.5 C-6 6 -6 -6 0 -10.5 Z"/></g><g style="fill:var(--elevated,#161616)" transform="translate(5 0) rotate(-22 80 86)"><path transform="translate(91 103) scale(.65) translate(-91 -103)" d="M91 101 C86 96 82 97 75 101 C64 107 54 103 53 90 C46 108 58 120 73 115 C82 113 88 108 91 105 C95 108 101 113 109 114 C123 117 134 106 127 89 C126 102 117 106 107 101 C100 97 96 96 91 101 Z"/></g></svg>';
  // Later and Download silence a version for the browser session; the close button only until reload.
  function paintUpdate(view, appView = typeof appUpdate === 'undefined' ? null : appUpdate.view()) {
    const notice = updateMessage(view, appView);
    let dismissed = null;
    try { dismissed = sessionStorage.getItem(UPDATE_DISMISSED); } catch (_) {}
    if (!notice || dismissed === notice.version || shownUpdate === notice.version) return;
    const {version, action} = notice;
    shownUpdate = version;
    const later = () => { try { sessionStorage.setItem(UPDATE_DISMISSED, version); } catch (_) {} };
    notify({update: true, text: notice.text, sub: 'New version', icon: UPDATE_ICON, actions: [{label: 'Later', run: later}, {label: action, run: async () => {
      later();
      if (action !== 'Update') return void window.open(notice.url, '_blank', 'noopener,noreferrer');
      await selectGlobal('settings'); settingsShowSection('about');
    }}]});
  }

  const read = async () => coreData(await api('/root/account'));
  const send = async (action, body) => coreData(await post('/root/account/' + action, body));

  function card(html) {
    if (!root) {
      root = document.createElement('div');
      root.className = 'account-gate';
      root.innerHTML = '<section class="onboarding-card account-gate-card" role="dialog" aria-modal="true" aria-labelledby="account-gate-title"></section>';
      document.body.append(root);
      blocked = [...document.body.children].filter(el => el !== root && !el.inert && el.className !== 'setup-notices');
      blocked.forEach(el => { el.inert = true; });
    }
    const section = root.querySelector('section');
    section.innerHTML = html;
    section.oninput = () => { for (const line of section.querySelectorAll('[data-account-error], [data-account-note]')) line.textContent = ''; };
    return section;
  }
  const write = (section, name, text) => { const line = section.querySelector(`[data-account-${name}]`); if (line) line.textContent = text; };
  function showError(section, error) {
    write(section, 'note', '');
    write(section, 'error', error?.message || 'That did not work. Try again.');
  }
  function showNote(section, text) {
    write(section, 'error', '');
    write(section, 'note', text);
  }
  async function attempt(section, button, label, waiting, again, work) {
    button.disabled = true; button.textContent = waiting;
    try { await work(); }
    catch (error) {
      if (['provider_unavailable', 'network_unavailable'].includes(error?.code)) offlineStep(again);
      else showError(section, error);
    } finally { button.disabled = false; button.textContent = label; }
  }

  function emailStep() {
    const section = card(`<h2 id="account-gate-title">sign in to qorqbot</h2>
      <p>Enter your email and we’ll send you a sign-in code. You do this once on this computer.</p>
      ${typeof onboardingPlan === 'undefined' ? '' : onboardingPlan.privateNote}
      <form class="account-gate-form" data-account-email novalidate>
        <input type="email" name="email" autocomplete="email" placeholder="you@example.com" required value="${esc(email)}" aria-label="email">
        <label class="account-gate-check"><input type="checkbox" name="marketing" ${marketing ? 'checked' : ''}> Send me occasional product news</label>
        <p class="account-gate-error" data-account-error role="alert"></p>
        <div class="onboarding-welcome-actions"><a class="account-gate-privacy" href="${PRIVACY_URL}" ${NEW_TAB}>Privacy</a>${optional ? '<button type="button" data-account-cancel>not now</button>' : ''}<button type="submit" class="btn-main">send code</button></div>
      </form>`);
    const form = section.querySelector('form'), input = form.email, button = form.querySelector('button[type=submit]');
    input.focus();
    const cancel = section.querySelector('[data-account-cancel]');
    if (cancel) cancel.onclick = () => finish(null);
    form.onsubmit = async event => {
      event.preventDefault();
      email = input.value.trim(); marketing = form.marketing.checked;
      await attempt(section, button, 'send code', 'sending…', emailStep, async () => {
        await send('start', {email});
        answers.code = '';
        codeStep();
      });
    };
  }

  function codeStep() {
    const radio = (value, text, on) => `<label><input type="radio" name="use" value="${value}" ${on ? 'checked' : ''}>${text}</label>`;
    const worked = answers.use === 'work';
    const section = card(`<h2 id="account-gate-title">check your email</h2>
      <p>We sent a code to <b>${esc(email)}</b>. It expires in 10 minutes.</p>
      <form class="account-gate-form" data-account-code novalidate>
        <input name="code" autocomplete="one-time-code" inputmode="numeric" maxlength="9" placeholder="123456" required aria-label="sign-in code" class="account-gate-code" value="${esc(answers.code)}">
        <fieldset class="account-gate-use"><legend>How will you use Qorqbot?</legend>
          <div class="account-gate-choice">${radio('personal', 'Personal', !worked)}
          ${radio('work', 'For work', worked)}</div>
        </fieldset>
        <input name="company" autocomplete="organization" placeholder="Company name" aria-label="company name" value="${esc(answers.company)}" hidden>
        <p class="onboarding-hint" data-account-work hidden>Work use needs a commercial license${freeUntil ? `, free until ${freeUntil}` : ''}. <a href="${LICENSE_URL}" ${NEW_TAB}>License</a></p>
        <p class="account-gate-error" data-account-error role="alert"></p>
        <p class="account-gate-note" data-account-note role="status"></p>
        <div class="onboarding-welcome-actions"><button type="button" data-account-back>back</button><button type="button" class="btn-line" data-account-resend>send again</button><button type="submit" class="btn-main">sign in</button></div>
      </form>`);
    const form = section.querySelector('form'), button = form.querySelector('button[type=submit]');
    const work = () => form.querySelector('input[name=use]:checked').value === 'work';
    const use = () => work() ? 'work' : 'personal';
    const keep = () => { answers = {code: form.code.value, use: use(), company: form.company.value}; };
    const radios = () => form.querySelectorAll('input[name=use]');
    const paintUse = () => {
      radios().forEach(input => input.closest('label').classList.toggle('is-on', input.checked));
      form.company.hidden = !work(); section.querySelector('[data-account-work]').hidden = !work();
    };
    radios().forEach(input => { input.onchange = () => { paintUse(); if (work()) form.company.focus(); }; });
    paintUse();
    (answers.code ? button : form.code).focus();
    section.querySelector('[data-account-back]').onclick = () => { keep(); emailStep(); };
    const resend = section.querySelector('[data-account-resend]');
    resend.onclick = async () => {
      keep();
      await attempt(section, resend, 'send again', 'sending…', codeStep, async () => {
        await send('start', {email});
        showNote(section, 'A new code is on its way.');
      });
    };
    form.onsubmit = async event => {
      event.preventDefault();
      keep();
      await attempt(section, button, 'sign in', 'signing in…', codeStep, async () => finish(await send('verify',
        {email, code: form.code.value.trim(), use: use(), company: work() ? form.company.value.trim() : null, marketing_ok: marketing})));
    };
  }

  function offlineStep(again) {
    const section = card(`<h2 id="account-gate-title">can’t reach the sign-in service</h2>
      <p>Qorqbot opens once you have signed in. Check your internet connection and try again.</p>
      <div class="onboarding-welcome-actions"><button type="button" class="btn-main" data-account-retry>try again</button></div>`);
    const retry = section.querySelector('[data-account-retry]');
    retry.onclick = again;
    retry.focus();
  }

  function finish(view) {
    root?.remove();
    root = null; optional = false; answers = noAnswers();
    blocked.forEach(el => { el.inert = false; }); blocked = [];
    if (view && typeof settingsAccountRefresh === 'function') settingsAccountRefresh();
    const done = resolveGate;
    resolveGate = null;
    done?.(view);
  }
  function show(view) {
    freeUntil = freeDate(view);
    resolveGate = null;
    emailStep();
  }

  async function boot() {
    // The update's own read waits for the first content; the account check never waits for it.
    const updateRead = typeof appUpdate === 'undefined' ? Promise.resolve()
      : new Promise(done => { const run = () => done(appUpdate.start()); if (typeof pageStart === 'undefined') run(); else pageStart.later(run); });
    let view;
    try { view = await read(); } catch (_) { return null; }
    void updateRead.catch(() => {}).then(() => paintUpdate(view));
    const recheck = async () => {
      try {
        const account = await read();
        let update = null;
        try { if (typeof appUpdate !== 'undefined') update = await appUpdate.refresh(); } catch (_) {}
        paintUpdate(account, update);
      } catch (_) {}
    };
    // The first read only starts the release check; its answer is there shortly after.
    setTimeout(recheck, FIRST_RECHECK);
    setInterval(recheck, RECHECK);
    if (!view.required) return view;
    freeUntil = freeDate(view);
    return new Promise(resolve => { resolveGate = resolve; emailStep(); });
  }
  async function signIn() {
    let view = null;
    try { view = await read(); } catch (_) {}
    if (view?.signed_in) return;
    optional = !!view && !view.required;
    show(view);
  }
  async function enforce() {
    let view;
    try { view = await read(); } catch (_) { return; }
    if (!view.required || root) return;
    optional = false;
    show(view);
  }
  return {boot, read, send, signIn, enforce, updateMessage, licenseMessage, freeDate, paintUpdate, LICENSE_URL, PRIVACY_URL};
})();
if (typeof module !== 'undefined') module.exports = accountGate;
