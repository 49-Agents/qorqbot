// The owner's Qorqbot sign-in, before the walkthrough: email, then the emailed code and how they use Qorqbot.
// The local server talks to the account service and keeps the token (qorqut/account.py); this page never sees it.
// Where sign-in is required there is no way past this screen: when the service cannot be reached the owner can only
// try again. Opened from Settings on an installation that does not require it, the card can be cancelled.
// Also shows the "new version" pop-up from the same /root/account read, checked again every six hours.
// `accountGate.updateMessage` and `accountGate.licenseMessage` are pure (tested with node --test).
const accountGate = (() => {
  const LICENSE_URL = 'https://qorqbot.com/license/';
  const PRIVACY_URL = 'https://qorqbot.com/privacy/';
  const UPDATE_DISMISSED = 'qorqbot:update-notice-dismissed';
  const RECHECK = 6 * 3600 * 1000, FIRST_RECHECK = 15000;
  let root = null, email = '', marketing = false, resolveGate = null, optional = false, blocked = [];

  function updateMessage(view, appView = null) {
    const inApp = appView?.supported && appView.available;
    const update = inApp || (view && view.update);
    if (!update || !update.version) return null;
    return {text: `Qorqbot ${update.version} is available.`, action: inApp ? 'Update' : 'Download', url: update.url || 'https://qorqbot.com/downloads/',
      version: update.version};
  }
  // "March 15, 2027" from an ISO date or timestamp, read as a calendar date so the time zone never shifts the day.
  function dateText(value) {
    const part = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value || ''));
    if (!part) return '';
    const day = new Date(Date.UTC(+part[1], +part[2] - 1, +part[3]));
    if (Number.isNaN(day.getTime())) return '';
    return day.toLocaleDateString('en-US', {year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC'});
  }
  // The license sentence for Settings, from the /root/account read (qorqut/account.py `_license_view`): paid, free or
  // not known. `paid` is true or false only when the license service said so; anything else is not known, and a
  // missing or older reply never reads as paid. Plain text: the caller escapes it. Nothing here limits use.
  function licenseMessage(view) {
    const license = view && view.license;
    if (!license) return null;
    const work = !!(view.account && view.account.use === 'work');
    const free = dateText(license.commercial_free_until);
    if (license.paid === true) {
      const price = license.price === 'monthly' || license.price === 'yearly' ? ` (${license.price})` : '';
      const until = dateText(license.paid_until);
      return {status: 'paid', text: `Paid license${price}${until ? ` through ${until}` : ''}.`};
    }
    if (license.paid === false) {
      return {status: 'free', text: work ? `Commercial license free until ${free || 'January 1, 2027'}.` : ''};
    }
    return {status: 'unknown', text: work
      ? `Commercial license free until ${free || 'January 1, 2027'}. Paid status not known yet.` : 'Paid status not known yet.'};
  }
  // The new-version notice is an ordinary pop-up (core.js notify), like every other notification: it stays until
  // Later, Download or its close button. Later and Download keep it away for this browser session; the close button only
  // until the page is next loaded. The six-hourly recheck never shows the same version twice on one page.
  // The Qorqbot mark in white (css/brand/qorqbot-mark.svg with the colours swapped): a white body, its eyes and mustache
  // in the pop-up's own background colour.
  const UPDATE_ICON = '<svg viewBox="26 32 110 110" aria-hidden="true"><path fill="#fff" d="M31 86 C31 60 52 37 79 37 C106 36 129 59 130 86 C131 113 109 136 81 136 C54 137 31 115 31 86 Z"/>'
    + '<g style="fill:var(--elevated,#161616)" transform="rotate(-22 80 86)"><path transform="translate(90 73) rotate(-12)" d="M0 -12 C8 -7 8 7 0 12 C-8 7 -8 -7 0 -12 Z"/><path transform="translate(116.5 72) rotate(-12)" d="M0 -10.5 C6 -6 6 6 0 10.5 C-6 6 -6 -6 0 -10.5 Z"/></g>'
    + '<g style="fill:var(--elevated,#161616)" transform="translate(5 0) rotate(-22 80 86)"><path transform="translate(91 103) scale(.65) translate(-91 -103)" d="M91 101 C86 96 82 97 75 101 C64 107 54 103 53 90 C46 108 58 120 73 115 C82 113 88 108 91 105 C95 108 101 113 109 114 C123 117 134 106 127 89 C126 102 117 106 107 101 C100 97 96 96 91 101 Z"/></g></svg>';
  let shownUpdate = null;
  function paintUpdate(view, appView = typeof appUpdate === 'undefined' ? null : appUpdate.view()) {
    const notice = updateMessage(view, appView);
    let dismissed = null;
    try { dismissed = sessionStorage.getItem(UPDATE_DISMISSED); } catch (_) { /* Shown again next time. */ }
    if (!notice || dismissed === notice.version || shownUpdate === notice.version) return;
    shownUpdate = notice.version;
    const later = () => { try { sessionStorage.setItem(UPDATE_DISMISSED, notice.version); } catch (_) { /* Still closes for this page. */ } };
    notify({update: true, text: notice.text, sub: 'New version', icon: UPDATE_ICON, actions: [
      {label: 'Later', run: later},
      {label: notice.action, run: async () => {
        later();
        if (notice.action === 'Update') { await selectGlobal('settings'); settingsShowSection('about'); }
        else window.open(notice.url, '_blank', 'noopener,noreferrer');
      }}]});
  }

  async function read() { return coreData(await api('/root/account')); }
  async function send(action, body) { return coreData(await post('/root/account/' + action, body)); }
  const unreachable = error => error && (error.code === 'provider_unavailable' || error.code === 'network_unavailable');

  function card(html) {
    if (!root) {
      root = document.createElement('div');
      root.className = 'account-gate';
      root.innerHTML = '<section class="onboarding-card account-gate-card" role="dialog" aria-modal="true" aria-labelledby="account-gate-title"></section>';
      document.body.append(root);
      // Nothing behind the screen can be reached, by mouse or keyboard, until it is gone. The dashboard notices
      // (js/setup-notice.js) stand above it and stay usable.
      blocked = [...document.body.children].filter(el => el !== root && !el.inert && el.className !== 'setup-notices');
      blocked.forEach(el => { el.inert = true; });
    }
    const section = root.querySelector('section');
    section.innerHTML = html;
    // A message about the last attempt goes away once the owner types again.
    section.oninput = () => { section.querySelectorAll('[data-account-error], [data-account-note]').forEach(line => { line.textContent = ''; }); };
    return section;
  }
  function showError(section, error) {
    const note = section.querySelector('[data-account-note]'); if (note) note.textContent = '';
    const line = section.querySelector('[data-account-error]');
    if (line) line.textContent = error?.message || 'That did not work. Try again.';
  }
  function showNote(section, text) {
    const line = section.querySelector('[data-account-error]'); if (line) line.textContent = '';
    const note = section.querySelector('[data-account-note]'); if (note) note.textContent = text;
  }
  const privacyLink = `<a class="account-gate-privacy" href="${PRIVACY_URL}" target="_blank" rel="noopener noreferrer">Privacy</a>`;
  function busy(button, on, label) { button.disabled = on; if (label) button.textContent = on ? '…' : label; }

  function emailStep() {
    const section = card(`<h2 id="account-gate-title">sign in to qorqbot</h2>
      <p>Enter your email and we’ll send you a sign-in code. You do this once on this computer.</p>
      <form class="account-gate-form" data-account-email novalidate>
        <input type="email" name="email" autocomplete="email" placeholder="you@example.com" required value="${esc(email)}" aria-label="email">
        <label class="account-gate-check"><input type="checkbox" name="marketing" ${marketing ? 'checked' : ''}> Send me occasional product news</label>
        <p class="account-gate-error" data-account-error role="alert"></p>
        <div class="onboarding-welcome-actions">${privacyLink}${optional ? '<button type="button" class="ghost" data-account-cancel>not now</button>' : ''}<button type="submit">send code</button></div>
      </form>`);
    const form = section.querySelector('form'), input = form.email, button = form.querySelector('button[type=submit]');
    input.focus();
    const cancel = section.querySelector('[data-account-cancel]');
    if (cancel) cancel.onclick = () => finish(null);
    form.onsubmit = async event => {
      event.preventDefault();
      email = input.value.trim(); marketing = form.marketing.checked;
      busy(button, true, 'send code');
      try { await send('start', {email}); codeStep(); }
      catch (error) { unreachable(error) ? offlineStep() : showError(section, error); }
      finally { busy(button, false, 'send code'); }
    };
  }

  function codeStep() {
    const section = card(`<h2 id="account-gate-title">check your email</h2>
      <p>We sent a code to <b>${esc(email)}</b>. It expires in 10 minutes.</p>
      <form class="account-gate-form" data-account-code novalidate>
        <input name="code" autocomplete="one-time-code" inputmode="numeric" maxlength="9" placeholder="123456" required aria-label="sign-in code" class="account-gate-code">
        <fieldset class="account-gate-use"><legend>How will you use Qorqbot?</legend>
          <div class="account-gate-choice"><label><input type="radio" name="use" value="personal" checked>Personal</label>
          <label><input type="radio" name="use" value="work">For work</label></div>
        </fieldset>
        <input name="company" autocomplete="organization" placeholder="Company name" aria-label="company name" hidden>
        <p class="onboarding-hint" data-account-work hidden>Work use needs a commercial license, free until January 1, 2027. <a href="${LICENSE_URL}" target="_blank" rel="noopener noreferrer">License</a></p>
        <p class="account-gate-error" data-account-error role="alert"></p>
        <p class="account-gate-note" data-account-note role="status"></p>
        <div class="onboarding-welcome-actions"><button type="button" class="ghost" data-account-back>back</button><button type="button" class="ghost" data-account-resend>send again</button><button type="submit">sign in</button></div>
      </form>`);
    const form = section.querySelector('form'), button = form.querySelector('button[type=submit]');
    const work = () => form.querySelector('input[name=use]:checked').value === 'work';
    form.querySelectorAll('input[name=use]').forEach(radio => radio.onchange = () => {
      form.company.hidden = !work(); section.querySelector('[data-account-work]').hidden = !work();
      if (work()) form.company.focus();
    });
    form.code.focus();
    section.querySelector('[data-account-back]').onclick = emailStep;
    section.querySelector('[data-account-resend]').onclick = async () => {
      try { await send('start', {email}); showNote(section, 'A new code is on its way.'); }
      catch (error) { unreachable(error) ? offlineStep() : showError(section, error); }
    };
    form.onsubmit = async event => {
      event.preventDefault();
      busy(button, true, 'sign in');
      try {
        const view = await send('verify', {email, code: form.code.value.trim(), use: work() ? 'work' : 'personal',
          company: work() ? form.company.value.trim() : null, marketing_ok: marketing});
        finish(view);
      } catch (error) { unreachable(error) ? offlineStep() : showError(section, error); }
      finally { busy(button, false, 'sign in'); }
    };
  }

  function offlineStep() {
    const section = card(`<h2 id="account-gate-title">can’t reach the sign-in service</h2>
      <p>Qorqbot opens once you have signed in. Check your internet connection and try again.</p>
      <div class="onboarding-welcome-actions"><button type="button" data-account-retry>try again</button></div>`);
    const retry = section.querySelector('[data-account-retry]');
    retry.onclick = emailStep; retry.focus();
  }

  function finish(view) {
    root?.remove(); root = null; optional = false;
    blocked.forEach(el => { el.inert = false; }); blocked = [];
    if (view && typeof settingsAccountRefresh === 'function') settingsAccountRefresh(view);
    const done = resolveGate; resolveGate = null;
    if (done) done(view);
  }

  // Resolves once the owner may use the dashboard: already signed in, signed in now, sign-in not required, or not
  // the owner (agents' embedded views never reach here).
  async function boot() {
    if (typeof appUpdate !== 'undefined') await appUpdate.start();
    let view;
    try { view = await read(); } catch (_) { return null; }
    paintUpdate(view);
    // The first read after a start only begins the release check; its answer is ready moments later.
    const recheck = async () => {
      try {
        const account = await read();
        let update = null;
        try { if (typeof appUpdate !== 'undefined') update = await appUpdate.refresh(); } catch (_) { /* Use the download notice. */ }
        paintUpdate(account, update);
      } catch (_) { /* Checked again later. */ }
    };
    setTimeout(recheck, FIRST_RECHECK);
    setInterval(recheck, RECHECK);
    if (!view.required) return view;
    return new Promise(resolve => { resolveGate = resolve; emailStep(); });
  }
  // From Settings: "Sign in" where sign-in is not required (the card can be cancelled), and after "Sign out" where
  // it is (the screen returns at once and stays).
  async function signIn() {
    let view = null;
    try { view = await read(); } catch (_) { /* Treated as required. */ }
    if (view && view.signed_in) return;
    optional = !!view && !view.required; resolveGate = null; emailStep();
  }
  async function enforce() {
    let view;
    try { view = await read(); } catch (_) { return; }
    if (view.required && !root) { optional = false; resolveGate = null; emailStep(); }
  }
  return {boot, read, send, signIn, enforce, updateMessage, licenseMessage, paintUpdate, LICENSE_URL, PRIVACY_URL};
})();
if (typeof module !== 'undefined') module.exports = accountGate;
