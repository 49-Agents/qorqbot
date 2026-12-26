// Chat for agents Qorqbot runs itself: state wording, refusals, question cards, Stop and the account notice.
// session.managed follows docs/MANAGED-RUNTIME.md; a session without it reads as open. Server strings reach the page escaped.
const agentRuntime = (() => {
  const WORKING = new Set(['working', 'blocked']);
  const STARTING_REASONS = new Set(['binding_not_ready', 'capture_not_ready', 'registering']);
  const PROVIDERS = ['claude', 'codex'];
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const clip = (value, max) => {
    const text = String(value ?? '').replace(/\s+/g, ' ').trim();
    return text.length > max ? text.slice(0, max - 1) + '…' : text;
  };
  const string = value => typeof value === 'string' ? value : '';
  const record = value => value && typeof value === 'object';

  function accountProblemOf(raw) {
    if (!record(raw) || !['usage_limit', 'sign_in'].includes(raw.kind) || !PROVIDERS.includes(raw.provider)) return null;
    const short = value => string(value).trim() ? clip(value, 120) : null;
    const account = record(raw.account) ? {email: short(raw.account.email) || '', plan: short(raw.account.plan) || ''} : null;
    const id = raw.other_provider?.id;
    return {kind: raw.kind, provider: raw.provider, resetsAt: short(raw.resets_at), resetsText: short(raw.resets_text),
      account: account?.email ? account : null, other: PROVIDERS.includes(id) && id !== raw.provider ? {id, ready: raw.other_provider.ready === true} : null};
  }

  function managedOf(session) {
    if (!session) return null;
    const raw = record(session.managed) ? session.managed : {}, off = raw.off === true;
    return {
      open: !(off || raw.open === false || session.reason === 'session_closed'), off, phase: string(raw.phase), activity: string(raw.activity),
      turnStartedAt: raw.turn_started_at ?? null, canStop: raw.can_stop === true,
      pending: (Array.isArray(raw.pending) ? raw.pending : []).filter(item => typeof item?.request_id === 'string' && item.request_id && item.kind === 'question'),
      closedText: clip(string(raw.closed_text), 240), accountProblem: accountProblemOf(raw.account_problem),
      turnError: raw.last_turn_status === 'error' ? clip(string(raw.turn_error), 300) : '',
    };
  }
  const working = (session, managed = managedOf(session)) => !!managed && managed.open && (managed.phase ? WORKING.has(managed.phase) : session.working === true);
  const closed = session => managedOf(session)?.open === false;
  const canOpen = session => closed(session) && session.can_send === true && !session.binding;

  // context.history: the conversation has messages; context.opening: a message that starts the session is on its way.
  function summary(session, label, viewing = true, context = {}) {
    const managed = managedOf(session);
    if (!managed) return null;
    const as = (key, line = '') => ({key, line});
    const starting = () => as('starting', `Starting ${label}…`);
    const {state, reason, compaction} = session;
    if (!managed.open) {
      if (context.opening) return starting();
      if (managed.off) return as('off', `${label} is off. It stays off until you send a message.`);
      return as('closed', managed.closedText || (context.history ? `${label} is asleep. It wakes when there is something to do.` : ''));
    }
    if (state !== 'live') {
      if (reason === 'registering') return starting();
      return as('offline', session.can_send ? `${label} isn’t running. Sending a message starts it.` : `${label} isn’t available right now.`);
    }
    if (reason === 'capture_disabled' && compaction == null) return as('disabled');
    if (reason === 'binding_not_ready' || reason === 'capture_not_ready' || managed.phase === 'starting' || (session.can_send && !viewing)) return starting();
    if (compaction != null) return as('compacting', `Shortening ${label}’s conversation…`);
    if (working(session, managed)) return as('working');
    // an account problem has its own notice in createBar
    if (managed.turnError && !managed.accountProblem) return as('error', `${label} couldn’t answer: ${managed.turnError}`);
    return as('live');
  }
  const startHint = (session, label) => managedOf(session)?.off ? `Send a message to turn ${label} on` : `Send a message to start ${label}`;
  const emptyText = (session, label) => managedOf(session)?.off ? `${label} is off. Send a message to turn it on.` : `${startHint(session, label)}. Its conversation will appear here.`;
  function placeholder(session, label, history) {
    const managed = managedOf(session);
    const what = !managed || managed.open ? '' : managed.off ? ' to turn it on' : history ? '' : ' to start it';
    return `Message ${label}${what}…`;
  }

  // ctx.finished: the chat is over; ctx.paired: a side conversation has the pane; ctx.opening: a starting message is on its way.
  function unavailableText(session, label, ctx = {}) {
    if (ctx.finished) return 'This chat is no longer available.';
    if (ctx.paired) return `Close the side conversation to message ${label}.`;
    if (!session) return 'Loading the conversation…';
    if (session.reason === 'capture_disabled') return 'Chat is unavailable.';
    const managed = managedOf(session);
    if (ctx.opening || (managed.open && (managed.phase === 'starting' || STARTING_REASONS.has(session.reason)))) return `Starting ${label}…`;
    if (session.can_send) return `Connecting to ${label}…`;
    return managed.open ? `${label} isn’t available right now.` : managed.closedText || `${label} can’t be started right now.`;
  }

  function activity(session) {
    const managed = managedOf(session);
    if (!managed?.open || !WORKING.has(managed.phase)) return {text: '', stop: false};
    return {text: managed.pending.length ? 'Waiting for your answer' : clip(managed.activity, 160) || 'Working', stop: managed.canStop};
  }

  const REFUSALS = {
    session_closed: 'Not running. Send the message again to start it.',
    terminal_changed: 'Not delivered. The session changed. Try again.',
    managed_command: 'This command isn’t available when Qorqbot runs the agent.',
    driver_unavailable: 'Couldn’t start. Check in Settings that Claude Code or Codex is connected, then send again.',
    cli_unavailable: 'This agent’s client (Claude Code or Codex) isn’t installed yet. Download it under Settings > Agents, then send again.',
    cli_not_signed_in: 'This agent’s client (Claude Code or Codex) isn’t signed in yet. Sign in under Settings > Agents, then send again.',
    resume_failed: 'Couldn’t continue the earlier conversation, so nothing was started.',
    resume_unavailable: 'The earlier conversation can’t be continued because its file is missing.',
    open_timeout: 'Still starting. Try again in a moment.',
    open_busy: 'Several sessions are starting right now. Try again in a moment.',
    session_opening: 'A session is being opened. Try again in a moment.',
    host_unverified: 'Couldn’t check the session. Try again in a moment.',
    binding_not_ready: 'Connecting. Try again in a moment.',
  };
  function refusalText(code, serverMessage = '') {
    // for these the server's own sentence names the agent and the fix; the table is the fallback
    const own = string(serverMessage).trim();
    if ((code === 'cli_unavailable' || code === 'cli_not_signed_in') && own && own.length <= 400) return own;
    return REFUSALS[code] || null;
  }
  // retried with the very same request and key
  const RETRYABLE = new Set(['open_timeout', 'open_busy', 'session_opening', 'host_unverified', 'binding_not_ready']);
  const isRetryable = code => RETRYABLE.has(code);
  const newConversationOffer = code => code === 'resume_unavailable' || code === 'resume_failed'
    ? {text: `${REFUSALS[code]} Nothing was sent.`, label: 'Start a new conversation'} : null;

  const questionList = questions => (Array.isArray(questions) ? questions : []).map(item => {
    if (typeof item === 'string') return {question: item, header: '', options: [], multi: false};
    const options = (Array.isArray(item?.options) ? item.options : []).map(option => typeof option === 'string' ? {label: option, description: ''}
      : {label: String(option?.label ?? ''), description: String(option?.description ?? '')}).filter(option => option.label);
    return {question: String(item?.question ?? ''), header: String(item?.header ?? ''), options, multi: item?.multiSelect === true || item?.multi_select === true};
  }).filter(item => item.question);

  function cardHtml(card, label, index = 0) {
    const name = escapeHtml(label);
    const body = questionList(card.questions).map(({question, header, options, multi}, q) => {
      const choices = options.map(option => {
        const value = escapeHtml(option.label), note = option.description ? `<small>${escapeHtml(clip(option.description, 200))}</small>` : '';
        return `<label class="mchat-option"><input type="${multi ? 'checkbox' : 'radio'}" name="mchat-${index}-${q}" data-q="${q}" value="${value}"><span>${value}${note}</span></label>`;
      }).join('');
      const other = options.length ? ['Another answer', 'Something else…'] : ['Your answer', 'Your answer…'];
      const tag = header ? `<span class="mchat-question-tag">${escapeHtml(clip(header, 40))}</span> ` : '';
      return [`<fieldset class="mchat-question"><legend>${tag}${escapeHtml(question)}</legend>`, `  ${choices}`,
        `  <input type="text" class="mchat-other" data-q-other="${q}" maxlength="2000" autocomplete="off" aria-label="${other[0]}" placeholder="${other[1]}">`,
        '</fieldset>'].join('\n      ');
    }).join('');
    return [`<section class="mchat-card" role="group" data-request-id="${escapeHtml(card.request_id)}" data-kind="question" aria-label="Question from ${name}">`,
      `  <p class="mchat-card-title">${name} has a question</p>`, `  <div class="mchat-card-body">${body}</div>`,
      '  <p class="mchat-card-error" role="alert" hidden></p>',
      '  <div class="mchat-card-actions"><button type="button" class="btn-main btn-sm" data-answer="submit">Send answer</button></div>',
      '</section>'].join('\n    ');
  }

  // {answers: {question: answer}} once every question has one, else null. Several choices join with ", "; typed text replaces a single choice.
  function questionDecision(card, element) {
    const answers = {};
    for (const [q, {question, multi}] of questionList(card.questions).entries()) {
      const chosen = [...element.querySelectorAll('[data-q]')].filter(input => input.dataset.q === String(q) && input.checked).map(input => input.value);
      const typed = element.querySelector(`[data-q-other="${q}"]`)?.value?.trim();
      const parts = multi ? [...chosen, ...(typed ? [typed] : [])] : typed ? [typed] : chosen.slice(0, 1);
      if (!parts.length) return null;
      answers[question] = parts.join(', ');
    }
    return Object.keys(answers).length ? {answers} : null;
  }

  // send(path, body) posts to the agent's chat route, returning data or throwing; binding() is the live session's binding id.
  // stopHere false: Stop sits elsewhere and calls stop(). clients is js/agent-clients.js; without it there is no account notice.
  function createBar({label, send, binding, onChange, onError, now = Date.now, doc = globalThis.document, stopHere = true, clients = null, clientsOptions = {}, useOther = null}) {
    const el = doc.createElement('div');
    el.className = 'mchat';
    el.hidden = true;
    el.innerHTML = `<div class="mchat-notice" role="alert" hidden><span class="mchat-notice-text"></span><button type="button" class="btn-main btn-sm mchat-notice-action"></button></div>
      <div class="mchat-notice mchat-account" role="alert" hidden></div>
      <div class="mchat-cards" role="group" aria-label="Waiting for you"></div>
      <div class="mchat-activity" role="status" aria-live="polite" hidden><span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="mchat-activity-text"></span><button type="button" class="btn-line btn-sm mchat-stop" hidden>Stop</button></div>`;
    const [notice, noticeText, noticeAction, accountBox, cardsHost, line, lineText, stop] = ['.mchat-notice', '.mchat-notice-text', '.mchat-notice-action',
      '.mchat-account', '.mchat-cards', '.mchat-activity', '.mchat-activity-text', '.mchat-stop'].map(selector => el.querySelector(selector));
    const cards = new Map(); // request id -> {node, data, sentAt, inflight}
    let choose = null, stopping = false, last = null, serial = 0, disposed = false;
    const lock = (node, on) => {
      for (const tag of ['button', 'input']) for (const item of node.querySelectorAll(tag)) item.disabled = on;
      node.querySelector('[data-answer]')?.setAttribute('title', on ? 'Sending your answer…' : 'Send your answer');
    };
    // the activity line may be moved elsewhere, and then takes no room here
    const resize = () => { el.hidden = !(cards.size || (!line.hidden && line.parentNode === el) || !notice.hidden || !accountBox.hidden); };
    const offer = (what, onChoose) => {
      noticeText.textContent = what.text;
      noticeAction.textContent = what.label;
      choose = onChoose;
      notice.hidden = el.hidden = false;
    };
    const clearOffer = () => {
      choose = null;
      notice.hidden = true;
      noticeText.textContent = '';
      resize();
    };
    const fail = (node, text) => {
      const box = node.querySelector('.mchat-card-error');
      box.textContent = text;
      box.hidden = !text;
    };

    // the products' sign-in state is read only while the account notice is up
    let problem = null, ctl = null, attempted = false, busy = '', error = '', shape = '', buttons = '';
    const dropAccount = () => {
      ctl?.stop();
      ctl = problem = null;
      attempted = false;
      busy = error = shape = '';
      accountBox.hidden = true;
      accountBox.innerHTML = '';
    };
    function paintAccount() {
      if (!problem || disposed) return;
      const {provider} = problem, view = ctl?.state.view;
      const info = clients.accountNotice(problem, view && view[provider], {agent: label, attempted, busy: ctl?.state.pending[provider] || busy, now: now(),
        error: error || ctl?.state.errors[provider] || ''});
      const next = JSON.stringify([info.key, info.text, info.small, info.error, info.actions, info.signin && clients.signInShape(info.signin)]);
      if (next !== shape) {
        const code = clients.captureCode(accountBox), hadFocus = accountBox.contains(doc.activeElement) && doc.activeElement.closest?.('button');
        shape = next;
        accountBox.dataset.state = info.key;
        buttons = info.actions.map(a => `<button type="button" class="${a.kind === 'quiet' ? 'btn-line' : 'btn-main'} btn-sm" data-account-action="${escapeHtml(a.id)}" data-provider="${escapeHtml(provider)}"${a.disabled ? ' disabled aria-busy="true"' : ''} aria-label="${escapeHtml(a.busy ? a.label : a.aria)}">${escapeHtml(a.label)}</button>`).join('');
        const small = info.small ? `<small>${escapeHtml(info.small)}</small>` : '';
        const wrong = info.error ? `<small class="mchat-notice-error" role="alert">${escapeHtml(info.error)}</small>` : '';
        // while a sign-in waits, the buttons belong to the sign-in step
        accountBox.innerHTML = `<span class="mchat-notice-text">${escapeHtml(info.text)}${small}${wrong}</span>
          <div class="mchat-notice-actions">${info.signin ? '' : buttons}</div>
          ${info.signin ? `<div class="ac-code" data-ac-signin data-provider="${escapeHtml(provider)}"></div>` : ''}`;
        const slot = accountBox.querySelector('[data-ac-signin]');
        if (slot) {
          clients.paintSignIn(slot, info.signin, buttons);
          clients.restoreCode(accountBox, code);
        }
        // focus passes from a replaced button to the next usable one
        if (hadFocus && !accountBox.contains(doc.activeElement)) accountBox.querySelector('button:not([disabled])')?.focus?.({preventScroll: true});
      } else if (info.signin) clients.paintSignIn(accountBox.querySelector('[data-ac-signin]'), info.signin, buttons);
      accountBox.hidden = el.hidden = false;
    }
    function syncAccount(found) {
      if (!found || !clients) {
        if (problem || ctl) dropAccount();
        return;
      }
      // the other product, or a limit turning into a sign-in, starts afresh
      if (problem && (problem.provider !== found.provider || problem.kind !== found.kind)) dropAccount();
      problem = found;
      if (!ctl) {
        ctl = clients.controller({...clientsOptions, onChange: paintAccount, live: () => !!problem && !disposed});
        void ctl.refresh({quiet: true});
      }
      paintAccount();
    }
    async function accountAction(id, provider) {
      if (!ctl || busy) return;
      error = '';
      if (id === 'use_other') {
        const other = problem?.other;
        if (!other || typeof useOther !== 'function') return;
        busy = id;
        paintAccount();
        try { await useOther(other.id); }
        catch (failure) { error = failure?.message || `Couldn’t switch ${label}. Try again.`; }
        finally {
          busy = '';
          if (!disposed) { paintAccount(); onChange(); }
        }
        return;
      }
      if (id !== 'cancel_connect') attempted = true;
      await ctl.run(provider, id);
      if (!disposed) onChange();
    }

    // note: {text, title} shown after the step while working, but not while a question waits
    function update(session, {note = null} = {}) {
      last = session;
      const managed = managedOf(session);
      const wanted = managed?.open ? managed.pending : [];
      for (const [id, card] of cards) if (!wanted.some(item => item.request_id === id)) {
        card.node.remove();
        cards.delete(id);
      }
      syncAccount(managed?.accountProblem);
      if (!managed) {
        stopping = false;
        clearOffer();
        el.hidden = true;
        return;
      }
      if (managed.open) clearOffer();
      const step = activity(session);
      const said = step.text && note?.text && !managed.pending.length ? note : null;
      line.hidden = !step.text;
      lineText.textContent = said ? `${step.text} · ${said.text}` : step.text;
      lineText.title = said ? said.title || said.text : '';
      stop.hidden = !step.stop || !stopHere;
      stop.disabled = stopping;
      stop.title = stopping ? 'Stopping…' : `Stop what ${label} is doing`;
      for (const item of wanted) {
        const known = cards.get(item.request_id);
        if (known) {
          // still listed after 8 s: the answer was not taken
          if (!known.inflight && known.sentAt && now() - known.sentAt > 8000) {
            known.sentAt = 0;
            lock(known.node, false);
          }
          continue;
        }
        const holder = doc.createElement('div');
        holder.innerHTML = cardHtml(item, label, serial++);
        const node = holder.firstElementChild;
        cards.set(item.request_id, {node, data: item, sentAt: 0, inflight: false});
        cardsHost.append(node);
      }
      cardsHost.hidden = cards.size === 0;
      resize();
    }
    async function interrupt() {
      if (!binding()) return void onError('Couldn’t stop. Try again in a moment.');
      if (stopping) return;
      stopping = stop.disabled = true;
      stop.title = 'Stopping…';
      try { await send('/interrupt', {expected_binding: binding()}); }
      catch { onError('Couldn’t stop. Try again.'); }
      finally {
        stopping = false;
        if (!disposed) {
          stop.disabled = false;
          stop.title = `Stop what ${label} is doing`;
          onChange();
        }
      }
    }
    async function answer(node) {
      const id = node?.dataset.requestId, card = cards.get(id);
      if (!card || card.inflight) return;
      const decision = questionDecision(card.data, card.node);
      if (!decision) return fail(card.node, 'Choose or type an answer for each question.');
      if (!binding()) return fail(card.node, 'Not connected. Try again in a moment.');
      fail(card.node, '');
      card.inflight = true;
      lock(card.node, true);
      try {
        await send('/answer', {expected_binding: binding(), request_id: id, decision});
        card.sentAt = now();
      } catch (failure) {
        card.sentAt = 0;
        lock(card.node, false);
        fail(card.node, ['not_found', 'terminal_changed', 'stale_request'].includes(failure?.code) ? 'This is no longer waiting for an answer.' : 'Couldn’t send your answer. Try again.');
      } finally {
        card.inflight = false;
        if (!disposed) onChange();
      }
    }
    const signIn = event => clients?.signInEvent(event, (provider, code) => { attempted = true; void ctl?.run(provider, 'submit_code', {code}); });
    el.addEventListener('click', event => {
      const hit = selector => event.target.closest(selector);
      if (hit('.mchat-stop')) return void interrupt();
      if (signIn(event)) return;
      const account = hit('[data-account-action]');
      if (account) {
        if (!account.disabled) void accountAction(account.dataset.accountAction, account.dataset.provider);
      } else if (hit('.mchat-notice-action')) {
        const run = choose;
        clearOffer();
        run?.();
      } else if (hit('[data-answer]')) void answer(hit('[data-answer]').closest('[data-request-id]'));
    });
    // moved outside the block, the line takes its own Stop press
    line.addEventListener('click', event => {
      if (line.parentNode === el || !event.target.closest('.mchat-stop')) return;
      event.stopPropagation?.();
      void interrupt();
    });
    el.addEventListener('keydown', event => {
      signIn(event);
      if (event.key !== 'Enter' || event.isComposing || !event.target.matches?.('[data-q-other]')) return;
      event.preventDefault();
      void answer(event.target.closest('[data-request-id]'));
    });
    return {
      el, line, update, offer, clearOffer,
      stop: () => interrupt(),
      get stopping() { return stopping; },
      dispose() {
        disposed = true;
        dropAccount();
        el.remove();
        line.remove();
        cards.clear();
      },
      get session() { return last; },
    };
  }

  return {managedOf, closed, canOpen, working, summary, startHint, emptyText, placeholder, unavailableText, activity, refusalText, isRetryable, newConversationOffer,
    questionList, cardHtml, questionDecision, createBar, escapeHtml};
})();
if (typeof module !== 'undefined') module.exports = agentRuntime;
