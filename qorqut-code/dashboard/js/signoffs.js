// Tests cut pieces of this file out as text between functions and comment markers and run them alone:
// keep the order, and keep each piece free of names it did not use before.
function sgChangedAt(s) {
  const times = [s.updated_at, s.decision?.at, s.created_at].map(Date.parse).filter(Number.isFinite);
  return times.length ? new Date(Math.max(...times)).toISOString() : null;
}
function sgChangedAge(value, now = Date.now()) {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return '';
  const minutes = Math.max(0, Math.floor((now - time) / 60000));
  if (minutes < 1) return 'Just now';
  if (minutes < 60) return `${minutes} min ago`;
  return minutes < 1440 ? `${Math.floor(minutes / 60)} hr ago` : `${Math.floor(minutes / 1440)} d ago`;
}
function sgAttentionTags(item) {
  return ['urgent', 'blocking'].filter(key => item.state === 'pending' && item.attention?.[key])
    .map(key => `<span class="sg-priority-tag">${key === 'urgent' ? 'Urgent' : 'Blocking'}</span>`).join('');
}
function sgPlatformComplete(s) {
  const submission = s.platform?.available === false ? null : s.platform?.submission;
  const p = submission?.payload;
  if (!p || typeof p !== 'object' || Array.isArray(p) || submission.tool !== 'email.send') return false;
  return Array.isArray(p.to) && p.to.length > 0 && typeof p.subject === 'string' && typeof p.body === 'string';
}
function sgPlatformStatus(s) {
  if (s.state === 'pending' && s.execution_state === 'awaiting_approval') return '';
  const labels = {awaiting_approval: 'Awaiting approval', queued: 'Queued', not_started: 'Preparing execution',
    dispatched: 'Awaiting delivery result', completed: 'Completed', canceled: 'Canceled', failed: 'Failed',
    reconciliation_required: 'Not confirmed'};
  const decided = {approved: 'Approved', rejected: 'Rejected'}[s.decision_state] || 'Pending';
  return `${decided} · ${labels[s.execution_state] || 'Not started'}`;
}
// Account email keeps the approval state; `outcome.kind`, never the operation name, marks the send result.
const sgEmailStages = {awaiting_approval: 'Awaiting approval', approved: 'Approved', queued: 'Approved · Queued',
  running: 'Approved · Sending', reconciling: 'Approved · Checking send', submitted: 'Approved',
  failed: 'Approved · Send failed', unconfirmed: 'Approved · Send unconfirmed', cancelled: 'Approved · Cancelled'};
function sgOutcomeText(value, max = 120) { return typeof value === 'string' ? value.slice(0, max) : ''; }
function sgEmailStatus(s) {
  const outcome = s?.outcome;
  if (outcome?.kind !== 'account_email' || !['approved', 'applied'].includes(s.state)) return null;
  if (Object.hasOwn(sgEmailStages, outcome.stage)) return sgEmailStages[outcome.stage];
  const label = sgOutcomeText(outcome.label);
  return outcome.stage === 'applied' ? `Approved · ${label || 'Applied'}` : label || 'Status unavailable';
}
function sgEmailOutcomeHtml(s) {
  const status = sgEmailStatus(s);
  if (status == null || s.outcome.stage === 'submitted') return '';
  const {stage, error, diagnostics} = s.outcome, label = sgOutcomeText(s.outcome.label);
  const d = diagnostics && typeof diagnostics === 'object' ? diagnostics : {};
  const note = stage === 'reconciling' ? 'The send result is being checked. It is not confirmed yet.'
    : stage === 'unconfirmed' ? 'The send result could not be confirmed. The message may or may not have been sent.' : '';
  const codes = [
    error && typeof error === 'object' && error.code && `Error: ${sgOutcomeText(error.code, 80)}${error.retryable === true ? ' (retryable)' : ''}`,
    d.engine_error && `Engine: ${sgOutcomeText(d.engine_error, 80)}`,
    Number.isInteger(d.provider_status) && d.provider_status >= 100 && d.provider_status <= 599 && `Provider status: ${d.provider_status}`,
    d.provider_error_type && `Provider error: ${sgOutcomeText(d.provider_error_type, 80)}`,
  ].filter(Boolean);
  const extra = label && label !== status ? ` · <span class="sg-outcome-label">${esc(label)}</span>` : '';
  return `<div class="sg-outcome" data-stage="${esc(sgOutcomeText(stage, 40))}"><p class="sg-notice" role="status"><strong>${esc(status)}</strong>${extra}</p>`
    + (note ? `<p class="sg-notice sg-outcome-note">${esc(note)}</p>` : '')
    + (codes.length ? `<p class="sg-notice sg-outcome-codes">${codes.map(esc).join(' · ')}</p>` : '') + '</div>';
}
const sgSendTime = at => sjDateTime(at, {weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short'});
function sgSendTimeHtml(s) {
  const at = s.preview?.not_before;
  if (!at) return '';
  const on = time => esc(sgSendTime(time));
  const line = s.execution_state === 'canceled' ? `Cancelled: ${esc(s.execution?.error?.message || 'it was not sent')}`
    : s.execution_state === 'completed' ? `Sent. It was planned for ${on(at)}`
    : s.held_until ? `Approved, goes out ${on(s.held_until)}`
    : s.state !== 'pending' ? `Not before ${on(at)}`
    : Date.parse(at) > Date.now() ? `Goes out ${on(at)}, also if you approve it earlier`
    : `Was to go out ${on(at)}; now it goes out as soon as you approve it`;
  return `<p class="sg-notice sg-send-time">${line}</p>`;
}
function sgItemStatus(s, labels) {
  if (s.held_until) return `Approved · Goes out ${sgSendTime(s.held_until)}`;
  if (s.state === 'answered') {
    const picked = s.decision?.selected_choices?.[0];
    if (s.decision?.talk_first) return 'Talk first';
    // a draft answered before it had Approve and Reject was only returned
    if (s.input?.kind === 'draft_review') return {approve: 'Approved', reject: 'Rejected'}[s.decision?.draft_answer] || 'Draft returned';
    if (sgIsAcknowledge(s)) return 'Acknowledged';
    if (sgIsBrowserAction(s)) return picked === 'done' ? 'Done' : picked === 'not_done' ? 'Could not do it' : labels[s.state];
    if (sgIsApproveReject(s) && (picked === 'approve' || picked === 'reject')) return picked === 'approve' ? 'Approved' : 'Rejected';
  }
  if (s.category === 'platform_action') return sgPlatformStatus(s);
  const email = sgEmailStatus(s);
  if (email) return email;
  if (s.operation_name === 'expert_message_send') {
    if (s.state === 'approved') return 'Approved · Awaiting delivery';
    if (s.state === 'applied' && (sgFrozenFields(s.preview, 'expert_message')?.has('session_id') || s.apply_result?.data?.session_id)) return 'Approved · Sent';
    if (s.state === 'failed') return s.error?.effect_status === 'partial_or_uncertain' ? 'Approved · Check delivery' : 'Approved · Delivery failed';
  }
  const executed = ['queued', 'dispatched', 'completed', 'canceled', 'failed', 'reconciliation_required'];
  return s.state === 'applied' && executed.includes(s.execution_state) ? sgPlatformStatus(s) : labels[s.state];
}
function sgExpertOutcomeHtml(s) {
  if (s?.operation_name !== 'expert_message_send' || !['approved', 'applied', 'failed', 'conflicted'].includes(s.state)) return '';
  const stage = s.state;
  if (stage === 'applied' && !(sgFrozenFields(s.preview, 'expert_message')?.has('session_id') || s.apply_result?.data?.session_id)) return '';
  if (stage === 'failed' && s.error?.effect_status === 'partial_or_uncertain')
    return '<p class="sg-notice" role="status">Check the conversation before sending again.</p>';
  const err = s.error && typeof s.error === 'object' ? s.error : null;
  const code = sgOutcomeText(err?.code, 80), retryable = err?.retryable === true;
  const [status, note] = stage === 'approved' ? ['Approved · Awaiting delivery', 'Waiting to be delivered to the Expert session.']
    : stage === 'applied' ? ['Sent', 'The Expert session accepted the message.']
    : stage === 'conflicted' ? ['Outdated', 'This proposal cannot be applied in its current state.']
    : ['Approved · Delivery failed', ['busy_elsewhere', 'still_open_elsewhere'].includes(code)
      ? 'Let the active answer finish or close that client, then click Retry.'
      : retryable ? 'Fix the issue, then click Retry.' : 'This message could not be delivered and cannot be retried.'];
  return `<div class="sg-outcome" data-stage="${esc(stage)}"><p class="sg-notice" role="status"><strong>${esc(status)}</strong></p><p class="sg-notice sg-outcome-note">${esc(note)}</p>`
    + (code ? `<p class="sg-notice sg-outcome-codes">${esc(`Error: ${code}${retryable ? ' (retryable)' : ''}`)}</p>` : '') + '</div>';
}
function sgIsDraftReview(s) { return s.category === 'input_request' && s.input?.kind === 'draft_review'; }
function sgIsAcknowledge(s) { return s.category === 'input_request' && s.input?.kind === 'acknowledge'; }
function sgRichText(text) {
  return typeof chatViewMarkdown === 'function' ? `<div class="sg-rich">${chatViewMarkdown(text)}</div>` : `<p>${renderSafeLinks(text)}</p>`;
}
// With a rowId, a report of "heading, bullet list" pairs folds into numbered briefs; any other shape reads as prose.
function sgReportHtml(text, rowId) {
  if (typeof chatViewMarkdown !== 'function') return sgInputExplanation(text);
  const markdown = chatViewMarkdown(text);
  if (!rowId) return `<div class="sg-report">${markdown}</div>`;
  const plain = sgReadingHtml(markdown);
  const template = document.createElement('template');
  template.innerHTML = markdown;
  const blocks = [...template.content.children];
  const first = blocks.findIndex(el => el.matches('ul'));
  if (first < 1 || blocks.length - first < 3) return plain;
  const intro = blocks.slice(0, first - 1);
  if (intro.some(el => !el.matches('blockquote,p:not(.gc-heading)'))) return plain;
  const isHeading = el => el?.matches('p.gc-heading') || el?.matches('p')
    && el.firstElementChild?.matches('strong:only-child') && el.firstElementChild.textContent === el.textContent;
  const brief = (item, index) => {
    const full = item.textContent.trim(), head = item.firstChild, strong = head?.nodeName === 'STRONG';
    const lead = strong ? head.textContent : full, words = lead.split(/\s+/);
    const title = (words.length > 6 ? words.slice(0, 6).join(' ') + '…' : lead).replace(/\s*[—–:]\s*$/, '');
    // the repeated lead is dropped only when it is plain text and a separator ends or follows it
    const after = item.childNodes[1]?.nodeType === 3 ? item.childNodes[1].data : null;
    if (strong && !head.children.length && words.length <= 6 && after !== null
      && (/[—–:]\s*$/.test(lead) || /^\s*[—–:]\s+/.test(after)) && full.length > lead.length + 3) {
      head.remove();
      item.firstChild.data = item.firstChild.data.replace(/^\s*[—–:]?\s+/, '');
    }
    const meta = full.match(/\((?:by |from )?((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}|blocked)\)$/i)?.[1];
    return `<li><details name="sg-report-${esc(rowId)}"><summary>
        <span aria-hidden="true">${String(index + 1).padStart(2, '0')}</span>
        <span class="sg-brief-title">${esc(title)}</span>
        <span class="sg-brief-meta">${esc(meta || '')}</span>
      </summary><div class="sg-brief-full">${item.innerHTML}</div></details></li>`;
  };
  const groups = [];
  for (let i = first - 1; i < blocks.length;) {
    const heading = blocks[i], list = blocks[i + 1];
    if (!isHeading(heading) || !list?.matches('ul') || list.querySelector('ul,ol')) return plain;
    const notes = [];
    for (i += 2; i < blocks.length && blocks[i].matches('p') && !isHeading(blocks[i]); i++) notes.push(blocks[i].outerHTML);
    const rows = [...list.children].map(brief);
    const note = notes.length ? `<div class="sg-brief-note">${notes.join('')}</div>` : '';
    groups.push(`<div class="sg-brief-group"><div class="sg-brief-label">${heading.innerHTML} <span>· ${rows.length}</span></div><div class="sg-brief-items"><ul>${rows.join('')}</ul>${note}</div></div>`);
  }
  const context = intro.length
    ? `<details class="sg-brief-context"><summary>Report context</summary>${intro.map(el => el.outerHTML).join('')}</details>` : '';
  return `<div class="sg-report sg-brief">${groups.join('')}${context}</div>`;
}
// Quoted paragraphs, bold lead lines and "**Name**: text" lists read as quotes, headings and tables.
function sgReadingHtml(markdown) {
  const template = document.createElement('template');
  template.innerHTML = markdown;
  for (const block of [...template.content.children]) {
    if (block.matches('p:not(.gc-heading)')) sgReadingParagraph(block);
    else if (block.matches('ul')) sgReadingTable(block);
  }
  return `<div class="sg-report sg-read">${template.innerHTML}</div>`;
}
// "Label (note)" sets the note apart; `extra` is a second note.
function sgReadingLabel(strong, extra) {
  const note = value => value ? `<span class="sg-read-note"> · ${esc(value)}</span>` : '';
  if (strong.children.length) return strong.innerHTML.replace(/:\s*$/, '') + note(extra);
  const text = strong.textContent.trim().replace(/:$/, '');
  const [, name = text, aside] = /^(.+?)\s*\(([^()]+)\)$/.exec(text) || [];
  return esc(name) + note(aside) + note(extra);
}
function sgReadingParagraph(p) {
  const text = p.textContent.trim();
  if (/^["“][^"“”]+["”]$/.test(text)) {
    const walker = document.createTreeWalker(p, NodeFilter.SHOW_TEXT), nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes[0].data = nodes[0].data.replace(/^\s*["“]/, '');
    nodes.at(-1).data = nodes.at(-1).data.replace(/["”]\s*$/, '');
    p.className = 'sg-read-quote';
    return;
  }
  const lead = p.firstChild;
  if (lead?.nodeName !== 'STRONG') return;
  const rest = [...p.childNodes].slice(1), restText = rest.map(n => n.textContent).join('');
  const label = lead.textContent.trim(), words = label.replace(/\s*\([^()]*\)$/, '').split(/\s+/).length;
  const heading = innerHTML => Object.assign(document.createElement('p'), {className: 'sg-read-heading', innerHTML});
  // the whole line bold, maybe with a bracketed note: a heading unless it reads as a sentence
  const tail = /^\s*\(([^()]+)\)\s*:?\s*$/.exec(restText);
  if ((!restText.trim() || tail && rest.every(n => n.nodeType === 3)) && words <= 14 && !/[.!?]$/.test(label)) {
    p.replaceWith(heading(sgReadingLabel(lead, tail?.[1])));
    return;
  }
  // a short bold label with a colon, then text
  const first = rest[0];
  if (words > 6 || first?.nodeType !== 3) return;
  const colon = /:$/.test(label), sep = /^\s*(?:\(([^()]+)\))?\s*:\s+(?=\S)/.exec(first.data);
  const cut = sep ? !colon && sep : colon && /^\s+(?=\S)/.exec(first.data);
  if (!cut) return;
  first.data = first.data.slice(cut[0].length).replace(/^\p{Ll}/u, c => c.toUpperCase());
  lead.remove();
  p.before(heading(sgReadingLabel(lead, sep?.[1])));
}
function sgReadingTable(list) {
  const rows = [];
  for (const item of [...list.children].map(li => li.cloneNode(true))) {
    const lead = item.firstChild, after = lead?.nextSibling;
    if (lead?.nodeName !== 'STRONG' || after?.nodeType !== 3 || item.querySelector('ul,ol')) return;
    const sep = (/:$/.test(lead.textContent.trim()) ? /^\s+(?=\S)/ : /^\s*(?:\(([^()]+)\))?\s*(?::|\s[—–-])\s+(?=\S)/).exec(after.data);
    if (!sep) return;
    const name = sgReadingLabel(lead, sep[1]);
    after.data = after.data.slice(sep[0].length);
    lead.remove();
    rows.push(`<tr><td>${name}</td><td>${item.innerHTML}</td></tr>`);
  }
  if (rows.length >= 2) list.outerHTML = `<table class="sg-read-table"><tbody>${rows.join('')}</tbody></table>`;
}
function sgIsQuestionnaire(s) { return s.category === 'input_request' && s.input?.schema_version === 2; }
function sgSnoozed(s) { return Date.parse(s.attention?.snoozed_until || '') > Date.now(); }
function sgIsAsk(s) { return s.category === 'input_request' && ['question', 'request'].includes(s.input?.kind); }
function sgIsBrowserAction(s) { return s.category === 'input_request' && s.input?.kind === 'browser_action'; }
// An ask whose only answers are Approve and Reject, shown as two buttons.
function sgIsApproveReject(s) {
  if (!sgIsAsk(s) || sgIsQuestionnaire(s) || s.input.selection_mode !== 'single' || !Array.isArray(s.input.choices)) return false;
  const ids = s.input.choices.map(c => c?.id).sort();
  return ids.length === 2 && ids[0] === 'approve' && ids[1] === 'reject';
}
function sgQuestionFormValid(s) {
  const form = s.input, list = form?.questions;
  if (!sgIsQuestionnaire(s) || form.kind !== 'question' || form.response_policy !== 'owner_only' || !Array.isArray(list)) return false;
  const named = item => typeof item?.id === 'string' && /^[a-zA-Z0-9_-]{1,40}$/.test(item.id);
  const unique = items => new Set(items.map(item => item?.id)).size === items.length;
  const filled = text => typeof text === 'string' && !!text.trim();
  return list.length > 0 && list.length <= 10 && unique(list) && list.every(q => named(q) && filled(q.prompt)
    && typeof q.required === 'boolean' && typeof q.notes_required === 'boolean'
    && ['none', 'single', 'multiple'].includes(q.selection_mode) && Array.isArray(q.choices)
    && (q.selection_mode === 'none' ? !q.choices.length : q.choices.length >= 2 && q.choices.length <= 26)
    && unique(q.choices) && q.choices.every(c => named(c) && filled(c.label) && filled(c.explanation)));
}
function sgQuestionAnswers(s, values) {
  return s.input.questions.map(q => {
    const a = values.find(v => v.question_id === q.id);
    return {question_id: q.id, selected_choices: [...(a?.selected_choices || [])].sort(), notes: a?.notes ?? '',
      ...(a?.not_now || a?.status === 'not_now' ? {not_now: true} : {})};
  });
}
// Limits count code points; the 64 KiB limit is on the saved JSON.
function sgQuestionErrors(s, answers) {
  const errors = {}, put = a => a.not_now || a.status === 'not_now';
  s.input.questions.forEach((q, i) => {
    const a = answers[i], notes = a.notes.trim(), filled = a.selected_choices.length > 0 || !!notes;
    const problem = put(a) ? filled && 'Not now cannot be combined with an answer.'
      : q.required && !filled ? 'Choose an option or write an answer.'
      : filled && q.notes_required && !notes ? 'A written answer is required.'
      : [...a.notes].length > 8000 && 'Use at most 8000 characters.';
    if (problem) errors[q.id] = problem;
  });
  const saved = answers.map(a => ({question_id: a.question_id, selected_choices: a.selected_choices, notes: a.notes,
    status: put(a) ? 'not_now' : a.notes.trim() || a.selected_choices.length ? 'answered' : 'skipped'}));
  if (answers.reduce((n, a) => n + [...a.notes].length, 0) > 32000 || new TextEncoder().encode(JSON.stringify(saved)).length > 65536)
    errors._form = 'Combined answers must contain at most 32000 characters of notes and fit within 64 KiB.';
  return errors;
}
function sgQuestionDecisionValid(s) {
  const answers = s.decision?.answers, questions = s.input?.questions;
  const valid = (a, i) => {
    const q = questions[i], picked = a?.selected_choices;
    return a?.question_id === q.id && typeof a.notes === 'string' && Array.isArray(picked) && new Set(picked).size === picked.length
      && picked.every(id => q.choices.some(c => c.id === id)) && (q.selection_mode !== 'single' || picked.length <= 1)
      && (a.status === 'not_now' ? !a.notes && !picked.length : a.status === (a.notes.trim() || picked.length ? 'answered' : 'skipped'));
  };
  return s.decision?.schema_version === 2 && Array.isArray(answers) && answers.length === questions.length
    && answers.every(valid) && !Object.keys(sgQuestionErrors(s, answers)).length;
}
function sgQuestionMatches(s, answers) {
  return s.state === 'answered' && sgQuestionDecisionValid(s) && sgEqual(sgQuestionAnswers(s, s.decision.answers), answers);
}
function sgAnswerTextField(label, id, className, maxLength) {
  const caption = Object.assign(document.createElement('label'), {className: 'sg-content-label', textContent: label, htmlFor: id});
  const field = Object.assign(document.createElement('textarea'), {id, rows: 1, className, maxLength, spellcheck: true});
  field.setAttribute('aria-label', label);
  return {caption, field};
}
function sgDraftValues(s) { return s.draft_review?.values || Object.fromEntries((s.input?.draft_fields || []).map(f => [f.id, f.value])); }
function sgDraftProblem(s, values, final = false) {
  for (const {id, label, multiline, required} of s.input.draft_fields) {
    const value = values[id];
    if (typeof value !== 'string' || value.length > 16000) return `${label} must contain at most 16000 characters.`;
    if (multiline === false && /[\r\n]/.test(value)) return `${label} must be a single line.`;
    if (final && required && !value.trim()) return `${label} is required before approving the draft.`;
  }
  const total = Object.values(values).reduce((n, value) => n + value.length, 0);
  return total > 32000 ? 'Draft content must contain at most 32000 characters.' : '';
}
function sgPlatformCancellation(s) {
  const execution = s.platform?.execution || {};
  const canCancel = !execution.historical && s.state === 'applied' && ['queued', 'dispatched'].includes(s.execution_state)
    && !execution.cancellation;
  return {canCancel, label: 'Cancel execution', notice: ''};
}
function sgPlatformPreview(s) {
  if (!sgPlatformComplete(s)) return '';
  const sub = s.platform.submission, p = sub.payload;
  const line = (label, value) => value == null || value === '' || Array.isArray(value) && !value.length ? ''
    : `<div class="sg-platform-field"><strong>${esc(label)}</strong><span>${esc(Array.isArray(value) ? value.join(', ') : String(value))}</span></div>`;
  return `<div class="sg-platform">${sub.why ? `<div class="sg-rationale"><h3>Purpose</h3>${sgRichText(sub.why)}</div>` : ''}\n    `
    + line('From', p.from_address) + line('To', p.to) + line('CC', p.cc) + line('BCC', p.bcc) + sgEmailTextHtml(p.subject, p.body)
    + line('Attachments', p.media) + line('Scheduled after', sub.not_before) + line('Window ends', sub.window_end) + '</div>';
}

const SG_HIDDEN_KEY = /pass(word|wd|phrase|code)|secret|credential|private[_-]?key|authorization|(access|refresh|auth|api|bearer|session)[_-]?(token|key)|(^|[_-])tokens?$|content_base64|attachment[_-]?bytes|(^|[_-])bytes$/i;
const SG_INTERNAL_KEY = /(^|[_-])(hash|digest|sha256|sha512|revision|etag|idempotency[_-]?key|request[_-]?id|principal[_-]?id|nonce|timestamp)s?($|[_-])|(^|[_-])(created|updated|applied|decided|deleted|last_attempt|first_seen|last_seen)_at$/i;
const SG_LABELS = {status: 'Status', state: 'Status', assignee: 'Assignee', assignee_id: 'Assignee', assigned_to: 'Assignee',
  owner: 'Owner', schedule: 'Schedule', cron: 'Schedule', permission: 'Permission', permissions: 'Permissions',
  tool_policy: 'Permission', role: 'Role', id: 'ID', title: 'Title', name: 'Name', description: 'Description',
  due: 'Due date', due_date: 'Due date', task_ids: 'Tasks'};
const SG_FIRST_CHANGES = 4;
const sgPlain = v => !!v && typeof v === 'object' && !Array.isArray(v);
const sgEmptyValue = v => v == null || v === '' || Array.isArray(v) && !v.length;
const sgIsCreationChange = change => !!change && change.kind === 'structured' && change.resource?.resource_id === 'new'
  && Array.isArray(change.fields) && change.fields.some(f => f && f.before == null && !sgEmptyValue(f.after))
  && change.fields.every(f => !f || f.before == null);
const sgCreationHeading = target => !target ? 'New item' : /^new\b/i.test(target) ? target : `New ${target[0].toLowerCase()}${target.slice(1)}`;
// Field order on a creation card; unlisted fields rank 9.
const SG_CREATION_ORDER = new Map(Object.entries({task: 0, tasks: 0, task_ids: 0, workflow: 1, type: 2, toolkits: 3,
  client: 4, model: 5, effort: 6, arguments: 7, when: 8, brief: 10}));
const SG_CREATION_ORDERS = {agent_type: new Map(Object.entries({id: 0, title: 1, description: 2, toolkits: 3, client: 4,
  model: 5, effort: 6, workflow: 7, instructions: 10}))};
function sgEqual(a, b) {
  if (a === b) return true;
  if (Array.isArray(a)) return Array.isArray(b) && a.length === b.length && a.every((x, i) => sgEqual(x, b[i]));
  return sgPlain(a) && sgPlain(b) && Object.keys({...a, ...b}).every(k => sgEqual(a[k], b[k]));
}
function sgLabel(segment) {
  const known = SG_LABELS[String(segment).toLowerCase()];
  if (known) return known;
  const words = String(segment).replace(/_json$/, '').replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_\-.]+/g, ' ').trim().toLowerCase();
  return words ? words[0].toUpperCase() + words.slice(1) : 'Value';
}
const sgSegments = path => String(path).split('.').filter(part => part && !/^\d+$/.test(part));
const sgTextBlock = (text, label) => `<div class="sg-text" tabindex="0" role="region" aria-label="${esc(label)}">${esc(text)}</div>`;
// An instant on a card, in the owner's zone and naming it; '' for any other value.
function sgInstant(v) {
  if (typeof v !== 'string' || !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)$/.test(v)) return '';
  return sjDateTime(v, {year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short'});
}
function sgValue(v) {
  const none = word => `<span class="sg-none">${word}</span>`;
  if (v == null) return none('None');
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  if (typeof v === 'number') return esc(String(v));
  if (sgInstant(v)) return esc(sgInstant(v));
  if (typeof v === 'string') {
    if (v === '') return none('Empty');
    return v.length > 240 || v.split('\n').length > 6 ? sgTextBlock(v, 'Full text') : `<span class="sg-val-text">${esc(v)}</span>`;
  }
  if (Array.isArray(v)) return v.length ? `<ul class="sg-val-list">${v.map(x => `<li>${sgValue(x)}</li>`).join('')}</ul>` : none('None');
  const entries = Object.entries(v).filter(([k]) => !SG_INTERNAL_KEY.test(k));
  if (!entries.length) return none('None');
  const rows = entries.map(([k, x]) => `<dt>${esc(sgLabel(k))}</dt><dd>${SG_HIDDEN_KEY.test(k) ? none('Value hidden') : sgValue(x)}</dd>`);
  return `<dl class="sg-val-obj">${rows.join('')}</dl>`;
}
// A held connector call ("Google Calendar (create event)") arrives as "label: value" lines, continuations indented four.
function sgConnectorCard(explanation) {
  const match = /^An agent wants to use (.+?) \((.+?)\)\. Nothing happens unless you approve\. Exactly what it will submit:\n\n([\s\S]*)$/.exec(typeof explanation === 'string' ? explanation : '');
  if (!match) return null;
  const [, service, action, body] = match, fields = [];
  for (const line of body.split('\n')) {
    if (line.startsWith('    ') && fields.length) { fields.at(-1)[1] += '\n' + line.slice(4); continue; }
    const at = line.indexOf(': ');
    if (at < 1) return null;
    fields.push([line.slice(0, at), line.slice(at + 2)]);
  }
  const text = value => esc(value).replace(/\n/g, '<br>');
  const rows = list => `<dl class="sg-gate-rows">${list.map(([label, value]) => `<dt>${esc(label)}</dt><dd>${value}</dd>`).join('')}</dl>`;
  const gate = inner => `<div class="sg-gate"><p class="sg-gate-note">An agent wants to use ${esc(service)} (${esc(action)}). Nothing happens unless you approve.</p>${inner}</div>`;
  if (service !== 'Google Calendar' || !/^(create|update) event$/.test(action)) return gate(rows(fields.map(([k, v]) => [k, text(v)])));
  const named = new Map(fields.map(([k, v]) => [k.toLowerCase(), v])), used = new Set();
  const take = key => { used.add(key); return named.get(key); };
  // wall time as written, formatted as if UTC so no zone shifts it
  const clock = value => {
    const m = /^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d)/.exec(value || '');
    return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5])) : null;
  };
  const day = date => date.toLocaleDateString('en-US', {weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC'});
  const hour = date => date.toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit', timeZone: 'UTC'});
  const startText = take('starttime'), endText = take('endtime'), zone = take('timezone');
  const start = clock(startText), end = clock(endText);
  let when = '';
  if (start) {
    const until = end ? ` – ${day(end) === day(start) ? '' : esc(day(end)) + ' · '}${esc(hour(end))}` : '';
    when = `<strong>${esc(day(start))}</strong> · ${esc(hour(start))}${until}`;
  } else if (startText || endText) when = esc([startText, endText].filter(Boolean).join(' → '));
  const whenLine = [when, zone ? `<span class="sg-cal-zone">${esc(zone)}</span>` : ''].filter(Boolean).join(' ');
  const json = value => { try { return JSON.parse(value); } catch { return undefined; } };
  const title = take('summary'), people = take('attendees'), about = take('description');
  const list = json(people || ''), guest = email => `<span class="sg-cal-guest">${esc(email)}</span>`;
  const guests = Array.isArray(list) && list.every(x => x && typeof x.email === 'string')
    ? list.map(x => guest(x.email)).join('') : people ? guest(people) : '';
  const meta = [];
  const calendar = take('calendarid'), meet = take('addgooglemeeturl'), reminders = take('overridereminders'), notify = take('notificationlevel');
  if (calendar) meta.push(['Calendar', esc(calendar)]);
  if (meet) meta.push(['Google Meet', meet === 'true' ? 'A Meet link is added' : esc(meet)]);
  if (reminders) {
    const parsed = json(reminders);
    meta.push(['Reminder', Array.isArray(parsed) && parsed.every(x => x && typeof x.minutes === 'number')
      ? parsed.map(x => `${esc(String(x.method || 'popup').replace(/^./, c => c.toUpperCase()))}, ${x.minutes} min before`).join('<br>')
      : esc(reminders)]);
  }
  if (notify) meta.push(['Notify guests', esc(notify === 'ALL' ? 'Everyone' : notify.toLowerCase())]);
  for (const [key, value] of fields) if (!used.has(key.toLowerCase())) meta.push([key, text(value)]);
  const block = (name, inner) => inner ? `<div class="sg-cal-${name}">${inner}</div>` : '';
  const parts = [block('title', title ? esc(title) : '<span class="sg-none">No title</span>'), block('when', whenLine),
    block('guests', guests), block('about', about && text(about)), meta.length ? rows(meta) : ''];
  return gate(`<div class="sg-cal">${parts.map(part => '\n      ' + part).join('')}</div>`);
}
// Overseer binds its exact saved delta/plan into the explanation: show that frozen material, unfiltered and unfetched,
// because any field of it may affect the decision.
function sgInputExplanation(explanation) {
  const gate = sgConnectorCard(explanation);
  if (gate) return gate;
  const prose = () => `<div class="sg-rationale">${sgRichText(explanation)}</div>`;
  const marker = '\n\nBound material:\n';
  if (typeof explanation !== 'string' || !explanation.includes(marker)) return prose();
  const split = explanation.lastIndexOf(marker);
  let material;
  try { material = JSON.parse(explanation.slice(split + marker.length)); } catch { return prose(); }
  if (!sgPlain(material) || !sgPlain(material.targets) || Object.keys(material).length < 2) return prose();
  const {delta} = material;
  if (delta !== undefined && (!sgPlain(delta) || delta.schema_version !== 1
    || typeof delta.change_direction !== 'string' || !delta.change_direction.trim() || !sgPlain(delta.scope))) return prose();
  const value = item => {
    if (item === null) return '<span class="sg-none">None</span>';
    if (typeof item === 'boolean') return item ? 'Yes' : 'No';
    if (Array.isArray(item)) return item.length ? `<ul>${item.map(x => `<li>${value(x)}</li>`).join('')}</ul>` : '<span class="sg-none">None</span>';
    if (sgPlain(item)) return `<dl>${Object.entries(item).map(([key, x]) => `<dt>${esc(sgLabel(key))}</dt><dd>${value(x)}</dd>`).join('')}</dl>`;
    return `<span class="sg-bound-text">${esc(String(item))}</span>`;
  };
  let content = '';
  const section = (label, item) => { content += `<section><h4>${esc(label)}</h4>${value(item)}</section>`; };
  if (delta) {
    section('Proposed change', delta.change_direction);
    const names = {description: 'Applies to', conditions: 'When', exceptions: 'Exceptions', project_ids: 'Projects',
      work_types: 'Types of work', workflow_refs: 'Workflows'};
    for (const [key, item] of Object.entries(delta.scope)) if (!sgEmptyValue(item)) section(names[key] || sgLabel(key), item);
    for (const [key, label] of [['target_refs', 'Areas to update'], ['uncertainties', 'Open questions'], ['ranking_reason', 'Why review this']])
      if (!sgEmptyValue(delta[key])) section(label, delta[key]);
    // bookkeeping stays in the saved record below; unknown new fields are shown
    const known = 'schema_version delta_id revision summary change_direction scope target_refs uncertainties ranking_reason created_at created_by proposal_ids support_summary'.split(' ');
    for (const [key, item] of Object.entries(delta)) if (!known.includes(key)) section(sgLabel(key), item);
    if (!sgEmptyValue(delta.support_summary))
      content += `<details><summary>Supporting observations</summary>${value(delta.support_summary)}</details>`;
  }
  for (const [key, item] of Object.entries(material)) if (key !== 'targets' && key !== 'delta') section(sgLabel(key), item);
  return `<div class="sg-rationale">${sgRichText(explanation.slice(0, split))}</div>
    <div class="sg-content sg-bound-material">${content}<details class="sg-bound-record"><summary>Saved record</summary>${sgTextBlock(JSON.stringify(material, null, 2), 'Exact saved approval record')}</details></div>`;
}
function sgChangeRows(changes) {
  const rows = [];
  for (const change of changes) {
    const {resource} = change;
    const target = resource && (typeof resource === 'string' ? resource : resource.label)
      || (resource?.resource_type ? sgLabel(resource.resource_type) : 'Change');
    const resourceType = resource && typeof resource === 'object' ? resource.resource_type || '' : '';
    if (change.kind === 'text') {
      if (change.before !== change.after)
        rows.push({target, resourceType, label: 'Text', text: true, before: change.before, after: change.after});
      continue;
    }
    const create = sgIsCreationChange(change);
    const add = (segments, before, after) => {
      if (segments.some(k => SG_INTERNAL_KEY.test(k)) || sgEqual(before ?? null, after ?? null)) return;
      if (create && sgEmptyValue(after)) return;
      const row = {target, resourceType, label: segments.map(sgLabel).join(' › '), create, topKey: String(segments[0] || '').toLowerCase()};
      if (segments.some(k => SG_HIDDEN_KEY.test(k))) rows.push({...row, hidden: true});
      else if ((before == null || sgPlain(before)) && (after == null || sgPlain(after)) && (sgPlain(before) || sgPlain(after)) && segments.length < 6) {
        for (const k of Object.keys({...before, ...after})) add([...segments, k], before?.[k], after?.[k]);
      } else rows.push({...row, before, after});
    };
    for (const field of change.fields || []) if (typeof field?.path === 'string') add(sgSegments(field.path), field.before, field.after);
  }
  return rows;
}
function sgRowHtml(r) {
  const none = word => `<span class="sg-none">${word}</span>`;
  const shown = (value, label, missing) => value ? sgTextBlock(value, label) : none(missing);
  let body;
  if (r.hidden) body = none(r.create ? 'Value hidden' : 'Changed · value hidden');
  else if (r.create) body = sgValue(r.after);
  else if (r.text) body = `${shown(r.after, `Proposed text for ${r.target}`, 'Removed')}<details class="sg-fulltext"><summary>Show before and after</summary><h4>Before</h4>${shown(r.before, 'Text before', 'None')}<h4>After</h4>${shown(r.after, 'Text after', 'Removed')}</details>`;
  else body = `<span class="sg-from">${sgValue(r.before)}</span><span class="sg-arrow" role="img" aria-label="changed to">→</span><span class="sg-to">${r.after == null ? none('Removed') : sgValue(r.after)}</span>`;
  return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd>${body}</dd></div>`;
}
function sgGroupRows(rows) {
  const groups = [];
  for (const r of rows) {
    if (groups.at(-1)?.target !== r.target) groups.push({target: r.target, resourceType: r.resourceType || '', rows: []});
    groups.at(-1).rows.push(r);
  }
  return groups;
}
// A group with no earlier value anywhere shows only its new values.
function sgRowGroups(rows) {
  return sgGroupRows(rows).map(g => {
    const added = g.rows.every(r => !r.hidden && !r.text && sgEmptyValue(r.before) && r.after != null);
    return `<section class="sg-change-group"><h4>${esc(g.target)}</h4><dl class="sg-changes">${g.rows.map(r => sgRowHtml(added ? {...r, create: true} : r)).join('')}</dl></section>`;
  }).join('');
}
function sgJobRows(changes) {
  const rows = [];
  for (const change of changes) {
    const fields = Object.fromEntries((change.fields || []).filter(f => typeof f?.path === 'string').map(f => [f.path, f.after]));
    const program = sgPlain(fields.program) ? fields.program : {};
    const kind = fields.program_kind ?? fields.kind ?? (typeof fields.program === 'string' ? fields.program : program.kind);
    const args = fields.arguments_json ?? fields.arguments ?? fields.args ?? program.arguments ?? program.args;
    const target = change.resource?.label || 'Scheduled job';
    if (typeof kind === 'string' && kind) rows.push({target, label: 'Program', value: kind});
    if (args != null) rows.push({target, label: 'Arguments', value: args});
  }
  return rows;
}
// Queue jobs are listed only when nothing else describes the change.
function sgChangesHtml(preview) {
  const isJob = change => change?.resource?.resource_type === 'jobs';
  const all = preview.changes.filter(Boolean);
  const rows = sgChangeRows(all.filter(change => !isJob(change)));
  const wrap = (inner, more = '') => `<div class="sg-content sg-changes-wrap${more}">${inner}</div>`;
  if (!rows.length) {
    const jobs = all.every(isJob) ? sgJobRows(all) : [];
    const block = r => `<section class="sg-change-group"><h4>${esc(r.target)}</h4><dl class="sg-changes"><div class="sg-change"><dt>${esc(r.label)}</dt><dd>${sgValue(r.value)}</dd></div></dl></section>`;
    return jobs.length ? wrap(`<h3>Proposed change</h3>${jobs.map(block).join('')}`) : '';
  }
  if (rows.every(r => r.create)) return wrap(sgGroupRows(rows).map(g => {
    const order = SG_CREATION_ORDERS[g.resourceType] || SG_CREATION_ORDER;
    const ordered = [...g.rows].sort((a, b) => (order.get(a.topKey) ?? 9) - (order.get(b.topKey) ?? 9));
    return `<section class="sg-change-group"><h3>${esc(sgCreationHeading(g.target))}</h3><dl class="sg-changes">${ordered.map(sgRowHtml).join('')}</dl></section>`;
  }).join(''), ' sg-create-wrap');
  const rest = rows.slice(SG_FIRST_CHANGES);
  const more = rest.length ? `<details class="sg-more-changes"><summary>Show all changes (${rest.length} more)</summary>${sgRowGroups(rest)}</details>` : '';
  return wrap(`<h3>Proposed change</h3>${sgRowGroups(rows.slice(0, SG_FIRST_CHANGES))}${more}`);
}
// null unless exactly one structured change of the type, with no malformed or conflicting field.
function sgFrozenFields(preview, resourceType) {
  const changes = (Array.isArray(preview?.changes) ? preview.changes : [])
    .filter(c => c?.kind === 'structured' && c.resource?.resource_type === resourceType);
  if (changes.length !== 1 || !Array.isArray(changes[0].fields)) return null;
  const map = new Map();
  for (const f of changes[0].fields) {
    if (!f || typeof f.path !== 'string' || !('after' in f) || map.has(f.path) && !sgEqual(map.get(f.path), f.after)) return null;
    map.set(f.path, f.after);
  }
  return map;
}
const sgNonblank = v => typeof v === 'string' && v.trim() !== '';
const sgStringList = v => Array.isArray(v) && v.every(sgNonblank);
const sgUnavailable = what => ({ok: false, html: `<div class="sg-content sg-unavailable" role="alert"><h3>Preview unavailable</h3><p>The exact ${esc(what)} could not be shown, so this proposal cannot be approved from here.</p></div>`});
const sgField = (label, valueHtml) => `<div class="sg-content-row" data-sg-field="${esc(String(label).toLowerCase())}"><span class="sg-content-label">${esc(label)}</span><span class="sg-content-value">${valueHtml}</span></div>`;
// Why it is proposed, then what was read for the owner. Earlier messages ("They wrote", "You wrote", "Dana wrote",
// "You last wrote here") fold under the recipient they belong to.
const sgEarlierMessage = fact => /\bwrote( here)?$/.test(fact.label);
function sgFactsHtml(preview) {
  const facts = (Array.isArray(preview.facts) ? preview.facts : []).filter(f => f && sgNonblank(f.label));
  const rows = facts.map((f, i) => {
    const parts = [sgNonblank(f.text) && esc(f.text),
      sgInstant(f.at) && `<span class="sg-fact-time">${esc(relativeDueTime(f.at))}, ${esc(sgInstant(f.at))}</span>`];
    const row = sgField(f.label, parts.filter(Boolean).join(' · '));
    if (!sgEarlierMessage(f)) return row;
    const open = i && sgEarlierMessage(facts[i - 1]) ? '' : '<details class="sg-earlier"><summary>Earlier messages</summary>';
    return open + row + (i < facts.length - 1 && sgEarlierMessage(facts[i + 1]) ? '' : '</details>');
  });
  return rows.length ? `<section class="sg-content sg-facts" aria-label="Facts">${rows.join('')}</section>` : '';
}
// Only selected same-origin assets of extensions add to this registry.
const SG_MESSAGE_RENDERERS = new Map();
function registerSignoffRenderer(operation, renderer) {
  if (!/^[a-z][a-z0-9_]+$/.test(operation) || SG_MESSAGE_RENDERERS.has(operation)
    || !['preview', 'values', 'fieldError'].every(name => typeof renderer?.[name] === 'function'))
    throw new Error('Invalid or duplicate Signoff renderer');
  SG_MESSAGE_RENDERERS.set(operation, Object.freeze(renderer));
  // extensions load late: rows already waiting on the strip move to their own group
  if (typeof attentionQueue !== 'undefined') attentionQueue.paintSignoffs?.();
}
window.registerSignoffRenderer = registerSignoffRenderer;
window.signoffMessageRenderer = operation => SG_MESSAGE_RENDERERS.get(operation);
// Short recipient text: first address (its name in "Name <addr>"), then " +N". A check also cuts the script here.
function sgAddressRecipient(list) {
  const items = [list].flat().filter(sgNonblank).map(a => a.trim());
  if (!items.length) return '';
  const name = /^"?([^<>"]*?)"?\s*<[^<>]*>$/.exec(items[0])?.[1].trim();
  return (name || items[0].replace(/^<|>$/g, '').trim()) + (items.length > 1 ? ` +${items.length - 1}` : '');
}
// '' when unknown; never throws.
function sgSignoffRecipient(s) {
  try {
    const preview = s?.preview, renderer = SG_MESSAGE_RENDERERS.get(s?.operation_name);
    if (typeof renderer?.recipient === 'function') return String(renderer.recipient(preview) || '').trim();
    for (const change of Array.isArray(preview?.changes) ? preview.changes : []) {
      if (change?.kind !== 'structured' || !/_account$/.test(change.resource?.resource_type || '') || !Array.isArray(change.fields)) continue;
      const to = change.fields.find(f => f?.path === 'to'), text = to && sgAddressRecipient(to.after);
      if (text) return text;
    }
    for (const effect of Array.isArray(preview?.effects) ? preview.effects : []) {
      const line = typeof effect === 'string' ? effect : effect?.description;
      if (typeof line === 'string' && line.startsWith('To: ') && line.slice(4).trim()) return line.slice(4).trim();
    }
  } catch (_) { /* odd shapes mean unknown */ }
  return '';
}
window.sgSignoffRecipient = sgSignoffRecipient;
const sgIsEmail = s => SG_MESSAGE_RENDERERS.get(s.operation_name)?.email === true
  || /^(account_email_|email_)(send|reply|forward)$/.test(s.operation_name || '');
function sgEmailTextHtml(subject, body) {
  return sgField('Subject', `<span data-sg-edit-field="subject">${subject ? esc(subject) : '<span class="sg-none">No subject</span>'}</span>`)
    + `<span class="sg-content-label sg-email-body-label">Body</span><div class="sg-text" data-sg-edit-field="body">${body ? esc(body) : '<span class="sg-none">Empty body</span>'}</div>`;
}
// The name links to the fixed copy that will be sent.
function sgMailFiles(extension, attachments) {
  if (!attachments?.length) return '';
  const item = a => {
    if (!/^[0-9a-f]{64}$/.test(a.sha256) || typeof a.size !== 'number') return `<li>${esc(a.filename)}</li>`;
    const href = `/api/root/extensions/${extension}/file?sha256=${a.sha256}&name=${encodeURIComponent(a.filename)}`;
    return `<li><a href="${esc(href)}" target="_blank" rel="noopener">${esc(a.filename)}</a> · ${esc(fmtBytes(a.size))} · ${esc(a.content_type)}</li>`;
  };
  return sgField('Attachments', `<ul class="sg-val-list">${attachments.map(item).join('')}</ul>`);
}
function sgMessageValues(s) {
  const renderer = SG_MESSAGE_RENDERERS.get(s.operation_name);
  return renderer ? renderer.values(s) : null;
}
function sgMessageFieldError(s, key, value) {
  const renderer = SG_MESSAGE_RENDERERS.get(s.operation_name);
  return renderer ? renderer.fieldError(key, value) : 'This field cannot be edited.';
}
const SG_TIMELINE_TYPES = {task: 'Task', project: 'Project', global: 'Global'};
function sgTimelineLine(c) {
  const text = sgNonblank(c?.text) ? c.text : '', question = sgNonblank(c?.question) ? c.question : '';
  switch (c?.action) {
    case 'add': return sgNonblank(c.kind) && text ? `Add ${c.kind}: ${text}` : null;
    case 'remove': return text ? `Remove: ${text}${sgNonblank(c.reason) ? ` (reason: ${c.reason})` : ''}` : null;
    case 'ask': return text ? `Ask${c.blocking ? ' (blocking)' : ''}: ${text}` : null;
    case 'answer': return question && text ? `Answer “${question}”: ${text}` : null;
    case 'drop': return question ? `Drop: ${question}` : null;
    default: return null;
  }
}
function sgTimelineFiling(preview) {
  const f = sgFrozenFields(preview, 'timeline_filing');
  const type = f?.get('item_type'), changes = f?.get('changes'), sources = f?.get('sources');
  const lines = Array.isArray(changes) ? changes.map(sgTimelineLine) : [];
  if (!SG_TIMELINE_TYPES[type] || !lines.length || lines.includes(null) || !Array.isArray(sources)) return sgUnavailable('timeline filing');
  const title = f.get('item_title');
  const item = type === 'global' ? 'Global' : `${SG_TIMELINE_TYPES[type]}: ${sgNonblank(title) ? title : f.get('item_id')}`;
  const quotes = sources.filter(q => sgNonblank(q?.quote)).map(q => `<blockquote class="sg-timeline-quote">${esc(q.quote)}</blockquote>`);
  return {ok: true, hiddenResources: ['timeline_filing'], html: '<section class="sg-content sg-timeline" aria-label="Proposed timeline filing">'
    + sgField('Item', `<strong>${esc(item)}</strong>`)
    + `<ul class="sg-timeline-changes">${lines.map(line => `<li>${esc(line)}</li>`).join('')}</ul>`
    + (quotes.length ? `<span class="sg-content-label">Your words</span>${quotes.join('')}` : '') + '</section>'};
}
registerSignoffRenderer('timeline_file', {preview: sgTimelineFiling, values: () => null, fieldError: () => 'This field cannot be edited.'});
function sgRuleCheck(preview) {
  const f = sgFrozenFields(preview, 'experience_rule');
  if (!f || !sgNonblank(f.get('text')) || !sgNonblank(f.get('applies_to'))) return sgUnavailable('rule');
  const by = sgNonblank(f.get('filed_by')) ? f.get('filed_by') : 'An agent';
  return {ok: true, hiddenResources: ['experience_rule'], html: '<section class="sg-content sg-rule-check" aria-label="Rule to check">'
    + `<p class="sg-rule-notice">${esc(by)} filed this rule from your words. It is already in the Learning Applier’s queue; no instruction changes until the weekly review.</p>`
    + '<span class="sg-content-label">Rule as filed</span>'
    + sgTextBlock(f.get('text'), 'Rule as filed').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="text"')
    + sgField('Applies to', esc(f.get('applies_to'))) + '</section>'};
}
registerSignoffRenderer('experience_rule_check', {
  preview: sgRuleCheck,
  fieldLabels: {text: 'Rule as filed'},
  values(s) {
    const text = sgFrozenFields(s.preview, 'experience_rule')?.get('text');
    return typeof text === 'string' ? {text} : null;
  },
  fieldError(key, value) {
    if (key !== 'text' || typeof value !== 'string') return 'This field cannot be edited.';
    return !value.trim() || value.trim().length > 2000 ? 'Enter a rule of 1 to 2,000 characters.' : '';
  }
});

registerSignoffRenderer('expert_message_send', {
  message: true,
  recipient(preview) {
    const fields = sgFrozenFields(preview, 'expert_message');
    if (!fields) return '';
    const [id, name, type] = ['session_id', 'session_name', 'class_title']
      .map(key => sgNonblank(fields.get(key)) ? fields.get(key).trim() : '');
    const session = name && id && name !== id ? `${name} (${id})` : name || id;
    return session && type && session !== type ? `${session} · ${type}` : session || type;
  },
  preview(preview) {
    const fields = sgFrozenFields(preview, 'expert_message');
    const [classId, classTitle, message, id, name] = ['class_id', 'class_title', 'message', 'session_id', 'session_name']
      .map(key => fields?.get(key));
    const hasSession = !!fields && (fields.has('session_id') || fields.has('session_name'));
    if (![classId, classTitle, message, ...(hasSession ? [id, name] : [])].every(sgNonblank))
      return sgUnavailable('Expert and message');
    const kind = classTitle !== classId ? `${esc(classTitle)} (${esc(classId)})` : esc(classTitle);
    const target = hasSession
      ? sgField('To', name !== id ? `${esc(name)} (${esc(id)})` : esc(name)) + sgField('Type', kind)
      : sgField('To', kind);
    return {ok: true, hiddenResources: ['expert_message'], html: '<section class="sg-content sg-expert-message">'
      + target + '<span class="sg-content-label">Message</span>' + sgTextBlock(message, 'Message') + '</section>'};
  },
  values() { return null; },
  fieldError() { return 'This field cannot be edited.'; }
});

// Apply every hunk: "before" must give "after" exactly. A check runs from here to the next marker plus the frozen-field block.
function sgPreferenceChange(preview, effects, resourceType) {
  const refused = () => sgUnavailable('preference change');
  const changes = (Array.isArray(preview?.changes) ? preview.changes : [])
    .filter(c => c?.kind === 'text' && c.resource?.resource_type === resourceType);
  const [change] = changes;
  if (changes.length !== 1 || ['diff', 'before', 'after'].some(key => typeof change[key] !== 'string')) return refused();
  const split = text => text ? text.replace(/\n+$/, '').split('\n') : [];
  const before = split(change.before), after = split(change.after), diff = change.diff.split('\n');
  if (!diff[0]?.startsWith('--- ') || !diff[1]?.startsWith('+++ ')) return refused();
  let i = 2, oldPos = 0, newPos = 0;
  const applied = [], hunks = [];
  while (i < diff.length) {
    const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$/.exec(diff[i++]);
    if (!match) return refused();
    const [oldCount, newCount] = [match[2], match[4]].map(n => n === undefined ? 1 : Number(n));
    // an empty range names the line before it
    const oldStart = match[1] - (oldCount ? 1 : 0), newStart = match[3] - (newCount ? 1 : 0);
    if (oldStart < oldPos || newStart < newPos || oldStart > before.length || newStart > after.length
      || oldStart - oldPos !== newStart - newPos) return refused();
    applied.push(...before.slice(oldPos, oldStart));
    oldPos = oldStart;
    newPos = newStart;
    const lines = [];
    while (i < diff.length && !diff[i].startsWith('@@ ')) {
      const line = diff[i++], mark = line[0], value = line.slice(1);
      if (![' ', '+', '-'].includes(mark) || mark !== '+' && before[oldPos++] !== value) return refused();
      if (mark !== '-') { applied.push(value); newPos++; }
      lines.push(line);
    }
    if (!lines.length || oldPos - oldStart !== oldCount || newPos - newStart !== newCount) return refused();
    hunks.push(lines);
  }
  applied.push(...before.slice(oldPos));
  if (!hunks.length || applied.length !== after.length || applied.join('\n') !== after.join('\n')) return refused();
  const row = line => {
    const [kind, name, sign] = {'+': [' add', 'Added', '+'], '-': [' del', 'Removed', '−']}[line[0]] || ['', '', ''];
    return `<div class="sg-diff-line${kind}"><span class="sg-diff-mark"${name ? ` role="img" aria-label="${name}"` : ''}>${sign}</span><span>${esc(line.slice(1))}</span></div>`;
  };
  let target = '';
  try { target = JSON.parse(change.resource.resource_id)[0]; } catch (_) { /* a skill preference */ }
  const label = resourceType === 'skill_rule' ? 'Your rule for this skill'
    : target === 'all' ? 'Preferences for all agents' : 'Preferences for this skill';
  return {ok: true, hiddenResources: [resourceType], html: `<section class="sg-content sg-rule-change"><span class="sg-content-label">${label}</span>`
    + `<div class="sg-text sg-diff" tabindex="0" role="region" aria-label="Preference change">${hunks.map(lines => lines.map(row).join('')).join('<div class="sg-diff-line">…</div>')}</div>`
    + (effects || []).map(effect => `<p class="sg-rule-effect">${esc(effect)}</p>`).join('') + '</section>'};
}
for (const [operation, type] of [['skill_rule_set', 'skill_rule'], ['preference_set', 'preference']])
  registerSignoffRenderer(operation, {preview: (preview, effects) => sgPreferenceChange(preview, effects, type),
    values: () => null, fieldError: () => 'This field cannot be edited.'});

// A proposal may name the Approve button and offer "edit these editable fields, then approve". (End of the cut above.)
function sgApproveLabel(s) {
  const label = s?.preview?.approve_label;
  return typeof label === 'string' && label.trim() ? label : 'Approve';
}
function sgAmendAndApprove(s) {
  const offer = s?.preview?.amend_and_approve;
  if (!sgPlain(offer) || typeof offer.label !== 'string' || !offer.label.trim() || !sgPlain(offer.changes)) return null;
  const keys = Object.keys(offer.changes);
  return keys.length && keys.every(key => Array.isArray(s.editable_fields) && s.editable_fields.includes(key)) ? offer : null;
}
// The frozen "identical send never confirmed" warning shows above any renderer, not as a change row.
function sgSendWarning(preview) {
  let text = '';
  const changes = preview.changes.map(c => {
    const found = c?.kind === 'structured' && /_account$/.test(c.resource?.resource_type || '') && Array.isArray(c.fields)
      && c.fields.find(f => f?.path === 'send_warning' && sgNonblank(f.after));
    if (!found) return c;
    text = found.after;
    return {...c, fields: c.fields.filter(f => f !== found)};
  });
  return text ? {html: `<p class="sg-notice sg-changed" role="alert">${esc(text)}</p>`, preview: {...preview, changes}} : {html: '', preview};
}
// Returns {ok, html} for operations that have an exact renderer; null means: show the generic changes.
function sgProposal(s, effects) {
  const renderer = SG_MESSAGE_RENDERERS.get(s.operation_name);
  return renderer ? renderer.preview(s.preview, effects, s.operation_name) : null;
}

const sgViews = new Set();
const SG_DENIED_CODES = ['forbidden', 'not_found', 'policy_denied', 'invalid_principal'];
const SG_STATE_LABELS = {pending: 'Pending', approved: 'Approved, applying', applied: 'Applied', rejected: 'Rejected', conflicted: 'Outdated', failed: 'Failed', answered: 'Answered', cancelled: 'Withdrawn'};
// Shared by every view. notSaved and reviewKept bring back what a refused instant decision needs.
const sgShared = {drafts: new Map(), choices: new Map(), questionDrafts: new Map(), busy: new Map(), receipts: new Map(),
  refreshed: new Set(), executions: new Map(), notSaved: new Map(), reviewKept: new Map()};
function sgDecisionNoun(action, s) {
  const known = {approve: 'Approval', reject: 'Rejection', retry: 'Retry'};
  return Object.hasOwn(known, action) ? known[action] : sgIsAcknowledge(s) ? 'Acknowledgement' : 'Answer';
}
// keepalive lets a request outlive the page, within the browser's 64 KB
const SG_KEEPALIVE_MAX = 60000;
const sgKeepalive = body => new TextEncoder().encode(JSON.stringify(body)).length < SG_KEEPALIVE_MAX;
let sgQuestionViewSequence = 0;
// Detail reads by id, painted only for a row of the same revision and always rechecked.
const sgDetails = new Map();
const sgClone = value => typeof structuredClone === 'function' ? structuredClone(value) : JSON.parse(JSON.stringify(value));
window.sgPruneDetails = pendingIds => {
  const keep = new Set(pendingIds);
  for (const id of [...sgDetails.keys()]) if (!keep.has(id)) sgDetails.delete(id);
};
const sgPrefetchQueue = [];
let sgPrefetchBusy = false;
// Read ahead one at a time; never marks anything viewed.
async function sgPrefetchNext() {
  if (sgPrefetchBusy) return;
  sgPrefetchBusy = true;
  try {
    while (sgPrefetchQueue.length) {
      const job = sgPrefetchQueue.shift();
      if (!job.isCurrent() || sgDetails.has(job.id)) continue;
      const base = job.slug && job.slug !== 'scope:global' ? `/project/${encodeURIComponent(job.slug)}/signoffs` : '/root/signoffs';
      try { await sgReadSignoff(base, job.id, () => false, job.isCurrent); } catch (_) { /* opening it shows the failure */ }
    }
  } finally { sgPrefetchBusy = false; }
}
window.sgPrefetch = (slug, id, projectId = null, isCurrent = () => true) => {
  if (!id || sgDetails.has(id) || sgPrefetchQueue.some(job => job.id === id && job.isCurrent())) return;
  sgPrefetchQueue.push({slug, id, projectId, isCurrent});
  void sgPrefetchNext();
};
window.sgForget = () => { sgDetails.clear(); sgPrefetchQueue.length = 0; };
// Follows the owner's message edits to the current revision while `follow` allows.
async function sgReadSignoff(base, id, follow = () => true, isCurrent = () => true) {
  if (typeof extensionsLoad === 'function') await extensionsLoad();
  if (!isCurrent()) return;
  const read = async key => coreData(await api(`${base}/${encodeURIComponent(key)}`)).signoff;
  let s = await read(id);
  if (!s || s.id !== id) throw new Error('The proposal did not match this reference.');
  const seen = new Set([id]);
  while (sgMessageValues(s) && s.superseded_by_id && follow(s)) {
    if (seen.has(s.superseded_by_id) || seen.size >= 64) throw new Error('Could not resolve the revised proposal.');
    const next = await read(s.superseded_by_id);
    if (!next || next.id !== s.superseded_by_id || next.review_project_id !== s.review_project_id || next.operation_name !== s.operation_name)
      throw new Error('The revised proposal did not match this reference.');
    if (next.preview?.owner_edit?.previous_id !== s.id) break;
    seen.add(next.id);
    s = next;
  }
  if (isCurrent()) sgDetails.set(s.id, sgClone(s));
  return s;
}
// Whether all a decision needs is there.
function sgCompletePreview(s) {
  const {input, preview} = s;
  if (input && Object.hasOwn(input, 'schema_version'))
    return !!preview && sgQuestionFormValid(s) && (s.state !== 'answered' || sgQuestionDecisionValid(s));
  if (sgIsDraftReview(s)) return !!preview && Array.isArray(input.choices) && Array.isArray(input.draft_fields)
    && input.draft_fields.length > 0 && s.draft_review && input.draft_fields.every(f => typeof s.draft_review.values?.[f.id] === 'string');
  if (input) return !!preview && Array.isArray(input.choices);
  if (s.category === 'platform_action') return sgPlatformComplete(s);
  const whole = c => c && (c.kind === 'structured' ? Array.isArray(c.fields)
    : c.kind === 'text' && typeof c.diff === 'string' && 'before' in c && 'after' in c);
  if (!Array.isArray(preview?.changes) || !preview.changes.length || !preview.changes.every(whole)) return false;
  const effects = (s.preview.effects || []).map(e => typeof e === 'string' ? e : e?.description).filter(e => typeof e === 'string');
  const proposal = sgProposal(s, effects);
  return !proposal || proposal.ok;
}

function sgCreateView(options) {
  const sg = {
    slug: null, projectId: null, generation: 0, mount: null, session: null,
    items: new Map(), order: [], selected: null, selections: new Map(),
    verified: new Map(), detailErrors: new Map(), detailRequest: 0, detailLoading: null,
    nextCursor: null, loading: false, loaded: false,
    listRequest: 0, error: null, changed: new Set(), provisional: new Set(), ...sgShared,
  };
  const active = options.active;
  const workspace = options.workspace || (() => state.project);
  const questionPrefix = `q${++sgQuestionViewSequence}-`;
  const messageEdits = new Map(), reviewEdits = new Map(), ownedWrites = new Set();
  const capture = () => ({slug: sg.slug, generation: sg.generation, mount: sg.mount});
  const mounted = c => c.slug === workspace() && c.slug === sg.slug && c.generation === sg.generation && c.mount === sg.mount
    && c.mount && c.mount.isConnected;
  const current = c => active() && mounted(c);
  const here = slug => workspace() === slug && sg.slug === slug;
  const make = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const button = (className, text) => Object.assign(make('button', className, text), {type: 'button'});
  const btn = (className, action, label, off, extra = '') =>
    `<button type="button" class="${className}" data-sg="${action}"${extra}${off ? ' disabled' : ''}>${label}</button>`;
  const rowOf = id => sg.mount && [...sg.mount.querySelectorAll('.sg-row')].find(row => row.dataset.id === id);
  const projectOf = id => (state.projects || []).find(b => b.id === id || b.project_id === id);
  const path = (slug, id = '') => `${options.global ? '/root' : '/project/' + encodeURIComponent(slug)}/signoffs${id ? '/' + encodeURIComponent(id) : ''}`;
  const binding = s => `${s.id}:${s.proposal_revision}:${s.payload_hash}`;
  const boundTo = (s, bound) => !options.readOnly && s.id === bound.signoff_id && s.proposal_revision === bound.proposal_revision
    && s.payload_hash === bound.payload_hash && !!bound.actionable;
  const expected = s => s.actionable !== false && (!options.expectedBinding || !s.superseded_by_id && boundTo(s, options.expectedBinding));
  const expertExpected = s => !!s && s.operation_name === 'expert_message_send' && !s.superseded_by_id && (!options.expectedBinding || !options.readOnly && s.id === options.expectedBinding.signoff_id && s.proposal_revision === options.expectedBinding.proposal_revision && s.payload_hash === options.expectedBinding.payload_hash && !!options.expectedBinding.actionable);
  const expertRetryable = s => expertExpected(s) && s.state === 'failed' && s.error?.retryable === true && s.decision_state !== 'rejected' && (!s.decision || s.decision.kind === 'approve');
  const serverSettled = (receipt, s) => receipt.action === 'retry'
    ? s.state !== 'failed' || s.status_revision !== receipt.body.expected_status_revision : s.state !== 'pending';
  const owner = () => sg.session && sg.session.principal_kind === 'human' && sg.session.is_owner === true && sg.session.principal_id;
  const busyKey = (slug, s) => `${sgIsQuestionnaire(s) ? 'questions:' + owner() + ':' + (s.review_project_id || 'global') : slug}:${binding(s)}`;
  const draftKey = s => {
    if (!owner() || !(sg.projectId || options.global)) return null;
    const bound = options.expectedBinding;
    return `sgdraft:${owner()}:${options.global ? 'scope:global' : sg.projectId}:${bound ? `${bound.signoff_id}:${bound.proposal_revision}:${bound.payload_hash}` : binding(s)}`;
  };
  const questionKey = s => owner() ? `sgquestions:${owner()}:${s.review_project_id || 'global'}:${binding(s)}` : null;
  const isAuth = error => error && ([401, 403].includes(error.httpStatus) || /^(unauthorized|forbidden|authentication_required|owner_required)$/.test(error.code));
  const offered = s => s.state === 'pending' && !!owner() && sgCompletePreview(s) && !s.superseded_by_id;
  const reviewable = s => expected(s) && sg.verified.get(s.id) === s.status_revision && sgCompletePreview(s) && owner()
    && !sg.error && !sg.detailErrors.get(s.id) && !s.superseded_by_id;
  // feedback fields that start one line tall and grow
  const fits = s => s.input && (options.inline || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s)
    || sgIsAcknowledge(s) || sgIsQuestionnaire(s));
  const stamp = value => value && !isNaN(new Date(value)) ? sjDateTime(new Date(value)) : '';
  const age = value => {
    const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000));
    if (!Number.isFinite(minutes)) return '';
    if (minutes < 60) return minutes < 1 ? 'Just now' : `${minutes}m ago`;
    return minutes < 1440 ? `${Math.floor(minutes / 60)}h ago` : `${Math.floor(minutes / 1440)}d ago`;
  };
  const invalidate = () => { sg.listRequest++; sg.detailRequest++; sg.loading = false; sg.detailLoading = null; };
  const drop = id => { sg.items.delete(id); sg.order = sg.order.filter(key => key !== id); };
  const clearItems = () => { sg.items.clear(); sg.order = []; sg.verified.clear(); };
  const choose = id => { sg.selected = id; sg.selections.set(sg.slug, id); };
  const accept = s => { sg.verified.set(s.id, s.status_revision); sg.detailErrors.delete(s.id); };
  const renderAll = () => sgViews.forEach(peer => peer.render());
  const refreshPeers = () => sgViews.forEach(peer => { if (peer !== view) peer.refresh(); });
  const claim = (key, receipt = {key, loading: true}) => { ownedWrites.add(key); sg.busy.set(key, receipt); };
  const decisionBody = s => ({proposal_revision: s.proposal_revision, payload_hash: s.payload_hash,
    expected_status_revision: s.status_revision, idempotency_key: newRequestId()});
  const receiptFor = (slug, s, action, body, key = busyKey(slug, s)) => ({key, slug, projectId: s.review_project_id || null,
    id: s.id, binding: binding(s), draftKey: sgIsQuestionnaire(s) ? questionKey(s) : draftKey(s), action, body, unknown: false});
  const isRevisionOf = (next, s) => next && next.supersedes_id === s.id && next.operation_name === s.operation_name
    && next.review_project_id === s.review_project_id;
  const rebind = (id, next) => {
    if (options.expectedBinding?.signoff_id === id) options.expectedBinding = {signoff_id: next.id,
      proposal_revision: next.proposal_revision, payload_hash: next.payload_hash, actionable: next.actionable !== false};
  };
  // reads started before an edit must not bring the old card back
  const supersede = (id, next) => {
    invalidate();
    drop(id);
    sg.verified.delete(id);
    merge(next);
    choose(next.id);
    sg.verified.set(next.id, next.status_revision);
  };
  // the selected detail counts as read once it is actually on screen
  let readTarget = null, readVisible = false;
  const readObserver = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver(entries => {
    for (const entry of entries) if (entry.target === readTarget) readVisible = entry.isIntersecting;
    markSelectedRead();
  });
  function markSelectedRead() {
    if (!active() || !sg.mount?.isConnected) return;
    const item = sg.items.get(sg.selected), detail = rowOf(sg.selected)?.querySelector('.sg-detail');
    if (detail !== readTarget) {
      readObserver?.disconnect();
      readTarget = detail;
      readVisible = !readObserver;
      if (detail) readObserver?.observe(detail);
    }
    if (readVisible && detail && item && !sg.error && !sg.detailErrors.has(item.id) && sg.verified.get(item.id) === item.status_revision
      && sgCompletePreview(item) && typeof attentionQueue !== 'undefined') attentionQueue.signoffViewed(item, detail);
  }
  document.addEventListener('visibilitychange', markSelectedRead);
  window.addEventListener('focus', markSelectedRead);
  // no private content outlives a denial in a record thread, and older reads cannot bring it back
  const dropDenied = error => {
    if (!options.dropOnDenied || !SG_DENIED_CODES.includes(error?.code)) return false;
    sg.generation++;
    invalidate();
    clearItems();
    sg.selected = null;
    sg.detailErrors.clear();
    sg.error = error;
    render();
    options.onUnavailable?.(error);
    return true;
  };
  const conversationSource = (id, projectId) => ({type: 'signoff', id,
    project: options.global ? projectOf(projectId)?.slug || null : sg.slug});
  const errorHtml = (error, action) => `<div class="sg-error" role="alert"><span>${esc(error.message || error)}</span>${action ? btn('btn-line btn-sm sg-command', action, 'Retry') : ''}</div>`;
  const resizeMessages = () => {
    if (!active()) return;
    sg.mount?.querySelectorAll('.sg-message-editor').forEach(fitMessage);
    sg.mount?.querySelectorAll(options.inline ? '.sg-feedback:not(.sg-decision-feedback)'
      : '.sg-draft-feedback .sg-feedback, .sg-question-notes').forEach(fitFeedback);
  };
  window.addEventListener('resize', resizeMessages);
  const canEditMessage = s => expected(s) && sgCompletePreview(s) && sgMessageValues(s)
    && Object.keys(sgMessageValues(s)).some(key => s.editable_fields?.includes(key))
    && s.state === 'pending' && !s.superseded_by_id && owner() && !sg.error && !sg.detailErrors.has(s.id)
    && sg.verified.get(s.id) === s.status_revision && !sg.busy.has(busyKey(sg.slug, s));
  // A fitted field is refitted when its width changes or a font loads, or its wrapped last lines get cut off.
  const fittedWidths = new WeakMap();
  const fitField = field => (field.classList.contains('sg-message-editor') ? fitMessage : fitFeedback)(field);
  const widthObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
    for (const {target, contentRect: {width}} of entries) {
      if (fittedWidths.get(target) === width) continue;
      fittedWidths.set(target, width);
      if (target.isConnected && width) fitField(target);
    }
  }) : null;
  const refitAll = () => sg.mount?.querySelectorAll('.sg-message-editor, .sg-feedback, .sg-question-notes')
    .forEach(field => { if (fittedWidths.has(field) && field.offsetParent) fitField(field); });
  document.fonts?.addEventListener?.('loadingdone', refitAll);
  const watchWidth = field => {
    if (!widthObserver || fittedWidths.has(field)) return;
    fittedWidths.set(field, field.getBoundingClientRect().width ? null : 0);
    widthObserver.observe(field);
  };
  // measuring collapses the field for a moment, and the browser does not restore the scroll positions it pulls up
  const keepScroll = (field, fit) => {
    watchWidth(field);
    const kept = [];
    for (let node = field.parentElement; node; node = node.parentElement) if (node.scrollTop) kept.push([node, node.scrollTop]);
    fit();
    for (const [node, top] of kept) if (node.scrollTop !== top) node.scrollTop = top;
  };
  const fitFeedback = field => keepScroll(field, () => {
    field.style.height = '';
    if (field.offsetParent && field.scrollHeight > field.clientHeight)
      field.style.height = field.scrollHeight + field.offsetHeight - field.clientHeight + 'px';
  });
  const fitMessage = field => keepScroll(field, () => { field.style.height = 'auto'; field.style.height = field.scrollHeight + 'px'; });
  function questionDraft(s) {
    const key = questionKey(s), blank = () => ({answers: sgQuestionAnswers(s, []), errors: {}, conflict: ''});
    if (!key) return blank();
    if (!sg.questionDrafts.has(key)) sg.questionDrafts.set(key, blank());
    return sg.questionDrafts.get(key);
  }
  function questionChanged(s) {
    const draft = questionDraft(s);
    draft.errors = {};
    draft.conflict = '';
    renderAll();
  }
  function questionGroup(s, q) {
    const id = `sg-question-${questionPrefix}${s.id}-${q.id}`, choosing = q.selection_mode !== 'none';
    const group = make('fieldset', 'sg-question');
    group.dataset.questionId = q.id;
    const legend = make('legend', '', q.required ? q.prompt : `${q.prompt} (optional)`);
    legend.id = id;
    const explanation = make('div', 'sg-question-explanation');
    explanation.innerHTML = q.explanation ? sgRichText(q.explanation) : '';
    explanation.hidden = !q.explanation;
    const guidance = make('p', 'sg-notice', q.notes_required && choosing ? 'Add a few words with your choice.' : '');
    guidance.hidden = !guidance.textContent;
    const choices = make('div', 'sg-question-choices');
    choices.setAttribute('role', q.selection_mode === 'single' ? 'radiogroup' : 'group');
    choices.setAttribute('aria-labelledby', id);
    const {caption, field} = sgAnswerTextField(choosing ? 'Something else' : 'Your answer', id + '-notes', 'sg-feedback sg-question-notes', 8000);
    caption.hidden = true;
    field.placeholder = choosing ? 'Something else…' : 'Your answer';
    field.removeAttribute('maxlength');  // code points are checked on Submit; maxlength counts UTF-16 units
    field.dataset.questionNotes = q.id;
    field.setAttribute('aria-describedby', id + '-error');
    const error = make('p', 'sg-question-error');
    error.id = id + '-error';
    error.setAttribute('role', 'alert');
    const notNow = button('sg-reject sg-question-not-now', 'Not now');
    notNow.dataset.questionNotNow = q.id;
    group.append(legend, explanation, guidance, choices, caption, field, notNow, error,
      make('p', 'sg-question-saved'), make('p', 'sg-question-retained'));
    return group;
  }
  function paintQuestions(detail, s, canReview, busy) {
    let host = detail.querySelector('.sg-questions');
    if (!sgQuestionFormValid(s)) { host?.remove(); return; }
    if (!host) {
      host = make('div', 'sg-questions sg-content');
      host.innerHTML = '<p class="sg-question-progress sg-notice" role="status"></p><div class="sg-question-fields"></div>';
      detail.querySelector('.sg-preview').after(host);
    }
    const draft = questionDraft(s), final = s.state === 'answered', locked = !canReview || !!busy || s.state !== 'pending';
    const savedValid = final && sgQuestionDecisionValid(s);
    const answers = savedValid ? sgQuestionAnswers(s, s.decision.answers) : draft.answers;
    const retained = !!draft.conflict || s.state !== 'pending' && draft.answers.some(a => a.not_now || a.notes || a.selected_choices.length)
      && !sgQuestionMatches(s, draft.answers);
    const say = (node, text) => { node.textContent = text; node.hidden = !text; };
    say(host.querySelector('.sg-question-progress'), draft.conflict
      || (retained ? 'This request is closed. Your unsubmitted answers are kept here.' : draft.errors._form || ''));
    const fields = host.querySelector('.sg-question-fields');
    const summary = (q, a) => a.not_now ? 'Not now' : !a.selected_choices.length && !a.notes.trim() ? 'Not answered (optional)'
      : [q.choices.filter(c => a.selected_choices.includes(c.id)).map(c => c.label).join(', '), a.notes].filter(Boolean).join('\n');
    s.input.questions.forEach((q, index) => {
      const a = answers[index];
      let group = [...fields.children].find(node => node.dataset.questionId === q.id);
      if (!group) fields.append(group = questionGroup(s, q));
      const part = name => group.querySelector('.sg-question-' + name);
      const field = part('notes'), choices = part('choices');
      field.hidden = final;
      choices.hidden = final || q.selection_mode === 'none';
      if (field.value !== a.notes) field.value = a.notes;
      field.readOnly = locked || !!a.not_now;
      field.disabled = !!a.not_now;
      field.setAttribute('aria-required', String(!a.not_now && q.required && (q.selection_mode === 'none' || q.notes_required)));
      const notNow = group.querySelector('[data-question-not-now]');
      notNow.hidden = final;
      notNow.disabled = locked;
      notNow.setAttribute('aria-pressed', String(!!a.not_now));
      const role = q.selection_mode === 'single' ? 'radio' : 'checkbox', off = locked || a.not_now ? ' disabled' : '';
      html(choices, q.choices.map(c => `<button type="button" class="sg-choice" role="${role}" aria-checked="${a.selected_choices.includes(c.id)}" data-question-choice="${esc(c.id)}"${off}><span class="sg-choice-name">${esc(c.label)}</span><span class="sg-choice-explanation">${esc(c.explanation)}</span></button>`).join(''));
      const error = part('error');
      say(error, final ? '' : draft.errors[q.id] || '');
      field.setAttribute('aria-invalid', String(!error.hidden));
      choices.setAttribute('aria-describedby', error.id);
      const saved = part('saved'), copy = part('retained');
      saved.hidden = !final;
      saved.textContent = !final ? '' : savedValid ? summary(q, a) : 'Saved answer unavailable. Reload this Signoff.';
      copy.hidden = !final || !retained;
      copy.textContent = copy.hidden ? '' : 'Your unsubmitted answer: ' + summary(q, draft.answers[index]);
      fitFeedback(field);
    });
  }
  function disposeBrowserTab(host) {
    host?._sgFull?.close(false);
    host?._sgCard?.dispose();
    if (host) host._sgCard = null;
  }
  // The shared live view on this Signoff's tab (a chip without it); a repaint of the same tab keeps it mounted.
  function paintBrowserTab(detail, s) {
    let host = detail.querySelector('.sg-browser-tab');
    if (!sgIsBrowserAction(s) || s.state !== 'pending') { disposeBrowserTab(host); host?.remove(); return; }
    if (host?._sgFull) { host._sgFit?.refit(); return; }
    const tab = s.tab;
    const available = tab?.available === true && typeof tab.agent_id === 'string' && typeof tab.tab_id === 'string';
    const live = available && typeof agliveMount === 'function';
    const chip = available && !live && typeof chatViewTabButton === 'function' && typeof chatViewTabTarget === 'function'
      && !!chatViewTabTarget(tab);
    // page and agent names come from outside: set as text only
    const signature = live ? JSON.stringify(['live', tab.agent_id, tab.tab_id])
      : chip ? JSON.stringify([tab.agent_id, tab.tab_id, tab.label ?? '', tab.agent_label ?? '']) : 'closed';
    if (!host) { host = make('div', 'sg-browser-tab'); detail.querySelector('.sg-preview').after(host); }
    if (host._sgTab === signature) { host._sgFit?.refit(); return; }
    disposeBrowserTab(host);
    host._sgTab = signature;
    if (live) mountLive(host, detail, tab, signature);
    else if (chip) { const card = chatViewTabButton(tab); host.replaceChildren(card.el); host._sgCard = card; }
    else host.replaceChildren(make('p', 'sg-notice', 'This tab is no longer open.'));
  }
  function mountLive(host, detail, tab, signature) {
    const stops = [];
    let disposed = false;
    const dispose = () => { disposed = true; stops.splice(0).forEach(stop => stop()); };
    host._sgCard = {dispose};
    host.replaceChildren();
    if (typeof sgFitLive === 'function') { host._sgFit = sgFitLive(host, () => sgLiveScroller(host)); stops.push(host._sgFit.stop); }
    // a replaced or hidden row closes the stream at the next picture
    const alive = () => { if (!disposed && !(host.isConnected && host._sgTab === signature && !detail.hidden)) dispose(); return !disposed; };
    const expand = typeof sgLiveFull === 'function' ? tabId => {
      if (host._sgFull) return;
      disposeBrowserTab(host);
      host.replaceChildren(make('p', 'sg-notice', 'This tab is open full screen.'));
      host._sgFull = sgLiveFull({...tab, tab_id: typeof tabId === 'string' && tabId ? tabId : tab.tab_id}, {
        alive: () => host.isConnected && !detail.hidden,
        onClose: repaint => { host._sgFull = null; host._sgTab = null; if (repaint && host.isConnected) renderAll(); }});
    } : null;
    const onDispose = stop => { if (disposed) stop(); else stops.push(stop); };
    void agliveMount(tab.agent_id, host, {current: alive, onDispose, tab: tab.tab_id, expand});
  }
  const laterButton = (s, off) => sgSnoozed(s) ? '' : btn('sg-later', 'later', 'Later', off);
  const saveLabel = edit => edit.saving ? 'Saving…' : edit.receipt ? 'Retry save' : 'Save';
  function paintDraftReview(detail, s, canReview, busy) {
    let host = detail.querySelector('.sg-draft-review');
    if (!sgIsDraftReview(s)) { host?.remove(); return; }
    if (!host) {
      host = make('div', 'sg-draft-review sg-content sg-email');
      host.innerHTML = (s.input.audience === 'external' ? '<p class="sg-notice sg-draft-audience">External: written for someone outside Qorqbot</p>' : '')
        + '<div class="sg-draft-fields"></div><p class="sg-draft-status sg-notice" role="status"></p>';
      detail.querySelector('.sg-preview').after(host);
    }
    const edit = reviewEdits.get(s.id), stale = edit && edit.revision !== s.status_revision;
    const values = edit?.values || s.decision?.draft_values || sgDraftValues(s);
    const fields = host.querySelector('.sg-draft-fields');
    for (const spec of s.input.draft_fields) {
      // existing fields are reused so focus survives a repaint
      let field = [...fields.querySelectorAll('[data-sg-draft-field]')].find(f => f.dataset.sgDraftField === spec.id);
      if (!field) {
        const group = make('div', 'sg-draft-field' + (spec.multiline === false ? ' sg-content-row' : ''));
        if (spec.multiline !== false) group.dataset.draftMultiline = 'true';
        const control = sgAnswerTextField(spec.label, `sg-draft-${s.id}-${spec.id}`, 'sg-text sg-message-editor sg-draft-editor', 16000);
        field = control.field;
        field.dataset.sgDraftField = spec.id;
        group.append(control.caption, field);
        fields.append(group);
      }
      if (field.value !== values[spec.id]) field.value = values[spec.id];
      field.readOnly = !canReview || s.state !== 'pending' || !!busy || !!edit?.saving || !!edit?.receipt;
      field.setAttribute('aria-required', String(!!spec.required));
      if (field.offsetParent) fitMessage(field); else watchWidth(field);
    }
    host.querySelector('.sg-draft-status').textContent = edit?.error
      || (stale ? 'This draft changed elsewhere. Discard your edits to load the latest version, or choose Keep my edits.' : '');
  }
  function reviewEditControls(s, canReview, busy) {
    const edit = reviewEdits.get(s.id);
    const stale = edit.revision !== s.status_revision, locked = !!busy || edit.saving, open = canReview && s.state === 'pending';
    return `<div class="sg-actions">${btn('sg-approve sg-primary-action', 'save-draft', saveLabel(edit), locked || stale && !edit.receipt || !open)}${btn('sg-reject', 'discard-draft', 'Discard', locked || edit.receipt)}${stale && open && !edit.receipt ? btn('sg-reject', 'rebase-draft', 'Keep my edits') : ''}</div>`;
  }
  function saveStart(edit) { edit.saving = true; edit.error = ''; render(); }
  function saveEnd(edit, c) { edit.saving = false; if (current(c)) render(); }
  // A refused save drops its request; a lost response keeps it, so retrying sends the identical one.
  function saveFailed(edit, c, error, refused, lost) {
    if (error.code && error.code !== 'invalid_response') {
      edit.error = error.message || 'Could not save. Your text is kept.';
      edit.receipt = null;
      if (current(c)) refused(error.details?.signoff);
    } else edit.error = lost;
  }
  async function saveReviewDraft(s) {
    const edit = reviewEdits.get(s.id);
    if (!edit || edit.saving || !edit.receipt && (edit.revision !== s.status_revision || s.state !== 'pending')) return;
    const problem = sgDraftProblem(s, edit.values);
    if (problem) { edit.error = problem; render(); return; }
    const c = capture();
    edit.receipt ||= {values: {...edit.values}, proposal_revision: s.proposal_revision, payload_hash: s.payload_hash,
      expected_status_revision: edit.revision, idempotency_key: newRequestId()};
    saveStart(edit);
    try {
      const next = coreData(await post(path(c.slug, s.id) + '/draft', edit.receipt)).signoff;
      if (!next || next.id !== s.id || binding(next) !== binding(s) || next.review_project_id !== s.review_project_id || !next.draft_review)
        throw new Error('The saved draft could not be verified.');
      reviewEdits.delete(s.id);
      if (current(c)) { invalidate(); merge(next); accept(next); }
      refreshPeers();
    } catch (error) {
      saveFailed(edit, c, error, returned => {
        if (returned) { merge(returned); sg.verified.set(s.id, returned.status_revision); } else void loadDetail(s.id, true);
      }, 'The response was lost. Retry save to check the same version.');
    } finally { saveEnd(edit, c); }
  }
  const readReference = (slug, id) => sgReadSignoff(path(slug), id, s => !options.expectedBinding && !messageEdits.has(s.id));
  async function readSession() {
    if (sg.session) return;
    const session = await loadSession();
    if (!session) throw failureError('network_unavailable');
    sg.session = session;
  }
  function authLost(error) {
    if (!isAuth(error)) return;
    sg.session = null;
    void loadSession(true);
  }
  function paintMessageEditor(detail, s) {
    const edit = messageEdits.get(s.id), enabled = canEditMessage(s);
    if (!edit && !enabled) return;
    const values = sgMessageValues(s);
    if (!values) return;
    for (const block of detail.querySelectorAll('[data-sg-edit-field]')) {
      const key = block.dataset.sgEditField;
      if (!s.editable_fields?.includes(key) && !edit) continue;
      let field = block;
      if (block.tagName !== 'TEXTAREA') {
        field = make('textarea', 'sg-text sg-message-editor');
        field.dataset.sgEditField = key;
        field.rows = 1;
        field.value = values[key];
        field.setAttribute('aria-label', SG_MESSAGE_RENDERERS.get(s.operation_name)?.fieldLabels?.[key]
          || (key === 'text' ? 'WhatsApp message text' : key === 'subject' ? 'Email subject' : 'Email body'));
        field.spellcheck = true;
        field.onfocus = () => startEdit(s.id);
        block.replaceWith(field);
      }
      field.readOnly = !edit || !!edit.saving || !!edit.receipt;
      field.dataset.editable = enabled ? 'true' : 'false';
      field.removeAttribute('title');
      if (edit && field.value !== edit.values[key]) field.value = edit.values[key];
      fitMessage(field);
    }
  }
  function startEdit(id) {
    const item = sg.items.get(id);
    if (!item || messageEdits.has(id) || !canEditMessage(item)) return;
    const values = sgMessageValues(item);
    messageEdits.set(id, {values: {...values}, original: {...values}, binding: binding(item), revision: item.status_revision,
      error: '', saving: false, receipt: null});
    render();
  }
  function messageEditControls(s) {
    const edit = messageEdits.get(s.id);
    const stale = edit.binding !== binding(s) || edit.revision !== s.status_revision || s.state !== 'pending' || s.superseded_by_id;
    const note = edit.error || (stale ? 'This proposal changed. Your text is kept; discard to load the current proposal.' : '');
    return `<p class="sg-notice" role="status">${esc(note)}</p><div class="sg-actions">${btn('sg-approve sg-primary-action', 'save-message', saveLabel(edit), edit.saving || stale && !edit.receipt)}${btn('sg-reject', 'cancel-message', 'Discard', edit.saving || edit.receipt)}</div>`;
  }
  async function saveMessage(s) {
    const edit = messageEdits.get(s.id);
    if (!edit || edit.saving) return;
    if (!edit.receipt && (!canEditMessage(s) || edit.binding !== binding(s) || edit.revision !== s.status_revision)) return;
    const changes = Object.fromEntries(Object.entries(edit.values).filter(([key, value]) => value !== edit.original[key]));
    for (const [key, value] of Object.entries(changes)) {
      const problem = sgMessageFieldError(s, key, value);
      if (problem) { edit.error = problem; render(); return; }
    }
    if (!edit.receipt && !Object.keys(changes).length) { messageEdits.delete(s.id); render(); return; }
    const c = capture();
    edit.receipt ||= {changes, proposal_revision: s.proposal_revision, payload_hash: s.payload_hash,
      expected_status_revision: edit.revision, idempotency_key: newRequestId()};
    saveStart(edit);
    try {
      const next = coreData(await post(path(c.slug, s.id) + '/amend', edit.receipt)).signoff;
      if (!isRevisionOf(next, s)) throw new Error('The saved revision could not be verified. Retry save to check it.');
      messageEdits.delete(s.id);
      rebind(s.id, next);
      if (current(c)) { supersede(s.id, next); render(); }
      refreshPeers();
      if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
    } catch (error) {
      saveFailed(edit, c, error, returned => { if (returned) merge(returned); }, 'The response was lost. Retry save to check the same edit.');
    } finally { saveEnd(edit, c); }
  }
  function html(el, value) {
    if (!el || el._sgHtml === value) return;
    // earlier messages the owner opened stay open across repaints
    const open = [...el.querySelectorAll('.sg-earlier')].map(fold => fold.open);
    el.innerHTML = value;
    el._sgHtml = value;
    if (open.includes(true)) el.querySelectorAll('.sg-earlier').forEach((fold, i) => { fold.open = !!open[i]; });
  }
  function draft(s) {
    const key = draftKey(s);
    if (!key) return '';
    if (!sg.drafts.has(key)) sg.drafts.set(key, '');
    return sg.drafts.get(key);
  }
  function saveDraft(key, value) {
    if (!key) return;
    sg.drafts.set(key, value);
    sgViews.forEach(peer => peer.syncDraft(key, value));
  }
  function merge(item) {
    if (!item?.id || !SG_STATE_LABELS[item.state]) return false;
    if (item.state !== 'pending') sg.notSaved.delete(item.id);
    const old = sg.items.get(item.id);
    if (old?.status_revision > item.status_revision) return false;
    if (old?.payload_hash && binding(old) !== binding(item) && !options.expectedBinding) {
      sg.verified.delete(item.id);
      sg.detailErrors.set(item.id, new Error('The proposal binding changed. Reload the proposal.'));
      return false;
    }
    if (!old) sg.order.push(item.id);
    // send results change without a new revision, and these two fields vanish when they no longer apply
    const next = {...old, ...item};
    for (const field of ['outcome', 'held_until']) if (!(field in item)) delete next[field];
    sg.items.set(item.id, next);
    return true;
  }
  function previewHtml(s) {
    const {preview} = s;
    if (s.platform?.available === false)
      return '<p class="sg-notice">This action’s integration is no longer installed. This is saved history; execution is disabled.</p>'
        + (preview?.rationale ? `<div class="sg-rationale">${sgRichText(preview.rationale)}</div>` : '')
        + (Array.isArray(preview?.changes) ? sgChangesHtml(preview) : '');
    if (s.category === 'platform_action') return sgPlatformPreview(s);
    if (s.input) {
      if (!sgIsAcknowledge(s)) {
        const heading = sgIsBrowserAction(s) ? `<h3 class="sg-browser-heading">${s.state === 'pending' ? 'Browser action needed' : 'Browser action'}</h3>` : '';
        return heading + sgInputExplanation(s.input.explanation);
      }
      const report = sgReportHtml(s.input.explanation, options.focusLayout && options.item ? s.id : null);
      return report + (s.request_key === 'daily-report' && typeof ownerTimelineReportMount === 'function'
        ? `<section class="sg-report-timeline" data-report-timeline data-until="${esc(s.created_at || '')}" aria-label="Timeline of this report"></section>` : '');
    }
    if (!Array.isArray(preview?.changes)) return '';
    const effects = (preview.effects || []).map(e => typeof e === 'string' ? e : e?.description).filter(e => typeof e === 'string');
    const proposal = sgProposal(s, effects), {html: warning, preview: rest} = sgSendWarning(preview);
    const shown = c => !(c?.resource && (proposal.hiddenResources || []).includes(c.resource.resource_type));
    const content = warning + sgSendTimeHtml(s) + (!proposal ? sgChangesHtml(rest)
      : proposal.html + (proposal.ok ? sgChangesHtml({...rest, changes: rest.changes.filter(shown)}) : ''));
    const why = preview.rationale
      ? `<div class="sg-rationale"><h3>${s.proposer_agent_id ? "Agent's explanation" : "Proposer's explanation"}</h3>${sgRichText(preview.rationale)}</div>` : '';
    // a message comes first; an unnamed change is explained before its fields
    const legacy = s.legacy_review_routing ? '<p class="sg-notice">Created under previous review routing.</p>' : '';
    return `${legacy}${proposal ? content + why : why + content}${sgFactsHtml(preview)}`;
  }
  function appliedRefresh(s, slug) {
    const key = busyKey(slug, s);
    if (s.state !== 'applied' || sg.refreshed.has(key) || workspace() !== slug) return;
    sg.refreshed.add(key);
    if (['project_archive', 'project_create'].includes(s.operation_name)) loadProject({preserveNavigation: true});
    if (options.global) return;
    if (typeof refreshTasksSoon === 'function') refreshTasksSoon();
    if (typeof refreshSideSoon === 'function') refreshSideSoon();
  }
  // Views with onResolved drop a decided card before the server answers, except one showing a live browser tab.
  const instantView = () => typeof options.onResolved === 'function';
  const liveBrowserMounted = s => {
    if (!sgIsBrowserAction(s)) return false;
    const host = rowOf(s.id)?.querySelector('.sg-browser-tab');
    return !!(host?._sgCard || host?._sgFull);
  };
  function leaveAtOnce(receipt, s) {
    Object.assign(receipt, {instant: true, resolvedNotified: true,
      noun: sgDecisionNoun(receipt.body.draft_answer || receipt.action, s), keepalive: sgKeepalive(receipt.body)});
    sg.notSaved.delete(s.id);
    sg.changed.delete(s.id);
    sgDetails.delete(s.id);
    const edit = receipt.body.draft_values && reviewEdits.get(s.id);
    if (edit) { edit.instant = true; sg.reviewKept.set(s.id, {values: {...edit.values}, revision: edit.revision}); }
  }
  const leaving = s => sg.busy.get(busyKey(sg.slug, s))?.instant === true;
  const sayHere = (text, more = {}) => say(text, {at: sg.mount?.isConnected ? sg.mount : document.querySelector('.agpad'), error: true, ...more});
  // A refused instant decision comes back marked and reopens; an owner typing elsewhere only gets a line with Open.
  function decisionRefused(receipt, error, form = false) {
    const {key, id, slug, noun} = receipt;
    sg.busy.delete(key);
    const edit = reviewEdits.get(id);
    if (edit) edit.instant = false;
    sg.notSaved.set(id, {error, form});
    if (typeof attentionQueue !== 'undefined') attentionQueue.signoffNotSaved?.(id);
    const onStrip = () => typeof attentionQueue !== 'undefined' && !!attentionQueue.openSignoff?.(id);
    const typing = document.activeElement?.matches?.('textarea, input, select, [contenteditable="true"]');
    if (typing || !onStrip()) sayHere(`${noun} not saved. ${error.message}`, {action: {label: 'Open',
      run: () => onStrip() || window.sgAttentionNavigate?.(slug === 'scope:global' ? null : slug, id)}});
    renderAll();
  }
  function seedRefused(s) {
    if (s.state !== 'pending') { sg.notSaved.delete(s.id); sg.reviewKept.delete(s.id); return; }
    const kept = sg.reviewKept.get(s.id), failed = sg.notSaved.get(s.id);
    if (kept && !reviewEdits.has(s.id))
      reviewEdits.set(s.id, {values: {...kept.values}, revision: kept.revision, saving: false, receipt: null, error: ''});
    if (failed && !failed.form) { sg.detailErrors.set(s.id, failed.error); sg.verified.delete(s.id); }
  }
  function messageRequired() {
    const row = rowOf(sg.selected), field = row?.querySelector('.sg-feedbackwrap .sg-feedback');
    if (!field) return;
    if (options.inline) row.classList.add('sg-open');
    if (!field.parentNode.querySelector('.sg-reason-missing')) {
      const note = elt('p', 'sg-reason-missing', 'Add a reason to reject.');
      note.id = `${field.id}-missing`;
      note.setAttribute('role', 'alert');
      field.after(note);
      field.setAttribute('aria-invalid', 'true');
      field.setAttribute('aria-describedby', note.id);
      field.addEventListener('input', () => {
        note.remove();
        field.removeAttribute('aria-invalid');
        field.removeAttribute('aria-describedby');
      }, {once: true});
    }
    field.focus({preventScroll: !!options.inline});
  }
  function addHistory(detail, s) {
    const history = make('details', 'sg-edit-history');
    history.innerHTML = '<summary>Message edit history</summary><p>Edited by the owner. The previous proposal is retained.</p><button type="button" class="btn-line btn-sm sg-command" data-previous-message>Show previous message</button><div class="sg-previous-message"></div>';
    detail.querySelector('.sg-preview').after(history);
    history.querySelector('button').onclick = async () => {
      const host = history.querySelector('.sg-previous-message');
      try {
        const previous = coreData(await api(path(sg.slug, s.supersedes_id))).signoff;
        if (previous?.id !== s.supersedes_id || previous.review_project_id !== s.review_project_id) throw new Error('History is unavailable.');
        const values = sgMessageValues(previous);
        host.textContent = values ? values.text ?? 'Subject: ' + values.subject + '\n\n' + values.body : 'History is unavailable.';
      } catch (e) { host.textContent = e.message; }
    };
  }
  function paintChoices(detail, s, canReview, busy) {
    const mode = s.input?.selection_mode;
    let markup = '';
    if (s.input && Array.isArray(s.input.choices) && mode !== 'none' && !sgIsBrowserAction(s) && !sgIsApproveReject(s)) {
      const chosen = sg.choices.get(draftKey(s)) || [];
      const picked = s.state === 'pending' ? chosen : s.decision?.selected_choices || [];
      const single = mode === 'single', titled = options.focusLayout && !sgIsAsk(s), titleId = `sg-choices-title-${esc(s.id)}`;
      const off = !canReview || busy || s.state !== 'pending' ? 'disabled' : '';
      const choice = (c, index) => {
        const marker = options.inline ? '' : `<span class="sg-choice-marker ${single ? 'sg-choice-letter' : 'sg-choice-ball'}" aria-hidden="true">${single ? String.fromCharCode(65 + index) : ''}</span>`;
        const explanation = options.inline ? '' : `<span aria-hidden="true">—</span>
          <span class="sg-choice-explanation" title="${esc(c.explanation)}">${esc(c.explanation)}</span>`;
        return `<button type="button" class="sg-choice" role="${single ? 'radio' : 'checkbox'}" aria-checked="${picked.includes(c.id)}" data-choice="${esc(c.id)}" ${off}>
          ${marker}
          <span class="sg-choice-name">${esc(c.label)}</span>${explanation}</button>`;
      };
      markup = `${titled ? `<h3 class="sg-choices-title" id="${titleId}">Choices</h3>` : ''}<div role="${single ? 'radiogroup' : 'group'}" ${titled ? `aria-labelledby="${titleId}"` : 'aria-label="Answer choices"'}>${s.input.choices.map(choice).join('')}</div>`;
    }
    html(detail.querySelector('.sg-choices'), markup);
  }
  function savedResponseHtml(s) {
    const {decision} = s;
    if (decision?.talk_first) return '<p class="sg-response-notes">Talk first</p>';
    if (!decision) return '';
    if (sgIsAcknowledge(s)) return `<p class="sg-meta">Acknowledged ${esc(stamp(decision.at))}</p>`;
    const notes = decision.message_id && !sgIsDraftReview(s) ? '' : decision.notes ?? decision.feedback ?? '';
    return `<p class="sg-response-notes">${esc(notes)}</p>${options.focusLayout ? '' : `<p class="sg-meta">Submitted ${esc(stamp(decision.at))}</p>`}`;
  }
  // Decision feedback is its own field, never a channel draft.
  function paintFeedback(detail, s, canReview, busy) {
    const feedback = detail.querySelector('.sg-feedbackwrap'), review = sgIsDraftReview(s);
    feedback.classList.toggle('sg-draft-feedback', review);
    const retained = review && reviewEdits.has(s.id) && s.state !== 'pending';
    if (!((s.state === 'pending' || retained) && sgCompletePreview(s) && owner() && !s.superseded_by_id
      && (!options.inline || s.input || s.rejection_requires_message))) { feedback.innerHTML = ''; return; }
    let field = feedback.querySelector('textarea');
    if (!field) {
      const id = `sg-feedback-${esc(s.id)}`;
      const ask = sgIsAsk(s), browser = sgIsBrowserAction(s), form = sgIsQuestionnaire(s), comment = sgIsAcknowledge(s) || form;
      const need = s.input ? (s.input.notes_required ? '(required)' : '(optional)')
        : s.rejection_requires_message ? '(required to reject)' : '(optional)';
      const unlabeled = !s.input || review || ask || browser || comment;
      const choices = Array.isArray(s.input?.choices) && s.input.choices.length && s.input.selection_mode !== 'none';
      const hint = browser || sgIsApproveReject(s) || review && !s.input.notes_required ? 'Add a note (optional)'
        : ask && !form ? (choices ? 'Something else…' : 'Your answer')
        : review ? 'Add a note…' : comment ? 'Add a comment…' : s.rejection_requires_message ? 'Add a reason to reject…' : 'Add a note…';
      const name = review ? 'Feedback' : comment ? 'Comment' : browser ? 'Note' : ask ? 'Answer' : 'Message to send with decision';
      feedback.innerHTML = (unlabeled ? '' : `<label class="sg-label" for="${id}">Answer ${need}</label>`)
        + `<textarea id="${id}" class="sg-feedback${!s.input ? ' sg-decision-feedback' : ''}" rows="${!s.input || fits(s) ? 1 : 3}"${!s.input ? ' wrap="off"' : ''} spellcheck="true"${unlabeled ? ` aria-label="${name} ${need}" placeholder="${hint}"` : ''}></textarea>`;
      field = feedback.querySelector('textarea');
      field.value = draft(s);
    }
    field.disabled = !retained && (!!busy || !canReview);
    field.readOnly = retained;
    if (fits(s)) fitFeedback(field);
  }
  function detailPaint(row, s) {
    const detail = row.querySelector('.sg-detail');
    const part = name => detail.querySelector('.sg-' + name);
    detail.hidden = s.id !== sg.selected;
    row.classList.toggle('sg-asks', sgIsAsk(s) || sgIsBrowserAction(s));
    row.querySelector('.sg-rowhead').setAttribute('aria-expanded', String(!detail.hidden));
    if (detail.hidden) {
      const tab = part('browser-tab');
      disposeBrowserTab(tab);
      if (tab) tab._sgTab = null;
      return;
    }
    const error = sg.detailErrors.get(s.id), busy = sg.busy.get(busyKey(sg.slug, s));
    const verified = sg.verified.get(s.id) === s.status_revision;
    const canReview = reviewable(s);
    if (verified && !messageEdits.has(s.id) && !reviewEdits.has(s.id)) options.onSelectedItem?.(s);
    if (!part('preview')) {
      detail.innerHTML = '<div class="sg-detail-body"><div class="sg-detailnotice"></div><div class="sg-attention-meta"></div><div class="sg-changed-host"></div><div class="sg-email-context"></div><div class="sg-preview"></div><div class="sg-attachments" hidden></div><div class="sg-choices"></div><div class="sg-savedresponse"></div><div class="sg-work" aria-label="Related work"></div></div><div class="sg-detail-footer"><div class="sg-feedbackwrap"></div><div class="sg-actionarea"></div></div>';
      if (!options.global && !options.inline) workRelatedChips(part('work'), sg.slug, 'signoffs', s.id);
    }
    const emailContext = part('email-context');
    if (s.email_context) historicalEmailMount(emailContext); else emailContext.replaceChildren();
    detail.setAttribute('aria-busy', String(!!busy || sg.detailLoading === s.id));
    const expertView = expertExpected(s) && ['approved', 'applied', 'failed'].includes(s.state);
    html(part('detailnotice'), !expected(s) && !expertView && options.expectedBinding
      ? '<p class="sg-notice">This question is read-only or has changed. Open the current change to review it.</p>'
      : error ? errorHtml(error, 'detail')
      : !verified ? `<p class="sg-notice">${sg.detailLoading === s.id ? 'Loading prepared change...' : 'This detail is out of date.'}</p>`
      : !sgCompletePreview(s) && s.platform?.available !== false
        ? errorHtml('The proposal could not be loaded completely. Reload it before approving.', 'detail') : '');
    const attention = s.attention || {};
    // Focus leaves priority flags and their author to Details
    const flags = options.focusLayout ? [] : [attention.urgent && 'Urgent', attention.blocking && 'Blocking'].filter(Boolean);
    const due = attention.deadline && sgInstant(attention.deadline);
    const meta = [flags.join(' · '), attention.reason, flags.length && `Set by ${attention.priority_updated_by_name || 'not recorded'}`,
      attention.deadline && `Deadline: ${relativeDueTime(attention.deadline)}${due ? ` (${due})` : ''}`,
      sgSnoozed(s) && `Returns ${relativeDueTime(attention.snoozed_until)}`].filter(Boolean).join(' · ');
    html(part('attention-meta'), meta ? `<p class="sg-notice">${esc(meta)}</p>` : '');
    // painted from the chip's row while the detail loads: nothing can be decided yet
    if (sg.provisional.has(s.id) && !verified) {
      html(part('preview'), '');
      html(part('actionarea'), s.state === 'pending' && !s.input
        ? `<div class="sg-actions">${btn('sg-approve sg-primary-action', 'approve', `${SVG_CHECK}Approve`, true)}${btn('sg-reject', 'reject', `${SVG_X}Reject`, true)}</div>` : '');
      return;
    }
    if (!messageEdits.has(s.id) || !part('message-editor'))
      html(part('preview'), sgEmailOutcomeHtml(s) + sgExpertOutcomeHtml(s) + previewHtml(s));
    const timeline = detail.querySelector('[data-report-timeline]');
    if (timeline && !timeline.dataset.mounted) void ownerTimelineReportMount(timeline);
    if (typeof sgAttachmentsMount === 'function') {
      if (options.inline) sgAttachmentsClear(part('attachments'));
      else sgAttachmentsMount(part('attachments'), part('preview'));
    }
    paintMessageEditor(detail, s);
    if (sgCompletePreview(s)) paintDraftReview(detail, s, canReview, busy);
    paintQuestions(detail, s, canReview, busy);
    paintBrowserTab(detail, s);
    if (!options.inline && s.preview?.owner_edit && !part('edit-history')) addHistory(detail, s);
    paintChoices(detail, s, canReview, busy);
    html(part('savedresponse'), savedResponseHtml(s));
    paintFeedback(detail, s, canReview, busy);
    const disabled = !canReview || !!busy ? ' disabled' : '';
    const actions = buttons => `<div class="sg-actions">${buttons}</div>`;
    let controls = '';
    // browser actions, approve/reject asks and draft reviews: two answers, sent with the note
    if (sgIsBrowserAction(s) || sgIsApproveReject(s) || sgIsDraftReview(s)) {
      const browser = sgIsBrowserAction(s), edit = sgIsDraftReview(s) && reviewEdits.get(s.id);
      const locked = disabled || edit && (edit.saving || edit.receipt || edit.revision !== s.status_revision);
      const answer = (className, value, label) => btn(className, 'respond', label, locked, ` data-answer="${value}"`);
      if (offered(s)) controls = actions(laterButton(s, disabled)
        + (browser ? answer('sg-reject', 'not_done', 'Could not do it') + answer('sg-approve sg-primary-action', 'done', 'Done')
          : answer('sg-reject', 'reject', `${SVG_X}Reject`) + answer('sg-approve sg-primary-action', 'approve', `${SVG_CHECK}Approve`)));
    } else if (s.input) {
      if (offered(s)) controls = actions(laterButton(s, disabled) + btn('sg-approve sg-primary-action', 'respond',
        sgIsAsk(s) ? 'Send' : sgIsAcknowledge(s) ? `${SVG_CHECK}Acknowledge` : 'Submit', disabled));
    } else {
      // a written note moves the highlight (and Ctrl+Enter) to Reject
      const noted = !!draft(s).trim(), amend = sgAmendAndApprove(s);
      if (offered(s)) controls = actions((!verified ? '' : laterButton(s, disabled)
        + btn(`sg-approve${noted ? '' : ' sg-primary-action'}`, 'approve', SVG_CHECK + esc(sgApproveLabel(s)), disabled)
        + (amend ? btn('sg-approve', 'amend-approve', esc(amend.label), disabled) : ''))
        + btn(`sg-reject${noted ? ' sg-primary-action' : ''}`, 'reject', `${SVG_X}Reject`, disabled));
    }
    if (busy?.unknown) controls += '<p class="sg-notice" role="status">The response was lost. Checking the saved decision...</p>'
      + btn('btn-line btn-sm sg-command', 'reconcile', 'Check decision', busy.checking);
    if (verified && !owner()) controls += '<p class="sg-notice">Signoff review requires an owner session.</p>';
    const note = text => `<p class="sg-notice">${text}</p>`;
    if (s.category === 'platform_action' && s.state !== 'pending') {
      const execution = s.platform?.execution || {};
      const pending = sg.executions.get(`${sg.slug}:${s.id}:execution`);
      const off = !verified || !owner() || !!sg.error || !!error || !!pending;
      const command = (action, label) => btn('btn-line btn-sm sg-command', action, label, off);
      const cancellation = sgPlatformCancellation(s);
      if (cancellation.canCancel) controls += command('cancel-execution', cancellation.label);
      if (cancellation.notice) controls += note(esc(cancellation.notice));
      if (!execution.historical && s.state === 'applied' && (execution.cancellation?.state === 'failed'
        || execution.error && execution.error.code !== 'external_failed' && ['failed', 'reconciliation_required'].includes(s.execution_state)))
        controls += command('retry-execution', 'Retry interrupted work');
      if (execution.error?.message) controls += note(esc(execution.error.message));
      if (execution.historical) controls += note('Imported history. Execution is disabled.');
      if (execution.cancellation) controls += note(`Cancellation: ${esc(execution.cancellation.outcome || execution.cancellation.state || 'requested')}`);
      if (execution.result?.url && /^https?:\/\//.test(execution.result.url))
        controls += `<p><a href="${esc(execution.result.url)}" target="_blank" rel="noopener">View result</a></p>`;
      if (pending) controls += note(pending.unknown ? 'Response lost. Check the saved execution request.' : 'Saving execution request…')
        + (pending.unknown ? '<button type="button" class="btn-line btn-sm sg-command" data-sg="check-execution">Check execution</button>' : '');
    } else if (s.state !== 'pending' && s.category !== 'platform_action' && s.execution?.error?.message
      && !(s.preview?.not_before && s.execution_state === 'canceled')) {  // the send-time line already says it
      controls += note(esc(s.execution.error.message));
    }
    if (s.state !== "pending" && s.error?.message && s.error.message !== s.execution?.error?.message) controls += `<div class="sg-error" role="alert"><span>${esc(s.error.message)}</span></div>`;
    if (s.held_until && owner()) {
      const held = !verified || busy || error || sg.error ? ' disabled' : '';
      controls += `<div class="sg-actions"><button type="button" class="sg-reject" data-sg="cancel-send"${held}>Cancel sending</button><button type="button" class="sg-approve sg-primary-action" data-sg="send-now"${held}>Send now</button></div>`;
    }
    if (expertRetryable(s) && owner()) controls += `<div class="sg-actions"><button type="button" class="sg-approve sg-primary-action" data-sg="retry"${!verified || sg.error || error || busy ? ' disabled' : ''}>Retry</button></div>`;
    const changedNote = sg.changed.has(s.id) && s.state === 'pending'
      ? '<p class="sg-notice sg-changed" role="status">This Signoff changed while you were reading it.</p>' : '';
    html(part('changed-host'), changedNote);
    html(part('actionarea'), messageEdits.has(s.id) ? messageEditControls(s)
      : reviewEdits.has(s.id) ? reviewEditControls(s, canReview, busy) : controls);
    if (verified && !detail._sgReady) { detail._sgReady = true; if (typeof uiSpeed !== 'undefined') uiSpeed.ready('signoff'); }
  }
  function newRow(s) {
    const row = make('article', 'sg-row mkcard'), detailId = `sg-detail-${esc(s.id)}`;
    row.dataset.id = s.id;
    row.innerHTML = `<button type="button" class="sg-rowhead" aria-expanded="false" aria-controls="${detailId}"><span class="sg-rowtitle"></span><span class="sg-state"></span><span class="sg-rowmeta"></span></button><div class="sg-row-actions"></div><div class="sg-detail" id="${detailId}" hidden></div>`;
    return row;
  }
  function rowPaint(row, s) {
    const part = name => row.querySelector('.sg-' + name);
    const heading = s.title || s.preview?.title || s.operation_name;
    row.dataset.state = s.state;
    // a blocking Signoff is framed red in every list
    row.classList.toggle('sg-row-blocking', s.state === 'pending' && !!s.attention?.blocking);
    part('rowtitle').textContent = heading;
    const status = () => esc(sgItemStatus(s, SG_STATE_LABELS));
    html(part('state'), options.inline ? `<span class="sg-state-tags">${status()}</span>`
      : `<span class="sg-state-tags">${sgAttentionTags(s) || (s.state === 'pending' ? '' : status())}</span>${s.state === 'pending' && sg.notSaved.has(s.id) ? '<span class="sg-not-saved">Not saved</span>' : ''}<time datetime="${esc(s.created_at)}" title="${esc(stamp(s.created_at))}">${esc(age(s.created_at))}</time>`);
    const project = state.projects.find(b => b.id === s.review_project_id || b.project_id === s.review_project_id);
    const portrait = project ? taskProjectLabel(project.name || project.slug)
      : s.review_project_id == null ? taskProjectLabel('Global', true) : taskProjectLabel('Unavailable project');
    const kind = sgIsDraftReview(s) ? 'Draft review' : sgIsAcknowledge(s) ? 'For your attention'
      : sgIsBrowserAction(s) ? 'Browser action' : 'Signoff';
    html(part('rowmeta'), options.inline ? `<span class="sg-inline-kind">${kind}</span>${portrait}` : portrait);
    row.dataset.input = s.input ? '1' : '';
    row.dataset.kind = sgIsAcknowledge(s) ? 'acknowledge' : '';
    if (options.inline) {
      row.classList.add('sg-open');
      const icon = s.operation_name === 'expert_message_send' ? aicon('zap', 'currentColor', 17)
        : sgIsEmail(s) ? aicon('mail', 'currentColor', 17)
        : ['preference_set', 'skill_rule_set'].includes(s.operation_name) ? aicon('brain', 'currentColor', 17)
        : s.operation_name?.startsWith('calendar_event_') ? T_VIEW_ICON.calendar
        : SG_MESSAGE_RENDERERS.get(s.operation_name)?.message || /message/.test(s.operation_name) ? RW_CHAT_ICON : T_VIEW_ICON.signoffs;
      part('rowtitle').innerHTML = `<span class="sg-reference-icon" aria-hidden="true">${icon}</span><span>${esc(heading)}</span>`;
    }
    const quickReview = expected(s) && s.state === 'pending' && !s.input && owner() && !s.superseded_by_id;
    const ready = quickReview && !messageEdits.has(s.id) && !sg.error && !sg.detailErrors.has(s.id) && !sg.busy.has(busyKey(sg.slug, s));
    const quick = part('row-actions');
    html(quick, quickReview ? `<div class="sg-actions">${btn('sg-reject', 'reject', `${SVG_X}Reject`, !ready)}${btn('sg-review', 'review', 'Review', !ready)}</div>` : '');
    quick.hidden = !quickReview;
  }
  function render() {
    if (!active() || !sg.mount || !sg.mount.isConnected) return;
    const scroll = sg.mount.scrollTop, focused = document.activeElement, oldRow = focused?.closest?.('.sg-row');
    const selectedRow = rowOf(sg.selected), anchorTop = selectedRow?.getBoundingClientRect().top;
    const part = name => sg.mount.querySelector('.sg-' + name);
    sg.mount.querySelector('.sg').setAttribute('aria-busy', String(sg.loading));
    html(part('listnotice'), !sg.slug ? '<p class="sg-empty">Pick a project first.</p>'
      : sg.error ? errorHtml(sg.error, 'list') + (sg.items.size ? '<p class="sg-notice">Showing the last update. Review is disabled until refreshed.</p>' : '')
      : sg.loading && !sg.loaded ? '<p class="sg-empty">Loading signoffs...</p>' : '');
    const attention = typeof sgAttention !== 'undefined' ? sgAttention : {urgent: []};
    const urgent = s => s.state === 'pending' && (s.attention?.urgent || s.attention?.blocking);
    // a decision that left at once takes its row with it
    const listed = sg.order.map(id => sg.items.get(id)).filter(s => s && !leaving(s));
    const groups = {
      urgent: listed.filter(urgent),
      waiting: listed.filter(s => !urgent(s) && !sgIsAcknowledge(s) && (s.state === 'pending' || messageEdits.has(s.id))),
      toread: listed.filter(s => !urgent(s) && sgIsAcknowledge(s) && s.state === 'pending'),
      execution: sg.order.map(id => sg.items.get(id)).filter(s => s && s.state !== 'pending' && !messageEdits.has(s.id)),
    };
    for (const [name, list] of Object.entries(groups)) {
      const section = part(name), content = section.querySelector('.sg-rows');
      section.hidden = !sg.slug || !sg.loaded && !sg.items.size || (name === 'execution' || name === 'toread') && !list.length;
      html(section.querySelector('.sg-sectionempty'), !options.item && name === 'waiting' && !list.length
        ? `<p class="sg-empty">${attention.urgent.length ? 'No other signoffs waiting.' : 'No signoffs waiting.'}</p>` : '');
      const heading = section.querySelector('h2');
      if (name === 'toread' && heading) heading.hidden = !!options.inline;
      list.forEach((s, index) => {
        const row = rowOf(s.id) || newRow(s);
        if (content.children[index] !== row) content.insertBefore(row, content.children[index] || null);
        rowPaint(row, s);
        detailPaint(row, s);
      });
      [...content.children].forEach(row => { if (!list.some(s => s.id === row.dataset.id)) row.remove(); });
    }
    part('urgent').hidden = !groups.urgent.length;
    const more = part('more');
    more.hidden = !sg.nextCursor;
    more.disabled = sg.loading;
    if (focused && !focused.isConnected && oldRow) rowOf(oldRow.dataset.id)?.querySelector('.sg-rowhead').focus({preventScroll: true});
    // keep the selected row where it was on screen
    const anchor = selectedRow?.isConnected ? selectedRow.getBoundingClientRect().top : null;
    sg.mount.scrollTop = scroll + (anchorTop != null && anchor != null ? anchor - anchorTop : 0);
    markSelectedRead();
  }
  function settle(slug, s) {
    const receipt = sg.busy.get(busyKey(slug, s));
    if (receipt && serverSettled(receipt, s)) finishReceipt(receipt, s);
  }
  async function loadDetail(id, force = false) {
    if (!active() || !sg.slug) return;
    const c = capture(), request = ++sg.detailRequest, old = sg.items.get(id);
    if (!force && old && sgCompletePreview(old) && sg.verified.get(id) === old.status_revision) { render(); return; }
    sg.detailLoading = id;
    sg.detailErrors.delete(id);
    render();
    const stale = () => !current(c) || request !== sg.detailRequest || sg.selected !== id;
    try {
      const s = await readReference(c.slug, id);
      if (stale()) return;
      if (!s || !options.global && s.review_project_id !== sg.projectId) throw new Error('The proposal did not match this workspace.');
      if (s.id !== id) { drop(id); choose(s.id); }
      if (merge(s)) {
        sg.verified.set(s.id, s.status_revision);
        settle(c.slug, s);
        appliedRefresh(s, c.slug);
      }
    } catch (error) {
      if (!stale()) {
        sg.detailErrors.set(id, error);
        sg.verified.delete(id);
        authLost(error);
        dropDenied(error);
      }
    } finally {
      if (mounted(c) && request === sg.detailRequest) { sg.detailLoading = null; render(); }
    }
  }
  // a cached copy serves only the revision the chip's row has
  function cachedFor({id, statusRevision}) {
    const cached = statusRevision != null ? sgDetails.get(id) : null;
    if (!cached) return null;
    if (cached.status_revision === statusRevision) return sgClone(cached);
    sgDetails.delete(id);
    return null;
  }
  function showProvisional(row, target) {
    sg.projectId = target.projectId;
    clearItems();
    sg.provisional.clear();
    if (!merge({...row})) return;
    sg.selected = row.id;
    sg.provisional.add(row.id);
    sg.detailLoading = row.id;
    render();
  }
  function showItem(item, target, c) {
    if (!item || item.review_project_id !== target.projectId
      || !options.inline && options.category != null && item.category !== options.category)
      throw new Error('The proposal did not match this workspace.');
    sg.projectId = target.projectId;
    clearItems();
    sg.provisional.clear();
    sg.detailLoading = null;
    merge(item);
    sg.selected = item.id;
    sg.verified.set(item.id, item.status_revision);
    seedRefused(item);
    settle(c.slug, item);
    sg.nextCursor = null;
    sg.error = null;
    sg.loaded = true;
    appliedRefresh(item, c.slug);
  }
  // Rereads the open Signoff; a newer revision is merged and noted, and one decided elsewhere moves the queue on.
  async function recheck(c, id) {
    try {
      const fresh = coreData(await api(path(c.slug, id))).signoff;
      if (!fresh || fresh.id !== id) return;
      sgDetails.set(id, sgClone(fresh));
      if (!current(c) || sg.selected !== id) return;
      const old = sg.items.get(id);
      if (!old || sg.provisional.has(id)
        || fresh.status_revision === old.status_revision && fresh.proposal_revision === old.proposal_revision) return;
      if (!merge(fresh)) return;
      accept(fresh);
      if (fresh.state === 'pending' && !fresh.superseded_by_id) sg.changed.add(id);
      else if (!sg.busy.has(busyKey(sg.slug, fresh))) options.onResolved?.(fresh);
      render();
    } catch (_) { /* the card stays; the server still checks a decision */ }
  }
  let stopFollowing = null;
  const unfollow = () => { stopFollowing?.(); stopFollowing = null; };
  // only a single-item view follows changes, and only while open
  function followOpen() {
    unfollow();
    if (!options.item || !sg.mount || typeof onChange !== 'function') return;
    stopFollowing = onChange(['signoffs'], options.item().projectId ?? null, () => {
      if (sg.selected && active() && sg.mount) void recheck(capture(), sg.selected);
    });
  }
  async function refresh(more = false) {
    if (!active() || !sg.slug || sg.loading) return;
    const c = capture(), request = ++sg.listRequest;
    const stale = () => !current(c) || request !== sg.listRequest;
    const query = new URLSearchParams({limit: '50', states: 'pending'});
    if (options.category) query.set('category', options.category);
    if (more && sg.nextCursor) query.set('cursor', sg.nextCursor);
    sg.loading = true;
    render();
    try {
      if (options.item) {
        const target = options.item();
        if (target.row?.id === target.id && !cachedFor(target)) showProvisional(target.row, target);
      }
      if (typeof extensionsLoad === 'function') await extensionsLoad();
      if (options.item) {
        const target = options.item(), cached = cachedFor(target);
        if (cached) {
          await readSession();
          if (stale()) return;
          showItem(cached, target, c);
          void recheck(c, target.id);
          return;
        }
        const [item] = await Promise.all([readReference(c.slug, target.id), readSession()]);
        if (!stale()) showItem(item, target, c);
        return;
      }
      const [listed] = await Promise.all([api(path(c.slug) + '?' + query), readSession()]);
      if (stale()) return;
      const data = coreData(listed);
      if (!Array.isArray(data.items) || !options.global && (!data.review_project_id || sg.projectId && data.review_project_id !== sg.projectId))
        throw new Error('The signoff list did not match this workspace.');
      sg.projectId = data.review_project_id;
      // a first page is the whole pending set: absent items left it, unless open or being written
      if (!more) {
        const fresh = new Set(data.items.map(item => item.id));
        for (const id of [...sg.order]) {
          if (id !== sg.selected && !fresh.has(id) && !messageEdits.has(id) && !sg.busy.has(busyKey(sg.slug, sg.items.get(id)))
            && !sg.executions.has(`${sg.slug}:${id}:execution`)) drop(id);
        }
      }
      for (const item of data.items)
        if (merge(item) && ['project_archive', 'project_create'].includes(item.operation_name)) appliedRefresh(item, c.slug);
      sg.nextCursor = data.next_cursor || null;
      sg.error = null;
      sg.loaded = true;
      const previous = sg.selections.get(sg.slug);
      if (!sg.selected && previous && sg.items.has(previous)) sg.selected = previous;
      render();
      if (sg.selected) await loadDetail(sg.selected, true);
    } catch (error) {
      if (!stale()) {
        sg.error = error;
        authLost(error);
        if (sg.provisional.size) { sg.items.clear(); sg.order = []; sg.selected = null; sg.provisional.clear(); sg.detailLoading = null; }
        if (options.item) dropDenied(error);
      }
    } finally {
      if (mounted(c) && request === sg.listRequest) { sg.loading = false; render(); }
    }
  }
  function select(id) {
    if (sg.selected === id) return;
    choose(id);
    if (!sg.items.get(id)) merge({id, title: 'Replacement proposal', state: 'pending', status_revision: 0});
    sg.detailRequest++;
    render();
    loadDetail(id);
  }
  function draftLanded(body, s) {
    const returned = s.decision?.draft_values, sent = body.draft_values;
    const sorted = list => JSON.stringify([...(list || [])].sort());
    return s.state === 'answered' && returned && s.decision.draft_answer === body.draft_answer
      && Object.keys(returned).length === Object.keys(sent).length && Object.entries(sent).every(([key, value]) => returned[key] === value)
      && (s.decision.notes || '') === (body.notes?.trim() ? body.notes : '')
      && sorted(s.decision.selected_choices) === sorted(body.selected_choices);
  }
  function finishReceipt(receipt, s) {
    const {key, id, action, body} = receipt, responded = action === 'respond';
    sg.busy.delete(key);
    if (responded && body.answers) {
      if (!sgQuestionFormValid(s) || !sgQuestionMatches(s, body.answers)) {
        sg.questionDrafts.set(receipt.draftKey, {answers: body.answers, errors: {},
          conflict: 'This request was closed or answered elsewhere. Your unsubmitted answers are kept below.'});
        return;
      }
      sg.questionDrafts.delete(receipt.draftKey);
    }
    if (responded && body.draft_values && !draftLanded(body, s)) {
      const edit = reviewEdits.get(s.id)
        || {values: {...body.draft_values}, revision: body.expected_status_revision, saving: false, receipt: null};
      edit.error = 'This review was closed or answered elsewhere. Your unsubmitted text is kept here to copy or discard.';
      reviewEdits.set(s.id, edit);
      return;
    }
    sg.receipts.set(key, s);
    // other views adopt the decision; the lists are reread by the change it announces
    sgViews.forEach(peer => { if (peer !== view) peer.adopt?.(s); });
    if (!responded && body.feedback) {
      // the note landed in the signoff thread
      const source = conversationSource(id, receipt.projectId);
      for (const host of document.querySelectorAll('[data-conversation]'))
        if (host.dataset.conversation === conversationKey(source)) host._conversation?.refresh();
    }
    saveDraft(receipt.draftKey, '');
    reviewEdits.delete(id);
    sg.reviewKept.delete(id);
    sg.notSaved.delete(id);
    sg.changed.delete(id);
    sgDetails.delete(id);
    sg.choices.delete(receipt.draftKey);
    if (typeof attentionQueue !== 'undefined') attentionQueue.signoffDecided?.(id);
    if (action !== 'retry' && s.state !== 'pending' && !receipt.resolvedNotified) {
      receipt.resolvedNotified = true;
      // after the pending-write and draft guards have cleared
      queueMicrotask(() => options.onResolved?.(s));
    }
  }
  const confirms = (receipt, s) => s && s.id === receipt.id && binding(s) === receipt.binding && s.review_project_id === receipt.projectId;
  const apply = (slug, s) => { if (here(slug)) { merge(s); accept(s); appliedRefresh(s, slug); } };
  async function reconcile(receipt) {
    if (receipt.checking) return;
    receipt.checking = true;
    render();
    const {slug, id} = receipt;
    try {
      const s = coreData(await api(path(slug, id))).signoff;
      if (!confirms(receipt, s)) throw new Error('The saved decision could not be verified.');
      if (serverSettled(receipt, s)) {
        finishReceipt(receipt, s);
        apply(slug, s);
      } else await submit(receipt, false);  // the same body and key are safe to replay
    } catch (error) {
      if (receipt.instant) decisionRefused(receipt, error);
      else if (workspace() === slug && sg.selected === id) sg.detailErrors.set(id, error);
    } finally { receipt.checking = false; render(); }
  }
  async function submit(receipt, autoReconcile = true) {
    const {key, slug, id, body} = receipt;
    try {
      const s = coreData(await post(`${path(slug, id)}/${receipt.action}`, body, receipt.keepalive ? {keepalive: true} : {})).signoff;
      if (!confirms(receipt, s)) throw new Error('The decision response could not be verified.');
      finishReceipt(receipt, s);
      apply(slug, s);
      storeLocalChange('signoffs', s.review_project_id ?? null);
    } catch (error) {
      const s = error.details && error.details.signoff;
      if (s && s.id === id && (!options.expectedBinding || binding(s) === receipt.binding) && serverSettled(receipt, s)) {
        finishReceipt(receipt, s);
        if (receipt.instant) {
          if (here(slug)) { merge(s); accept(s); }
          sayHere('This was already decided somewhere else.', {error: false});
        } else if (here(slug)) {
          merge(s);
          sg.verified.delete(s.id);
          sg.detailErrors.set(s.id, error);
          if (active() && sg.selected === s.id) loadDetail(s.id, true);
        }
      } else if (error.code && error.code !== 'invalid_response'
        && !(receipt.instant && ['busy', 'network_unavailable'].includes(error.code))) {
        sg.busy.delete(key);
        if (body.answers && error.code === 'validation_error' && sg.questionDrafts.has(receipt.draftKey)) {
          sg.questionDrafts.get(receipt.draftKey).errors = error.details?.field_errors || {_form: error.message};
          if (here(slug)) sg.detailErrors.delete(id);
          if (receipt.instant) decisionRefused(receipt, error, true);
          return;
        }
        if (here(slug)) {
          sg.detailErrors.set(id, error);
          sg.verified.delete(id);
          authLost(error);
          if (options.expectedBinding && !isAuth(error)) void loadDetail(id, true);
        }
        if (receipt.instant) decisionRefused(receipt, error);
      } else {
        receipt.unknown = true;
        if (autoReconcile) await reconcile(receipt);
        else if (receipt.instant) decisionRefused(receipt, error);
      }
    } finally { if (body.answers) renderAll(); else render(); }
  }
  // Reject from a closed row: the detail is read and checked first.
  async function quickReject(id) {
    const item = sg.items.get(id);
    if (messageEdits.has(id) || !active() || !item || !expected(item) || !owner() || item.state !== 'pending' || item.input
      || item.superseded_by_id || sg.error) return;
    const c = capture(), key = busyKey(c.slug, item);
    if (sg.busy.has(key)) return;
    claim(key);
    render();
    try {
      const detail = coreData(await api(path(c.slug, id))).signoff;
      if (!current(c)) return;
      if (!detail || detail.id !== id || !options.global && detail.review_project_id !== sg.projectId || detail.input
        || !sgCompletePreview(detail)) throw new Error('Open this signoff to review and respond.');
      merge(detail);
      accept(detail);
      if (detail.rejection_requires_message) {
        sg.busy.delete(key);
        sg.selected = id;
        render();
        messageRequired();
        return;
      }
      const receipt = receiptFor(c.slug, detail, 'reject', {...decisionBody(detail), feedback: null}, key);
      if (instantView()) leaveAtOnce(receipt, detail);
      sg.busy.set(key, receipt);
      render();
      if (receipt.instant) { void submit(receipt); options.onResolved?.(detail); }
      else await submit(receipt);
    } catch (error) {
      sg.busy.delete(key);
      if (current(c)) {
        sg.detailErrors.set(id, error);
        authLost(error);
        if (sg.selected !== id) sayHere(`Not rejected. ${error.message || 'Try again.'}`);
      }
    } finally { render(); }
  }
  // Completes a respond body; false when it cannot be sent yet, with the card saying why.
  function fillAnswer(s, body, answer) {
    const complain = text => html(sg.mount.querySelector('.sg-detail:not([hidden]) .sg-detailnotice'), errorHtml(text));
    if (sgIsAcknowledge(s)) {
      if (draft(s).trim()) body.notes = draft(s);
      return true;
    }
    if (sgIsQuestionnaire(s)) {
      const comment = draft(s), form = questionDraft(s);
      body.answers = sgQuestionAnswers(s, form.answers);
      if (comment.trim()) body.notes = comment;
      form.errors = sgQuestionErrors(s, body.answers);
      if (!Object.keys(form.errors).length) return true;
      render();
      sg.mount.querySelector('.sg-question [aria-invalid="true"]')?.focus();
      return false;
    }
    const review = sgIsDraftReview(s), rejecting = review && answer === 'reject';
    if (review) {
      if (!['approve', 'reject'].includes(answer)) return false;
      const edit = reviewEdits.get(s.id);
      if (edit && (edit.saving || edit.receipt || edit.revision !== s.status_revision)) return false;
      body.draft_values = {...(edit?.values || sgDraftValues(s))};
      body.draft_answer = answer;
      // rejecting may leave required fields empty
      const problem = sgDraftProblem(s, body.draft_values, !rejecting);
      if (problem) { complain(problem); return false; }
    }
    body.notes = draft(s);
    const byButton = sgIsBrowserAction(s) || sgIsApproveReject(s);
    body.selected_choices = byButton ? [answer] : sg.choices.get(draftKey(s)) || [];
    if (byButton && !(s.input.choices || []).some(c => c.id === answer)) return false;
    if (s.input.selection_required && !rejecting && !body.selected_choices.length && !body.notes.trim()
      || s.input.notes_required && !body.notes.trim()) {
      complain('Complete the required answer before submitting.');
      return false;
    }
    return true;
  }
  function decide(action, answer) {
    const s = sg.items.get(sg.selected);
    if (!s || !['approve', 'reject', 'respond', 'retry'].includes(action)) return;
    const allowed = action === 'retry' ? expertRetryable(s) : expected(s) && s.state === 'pending';
    if (!active() || !allowed || !owner() || !sgCompletePreview(s) || sg.error || sg.detailErrors.has(s.id)
      || sg.verified.get(s.id) !== s.status_revision || s.superseded_by_id || messageEdits.has(s.id)) return;
    const key = busyKey(sg.slug, s);
    if (sg.busy.has(key)) return;
    const body = decisionBody(s);
    if (action === 'respond') {
      if (!fillAnswer(s, body, answer)) return;
    } else if (action !== 'retry') {
      body.feedback = draft(s).trim() || null;
      if (action === 'reject' && s.rejection_requires_message && !body.feedback) { messageRequired(); return; }
    }
    const receipt = receiptFor(sg.slug, s, action, body, key);
    const atOnce = action !== 'retry' && instantView() && !liveBrowserMounted(s);
    if (atOnce) leaveAtOnce(receipt, s);
    claim(key, receipt);
    renderAll();
    void submit(receipt);
    if (atOnce) options.onResolved?.(s);
  }
  function later(anchor) {
    const id = sg.selected;
    laterMenu(anchor, date => void putOff(id, date.toISOString()), {days: 30});
  }
  // Later decides nothing: the Signoff returns at `until`, with what was typed kept.
  async function putOff(id, until) {
    const s = sg.items.get(id);
    if (!s || sg.selected !== id || !reviewable(s) || sg.busy.get(busyKey(sg.slug, s)) || !active() || s.state !== 'pending'
      || sgSnoozed(s)) return;
    const c = capture(), key = busyKey(c.slug, s);
    claim(key);
    renderAll();
    let saved = false;
    try {
      coreData(await post(`/me/attention/signoffs/${encodeURIComponent(s.id)}/snooze`, {until}));
      saved = true;
      sgDetails.delete(s.id);
      const item = sg.items.get(s.id);
      if (item) sg.items.set(s.id, {...item, attention: {...item.attention, snoozed_until: until}});
    } catch (error) {
      authLost(error);
      sayHere(`Not put off. ${error.message || 'Try again.'}`);
    } finally { sg.busy.delete(key); renderAll(); }
    if (!saved) return;
    storeLocalChange('signoffs', s.review_project_id ?? null);
    if (typeof sgAttentionRefresh === 'function') void sgAttentionRefresh();
    options.onResolved?.(s, {snoozedUntil: until});
  }
  // The edit is saved first, so a failed approval leaves the edited proposal waiting, never half done.
  async function amendAndApprove() {
    const s = sg.items.get(sg.selected), offer = sgAmendAndApprove(s);
    if (!offer || !active() || !expected(s) || !owner() || !sgCompletePreview(s) || sg.error || sg.detailErrors.has(s.id)
      || sg.verified.get(s.id) !== s.status_revision || s.superseded_by_id || s.state !== 'pending' || messageEdits.has(s.id)) return;
    const c = capture(), key = busyKey(c.slug, s), feedback = draft(s).trim() || null;
    if (sg.busy.has(key)) return;
    claim(key);
    render();
    let next;
    try {
      next = coreData(await post(path(c.slug, s.id) + '/amend', {changes: offer.changes, ...decisionBody(s)})).signoff;
      if (!isRevisionOf(next, s) || next.state !== 'pending')
        throw new Error('The edited proposal could not be verified. Reload it before deciding.');
    } catch (error) {
      sg.busy.delete(key);
      if (current(c)) {
        if (error.details?.signoff) merge(error.details.signoff);
        sg.detailErrors.set(s.id, error);
      }
      render();
      return;
    }
    sg.busy.delete(key);
    rebind(s.id, next);
    if (!current(c)) return;
    supersede(s.id, next);
    const receipt = receiptFor(c.slug, next, 'approve', {...decisionBody(next), feedback});
    claim(receipt.key, receipt);
    renderAll();
    await submit(receipt);
    refreshPeers();
  }
  // An approved message held for its send time: send it now or cancel it.
  async function heldCommand(action) {
    const s = sg.items.get(sg.selected);
    if (!s?.held_until || !active() || !owner()) return;
    const c = capture(), key = busyKey(c.slug, s);
    if (sg.busy.has(key)) return;
    claim(key);
    render();
    try { coreData(await post(`${path(c.slug, s.id)}/${action}`, {})); }
    catch (error) { sayHere(`${action === 'send-now' ? 'Not sent now.' : 'Sending was not cancelled.'} ${error.message || 'Try again.'}`); }
    sg.busy.delete(key);
    if (current(c) && sg.selected === s.id) await loadDetail(s.id, true);
    refreshPeers();
  }
  async function executionCommand(action) {
    const s = sg.items.get(sg.selected);
    if (!active() || !s || !owner()) return;
    const key = `${sg.slug}:${s.id}:execution`;
    let receipt = sg.executions.get(key);
    if (receipt && action !== 'check-execution') return;
    if (!receipt) {
      if (sg.error || sg.verified.get(s.id) !== s.status_revision || sg.detailErrors.has(s.id)) return;
      const cancelling = action === 'cancel-execution';
      const body = {signoff_id: s.id, status_revision: s.status_revision, idempotency_key: newRequestId()};
      if (cancelling) {
        const asked = {slug: sg.slug, id: s.id, revision: s.status_revision, binding: binding(s), projectId: s.review_project_id, principal: owner()};
        const accepted = options.confirmExecutionCancel ? await options.confirmExecutionCancel()
          : window.confirm('Request cancellation? Work that has already started may still need reconciliation.');
        const item = sg.items.get(asked.id);
        // the prompt may have stayed open a long time: check everything again
        if (!accepted || !active() || sg.slug !== asked.slug || workspace() !== asked.slug || sg.selected !== asked.id || !item
          || binding(item) !== asked.binding || item.review_project_id !== asked.projectId || item.status_revision !== asked.revision
          || sg.verified.get(asked.id) !== asked.revision || owner() !== asked.principal || !asked.principal || sg.error
          || sg.detailErrors.has(asked.id) || sg.executions.has(key)) return;
      }
      receipt = {slug: sg.slug, id: s.id, operation: cancelling ? 'signoffs_platform_cancel' : 'signoffs_platform_retry', body};
      ownedWrites.add(key);
      sg.executions.set(key, receipt);
    }
    if (receipt.saving) return;
    receipt.saving = true;
    receipt.unknown = false;
    render();
    try {
      coreData(await post(`/project/${encodeURIComponent(receipt.slug)}/operations/${receipt.operation}`, receipt.body));
      sg.executions.delete(key);
      if (sg.slug === receipt.slug && sg.selected === receipt.id) await loadDetail(receipt.id, true);
      sgViews.forEach(peer => peer.refresh());
    } catch (error) {
      if (error.code && error.code !== 'invalid_response') {
        sg.executions.delete(key);
        if (sg.slug === receipt.slug) { sg.detailErrors.set(receipt.id, error); sg.verified.delete(receipt.id); }
      } else receipt.unknown = true;
    } finally { receipt.saving = false; render(); }
  }
  const toggled = (list, id, single) => list.includes(id) ? (single ? [] : list.filter(x => x !== id)) : single ? [id] : [...list, id];
  const itemAt = node => sg.items.get(node.closest('.sg-row').dataset.id);
  function runCommand(command, row) {
    const action = command.dataset.sg, id = row?.dataset.id, s = sg.items.get(id);
    if (['save-draft', 'discard-draft', 'rebase-draft'].includes(action)) {
      if (!s) return;
      const edit = reviewEdits.get(s.id);
      if (action === 'save-draft') void saveReviewDraft(s);
      else if (edit && !edit.saving && !edit.receipt) {
        if (action === 'discard-draft') reviewEdits.delete(s.id);
        else if (s.state === 'pending' && sg.verified.get(s.id) === s.status_revision) { edit.revision = s.status_revision; edit.error = ''; }
        render();
      }
      return;
    }
    if (action === 'save-message' || action === 'cancel-message') {
      const edit = s && messageEdits.get(s.id);
      if (!edit) return;
      if (action === 'save-message') void saveMessage(s);
      else if (!edit.saving && !edit.receipt) {
        messageEdits.delete(s.id);
        row.querySelector('.sg-preview')._sgHtml = null;
        render();
        void refresh();
      }
      return;
    }
    // a closed card never approves: Review opens it, and Approve lives only there
    if (row && action === 'review') { if (sg.selected === id) loadDetail(id, true); else select(id); return; }
    if (row && id !== sg.selected) {
      if (action === 'reject') { void quickReject(id); return; }
      choose(id);
    }
    if (action === 'list') refresh();
    else if (action === 'more') refresh(true);
    else if (action === 'detail') loadDetail(sg.selected, true);
    else if (action === 'reconcile') {
      const item = sg.items.get(sg.selected), receipt = item && sg.busy.get(busyKey(sg.slug, item));
      if (receipt) reconcile(receipt);
    } else if (['cancel-execution', 'retry-execution', 'check-execution'].includes(action)) executionCommand(action);
    else if (action === 'amend-approve') void amendAndApprove();
    else if (action === 'later') later(command);
    else if (action === 'send-now' || action === 'cancel-send') void heldCommand(action);
    else decide(action, command.dataset.answer);
  }
  function onClick(target, body) {
    if (target.matches('.sg-draft-editor') || target.matches('.sg-message-editor')) return;
    const notNow = target.closest('[data-question-not-now]');
    if (notNow && !notNow.disabled) {
      const s = itemAt(notNow), a = questionDraft(s).answers.find(a => a.question_id === notNow.dataset.questionNotNow);
      if (a.not_now) delete a.not_now;
      else Object.assign(a, {not_now: true, selected_choices: [], notes: ''});
      questionChanged(s);
      notNow.focus();
      return;
    }
    const asked = target.closest('[data-question-choice]');
    if (asked && !asked.disabled) {
      const s = itemAt(asked), group = asked.closest('.sg-question'), id = asked.dataset.questionChoice;
      const q = s.input.questions.find(q => q.id === group.dataset.questionId);
      const a = questionDraft(s).answers.find(a => a.question_id === q.id);
      const picked = a.selected_choices.includes(id), next = toggled(a.selected_choices, id, q.selection_mode === 'single');
      a.selected_choices = picked ? next : next.sort();
      questionChanged(s);
      ([...group.querySelectorAll('[data-question-choice]')].find(el => el.dataset.questionChoice === id)
        || group.querySelector('button'))?.focus();
      return;
    }
    const choice = target.closest('[data-choice]');
    if (choice && !choice.disabled) {
      const s = sg.items.get(sg.selected), key = draftKey(s), id = choice.dataset.choice;
      sg.choices.set(key, toggled(sg.choices.get(key) || [], id, s.input.selection_mode === 'single'));
      render();
      [...body.querySelectorAll('[data-choice]')].find(x => x.dataset.choice === id)?.focus();
      return;
    }
    const command = target.closest('[data-sg]');
    if (command && !command.disabled) { runCommand(command, command.closest('.sg-row')); return; }
    const row = target.closest('.sg-row');
    if (row) select(row.dataset.id);
  }
  function onKeydown(event) {
    const {target, key} = event;
    const chord = event.ctrlKey && !event.metaKey || event.metaKey && !event.ctrlKey && target.matches('.sg-question-notes');
    if (key === 'Enter' && chord && !event.shiftKey && !event.altKey && !event.isComposing && target.matches('.sg-feedback')) {
      event.preventDefault();
      event.stopPropagation();
      // press whichever button is highlighted
      const detail = target.closest('.sg-detail');
      const main = detail?.querySelector('.sg-reject.sg-primary-action') || detail?.querySelector('.sg-approve:not(:disabled)');
      if (!event.repeat && main && !main.disabled) main.click();
      return;
    }
    const choice = target.closest('[role="radio"]');
    if (!choice || !['ArrowDown', 'ArrowRight', 'ArrowUp', 'ArrowLeft'].includes(key)) return;
    event.preventDefault();
    const choices = [...choice.parentElement.querySelectorAll('[role="radio"]:not(:disabled)')];
    const step = key === 'ArrowDown' || key === 'ArrowRight' ? 1 : -1;
    choices[(choices.indexOf(choice) + step + choices.length) % choices.length]?.click();
  }
  function onInput(target) {
    if (target.matches('.sg-question-notes')) {
      const s = itemAt(target);
      if (!s || target.readOnly) return;
      questionDraft(s).answers.find(a => a.question_id === target.dataset.questionNotes).notes = target.value;
      questionChanged(s);
    } else if (target.matches('.sg-draft-editor')) {
      const s = itemAt(target);
      if (!s || target.readOnly) return;
      let edit = reviewEdits.get(s.id);
      if (!edit) reviewEdits.set(s.id, edit = {values: {...sgDraftValues(s)}, revision: s.status_revision, saving: false, receipt: null, error: ''});
      edit.values[target.dataset.sgDraftField] = target.value;
      edit.error = '';
      render();
    } else if (target.matches('.sg-message-editor')) {
      const edit = messageEdits.get(target.closest('.sg-row').dataset.id);
      if (!edit || edit.saving || edit.receipt) return;
      edit.values[target.dataset.sgEditField] = target.value;
      edit.error = '';
      fitMessage(target);
    } else if (target.matches('.sg-feedback')) {
      const s = sg.items.get(sg.selected);
      if (!s) return;
      saveDraft(draftKey(s), target.value);
      if (fits(s)) fitFeedback(target);
      render();
    }
  }
  function mount() {
    const body = options.body();
    sg.generation++;
    sg.loading = false;
    sg.detailLoading = null;
    sg.mount = active() ? body : null;
    if (!sg.mount) return;
    followOpen();
    if (options.item) {
      clearItems();
      sg.selected = null;
      sg.detailErrors.clear();
      sg.error = null;
      sg.loaded = false;
    }
    body.classList.add('sg-body');
    body.classList.toggle('sg-inline', !!options.inline);
    body.classList.toggle('sg-single', !!options.item);
    const section = (name, title, hidden = '') => `<section class="sg-${name}"${hidden}>${title ? `<h2>${title}</h2>` : ''}<div class="sg-sectionempty"></div><div class="sg-rows mkcards"></div></section>`;
    body.innerHTML = `<div class="sg"><div class="sg-listnotice"></div>${section('urgent', 'Urgent / blocking · All projects')}${section('waiting')}${section('toread', 'For your attention', ' hidden')}${section('execution', 'Execution and history')}<button type="button" class="sg-command sg-more" data-sg="more" hidden>Load more</button></div>`;
    body.onclick = event => onClick(event.target, body);
    body.onkeydown = onKeydown;
    body.oninput = event => onInput(event.target);
    render();
    refresh();
  }
  const view = {
    render,
    // an instant decision is neither an unsaved edit nor a write the card must wait for
    hasUnsaved: () => messageEdits.size > 0 || [...reviewEdits.values()].some(edit => !edit.instant),
    hasPendingWrite: () => {
      const held = key => { const receipt = sg.busy.get(key); return !!receipt && !receipt.instant; };
      if ([...messageEdits.values(), ...reviewEdits.values()].some(edit => edit.saving || edit.receipt)) return true;
      if ([...ownedWrites].some(key => held(key) || sg.executions.has(key))) return true;
      return [sg.selected, options.item?.()?.id].some(id => id
        && (sg.items.has(id) && held(busyKey(sg.slug, sg.items.get(id))) || sg.executions.has(`${sg.slug}:${id}:execution`)));
    },
    async save() {
      const [edits, store] = reviewEdits.size ? [reviewEdits, saveReviewDraft] : [messageEdits, saveMessage];
      if (!edits.size) return true;
      const s = sg.items.get(sg.selected);
      if (!s || !edits.has(s.id)) return false;
      await store(s);
      return !edits.has(s.id);
    },
    paint() {
      if (sg.slug !== workspace()) {
        sg.slug = workspace();
        sg.projectId = null;
        clearItems();
        sg.selected = null;
        sg.detailErrors.clear();
        sg.detailRequest++;
        sg.nextCursor = null;
        sg.error = null;
        sg.loaded = false;
      }
      mount();
    },
    refresh: () => refresh(),
    adopt(s) {
      if (!sg.items.has(s.id)) return;
      if (merge(s)) accept(s);
      render();
    },
    syncDraft(key, value) {
      const s = sg.items.get(sg.selected);
      const field = rowOf(sg.selected)?.querySelector('.sg-feedbackwrap .sg-feedback');
      if (!s || draftKey(s) !== key || !field || field.value === value) return;
      field.value = value;
      if (s.input && (options.inline || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s))) fitFeedback(field);
    },
    suspend() {
      unfollow();
      readObserver?.disconnect();
      readTarget = null;
      readVisible = false;
      sg.generation++;
      sg.mount = null;
      sg.loading = false;
      sg.detailLoading = null;
    },
    dispose() {
      view.suspend();
      window.removeEventListener('focus', markSelectedRead);
      document.removeEventListener('visibilitychange', markSelectedRead);
      window.removeEventListener('resize', resizeMessages);
      widthObserver?.disconnect();
      document.fonts?.removeEventListener?.('loadingdone', refitAll);
      sgViews.delete(view);
      document.removeEventListener('click', outsideClick);
    },
  };
  // a click outside every row closes the open one
  const outsideClick = event => {
    if (options.item || !active() || !sg.selected || !sg.mount) return;
    const trail = event.composedPath();
    if (trail.some(node => node.dataset?.action === 'open')) return;
    const row = trail.find(node => node.classList?.contains('sg-row'));
    if (row && sg.mount.contains(row)) return;
    sg.selected = null;
    sg.selections.delete(sg.slug);
    sg.detailRequest++;
    render();
  };
  document.addEventListener('click', outsideClick);
  sgViews.add(view);
  return view;
}
// In Chat or a record thread a Signoff is one button that opens it in Focus; showing it is not an owner read.
function sgChatRowIcon(s) {
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.signoffIcon === 'function') return attentionQueue.signoffIcon(s);
  return typeof T_VIEW_ICON === 'object' ? T_VIEW_ICON.signoffs || '' : '';
}
function sgChatMount(ref, host, options = {}) {
  const projectId = ref.project_id || null;
  const slug = ref.project_slug || (projectId
    ? (state.projects || []).find(b => b.id === projectId || b.project_id === projectId)?.slug : null);
  // an unresolved project mounts nothing, so no broader route is ever tried
  if (projectId && !slug) return null;
  const base = `${projectId ? '/project/' + encodeURIComponent(slug) : '/root'}/signoffs`;
  let signoff = null, error = null, request = 0, nearby = false, disposed = false, observer = null, sessionRead = false;
  const active = () => !disposed && nearby && host.isConnected && (options.active ? options.active() : true);
  const owner = () => state.session?.principal_kind === 'human' && state.session.is_owner === true;
  const row = Object.assign(document.createElement('button'), {type: 'button', className: 'sg-chat-row'});
  row.innerHTML = '<span class="sg-chat-row-icon" aria-hidden="true"></span><span class="sg-chat-row-title"></span><span class="sg-chat-row-state"><span class="sg-chat-row-word"></span><time class="sg-updated"></time></span><span class="sg-chat-row-chevron" aria-hidden="true">›</span>';
  const [icon, title, word, time] = ['.sg-chat-row-icon', '.sg-chat-row-title', '.sg-chat-row-word', 'time']
    .map(selector => row.querySelector(selector));
  const failure = Object.assign(document.createElement('div'), {className: 'sg-error', hidden: true});
  failure.setAttribute('role', 'alert');
  failure.innerHTML = '<span></span><button type="button" class="btn-line btn-sm sg-command">Retry</button>';
  failure.querySelector('button').onclick = () => void refresh();
  host.classList.add('sg-chat-ref');
  host.replaceChildren(row, failure);
  row.onclick = () => void Promise.resolve(window.sgAttentionNavigate?.(slug || null, ref.id)).catch(() => {});
  const tick = () => {
    const age = sgChangedAge(time.dateTime);
    if (time.textContent !== age) time.textContent = age;
  };
  function paint() {
    if (disposed) return;
    const s = signoff;
    failure.hidden = !error || !!s;
    failure.firstChild.textContent = error ? error.message || String(error) : '';
    row.hidden = !s && !!error;
    row.disabled = !s;
    row.dataset.state = s?.state || '';
    row.classList.toggle('sg-chat-row-waiting', !!s && s.state === 'pending' && s.actionable !== false && !s.superseded_by_id && owner());
    const name = s ? s.title || s.preview?.title || s.operation_name || 'Signoff' : 'Loading Signoff…';
    const status = !s ? '' : s.state === 'pending' ? 'Waiting' : sgItemStatus(s, SG_STATE_LABELS) || s.state;
    const glyph = s ? sgChatRowIcon(s) : '';
    if (icon._html !== glyph) { icon.innerHTML = glyph; icon._html = glyph; }
    title.textContent = name;
    word.textContent = status;
    const changed = s ? sgChangedAt(s) : null;
    time.dateTime = changed || '';
    time.title = changed && typeof sjDateTime === 'function' ? 'Last changed: ' + sjDateTime(new Date(changed)) : '';
    tick();
    row.setAttribute('aria-label', s ? `Signoff: ${name}, ${status}` : 'Loading Signoff');
  }
  async function refresh() {
    if (!active()) return;
    const mine = ++request, stale = () => disposed || mine !== request;
    try {
      const needSession = !(sessionRead || owner());
      const [s, session] = await Promise.all([sgReadSignoff(base, ref.id), needSession ? loadSession() : null]);
      if (stale()) return;
      if (needSession && !session) throw failureError('network_unavailable');
      if (session) sessionRead = true;
      if (!s || s.review_project_id !== projectId) throw new Error('The proposal did not match this workspace.');
      signoff = s;
      error = null;
    } catch (e) {
      if (stale()) return;
      error = e;
      // a denied read leaves no private content in a record thread
      if (options.dropOnDenied && SG_DENIED_CODES.includes(e?.code)) { signoff = null; options.onUnavailable?.(e); }
    }
    paint();
  }
  // only nearby rows reread, so old history does not poll
  queueMicrotask(() => {
    if (disposed || !host.isConnected) return;
    if (typeof IntersectionObserver === 'undefined') { nearby = true; void refresh(); return; }
    observer = new IntersectionObserver(entries => {
      if (disposed) return;
      const was = nearby;
      nearby = entries[entries.length - 1].isIntersecting;
      if (nearby && !was) void refresh();
    }, {rootMargin: '300px 0px'});
    observer.observe(host);
  });
  const ageTimer = setInterval(() => { if (!disposed && host.isConnected && !document.hidden && signoff) tick(); }, 30000);
  const view = {
    render: paint, refresh, paint,
    adopt(s) {
      if (disposed || s.id !== ref.id || (s.review_project_id ?? null) !== projectId) return;
      signoff = s;
      error = null;
      paint();
    },
    hasUnsaved: () => false, hasPendingWrite: () => false, syncDraft() {},
    dispose() { disposed = true; observer?.disconnect(); clearInterval(ageTimer); sgViews.delete(view); },
  };
  sgViews.add(view);
  paint();
  return view;
}
window.sgAttentionViewsPaint = () => sgViews.forEach(view => view.render());
