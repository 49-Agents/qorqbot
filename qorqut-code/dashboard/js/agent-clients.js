const agentClients = (() => {
  const PROVIDERS = ['claude', 'codex'];
  const NAMES = {claude: 'Claude Code', codex: 'Codex'};
  const ACCOUNTS = {claude: 'your Claude account', codex: 'your ChatGPT account'};
  const SITES = {claude: 'claude.com/code', codex: 'github.com/openai/codex'};
  // Polls every POLL_MS up to POLL_LIMIT reads, then every SLOW_MS for as long as it takes.
  const POLL_MS = 2000, SLOW_MS = 15000, POLL_FAILURES = 5, POLL_LIMIT = 450;
  const FIRST_READ_MS = 5000, SWITCHED_MS = 10 * 60 * 1000, DONE_MS = 1200;
  const LATER_KEY = 'qorqbot:agent-setup-later';
  const BUSY = {download: 'Starting…', connect: 'Opening your browser…', switch: 'Opening sign-in…', cancel_download: 'Cancelling…',
    cancel_connect: 'Cancelling…', use_other: 'Switching…'};
  const SIGNIN_FALLBACK = 'Page did not open, or Qorqbot runs on another computer? Open the sign-in page yourself and paste the code it shows.';
  // simple-icons marks, CC0.
  const LOGO_PATHS = {
    claude: 'm4.7144 15.9555 4.7174-2.6471.079-.2307-.079-.1275h-.2307l-.7893-.0486-2.6956-.0729-2.3375-.0971-2.2646-.1214-.5707-.1215-.5343-.7042.0546-.3522.4797-.3218.686.0608 1.5179.1032 2.2767.1578 1.6514.0972 2.4468.255h.3886l.0546-.1579-.1336-.0971-.1032-.0972L6.973 9.8356l-2.55-1.6879-1.3356-.9714-.7225-.4918-.3643-.4614-.1578-1.0078.6557-.7225.8803.0607.2246.0607.8925.686 1.9064 1.4754 2.4893 1.8336.3643.3035.1457-.1032.0182-.0728-.164-.2733-1.3539-2.4467-1.445-2.4893-.6435-1.032-.17-.6194c-.0607-.255-.1032-.4674-.1032-.7285L6.287.1335 6.6997 0l.9957.1336.419.3642.6192 1.4147 1.0018 2.2282 1.5543 3.0296.4553.8985.2429.8318.091.255h.1579v-.1457l.1275-1.706.2368-2.0947.2307-2.6957.0789-.7589.3764-.9107.7468-.4918.5828.2793.4797.686-.0668.4433-.2853 1.8517-.5586 2.9021-.3643 1.9429h.2125l.2429-.2429.9835-1.3053 1.6514-2.0643.7286-.8196.85-.9046.5464-.4311h1.0321l.759 1.1293-.34 1.1657-1.0625 1.3478-.8804 1.1414-1.2628 1.7-.7893 1.36.0729.1093.1882-.0183 2.8535-.607 1.5421-.2794 1.8396-.3157.8318.3886.091.3946-.3278.8075-1.967.4857-2.3072.4614-3.4364.8136-.0425.0304.0486.0607 1.5482.1457.6618.0364h1.621l3.0175.2247.7892.522.4736.6376-.079.4857-1.2142.6193-1.6393-.3886-3.825-.9107-1.3113-.3279h-.1822v.1093l1.0929 1.0686 2.0035 1.8092 2.5075 2.3314.1275.5768-.3218.4554-.34-.0486-2.2039-1.6575-.85-.7468-1.9246-1.621h-.1275v.17l.4432.6496 2.3436 3.5214.1214 1.0807-.17.3521-.6071.2125-.6679-.1214-1.3721-1.9246L14.38 17.959l-1.1414-1.9428-.1397.079-.674 7.2552-.3156.3703-.7286.2793-.6071-.4614-.3218-.7468.3218-1.4753.3886-1.9246.3157-1.53.2853-1.9004.17-.6314-.0121-.0425-.1397.0182-1.4328 1.9672-2.1796 2.9446-1.7243 1.8456-.4128.164-.7164-.3704.0667-.6618.4008-.5889 2.386-3.0357 1.4389-1.882.929-1.0868-.0062-.1579h-.0546l-6.3385 4.1164-1.1293.1457-.4857-.4554.0608-.7467.2307-.2429 1.9064-1.3114Z',
    codex: 'M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z',
  };
  const logoHtml = provider => `<span class="ac-logo" data-provider="${esc(provider)}" aria-hidden="true"><svg viewBox="0 0 24 24" focusable="false"><path d="${LOGO_PATHS[provider] || ''}"/></svg></span>`;

  const item = (view, provider) => view?.[provider] || {};
  const phase = it => it.install?.phase || 'not_downloaded';
  const signingIn = it => !!(it.installed && it.sign_in?.state === 'connecting');
  const ready = it => !!(it.installed && it.signed_in);
  const str = value => ['string', 'number'].includes(typeof value) ? String(value).trim() : '';
  const bare = text => str(text).replace(/[.\s]+$/, '');
  const sentence = text => bare(text) ? bare(text) + '.' : '';
  const failedSignIn = it => it.sign_in?.state === 'failed';
  const restarting = it => it.switched?.state === 'restarting';
  const percent = value => Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : null;
  const whoIs = account => {
    const email = str(account?.email), plan = str(account?.plan);
    return email && `${email}${plan ? ` (${plan})` : ''}`;
  };
  function resetsPhrase(text, at, now = Date.now()) {
    const own = bare(text);
    if (own) return own;
    const when = new Date(str(at));
    if (Number.isNaN(when.getTime())) return '';
    const time = when.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
    if (when.toDateString() === new Date(now).toDateString()) return `at ${time}`;
    return `${when.toLocaleDateString([], {month: 'short', day: 'numeric'})}, ${time}`;
  }
  // Recent completed switch only; a first sign-in (no previous account) switched nothing.
  function switchedNote(switched, now) {
    const previous = switched?.previous_account;
    if (!previous || typeof previous !== 'object') return '';
    const at = Date.parse(str(switched.at));
    if (Number.isNaN(at) || now - at > SWITCHED_MS) return '';
    const [restarted, continued, failed] = ['restarted', 'continued', 'failed'].map(key => Math.max(0, Math.floor(Number(switched[key]) || 0)));
    const lead = switched.changed === false ? 'Signed in again as the same account.' : 'Switched just now.';
    if (switched.state === 'restarting') return `${lead} Restarting agents…`;
    const parts = [];
    if (restarted) parts.push(`${restarted} agent${restarted === 1 ? '' : 's'} restarted`);
    if (continued) parts.push(`${continued} continued where the limit stopped ${continued === 1 ? 'it' : 'them'}`);
    let done = parts.length ? ` ${parts.join(', ')}.` : '';
    if (!done && !failed && switched.changed !== false) done = ' No agents needed restarting.';
    return `${lead}${done}${failed ? ` ${failed} did not restart.` : ''}`;
  }

  // The sign-in part below is shared with the notice in Chat (js/agent-runtime.js).
  function signInState(provider, it, pending = null) {
    if (!signingIn(it || {})) return null;
    const info = it.sign_in, url = str(info.page_url), code = str(info.user_code);
    const device = info.method === 'device_code' && !!code;
    return {provider, name: NAMES[provider], pageUrl: /^https?:\/\//i.test(url) ? url : '', userCode: device ? code : '',
      acceptsCode: info.accepts_code === true && !device, codeSubmitted: info.code_submitted === true, busy: pending === 'submit_code',
      switching: info.switching === true, previous: whoIs(info.previous_account) || (it.signed_in ? whoIs(it.account) : '')};
  }
  const stillSignedIn = ({switching, previous}) => !switching ? ''
    : previous ? `Still signed in as ${previous} until you finish.` : 'Your current sign-in stays until you finish.';
  // A submitted code is updated in place, so it is not part of the shape and the field keeps text and focus.
  const signInShape = s => JSON.stringify([s.provider, s.pageUrl, s.userCode, s.acceptsCode]);
  // `actions`: the caller's buttons for this step, placed before Connect.
  function signInHtml(s, actions = '') {
    const link = s.pageUrl ? `<a class="btn-line btn-sm ac-open" href="${esc(s.pageUrl)}" target="_blank" rel="noopener noreferrer" data-ac-open
      aria-label="Open the ${esc(s.name)} sign-in page in a new tab">Open sign-in page</a>` : '';
    const device = s.userCode ? `<span class="ac-usercode"><span class="ac-usercode-label">Code to type on the page</span><code data-ac-user-code>${esc(s.userCode)}</code></span>
      <button type="button" class="btn-line btn-sm ac-copy" data-ac-copy aria-label="Copy the ${esc(s.name)} sign-in code">Copy</button>` : '';
    const field = s.acceptsCode ? `<input type="text" data-ac-code maxlength="512" placeholder="Paste the code from the page" aria-label="Code from the ${esc(s.name)} sign-in page" autocomplete="off" spellcheck="false">` : '';
    const connect = s.acceptsCode ? `<button type="button" class="btn-main btn-sm ac-connect" data-ac-finish aria-label="Connect ${esc(s.name)} with this code">Connect</button>` : '';
    return `${device}${field}<p class="ac-checking" data-ac-checking role="status" hidden>Checking the code…</p>
      <div class="ac-signin-actions">${link}<span class="ac-signin-gap"></span>${actions}${connect}</div>`;
  }
  const codeField = root => root.querySelector('[data-ac-code]');
  const captureCode = root => {
    const input = codeField(root);
    return input ? {value: input.value || '', focused: document.activeElement === input, start: input.selectionStart, end: input.selectionEnd} : null;
  };
  function restoreCode(root, kept) {
    const input = kept && codeField(root);
    if (!input) return;
    input.value = kept.value;
    if (!kept.focused || input.disabled) return;
    input.focus({preventScroll: true});
    try { input.setSelectionRange(kept.start, kept.end); } catch (_) {}
  }
  function paintSignIn(host, s, actions = '') {
    const shape = signInShape(s) + actions;
    if (host.dataset.shape !== shape) {
      const kept = captureCode(host);
      Object.assign(host.dataset, {provider: s.provider, shape});
      host.innerHTML = signInHtml(s, actions);
      restoreCode(host, kept);
    }
    const checking = s.codeSubmitted || s.busy;
    for (const selector of ['[data-ac-code]', '[data-ac-finish]']) {
      const control = host.querySelector(selector);
      if (control) control.disabled = checking;
    }
    const note = host.querySelector('[data-ac-checking]');
    if (note) note.hidden = !checking;
  }
  function signInEvent(event, submit) {
    const target = event.target, host = target.closest?.('[data-ac-signin]');
    if (!host) return false;
    const finish = () => {
      const input = codeField(host), code = String(input?.value || '').trim();
      if (code) submit(host.dataset.provider, code);
      else input?.focus();
    };
    if (event.type === 'keydown') {
      if (event.key !== 'Enter' || event.isComposing || !target.matches('[data-ac-code]')) return false;
      event.preventDefault(); finish();
      return true;
    }
    const connect = target.closest('[data-ac-finish]');
    if (connect) { if (!connect.disabled) finish(); return true; }
    const copy = target.closest('[data-ac-copy]');
    if (!copy) return false;
    void copyFrom(copy, host.querySelector('[data-ac-user-code]')?.textContent || '');
    return true;
  }

  function rowState(provider, it, {pending = null, error = '', now = Date.now()} = {}) {
    it = it || {};
    const name = NAMES[provider];
    const row = {provider, name, key: '', tone: 'warn', pill: '', detail: '', note: '', notes: [], signin: null, progress: null, indeterminate: false, actions: [], error: error || ''};
    const show = (key, pill, tone, detail) => Object.assign(row, {key, pill, tone, detail});
    const act = (id, label, aria, kind = 'primary') => row.actions.push({id, label, kind, aria});
    const at = phase(it);
    if (signingIn(it)) {
      const s = row.signin = signInState(provider, it, pending);
      show('connecting', 'Signing in', 'info', s.userCode ? 'Open the sign-in page on any device and type the code below. This page updates when you are done.'
        : 'Finish signing in on the sign-in page. This page updates when you are done.');
      const fallback = s.acceptsCode ? SIGNIN_FALLBACK : s.pageUrl && !s.userCode ? 'Page did not open? Open the sign-in page yourself.' : '';
      row.notes = [fallback, stillSignedIn(s)].filter(Boolean);
      act('cancel_connect', 'Cancel', `Cancel signing in to ${name}`, 'quiet');
    } else if (at === 'downloading' && !it.installed) {
      show('downloading', 'Downloading', 'info', `Downloading ${name}. Keep Qorqbot open until it finishes.`);
      row.progress = percent(it.install?.progress);
      row.indeterminate = row.progress === null;
      act('cancel_download', 'Cancel', `Cancel the ${name} download`, 'quiet');
    } else if (ready(it)) {
      const info = it.account || {}, version = str(it.version);
      const account = whoIs(info), who = account ? ` as ${account}` : info.method === 'api_key' ? ' with an API key' : '';
      show('ready', 'Ready', 'ok', `Signed in${who}.${version ? ` Version ${version}.` : ''}`);
      if (it.source === 'managed') row.notes.push('Agents use this copy from their next session on.');
      const limit = it.limit?.reached === true;
      if (limit) {
        const resets = resetsPhrase(it.limit.resets_text, it.limit.resets_at, now);
        show('limit', 'Limit reached', 'warn', `Signed in${who}. Usage limit reached${resets ? `, resets ${resets}` : ''}.`);
        row.notes.unshift(`Agents on ${name} wait until then, or until you switch.`);
      }
      if (failedSignIn(it)) {
        const why = bare(it.sign_in.reason);
        row.notes.unshift(`Signing in to another account did not finish${why ? ` (${why})` : ''}. Nothing changed.`);
      }
      const switched = switchedNote(it.switched, now);
      if (switched) row.notes.unshift(switched);
      act('switch', 'Switch account', `Switch the ${name} account`, limit ? 'primary' : 'quiet');
    } else if (it.installed) {
      const failed = failedSignIn(it), why = failed ? bare(it.sign_in.reason) : '';
      show('connect', 'Sign in needed', 'warn', failed ? `Signing in did not finish${why ? ` (${why})` : ''}. Press Connect to try again.`
        : `${name} is installed. Sign in with ${ACCOUNTS[provider]} to finish.`);
      act('connect', 'Connect', `Connect ${name}`);
    } else if (at === 'unsupported') {
      show('unsupported', 'Not available', 'warn',
        `${sentence(it.install.message) || `Qorqbot cannot download ${name} for this computer.`} Install it yourself from ${SITES[provider]}, then press Check again.`);
      act('refresh', 'Check again', `Check again for ${name}`, 'quiet');
    } else if (at === 'error') {
      show('error', 'Download failed', 'warn', `${sentence(it.install.message) || 'The download did not finish.'} Check your internet connection, then try again.`);
      act('download', 'Try again', `Try again to download ${name}`);
    } else if (at === 'ready') {
      show('finishing', 'Finishing', 'info', `Almost done. Getting ${name} ready…`);
      row.indeterminate = true;
    } else {
      // A server message (an installed copy that is too old) wins over the default.
      show('download', 'Not installed', 'warn', sentence(it.install?.message) || `Qorqbot downloads ${name}, then opens its sign-in page.`);
      act('download', 'Connect', `Connect ${name}`);
    }
    row.note = row.notes.join(' ');
    if (pending && pending !== 'submit_code') {
      row.actions = row.actions.map(action => ({...action, busy: action.id === pending, disabled: true,
        label: action.id === pending ? BUSY[pending] || '…' : action.label}));
      if (!row.actions.some(action => action.busy)) row.actions.push({id: pending, label: BUSY[pending] || '…', kind: 'quiet', busy: true, disabled: true});
    }
    return row;
  }
  const rows = (view, state = {}) => PROVIDERS.map(provider =>
    rowState(provider, item(view, provider), {pending: state.pending?.[provider], error: state.errors?.[provider], now: state.now}));
  const hasReady = view => PROVIDERS.some(provider => ready(item(view, provider)));
  const needsPoll = view => PROVIDERS.some(provider => {
    const it = item(view, provider);
    return signingIn(it) || restarting(it) || (!it.installed && ['downloading', 'ready'].includes(phase(it)));
  });

  const defaultRead = async () => coreData(await api('/root/agent-clients'));
  const defaultAct = async (provider, action, extra = {}) => coreData(await post('/root/agent-clients', {provider, action, ...extra}));

  function controller({read = defaultRead, act = defaultAct, onChange = () => {}, live = () => true, view = null,
    delay = POLL_MS, slow = SLOW_MS, schedule = setTimeout, cancel = clearTimeout} = {}) {
    const state = {view, loading: !view, loadError: '', errors: {}, pending: {}};
    let timer = null, seq = 0, failures = 0, polls = 0, stopped = false;
    const wanted = new Set();   // products whose Connect press is still to be followed by their sign-in
    const emit = () => { if (!stopped && live()) onChange(state); };
    const idle = () => stopped || !live() || !state.view || !needsPoll(state.view);
    const unschedule = () => { cancel(timer); timer = null; };
    const later = ms => schedule(() => refresh({quiet: true}), ms);
    const settle = () => {
      unschedule();
      if (!idle()) timer = later(polls++ >= POLL_LIMIT ? slow : delay);
    };
    // A press on a product that was not installed: once it is, its sign-in opens by itself, one time.
    function follow() {
      if (stopped || !live() || !state.view) return;
      for (const provider of wanted) {
        const it = item(state.view, provider);
        if (state.pending[provider]) continue;
        if (!it.installed) {
          if (['error', 'unsupported'].includes(phase(it))) wanted.delete(provider);
          continue;
        }
        wanted.delete(provider);
        if (!it.signed_in && !signingIn(it)) void run(provider, 'connect');
      }
    }
    async function refresh({quiet = false} = {}) {
      if (stopped || !live()) return state.view;
      const mine = ++seq, stale = () => mine !== seq || stopped;
      if (!quiet) { state.loading = !state.view; emit(); }
      try {
        const next = await read();
        if (stale()) return state.view;
        failures = 0;
        Object.assign(state, {view: next, loading: false, loadError: ''});
      } catch (error) {
        if (stale()) return state.view;
        state.loading = false;
        // A quiet poll is retried, at half the pace, before the owner is told.
        if (!quiet || ++failures >= POLL_FAILURES) state.loadError = error?.message || 'Could not check Claude Code and Codex.';
        else {
          emit(); cancel(timer);
          timer = later((polls >= POLL_LIMIT ? slow : delay) * 2);
          return state.view;
        }
      }
      emit(); settle(); follow();
      return state.view;
    }
    async function run(provider, action, extra) {
      if (action === 'refresh') return refresh();
      polls = failures = 0;
      if (action === 'download') wanted.add(provider);
      else if (action.startsWith('cancel_')) wanted.delete(provider);
      state.pending[provider] = action; state.errors[provider] = ''; emit();
      try {
        const next = await act(provider, action, extra);
        seq++;
        if (!stopped) { state.view = next; state.loadError = ''; }
      } catch (error) {
        state.errors[provider] = error?.message || 'That did not work. Try again.';
        wanted.delete(provider);
      } finally { delete state.pending[provider]; }
      emit(); settle(); follow();
      return state.view;
    }
    const resume = () => {
      if (idle()) return Promise.resolve(state.view);
      polls = failures = 0;
      return refresh({quiet: true});
    };
    const stop = () => { stopped = true; unschedule(); };
    return {state, refresh, run, resume, stop};
  }

  // The progress value is left out: it is updated in place so a button keeps focus.
  const signature = row => JSON.stringify([row.key, row.tone, row.pill, row.detail, row.notes, row.indeterminate, row.error, row.actions, row.signin && signInShape(row.signin)]);
  const rowActionsHtml = ({provider, actions}) => actions.map(({id, label, kind, aria, busy, disabled}) =>
    `<button type="button" class="${kind === 'quiet' ? 'btn-line' : 'btn-main'} btn-sm" data-ac-action="${esc(id)}" data-provider="${esc(provider)}"${disabled ? ' disabled aria-busy="true"' : ''}
    aria-label="${esc(busy ? label : aria || label)}">${esc(label)}</button>`).join('');
  function rowHtml(row) {
    const {indeterminate: spin, progress} = row, provider = esc(row.provider);
    const bar = row.key !== 'downloading' && row.key !== 'finishing' ? ''
      : `<div class="ac-progress${spin ? ' is-indeterminate' : ''}" role="progressbar" aria-label="${esc(row.name)} download" aria-valuemin="0" aria-valuemax="100"${spin ? '' : ` aria-valuenow="${progress}"`}><i${spin ? '' : ` style="width:${progress}%"`}></i></div>
        <p class="ac-percent" data-ac-percent>${spin ? '' : progress + '%'}</p>`;
    const notes = row.notes.map(note => `<p class="ac-note">${esc(note)}</p>`).join('');
    const signin = row.signin ? `<div class="ac-code" data-ac-signin data-provider="${provider}"></div>` : '';
    const problem = row.error ? `<p class="ac-error" role="alert">${esc(row.error)}</p>` : '';
    return `<div class="ac-main"><div class="ac-head">${logoHtml(row.provider)}<span class="ac-name">${esc(row.name)}</span><span class="ac-pill" data-tone="${esc(row.tone)}">${esc(row.pill)}</span></div>
      <p class="ac-detail">${esc(row.detail)}</p>${notes}${signin}${bar}${problem}</div>
      <div class="ac-actions">${row.signin ? '' : rowActionsHtml(row)}</div>`;
  }

  // `options.view`: a read the caller already has; `options.search !== false` marks rows for Settings search.
  function mount(container, options = {}) {
    const root = document.createElement('div');
    root.className = 'ac-list';
    root.innerHTML = '<p class="ac-load" data-ac-load role="status">Checking Claude Code and Codex…</p><div class="ac-rows" data-ac-rows></div><p class="ac-sr" data-ac-sr role="status"></p>';
    container.replaceChildren(root);
    const live = () => root.isConnected;
    const load = root.querySelector('[data-ac-load]'), list = root.querySelector('[data-ac-rows]'), announce = root.querySelector('[data-ac-sr]');
    const seen = new Map(), refocus = new Set();
    const RELOAD = '<button type="button" class="btn-line btn-sm" data-ac-reload>Try again</button>';
    function paintRow(row) {
      const {provider} = row;
      let el = list.querySelector(`[data-ac-row="${provider}"]`);
      if (!el) {
        el = document.createElement('div');
        el.className = 'client-row';
        el.dataset.acRow = provider;
        if (options.search !== false) el.dataset.search = `${row.name} claude codex agents model provider install download sign in connect account switch limit usage ready`.toLowerCase();
        list.append(el);
      }
      const next = signature(row);
      if (seen.get(provider) !== next) {
        // A focused button that turns busy hands focus to the next enabled one, possibly on a later paint.
        if (el.contains(document.activeElement) && document.activeElement.closest('button')) refocus.add(provider);
        const first = !seen.has(provider), kept = captureCode(el);
        el.dataset.state = row.key; el.dataset.tone = row.tone;
        el.innerHTML = rowHtml(row);
        const slot = el.querySelector('[data-ac-signin]');
        if (slot) { paintSignIn(slot, row.signin, rowActionsHtml(row)); restoreCode(el, kept); }
        const button = refocus.has(provider) && el.querySelector('[data-ac-action]:not([disabled])');
        if (button) { button.focus({preventScroll: true}); refocus.delete(provider); }
        if (!first) announce.textContent = `${row.name}: ${row.pill}. ${row.detail}`;
        seen.set(provider, next);
      } else if (row.signin) paintSignIn(el.querySelector('[data-ac-signin]'), row.signin, rowActionsHtml(row));
      else if (row.progress !== null) {
        const bar = el.querySelector('.ac-progress'), text = el.querySelector('[data-ac-percent]');
        if (bar) { bar.setAttribute('aria-valuenow', row.progress); bar.firstElementChild.style.width = row.progress + '%'; }
        if (text) text.textContent = row.progress + '%';
      }
    }
    function paint(state) {
      const {view, loadError} = state;
      load.hidden = !!view;
      load.innerHTML = !view && loadError ? `${esc(loadError)} ${RELOAD}` : 'Checking Claude Code and Codex…';
      if (!view) return;
      root.querySelector('[data-ac-stale]')?.remove();
      for (const row of rows(view, state)) paintRow(row);
      if (loadError) list.insertAdjacentHTML('afterend', `<p class="ac-error" role="alert" data-ac-stale>${esc(loadError)} ${RELOAD}</p>`);
      options.onChange?.(state.view);
      root.dispatchEvent(new CustomEvent('agent-clients-painted', {bubbles: true}));
    }
    const ctl = controller({...options, view: options.view || null, live, onChange: paint});
    const unlisten = () => document.removeEventListener('visibilitychange', onVisible);
    const onVisible = () => {
      if (!live()) unlisten();
      else if (document.visibilityState === 'visible') void ctl.resume();
    };
    document.addEventListener('visibilitychange', onVisible);
    const stop = () => { ctl.stop(); unlisten(); };
    const submitCode = (provider, code) => { void ctl.run(provider, 'submit_code', {code}); };
    root.addEventListener('keydown', event => { signInEvent(event, submitCode); });
    root.addEventListener('click', event => {
      if (signInEvent(event, submitCode)) return;
      const button = event.target.closest('[data-ac-action]');
      if (button && !button.disabled) void ctl.run(button.dataset.provider, button.dataset.acAction);
      else if (event.target.closest('[data-ac-reload]')) void ctl.refresh();
    });
    if (!options.view) void ctl.refresh();
    else {
      paint(ctl.state);
      if (needsPoll(options.view)) void ctl.refresh({quiet: true});
    }
    return {root, refresh: ctl.refresh, stop, state: ctl.state};
  }

  const SHORT_NAMES = {claude: 'Claude', codex: 'Codex'}, SWITCH_WORD = {claude: 'Claude', codex: 'ChatGPT'};
  // The Chat notice for a usage limit or a rejected sign-in. `problem` is session.managed.account_problem as
  // agentRuntime.managedOf shapes it; `attempted`: the owner pressed a sign-in button in this notice.
  function accountNotice(problem, it, {agent = 'this agent', attempted = false, busy = '', error = '', now = Date.now()} = {}) {
    it = it || {};
    const provider = problem.provider, name = NAMES[provider], limit = problem.kind === 'usage_limit';
    const who = whoIs(problem.account) || whoIs(it.account);
    const resets = limit ? resetsPhrase(problem.resetsText || it.limit?.resets_text, problem.resetsAt || it.limit?.resets_at, now) : '';
    const other = problem.other?.ready && NAMES[problem.other.id] ? problem.other : null;
    const notice = {key: '', text: '', small: '', error: error || '', actions: [], signin: signInState(provider, it, busy)};
    const show = (key, text, small) => Object.assign(notice, {key, text, small});
    const act = (id, label, aria = label, kind = 'primary') => notice.actions.push({id, label, kind, aria});
    const useOther = () => {
      if (!limit || !other) return;
      const use = `Use ${NAMES[other.id]} for ${agent}`;
      act('use_other', use, `${use} instead of ${name}`, 'quiet');
    };
    const s = notice.signin;
    if (s) {
      show('signing', s.userCode ? 'Open the sign-in page and type the code shown here.' : 'Finish signing in on the sign-in page.',
        [s.acceptsCode ? SIGNIN_FALLBACK : '', stillSignedIn(s)].filter(Boolean).join(' '));
      act('cancel_connect', 'Cancel', `Cancel signing in to ${name}`, 'quiet');
    } else if (attempted && restarting(it)) {
      const account = whoIs(it.switched.account);
      show('switching', 'Signed in. Restarting agents…', account ? `Now signed in as ${account}.` : '');
    } else if (attempted && failedSignIn(it)) {
      show('failed', 'Signing in did not finish. Nothing changed.',
        [who ? `Still signed in as ${who}.` : '', resets ? `The limit resets ${resets}.` : '', sentence(it.sign_in.reason)].filter(Boolean).join(' '));
      act(limit ? 'switch' : 'connect', 'Try again', `Try signing in to ${name} again`);
      useOther();
    } else if (limit) {
      show('limit', `${SHORT_NAMES[provider]} usage limit reached.${resets ? ` It resets ${resets}.` : ''}`,
        `${who ? `Signed in as ${who}. ` : ''}Every agent on ${name} is waiting.`);
      act('switch', `Switch ${SWITCH_WORD[provider]} account`, `Switch the ${name} account`);
      useOther();
    } else {
      show('signed_out', `${name} is signed out.`, who ? `The sign-in for ${who} is no longer accepted.` : 'The sign-in is no longer accepted.');
      act('connect', 'Sign in again', `Sign in to ${name} again`);
    }
    if (busy && busy !== 'submit_code') notice.actions = notice.actions.map(action => ({...action, disabled: true, busy: action.id === busy,
      label: action.id === busy ? BUSY[busy] || '…' : action.label}));
    return notice;
  }

  // The first-run screen: never rejects, and no failure holds the dashboard.
  async function preflight({timeout = FIRST_READ_MS, ...options} = {}) {
    try {
      let skipped = false;
      try { skipped = sessionStorage.getItem(LATER_KEY) === '1'; } catch (_) {}
      if (skipped) return null;
      let timer, first;
      const late = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('The check took too long.')), timeout); });
      try { first = await Promise.race([(options.read || defaultRead)(), late]); }
      finally { clearTimeout(timer); }
      if (!first || typeof first !== 'object') return null;
      return hasReady(first) ? first : await gateScreen(first, options);
    } catch (_) { return null; }
  }

  function gateScreen(first, options) {
    return new Promise(resolve => {
      let gate = null, panel = null, blocked = [], done = false, leaving = null;
      const finish = view => {
        if (done) return;
        done = true;
        clearTimeout(leaving);
        try { panel?.stop(); } catch (_) {}
        try { gate?.remove(); } catch (_) {}
        blocked.forEach(el => { el.inert = false; });
        resolve(view);
      };
      try {
        gate = document.createElement('div');
        gate.className = 'ac-gate';
        gate.innerHTML = `<section class="onboarding-card ac-gate-card" role="dialog" aria-modal="true" aria-labelledby="ac-gate-title" aria-describedby="ac-gate-lead">
          <h2 id="ac-gate-title">get your agents ready</h2>
          <p id="ac-gate-lead">Your agents work through Claude Code or Codex. Connect one of them below. You only do this once.</p>
          <div class="ac-gate-rows" data-ac-gate-rows></div>
          <p class="ac-gate-hint" id="ac-gate-hint" data-ac-gate-hint role="status"></p>
          <div class="ac-gate-actions"><button type="button" class="ac-later" data-ac-later>Set up later</button>
            <button type="button" class="btn-main" data-ac-continue aria-describedby="ac-gate-hint" disabled>Continue</button></div>
        </section>`;
        document.body.append(gate);
        blocked = [...document.body.children].filter(el => el !== gate && !el.inert && el.className !== 'setup-notices');
        blocked.forEach(el => { el.inert = true; });
        const next = gate.querySelector('[data-ac-continue]'), later = gate.querySelector('[data-ac-later]'), hint = gate.querySelector('[data-ac-gate-hint]');
        let last = first;
        const onChange = view => {
          last = view;
          const ok = hasReady(view), wasOk = !next.disabled;
          next.disabled = !ok; later.hidden = ok;
          hint.textContent = ok ? 'You are set. Opening your workspace…' : 'Continue unlocks when Claude Code or Codex says Ready.';
          if (ok && !wasOk) next.focus();
          // Ready: the screen says so and moves on by itself.
          if (!ok) { clearTimeout(leaving); leaving = null; }
          else leaving ||= setTimeout(() => finish(last), options.doneAfter ?? DONE_MS);
        };
        panel = mount(gate.querySelector('[data-ac-gate-rows]'), {...options, view: first, search: false, onChange});
        next.onclick = () => finish(last);
        later.onclick = () => {
          try { sessionStorage.setItem(LATER_KEY, '1'); } catch (_) {}
          finish(last);
        };
        (gate.querySelector('[data-ac-action]:not([disabled])') || later).focus();
      } catch (_) { finish(null); }
    });
  }

  return {rowState, rows, hasReady, needsPoll, controller, mount, preflight, accountNotice, resetsPhrase, signInState, signInHtml, signInShape, paintSignIn,
    signInEvent, captureCode, restoreCode, logoHtml, PROVIDERS, NAMES, SWITCHED_MS, POLL_MS, SLOW_MS, POLL_LIMIT, FIRST_READ_MS};
})();
if (typeof module !== 'undefined') module.exports = agentClients;
