// Settings > Saved sign-ins: websites the agents may sign in to with a username and password the owner saves here.
// Server (qorqut/saved_sign_ins.py): GET /root/sign-ins -> {sign_ins: [{id, site, username, created_at, updated_at}], unreadable};
// POST /root/sign-ins {id?, site, username, password?} -> {sign_in}; DELETE /root/sign-ins/<id> -> {deleted}.
// No reply ever carries a password, and this page never shows one it did not just type: the password field is empty when an
// entry is edited, and left empty it keeps the saved password.
// `siteOf`, `check` and `listHtml` are pure (tested with node --test); `mount` draws the section into a container.
const savedSignIns = (() => {
  const ROUTE = '/root/sign-ins';
  const INTRO = 'Agents sign in to these websites for you, so they do not have to ask. An agent fills the saved username and password into the site’s own https sign-in page, or a page of one of its subdomains, and never receives the password.';
  const STORED = 'Passwords are stored on this computer in a file only your user account can read, and never sent to Qorqbot’s servers. Agents never receive a password: Qorqbot types it into the page itself and hides it in the text agents read back, which keeps it out of their replies and transcripts. This is not a hard wall: an agent that set out to get it could still see it, for example in a screenshot of the field or, for agents with full computer access such as Codex in Full Access mode, by opening the file. Claude Code agents are blocked from opening it in the usual ways.';
  const GOOGLE_HINT = 'For Gmail or any Google account, save google.com.';
  // Sites whose sign-in page is on another host, so a sign-in saved for them would never be filled. Said, never rewritten.
  const SIGN_IN_ELSEWHERE = {
    'gmail.com': ['Gmail', 'accounts.google.com', 'google.com'], 'googlemail.com': ['Gmail', 'accounts.google.com', 'google.com'],
    'mail.google.com': ['Gmail', 'accounts.google.com', 'google.com'], 'youtube.com': ['YouTube', 'accounts.google.com', 'google.com'],
  };
  const EMPTY = 'No sign-ins saved yet.';
  const KEEP = 'Leave empty to keep the saved password';
  const LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

  // The site as the server saves it: the host of a pasted address, lowercase, without www. Returns '' when it is not a host.
  function siteOf(value) {
    let text = String(value ?? '').trim();
    if (!text || text.length > 300) return '';
    if (!text.includes('://')) text = 'https://' + text;
    let host;
    try {
      const url = new URL(text);
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return '';
      host = url.hostname.toLowerCase().replace(/\.$/, '');
    } catch (_) { return ''; }
    host = host.replace(/^www\./, '');
    const labels = host.split('.');
    return labels.length > 1 && labels.every(label => LABEL.test(label)) ? host : '';
  }

  // What to tell the owner about the site typed: null, or {message, suggest} when its sign-in page is on another host.
  function siteAdvice(value) {
    const site = siteOf(value), known = SIGN_IN_ELSEWHERE[site];
    if (!known) return null;
    const [name, page, suggest] = known;
    return {suggest, message: `${name} signs in on Google’s page, ${page}, so a sign-in saved for ${site} would never be filled there. Save ${suggest} instead.`};
  }

  const oneLine = value => !/[\u0000-\u001f\u007f]/.test(value);
  // What is wrong with the form, as {field: message}; empty when it can be sent. `editing` allows an empty password.
  function check({site, username, password}, editing = false) {
    const errors = {};
    if (!siteOf(site)) errors.site = 'Enter a website address, such as google.com.';
    const name = String(username ?? '').trim();
    if (!name || name.length > 320 || !oneLine(name)) errors.username = 'Enter the username or email address.';
    const secret = String(password ?? '');
    if ((!editing && !secret) || secret.length > 1024 || !oneLine(secret)) errors.password = 'Enter the password, on one line.';
    return errors;
  }

  const rowHtml = (item, confirming) => `<div class="st-row ssi-row" data-ssi-row="${esc(item.id)}" data-search="${esc(('saved sign-in password login ' + item.site + ' ' + item.username).toLowerCase())}">
    <div class="st-row-text"><div class="st-label">${esc(item.site)}</div><div class="st-help">${esc(item.username)}</div><div class="st-help ssi-scope">Fills on ${esc(item.site)} and its subdomains</div></div>
    <div class="st-control">${confirming === item.id
      ? `<span class="st-help">Delete this sign-in?</span><button type="button" class="quiet danger" data-ssi-action="confirm-delete" data-ssi-id="${esc(item.id)}">Delete</button><button type="button" class="quiet" data-ssi-action="cancel-delete">Keep</button>`
      : `<button type="button" class="quiet" data-ssi-action="edit" data-ssi-id="${esc(item.id)}">Edit</button><button type="button" class="quiet" data-ssi-action="delete" data-ssi-id="${esc(item.id)}">Delete</button>`}</div></div>`;

  function listHtml(view, confirming = null) {
    const items = (view && Array.isArray(view.sign_ins)) ? view.sign_ins : [];
    const unreadable = view && view.unreadable > 0
      ? `<p class="st-help ssi-error">${view.unreadable === 1 ? 'One saved sign-in could not be read and is not used.' : `${view.unreadable} saved sign-ins could not be read and are not used.`}</p>` : '';
    return (items.length ? `<div class="st-rows">${items.map(item => rowHtml(item, confirming)).join('')}</div>` : `<p class="st-help" data-ssi-empty>${EMPTY}</p>`) + unreadable;
  }

  const formHtml = item => `<form class="ssi-form" data-ssi-form autocomplete="off" novalidate>
    <label class="ssi-field"><span class="st-label">Website</span><input class="inp" name="site" placeholder="google.com" spellcheck="false" autocapitalize="off" value="${esc(item ? item.site : '')}"><span class="st-help">${GOOGLE_HINT}</span><span class="st-help ssi-advice" data-ssi-advice role="status"></span><span class="ssi-hint st-help" data-ssi-error="site"></span></label>
    <label class="ssi-field"><span class="st-label">Username or email</span><input class="inp" name="username" spellcheck="false" autocapitalize="off" autocomplete="off" value="${esc(item ? item.username : '')}"><span class="ssi-hint st-help" data-ssi-error="username"></span></label>
    <label class="ssi-field"><span class="st-label">Password</span><span class="ssi-secret"><input class="inp" name="password" type="password" autocomplete="new-password" spellcheck="false" placeholder="${item ? esc(KEEP) : ''}"><button type="button" class="quiet" data-ssi-action="toggle" aria-pressed="false">Show</button></span><span class="ssi-hint st-help" data-ssi-error="password"></span></label>
    <div class="ssi-buttons"><button type="submit" class="ef-btn ef-save" data-ssi-action="save">${item ? 'Save changes' : 'Save sign-in'}</button><button type="button" class="quiet" data-ssi-action="cancel">Cancel</button></div>
    <p class="st-help ssi-error" data-ssi-note role="status"></p></form>`;

  const defaults = {
    read: async () => coreData(await api(ROUTE)),
    save: async body => {
      const result = await post(ROUTE, body);
      try { return coreData(result); }
      catch (error) { error.fieldErrors = (result && result.coreError && result.coreError.field_errors) || {}; throw error; }
    },
    remove: async id => coreData(await api(ROUTE + '/' + encodeURIComponent(id), {method: 'DELETE'})),
  };

  // Draws the section into `container`. Options (all optional): read, save, remove, toast, onChange.
  function mount(container, options = {}) {
    const {read, save, remove} = {...defaults, ...options};
    let view = null, failed = false, editing = null, confirming = null, busy = false;
    container.innerHTML = `<p class="st-help">${INTRO}</p><p class="st-help">${STORED}</p>
      <div data-ssi-list><p class="st-help">Loading…</p></div>
      <div data-ssi-editor></div>
      <button type="button" class="cx-link envadd" data-ssi-action="add">+ Add a sign-in</button>`;
    const list = container.querySelector('[data-ssi-list]'), editor = container.querySelector('[data-ssi-editor]');
    const addButton = container.querySelector('[data-ssi-action="add"]');
    function paint() {
      list.innerHTML = failed ? '<p class="st-help ssi-error">Could not read the saved sign-ins. <button type="button" class="quiet" data-ssi-action="retry">Try again</button></p>'
        : view ? listHtml(view, confirming) : '<p class="st-help">Loading…</p>';
      addButton.hidden = editing !== null;
      options.onChange?.();
    }
    function openEditor(item) {
      editing = item ? item.id : '';
      confirming = null;
      editor.innerHTML = formHtml(item);
      paint();
      advise();
      editor.querySelector(item ? 'input[name="password"]' : 'input[name="site"]')?.focus();
    }
    function closeEditor() { editing = null; editor.innerHTML = ''; paint(); }
    async function refresh() {
      try { view = await read(); failed = false; } catch (_) { failed = true; }
      if (container.isConnected) paint();
    }
    async function submit() {
      const form = editor.querySelector('[data-ssi-form]');
      if (!form || busy) return;
      const values = {site: form.site.value, username: form.username.value, password: form.password.value};
      const errors = check(values, !!editing);
      form.querySelectorAll('[data-ssi-error]').forEach(slot => { slot.textContent = errors[slot.dataset.ssiError] || ''; });
      if (Object.keys(errors).length) return;
      const body = {site: values.site, username: values.username};
      if (editing) body.id = editing;
      if (values.password) body.password = values.password;
      const adding = editing === '';
      busy = true;
      form.querySelector('[data-ssi-action="save"]').disabled = true;
      try {
        await save(body);
        form.password.value = '';
        closeEditor();
        options.toast?.(adding ? 'Sign-in saved.' : 'Sign-in changed.');
        await refresh();
      } catch (error) {
        const fields = (error && error.fieldErrors) || {};
        form.querySelectorAll('[data-ssi-error]').forEach(slot => { slot.textContent = fields[slot.dataset.ssiError] || ''; });
        form.querySelector('[data-ssi-note]').textContent = Object.keys(fields).length ? '' : (error && error.message) || 'Could not save the sign-in.';
        form.querySelector('[data-ssi-action="save"]').disabled = false;
      }
      busy = false;
    }
    container.addEventListener('submit', event => { event.preventDefault(); void submit(); });
    // Advice on the site as it is typed: shown beside the field with a button, and the field is changed only by that button.
    function advise() {
      const form = editor.querySelector('[data-ssi-form]'), slot = form && form.querySelector('[data-ssi-advice]');
      if (!slot) return;
      const advice = siteAdvice(form.site.value);
      slot.innerHTML = advice ? `${esc(advice.message)} <button type="button" class="quiet" data-ssi-action="use-site" data-ssi-site="${esc(advice.suggest)}">Use ${esc(advice.suggest)}</button>` : '';
    }
    container.addEventListener('input', event => { if (event.target.name === 'site') advise(); });
    container.addEventListener('click', async event => {
      const button = event.target.closest('[data-ssi-action]');
      if (!button) return;
      const action = button.dataset.ssiAction, id = button.dataset.ssiId;
      const item = view && view.sign_ins && view.sign_ins.find(entry => entry.id === id);
      if (action === 'use-site') {
        const form = editor.querySelector('[data-ssi-form]');
        if (form) { form.site.value = button.dataset.ssiSite; advise(); form.site.focus(); }
      } else if (action === 'add') openEditor(null);
      else if (action === 'edit' && item) openEditor(item);
      else if (action === 'cancel') closeEditor();
      else if (action === 'retry') { failed = false; view = null; paint(); await refresh(); }
      else if (action === 'toggle') {
        const input = button.parentElement.querySelector('input');
        const show = input.type === 'password';
        input.type = show ? 'text' : 'password';
        button.textContent = show ? 'Hide' : 'Show';
        button.setAttribute('aria-pressed', String(show));
      } else if (action === 'delete' && item) { confirming = item.id; paint(); }
      else if (action === 'cancel-delete') { confirming = null; paint(); }
      else if (action === 'confirm-delete' && item && !busy) {
        busy = true; button.disabled = true;
        try { await remove(item.id); confirming = null; options.toast?.(`Sign-in for ${item.site} deleted.`); }
        catch (error) { options.toast?.((error && error.message) || 'Could not delete the sign-in.'); }
        busy = false;
        await refresh();
      }
    });
    void refresh();
    return {refresh};
  }

  return {siteOf, siteAdvice, check, listHtml, mount, INTRO, STORED, GOOGLE_HINT};
})();
if (typeof module !== 'undefined') module.exports = savedSignIns;
