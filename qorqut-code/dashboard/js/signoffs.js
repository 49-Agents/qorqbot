// A chat age describes persisted signoff changes, never polling or local keystrokes.
function sgChangedAt(s) {
  const times = [s.updated_at, s.decision?.at, s.created_at].map(Date.parse).filter(Number.isFinite);
  return times.length ? new Date(Math.max(...times)).toISOString() : null;
}
function sgChangedAge(value, now = Date.now()) {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return '';
  const minutes = Math.max(0, Math.floor((now - time) / 60000));
  return minutes < 1 ? 'Just now' : minutes < 60 ? `${minutes} min ago`
    : minutes < 1440 ? `${Math.floor(minutes / 60)} hr ago` : `${Math.floor(minutes / 1440)} d ago`;
}
function sgAttentionTags(item) {
  return ['urgent', 'blocking'].filter(key => item.state === 'pending' && item.attention?.[key])
    .map(key => `<span class="sg-priority-tag">${key === 'urgent' ? 'Urgent' : 'Blocking'}</span>`).join('');
}
// Exact approved platform content is shared by the drawer and Marketing review.
function sgPlatformComplete(s) {
  if (s.platform?.available === false) return false;
  const submission = s.platform?.submission;
  if (!submission || typeof submission.payload !== "object" || !submission.payload || Array.isArray(submission.payload)) return false;
  const p = submission.payload;
  if (submission.tool === "email.send") return Array.isArray(p.to) && p.to.length > 0 && typeof p.subject === "string" && typeof p.body === "string";
  return false;
}
function sgPlatformStatus(s) {
  if (s.state === "pending" && s.execution_state === "awaiting_approval") return "";
  const labels = { awaiting_approval: "Awaiting approval", queued: "Queued", not_started: "Preparing execution",
    dispatched: "Awaiting delivery result", completed: "Completed",
    canceled: "Canceled", failed: "Failed", reconciliation_required: "Not confirmed" };
  return `${s.decision_state === "approved" ? "Approved" : s.decision_state === "rejected" ? "Rejected" : "Pending"} · ${labels[s.execution_state] || "Not started"}`;
}
// Account-email Signoffs keep the approval state; the send result is a separate outcome object. Outcome kind, never operation_name, marks them.
const sgEmailStages = { awaiting_approval: "Awaiting approval", approved: "Approved", queued: "Approved · Queued", running: "Approved · Sending",
  reconciling: "Approved · Checking send", submitted: "Approved", failed: "Approved · Send failed", unconfirmed: "Approved · Send unconfirmed", cancelled: "Approved · Cancelled" };
function sgOutcomeText(value, max = 120) { return typeof value === "string" ? value.slice(0, max) : ""; }
function sgEmailStatus(s) {
  const outcome = s && s.outcome;
  if (!outcome || outcome.kind !== "account_email" || !["approved", "applied"].includes(s.state)) return null;
  if (Object.hasOwn(sgEmailStages, outcome.stage)) return sgEmailStages[outcome.stage];
  if (outcome.stage === "applied") return `Approved · ${sgOutcomeText(outcome.label) || "Applied"}`;
  return sgOutcomeText(outcome.label) || "Status unavailable";
}
function sgEmailOutcomeHtml(s) {
  const status = sgEmailStatus(s);
  if (status == null || s.outcome.stage === "submitted") return "";
  const outcome = s.outcome, label = sgOutcomeText(outcome.label), stage = outcome.stage;
  const note = stage === "reconciling" ? "The send result is being checked. It is not confirmed yet."
    : stage === "unconfirmed" ? "The send result could not be confirmed. The message may or may not have been sent." : "";
  const codes = [], err = outcome.error && typeof outcome.error === "object" ? outcome.error : null;
  if (err && err.code) codes.push(`Error: ${sgOutcomeText(err.code, 80)}${err.retryable === true ? " (retryable)" : ""}`);
  const d = outcome.diagnostics && typeof outcome.diagnostics === "object" ? outcome.diagnostics : {};
  if (d.engine_error) codes.push(`Engine: ${sgOutcomeText(d.engine_error, 80)}`);
  if (Number.isInteger(d.provider_status) && d.provider_status >= 100 && d.provider_status <= 599) codes.push(`Provider status: ${d.provider_status}`);
  if (d.provider_error_type) codes.push(`Provider error: ${sgOutcomeText(d.provider_error_type, 80)}`);
  return `<div class="sg-outcome" data-stage="${esc(sgOutcomeText(stage, 40))}"><p class="sg-notice" role="status"><strong>${esc(status)}</strong>${label && label !== status ? ` · <span class="sg-outcome-label">${esc(label)}</span>` : ""}</p>`
    + (note ? `<p class="sg-notice sg-outcome-note">${esc(note)}</p>` : "")
    + (codes.length ? `<p class="sg-notice sg-outcome-codes">${codes.map(esc).join(" · ")}</p>` : "") + `</div>`;
}
// When a message with a send time goes out, in the owner's timezone.
const sgSendTime = at => sjDateTime(at, {weekday:'short', month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', timeZoneName:'short'});
function sgSendTimeHtml(s) {
  const at = s.preview?.not_before;
  if (!at) return '';
  return `<p class="sg-notice sg-send-time">${s.execution_state === 'canceled' ? `Cancelled: ${esc(s.execution?.error?.message || 'it was not sent')}`
    : s.execution_state === 'completed' ? `Sent. It was planned for ${esc(sgSendTime(at))}`
    : s.held_until ? `Approved, goes out ${esc(sgSendTime(s.held_until))}` : s.state !== 'pending' ? `Not before ${esc(sgSendTime(at))}`
    : Date.parse(at) > Date.now() ? `Goes out ${esc(sgSendTime(at))}, also if you approve it earlier`
    : `Was to go out ${esc(sgSendTime(at))}; now it goes out as soon as you approve it`}</p>`;
}
function sgItemStatus(s, labels) {
  if (s.held_until) return `Approved · Goes out ${sgSendTime(s.held_until)}`;
  if (s.state === 'answered' && s.decision?.talk_first) return 'Talk first';
  if (s.input?.kind === 'draft_review' && s.state === 'answered') return 'Draft returned';
  if (sgIsAcknowledge(s) && s.state === 'answered') return 'Acknowledged';
  if (sgIsBrowserAction(s) && s.state === 'answered') return s.decision?.selected_choices?.[0] === 'done' ? 'Done' : s.decision?.selected_choices?.[0] === 'not_done' ? 'Could not do it' : labels[s.state];
  if (sgIsApproveReject(s) && s.state === 'answered') { const id = s.decision?.selected_choices?.[0]; if (id === 'approve') return 'Approved'; if (id === 'reject') return 'Rejected'; }
  if (s.category === "platform_action") return sgPlatformStatus(s);
  const emailStatus = sgEmailStatus(s);
  if (emailStatus) return emailStatus;
  if (s.operation_name === 'expert_message_send') {
    if (s.state === 'approved') return 'Approved · Awaiting delivery';
    if (s.state === 'applied' && (sgFrozenFields(s.preview, 'expert_message')?.has('session_id') || s.apply_result?.data?.session_id)) return 'Approved · Sent';
    if (s.state === 'failed') return s.error?.effect_status === 'partial_or_uncertain' ? 'Approved · Check delivery' : 'Approved · Delivery failed';
  }
  if (s.state === "applied" && ["queued", "dispatched", "completed", "canceled", "failed", "reconciliation_required"].includes(s.execution_state)) {
    return sgPlatformStatus(s);
  }
  return labels[s.state];
}
function sgExpertOutcomeHtml(s) {
  if (!s || s.operation_name !== 'expert_message_send' || !['approved', 'applied', 'failed', 'conflicted'].includes(s.state)) return '';
  const stage = s.state;
  const hasSession = !!(sgFrozenFields(s.preview, 'expert_message')?.has('session_id') || s.apply_result?.data?.session_id);
  if (stage === 'applied' && !hasSession) return '';
  if (stage === 'failed' && s.error?.effect_status === 'partial_or_uncertain')
    return '<p class="sg-notice" role="status">Check the conversation before sending again.</p>';
  const status = stage === 'approved' ? 'Approved · Awaiting delivery'
    : stage === 'applied' ? 'Sent'
    : stage === 'failed' ? 'Approved · Delivery failed'
    : 'Outdated';
  const err = s.error && typeof s.error === 'object' ? s.error : null;
  const code = sgOutcomeText(err?.code, 80);
  const retryable = err?.retryable === true;
  const note = stage === 'approved' ? 'Waiting to be delivered to the Expert session.'
    : stage === 'applied' ? 'The Expert session accepted the message.'
    : stage === 'failed' ? (
      ['busy_elsewhere', 'still_open_elsewhere'].includes(code)
        ? 'Let the active answer finish or close that client, then click Retry.'
        : retryable ? 'Fix the issue, then click Retry.'
        : 'This message could not be delivered and cannot be retried.'
    )
    : 'This proposal cannot be applied in its current state.';
  const codes = [];
  if (code) codes.push(`Error: ${code}${retryable ? ' (retryable)' : ''}`);
  return `<div class="sg-outcome" data-stage="${esc(stage)}"><p class="sg-notice" role="status"><strong>${esc(status)}</strong></p>`
    + (note ? `<p class="sg-notice sg-outcome-note">${esc(note)}</p>` : '')
    + (codes.length ? `<p class="sg-notice sg-outcome-codes">${codes.map(esc).join(' · ')}</p>` : '') + `</div>`;
}
function sgIsDraftReview(s) { return s.category === 'input_request' && s.input?.kind === 'draft_review'; }
// A report or document to read: one Acknowledge button and no answer. Its conversation is the thread of the Task it belongs to.
function sgIsAcknowledge(s) { return s.category === 'input_request' && s.input?.kind === 'acknowledge'; }
// Agent-written text (explanations, rationale, purpose, question notes) in the chat's markdown: bold, lists, headings,
// links. Without the chat renderer it falls back to plain text with links.
function sgRichText(text) {
  return typeof chatViewMarkdown === 'function' ? `<div class="sg-rich">${chatViewMarkdown(text)}</div>` : `<p>${renderSafeLinks(text)}</p>`;
}
// Enhance simple heading/list reports only. Never require a new submission format.
function sgReportHtml(text, rowId) {
  if (typeof chatViewMarkdown !== 'function') return sgInputExplanation(text);
  const markdown = chatViewMarkdown(text);
  const original = rowId ? sgReadingHtml(markdown) : `<div class="sg-report">${markdown}</div>`;
  if (!rowId) return original;
  const template = document.createElement('template');
  template.innerHTML = markdown;
  const blocks = [...template.content.children];
  const first = blocks.findIndex(el => el.matches('ul'));
  if (first < 1 || blocks.length - first < 3) return original;
  const intro = blocks.slice(0, first - 1);
  if (intro.some(el => !el.matches('blockquote,p:not(.gc-heading)'))) return original;
  const groups = [];
  const isHeading = el => el?.matches('p.gc-heading') || (el?.matches('p') &&
    el.firstElementChild?.matches('strong:only-child') && el.firstElementChild.textContent === el.textContent);
  for (let i = first - 1; i < blocks.length;) {
    const heading = blocks[i], list = blocks[i + 1];
    if (!isHeading(heading)) return original;
    if (!list?.matches('ul') || list.querySelector('ul,ol')) return original;
    i += 2;
    // A plain line after a list ("Nothing was dropped.") stays with that group as its note.
    const notes = [];
    while (i < blocks.length && blocks[i].matches('p') && !isHeading(blocks[i])) notes.push(blocks[i++].outerHTML);
    const rows = [...list.children].map((item, index) => {
      const full = item.textContent.trim();
      const lead = item.firstChild?.nodeName === 'STRONG' ? item.firstChild.textContent : full;
      const words = lead.split(/\s+/);
      const title = (words.length > 6 ? words.slice(0, 6).join(' ') + '…' : lead).replace(/\s*[—–:]\s*$/, '');
      // Skip the repeated lead only when it is plain text and a separator ends it or follows it.
      const after = item.childNodes[1]?.nodeType === 3 ? item.childNodes[1].data : null;
      if (item.firstChild?.nodeName === 'STRONG' && !item.firstChild.children.length && words.length <= 6 && after !== null &&
          (/[—–:]\s*$/.test(lead) || /^\s*[—–:]\s+/.test(after)) && full.length > lead.length + 3) {
        item.firstChild.remove();
        item.firstChild.data = item.firstChild.data.replace(/^\s*[—–:]?\s+/, '');
      }
      const meta = full.match(/\((?:by |from )?((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}|blocked)\)$/i)?.[1];
      return `<li><details name="sg-report-${esc(rowId)}"><summary>
        <span aria-hidden="true">${String(index + 1).padStart(2,'0')}</span>
        <span class="sg-brief-title">${esc(title)}</span>
        <span class="sg-brief-meta">${esc(meta || '')}</span>
      </summary><div class="sg-brief-full">${item.innerHTML}</div></details></li>`;
    });
    groups.push(`<div class="sg-brief-group"><div class="sg-brief-label">${heading.innerHTML} <span>· ${rows.length}</span></div><div class="sg-brief-items"><ul>${rows.join('')}</ul>${notes.length ? `<div class="sg-brief-note">${notes.join('')}</div>` : ''}</div></div>`);
  }
  const context = intro.length ? `<details class="sg-brief-context"><summary>Report context</summary>${intro.map(el => el.outerHTML).join('')}</details>` : '';
  return `<div class="sg-report sg-brief">${groups.join('')}${context}</div>`;
}
// A report read on its own in the Focus review: a paragraph wholly in quotation marks reads as a quote, a bold lead line
// as a light heading, and a bullet list whose every item is "**Name**: text" as a two-column table.
function sgReadingHtml(markdown) {
  const template = document.createElement('template');
  template.innerHTML = markdown;
  for (const block of [...template.content.children]) {
    if (block.matches('p:not(.gc-heading)')) sgReadingParagraph(block);
    else if (block.matches('ul')) sgReadingTable(block);
  }
  return `<div class="sg-report sg-read">${template.innerHTML}</div>`;
}
// "Label (note)" becomes the label with the note set apart in grey.
function sgReadingLabel(strong) {
  const text = strong.textContent.trim().replace(/:$/, '');
  if (strong.children.length) return strong.innerHTML.replace(/:\s*$/, '');
  const note = /^(.+?)\s*\(([^()]+)\)$/.exec(text);
  return note ? `${esc(note[1])}<span class="sg-read-note"> · ${esc(note[2])}</span>` : esc(text);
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
  const heading = html => Object.assign(document.createElement('p'), {className: 'sg-read-heading', innerHTML: html});
  // The whole line is bold, or bold with a bracketed note after it: a heading, unless it reads as a sentence.
  const tail = /^\s*\(([^()]+)\)\s*:?\s*$/.exec(restText);
  if ((!restText.trim() || (tail && rest.every(n => n.nodeType === 3))) && words <= 14 && !/[.!?]$/.test(label)) {
    p.replaceWith(heading(sgReadingLabel(lead) + (tail ? `<span class="sg-read-note"> · ${esc(tail[1])}</span>` : '')));
    return;
  }
  // A short bold label ending in a colon, then the text: the label above as a heading, the text below it.
  const first = rest[0], sep = first?.nodeType === 3 ? /^\s*(?:\(([^()]+)\))?\s*:\s+(?=\S)/.exec(first.data) : null;
  if (words > 6 || !first || !(sep || (/:$/.test(label) && first.nodeType === 3 && /^\s+\S/.test(first.data)))) return;
  if (sep && /:$/.test(label)) return;
  first.data = first.data.slice(sep ? sep[0].length : first.data.match(/^\s+/)[0].length).replace(/^\p{Ll}/u, c => c.toUpperCase());
  lead.remove();
  p.before(heading(sgReadingLabel(lead) + (sep?.[1] ? `<span class="sg-read-note"> · ${esc(sep[1])}</span>` : '')));
}
function sgReadingTable(list) {
  const rows = [];
  for (const item of [...list.children].map(li => li.cloneNode(true))) {
    const lead = item.firstChild, after = lead?.nextSibling;
    if (lead?.nodeName !== 'STRONG' || after?.nodeType !== 3 || item.querySelector('ul,ol')) return;
    const sep = /:$/.test(lead.textContent.trim()) ? /^\s+(?=\S)/.exec(after.data) : /^\s*(?:\(([^()]+)\))?\s*(?::|\s[—–-])\s+(?=\S)/.exec(after.data);
    if (!sep) return;
    const name = sgReadingLabel(lead) + (sep[1] ? `<span class="sg-read-note"> · ${esc(sep[1])}</span>` : '');
    after.data = after.data.slice(sep[0].length);
    lead.remove();
    rows.push(`<tr><td>${name}</td><td>${item.innerHTML}</td></tr>`);
  }
  if (rows.length < 2) return;
  list.outerHTML = `<table class="sg-read-table"><tbody>${rows.join('')}</tbody></table>`;
}
function sgIsQuestionnaire(s) { return s.category === 'input_request' && s.input?.schema_version === 2; }
// A card the owner put off: still waiting, out of the queue until this time.
function sgSnoozed(s) { return Date.parse(s.attention?.snoozed_until || '') > Date.now(); }
// A question for the owner (asking or requesting something), as opposed to a draft to review or something to read.
function sgIsAsk(s) { return s.category === 'input_request' && ['question', 'request'].includes(s.input?.kind); }
// Something the owner does in a browser tab: the tab's card, one optional note and two answers (Done, Could not do it), no radios.
function sgIsBrowserAction(s) { return s.category === 'input_request' && s.input?.kind === 'browser_action'; }
// An ask whose only answers are Approve and Reject, one of them: shown as a decision, Reject and Approve buttons under an optional
// note, with no choice list and no Send.
function sgIsApproveReject(s) {
  const ids = sgIsAsk(s) && !sgIsQuestionnaire(s) && s.input.selection_mode === 'single' && Array.isArray(s.input.choices) ? s.input.choices.map(c => c?.id).sort() : [];
  return ids.length === 2 && ids[0] === 'approve' && ids[1] === 'reject';
}
function sgQuestionFormValid(s) {
  const f = s.input, qs = f?.questions;
  return sgIsQuestionnaire(s) && f.kind === 'question' && f.response_policy === 'owner_only'
    && Array.isArray(qs) && qs.length > 0 && qs.length <= 10 && new Set(qs.map(q => q?.id)).size === qs.length
    && qs.every(q => q && typeof q.id === 'string' && /^[a-zA-Z0-9_-]{1,40}$/.test(q.id) && typeof q.prompt === 'string' && q.prompt.trim()
      && typeof q.required === 'boolean' && typeof q.notes_required === 'boolean'
      && ['none','single','multiple'].includes(q.selection_mode) && Array.isArray(q.choices)
      && (q.selection_mode === 'none' ? !q.choices.length : q.choices.length >= 2 && q.choices.length <= 26)
      && new Set(q.choices.map(c => c?.id)).size === q.choices.length
      && q.choices.every(c => c && typeof c.id === 'string' && /^[a-zA-Z0-9_-]{1,40}$/.test(c.id) && typeof c.label === 'string' && c.label.trim() && typeof c.explanation === 'string' && c.explanation.trim()));
}
function sgQuestionAnswers(s, values) {
  return s.input.questions.map(q => {
    const a = values.find(a => a.question_id === q.id);
    return {question_id:q.id, selected_choices:[...(a?.selected_choices || [])].sort(), notes:a?.notes ?? '',
      ...((a?.not_now || a?.status === 'not_now') ? {not_now:true} : {})};
  });
}
function sgQuestionErrors(s, answers) {
  const errors = {};
  for (const [i,q] of s.input.questions.entries()) {
    const a = answers[i], filled = a.selected_choices.length > 0 || !!a.notes.trim();
    if ((a.not_now || a.status === 'not_now') && filled) errors[q.id] = 'Not now cannot be combined with an answer.';
    else if (a.not_now || a.status === 'not_now') continue;
    else if (q.required && !filled) errors[q.id] = 'Choose an option or write an answer.';
    else if (filled && q.notes_required && !a.notes.trim()) errors[q.id] = 'A written answer is required.';
    else if ([...a.notes].length > 8000) errors[q.id] = 'Use at most 8000 characters.';
  }
  const saved = answers.map(a => ({question_id:a.question_id, selected_choices:a.selected_choices, notes:a.notes,
    status:a.not_now || a.status === 'not_now' ? 'not_now' : a.notes.trim() || a.selected_choices.length ? 'answered' : 'skipped'}));
  if (answers.reduce((n,a) => n+[...a.notes].length,0) > 32000 || new TextEncoder().encode(JSON.stringify(saved)).length > 65536)
    errors._form = 'Combined answers must contain at most 32000 characters of notes and fit within 64 KiB.';
  return errors;
}
function sgQuestionDecisionValid(s) {
  const answers = s.decision?.answers;
  return s.decision?.schema_version === 2 && Array.isArray(answers) && answers.length === s.input.questions.length
    && answers.every((a,i) => a?.question_id === s.input.questions[i].id && typeof a.notes === 'string'
      && Array.isArray(a.selected_choices) && new Set(a.selected_choices).size === a.selected_choices.length
      && a.selected_choices.every(id => s.input.questions[i].choices.some(c => c.id === id))
      && (s.input.questions[i].selection_mode !== 'single' || a.selected_choices.length <= 1)
      && (a.status === 'not_now' ? !a.notes && !a.selected_choices.length
        : a.status === (a.notes.trim() || a.selected_choices.length ? 'answered' : 'skipped')))
    && !Object.keys(sgQuestionErrors(s, answers)).length;
}
function sgQuestionMatches(s, answers) {
  return s.state === 'answered' && sgQuestionDecisionValid(s) && sgEqual(sgQuestionAnswers(s, s.decision.answers), answers);
}
// Shared editable-text scaffold. Both draft content and question answers retain their DOM nodes during refresh.
function sgAnswerTextField(label, id, className, maxLength) {
  const caption = document.createElement('label'); caption.className = 'sg-content-label'; caption.textContent = label; caption.htmlFor = id;
  const field = document.createElement('textarea'); field.id = id; field.rows = 1; field.className = className;
  field.maxLength = maxLength; field.spellcheck = true; field.setAttribute('aria-label', label);
  return {caption, field};
}
function sgDraftValues(s) { return s.draft_review?.values || Object.fromEntries((s.input?.draft_fields || []).map(f => [f.id, f.value])); }
function sgDraftProblem(s, values, final = false) {
  for (const field of s.input.draft_fields) {
    const value = values[field.id];
    if (typeof value !== 'string' || value.length > 16000) return `${field.label} must contain at most 16000 characters.`;
    if (field.multiline === false && /[\r\n]/.test(value)) return `${field.label} must be a single line.`;
    if (final && field.required && !value.trim()) return `${field.label} is required before returning the draft.`;
  }
  return Object.values(values).reduce((n, value) => n + value.length, 0) > 32000 ? 'Draft content must contain at most 32000 characters.' : '';
}
function sgPlatformCancellation(s) {
  const execution = s.platform?.execution || {};
  return {
    canCancel: !execution.historical && s.state === 'applied' && ['queued', 'dispatched'].includes(s.execution_state)
      && !execution.cancellation,
    label: 'Cancel execution', notice: '',
  };
}
function sgPlatformPreview(s) {
  if (!sgPlatformComplete(s)) return "";
  const sub = s.platform.submission, p = sub.payload;
  const line = (label, value) => value == null || value === "" || Array.isArray(value) && !value.length ? "" : `<div class="sg-platform-field"><strong>${esc(label)}</strong><span>${esc(Array.isArray(value) ? value.join(", ") : String(value))}</span></div>`;
  const message = (subject, body) => `${subject ? `<h3>${esc(subject)}</h3>` : ""}<pre class="sg-message">${esc(body)}</pre>`;
  const content = line("From", p.from_address) + line("To", p.to) + line("CC", p.cc) + line("BCC", p.bcc) + sgEmailTextHtml(p.subject, p.body);
  return `<div class="sg-platform">${sub.why ? `<div class="sg-rationale"><h3>Purpose</h3>${sgRichText(sub.why)}</div>` : ""}
    ${content}${line("Attachments", p.media)}${line("Scheduled after", sub.not_before)}${line("Window ends", sub.window_end)}</div>`;
}

// Proposal content shown before any decision. It reads only the frozen preview: nothing here fetches provider data or rewrites text.
const SG_HIDDEN_KEY = /pass(word|wd|phrase|code)|secret|credential|private[_-]?key|authorization|(access|refresh|auth|api|bearer|session)[_-]?(token|key)|(^|[_-])tokens?$|content_base64|attachment[_-]?bytes|(^|[_-])bytes$/i;
const SG_INTERNAL_KEY = /(^|[_-])(hash|digest|sha256|sha512|revision|etag|idempotency[_-]?key|request[_-]?id|principal[_-]?id|nonce|timestamp)s?($|[_-])|(^|[_-])(created|updated|applied|decided|deleted|last_attempt|first_seen|last_seen)_at$/i;
const SG_LABELS = { status: 'Status', state: 'Status', assignee: 'Assignee', assignee_id: 'Assignee', assigned_to: 'Assignee', owner: 'Owner', schedule: 'Schedule', cron: 'Schedule',
  permission: 'Permission', permissions: 'Permissions', tool_policy: 'Permission', role: 'Role', id: 'ID', title: 'Title', name: 'Name', description: 'Description', due: 'Due date', due_date: 'Due date',
  task_ids: 'Tasks' };
const SG_FIRST_CHANGES = 4;
const sgPlain = v => !!v && typeof v === 'object' && !Array.isArray(v);
const sgEmptyValue = v => v == null || v === '' || (Array.isArray(v) && !v.length);
const sgIsCreationChange = change => !!change && change.kind === 'structured'
  && change.resource?.resource_id === 'new'
  && Array.isArray(change.fields) && change.fields.some(f => f && f.before == null && !sgEmptyValue(f.after))
  && change.fields.every(f => !f || f.before == null);
const sgCreationHeading = target => !target ? 'New item' : /^new\b/i.test(target) ? target : `New ${target[0].toLowerCase()}${target.slice(1)}`;
const SG_CREATION_ORDER = new Map([
  ['task', 0], ['tasks', 0], ['task_ids', 0],
  ['workflow', 1], ['type', 2], ['toolkits', 3], ['client', 4], ['model', 5], ['effort', 6], ['arguments', 7], ['when', 8],
  ['brief', 10],
]);
const SG_CREATION_ORDERS = {
  agent_type: new Map([
    ['id', 0], ['title', 1], ['description', 2], ['toolkits', 3], ['client', 4], ['model', 5], ['effort', 6], ['workflow', 7],
    ['instructions', 10],
  ]),
};
function sgEqual(a, b) {
  if (a === b) return true;
  if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((x, i) => sgEqual(x, b[i]));
  if (sgPlain(a) && sgPlain(b)) { const keys = new Set([...Object.keys(a), ...Object.keys(b)]); return [...keys].every(k => sgEqual(a[k], b[k])); }
  return false;
}
function sgLabel(segment) {
  const key = String(segment).toLowerCase();
  if (SG_LABELS[key]) return SG_LABELS[key];
  const words = String(segment).replace(/_json$/, '').replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_\-.]+/g, ' ').trim().toLowerCase();
  return words ? words[0].toUpperCase() + words.slice(1) : 'Value';
}
const sgSegments = path => String(path).split('.').filter(part => part && !/^\d+$/.test(part));
const sgTextBlock = (text, label) => `<div class="sg-text" tabindex="0" role="region" aria-label="${esc(label)}">${esc(text)}</div>`;
// An instant on a card in the owner's time zone, which it names; '' for any other value.
function sgInstant(v) {
  return typeof v === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)$/.test(v)
    ? sjDateTime(v, {year: 'numeric', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short'}) : '';
}
function sgValue(v) {
  if (v == null) return '<span class="sg-none">None</span>';
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  if (typeof v === 'number') return esc(String(v));
  if (sgInstant(v)) return esc(sgInstant(v));
  if (typeof v === 'string') return v === '' ? '<span class="sg-none">Empty</span>' : v.length > 240 || v.split('\n').length > 6 ? sgTextBlock(v, 'Full text') : `<span class="sg-val-text">${esc(v)}</span>`;
  if (Array.isArray(v)) return v.length ? `<ul class="sg-val-list">${v.map(x => `<li>${sgValue(x)}</li>`).join('')}</ul>` : '<span class="sg-none">None</span>';
  const entries = Object.entries(v).filter(([k]) => !SG_INTERNAL_KEY.test(k));
  return entries.length ? `<dl class="sg-val-obj">${entries.map(([k, x]) => `<dt>${esc(sgLabel(k))}</dt><dd>${SG_HIDDEN_KEY.test(k) ? '<span class="sg-none">Value hidden</span>' : sgValue(x)}</dd>`).join('')}</dl>` : '<span class="sg-none">None</span>';
}
// A connector call held for approval ("An agent wants to use Google Calendar (create event)...") arrives as labeled lines. Shown as a card:
// a calendar event reads like an event, any other call as a label and value grid. Every submitted field stays on screen.
function sgConnectorCard(explanation) {
  const match = /^An agent wants to use (.+?) \((.+?)\)\. Nothing happens unless you approve\. Exactly what it will submit:\n\n([\s\S]*)$/.exec(typeof explanation === 'string' ? explanation : '');
  if (!match) return null;
  const [, service, action, body] = match, fields = [];
  for (const line of body.split('\n')) {
    if (line.startsWith('    ') && fields.length) { fields[fields.length - 1][1] += '\n' + line.slice(4); continue; }
    const at = line.indexOf(': ');
    if (at < 1) return null;
    fields.push([line.slice(0, at), line.slice(at + 2)]);
  }
  if (!fields.length) return null;
  const note = `<p class="sg-gate-note">An agent wants to use ${esc(service)} (${esc(action)}). Nothing happens unless you approve.</p>`;
  const json = text => { try { return JSON.parse(text); } catch { return undefined; } };
  const rows = list => `<dl class="sg-gate-rows">${list.map(([label, value]) => `<dt>${esc(label)}</dt><dd>${value}</dd>`).join('')}</dl>`;
  const text = value => esc(value).replace(/\n/g, '<br>');
  if (service === 'Google Calendar' && /^(create|update) event$/.test(action)) {
    const get = new Map(fields.map(([k, v]) => [k.toLowerCase(), v])), used = new Set();
    const take = key => { used.add(key); return get.get(key); };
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
      const sameDay = end && day(end) === day(start);
      when = `<strong>${esc(day(start))}</strong> · ${esc(hour(start))}${end ? ` – ${sameDay ? '' : esc(day(end)) + ' · '}${esc(hour(end))}` : ''}`;
    } else if (startText || endText) when = esc([startText, endText].filter(Boolean).join(' → '));
    const title = take('summary'), people = take('attendees'), about = take('description');
    const list = json(people || '');
    const guests = Array.isArray(list) && list.every(x => x && typeof x.email === 'string')
      ? list.map(x => `<span class="sg-cal-guest">${esc(x.email)}</span>`).join('') : (people ? `<span class="sg-cal-guest">${esc(people)}</span>` : '');
    const meta = [];
    const calendar = take('calendarid'); if (calendar) meta.push(['Calendar', esc(calendar)]);
    const meet = take('addgooglemeeturl'); if (meet) meta.push(['Google Meet', meet === 'true' ? 'A Meet link is added' : esc(meet)]);
    const reminders = take('overridereminders');
    if (reminders) {
      const parsed = json(reminders);
      meta.push(['Reminder', Array.isArray(parsed) && parsed.every(x => x && typeof x.minutes === 'number')
        ? parsed.map(x => `${esc(String(x.method || 'popup').replace(/^./, c => c.toUpperCase()))}, ${x.minutes} min before`).join('<br>') : esc(reminders)]);
    }
    const notify = take('notificationlevel'); if (notify) meta.push(['Notify guests', esc(notify === 'ALL' ? 'Everyone' : notify.toLowerCase())]);
    for (const [key, value] of fields) if (!used.has(key.toLowerCase())) meta.push([key, text(value)]);
    return `<div class="sg-gate">${note}<div class="sg-cal">
      <div class="sg-cal-title">${title ? esc(title) : '<span class="sg-none">No title</span>'}</div>
      ${when ? `<div class="sg-cal-when">${when}${zone ? ` <span class="sg-cal-zone">${esc(zone)}</span>` : ''}</div>` : (zone ? `<div class="sg-cal-when"><span class="sg-cal-zone">${esc(zone)}</span></div>` : '')}
      ${guests ? `<div class="sg-cal-guests">${guests}</div>` : ''}
      ${about ? `<div class="sg-cal-about">${text(about)}</div>` : ''}
      ${meta.length ? rows(meta) : ''}</div></div>`;
  }
  return `<div class="sg-gate">${note}${rows(fields.map(([k, v]) => [k, text(v)]))}</div>`;
}
// Overseer binds its exact saved delta/plan into the explanation. Present that
// frozen material without rewriting the Signoff or fetching a newer revision.
function sgInputExplanation(explanation) {
  const gate = sgConnectorCard(explanation);
  if (gate) return gate;
  const fallback = () => `<div class="sg-rationale">${sgRichText(explanation)}</div>`;
  const marker = '\n\nBound material:\n';
  if (typeof explanation !== 'string' || !explanation.includes(marker)) return fallback();
  const split = explanation.lastIndexOf(marker);
  let material;
  try { material = JSON.parse(explanation.slice(split + marker.length)); } catch { return fallback(); }
  if (!sgPlain(material) || !sgPlain(material.targets) || Object.keys(material).length < 2) return fallback();
  const delta = material.delta;
  if (delta !== undefined && (!sgPlain(delta) || delta.schema_version !== 1 ||
      typeof delta.change_direction !== 'string' || !delta.change_direction.trim() || !sgPlain(delta.scope))) return fallback();

  // Unlike generic change previews, do not filter fields in plans, evidence or
  // unfamiliar material: those may affect the owner's decision.
  const value = item => {
    if (item === null) return '<span class="sg-none">None</span>';
    if (typeof item === 'boolean') return item ? 'Yes' : 'No';
    if (Array.isArray(item)) return item.length ? `<ul>${item.map(x => `<li>${value(x)}</li>`).join('')}</ul>` : '<span class="sg-none">None</span>';
    if (sgPlain(item)) return `<dl>${Object.entries(item).map(([key, x]) => `<dt>${esc(sgLabel(key))}</dt><dd>${value(x)}</dd>`).join('')}</dl>`;
    return `<span class="sg-bound-text">${esc(String(item))}</span>`;
  };
  const section = (label, item) => `<section><h4>${esc(label)}</h4>${value(item)}</section>`;
  const nonempty = item => item != null && item !== '' && (!Array.isArray(item) || item.length);
  let content = '';
  if (delta) {
    content += section('Proposed change', delta.change_direction);
    const labels = {description: 'Applies to', conditions: 'When', exceptions: 'Exceptions',
      project_ids: 'Projects', work_types: 'Types of work', workflow_refs: 'Workflows'};
    for (const [key, item] of Object.entries(delta.scope)) {
      if (nonempty(item)) content += section(labels[key] || sgLabel(key), item);
    }
    if (nonempty(delta.target_refs)) content += section('Areas to update', delta.target_refs);
    if (nonempty(delta.uncertainties)) content += section('Open questions', delta.uncertainties);
    if (nonempty(delta.ranking_reason)) content += section('Why review this', delta.ranking_reason);
    // Bookkeeping remains available in the exact saved record below. New fields
    // are shown rather than silently discarded by an older client.
    const known = new Set(['schema_version', 'delta_id', 'revision', 'summary', 'change_direction', 'scope',
      'target_refs', 'uncertainties', 'ranking_reason', 'created_at', 'created_by', 'proposal_ids', 'support_summary']);
    for (const [key, item] of Object.entries(delta)) {
      if (!known.has(key)) content += section(sgLabel(key), item);
    }
    if (nonempty(delta.support_summary)) content += `<details><summary>Supporting observations</summary>${value(delta.support_summary)}</details>`;
  }
  for (const [key, item] of Object.entries(material)) {
    if (key !== 'targets' && key !== 'delta') content += section(sgLabel(key), item);
  }
  return `<div class="sg-rationale">${sgRichText(explanation.slice(0, split))}</div>
    <div class="sg-content sg-bound-material">${content}<details class="sg-bound-record"><summary>Saved record</summary>${sgTextBlock(JSON.stringify(material, null, 2), 'Exact saved approval record')}</details></div>`;
}
function sgChangeRows(changes) {
  const rows = [];
  const target = change => change.resource && (typeof change.resource === 'string' ? change.resource : change.resource.label) || (change.resource && change.resource.resource_type ? sgLabel(change.resource.resource_type) : 'Change');
  const add = (to, segments, before, after, create = false, resourceType = '') => {
    if (segments.some(k => SG_INTERNAL_KEY.test(k)) || sgEqual(before ?? null, after ?? null)) return;
    if (create && sgEmptyValue(after)) return;
    const topKey = String(segments[0] || '').toLowerCase();
    if (segments.some(k => SG_HIDDEN_KEY.test(k))) { rows.push({ target: to, resourceType, label: segments.map(sgLabel).join(' › '), hidden: true, create, topKey }); return; }
    if ((before == null || sgPlain(before)) && (after == null || sgPlain(after)) && (sgPlain(before) || sgPlain(after)) && segments.length < 6) {
      for (const k of new Set([...Object.keys(before || {}), ...Object.keys(after || {})])) add(to, [...segments, k], before?.[k], after?.[k], create, resourceType);
      return;
    }
    rows.push({ target: to, resourceType, label: segments.map(sgLabel).join(' › '), before, after, create, topKey });
  };
  for (const change of changes) {
    const to = target(change);
    const resourceType = change.resource && typeof change.resource === 'object' ? (change.resource.resource_type || '') : '';
    if (change.kind === 'text') {
      if (change.before !== change.after) rows.push({ target: to, resourceType, label: 'Text', text: true, before: change.before, after: change.after });
    } else {
      const create = sgIsCreationChange(change);
      for (const field of change.fields || []) if (field && typeof field.path === 'string') add(to, sgSegments(field.path), field.before, field.after, create, resourceType);
    }
  }
  return rows;
}
function sgRowHtml(r) {
  if (r.create) {
    if (r.hidden) return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd><span class="sg-none">Value hidden</span></dd></div>`;
    return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd>${sgValue(r.after)}</dd></div>`;
  }
  if (r.hidden) return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd><span class="sg-none">Changed · value hidden</span></dd></div>`;
  if (r.text) {
    const body = !r.after ? '<span class="sg-none">Removed</span>' : sgTextBlock(r.after, `Proposed text for ${r.target}`);
    return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd>${body}<details class="sg-fulltext"><summary>Show before and after</summary><h4>Before</h4>${!r.before ? '<span class="sg-none">None</span>' : sgTextBlock(r.before, 'Text before')}<h4>After</h4>${!r.after ? '<span class="sg-none">Removed</span>' : sgTextBlock(r.after, 'Text after')}</details></dd></div>`;
  }
  return `<div class="sg-change"><dt>${esc(r.label)}</dt><dd><span class="sg-from">${sgValue(r.before)}</span><span class="sg-arrow" role="img" aria-label="changed to">→</span><span class="sg-to">${r.after == null ? '<span class="sg-none">Removed</span>' : sgValue(r.after)}</span></dd></div>`;
}
function sgGroupRows(rows) {
  const groups = [];
  for (const r of rows) { const last = groups[groups.length - 1]; if (last && last.target === r.target) last.rows.push(r); else groups.push({ target: r.target, resourceType: r.resourceType || '', rows: [r] }); }
  return groups;
}
function sgRowGroups(rows) {
  return sgGroupRows(rows).map(g => `<section class="sg-change-group"><h4>${esc(g.target)}</h4><dl class="sg-changes">${g.rows.map(sgRowHtml).join('')}</dl></section>`).join('');
}
function sgJobRows(changes) {
  const rows = [];
  for (const change of changes) {
    const fields = Object.fromEntries((change.fields || []).filter(f => f && typeof f.path === 'string').map(f => [f.path, f.after]));
    const program = sgPlain(fields.program) ? fields.program : {};
    const kind = fields.program_kind ?? fields.kind ?? (typeof fields.program === 'string' ? fields.program : program.kind);
    const args = fields.arguments_json ?? fields.arguments ?? fields.args ?? program.arguments ?? program.args;
    const to = change.resource && change.resource.label || 'Scheduled job';
    if (typeof kind === 'string' && kind) rows.push({ target: to, label: 'Program', value: kind });
    if (args != null) rows.push({ target: to, label: 'Arguments', value: args });
  }
  return rows;
}
// Generic readable content. Queue jobs only appear when nothing else describes the change.
function sgChangesHtml(preview) {
  const type = change => change && change.resource && change.resource.resource_type;
  const all = preview.changes.filter(Boolean);
  const rows = sgChangeRows(all.filter(change => type(change) !== 'jobs'));
  if (!rows.length) {
    const jobs = all.every(change => type(change) === 'jobs') ? sgJobRows(all) : [];
    return jobs.length ? `<div class="sg-content sg-changes-wrap"><h3>Proposed change</h3>${jobs.map(r => `<section class="sg-change-group"><h4>${esc(r.target)}</h4><dl class="sg-changes"><div class="sg-change"><dt>${esc(r.label)}</dt><dd>${sgValue(r.value)}</dd></div></dl></section>`).join('')}</div>` : '';
  }
  if (rows.every(r => r.create)) {
    return `<div class="sg-content sg-changes-wrap sg-create-wrap">${sgGroupRows(rows).map(g => {
      const order = SG_CREATION_ORDERS[g.resourceType] || SG_CREATION_ORDER;
      const ordered = [...g.rows].sort((a, b) => (order.get(a.topKey) ?? 9) - (order.get(b.topKey) ?? 9));
      return `<section class="sg-change-group"><h3>${esc(sgCreationHeading(g.target))}</h3><dl class="sg-changes">${ordered.map(sgRowHtml).join('')}</dl></section>`;
    }).join('')}</div>`;
  }
  const rest = rows.slice(SG_FIRST_CHANGES);
  return `<div class="sg-content sg-changes-wrap"><h3>Proposed change</h3>${sgRowGroups(rows.slice(0, SG_FIRST_CHANGES))}${rest.length ? `<details class="sg-more-changes"><summary>Show all changes (${rest.length} more)</summary>${sgRowGroups(rest)}</details>` : ''}</div>`;
}
// Frozen structured fields of one resource type; conflicting duplicates or malformed entries make the whole preview unavailable.
function sgFrozenFields(preview, resourceType) {
  const changes = (preview && Array.isArray(preview.changes) ? preview.changes : []).filter(c => c && c.kind === 'structured' && c.resource && c.resource.resource_type === resourceType);
  if (changes.length !== 1 || !Array.isArray(changes[0].fields)) return null;
  const map = new Map();
  for (const f of changes[0].fields) {
    if (!f || typeof f.path !== 'string' || !('after' in f)) return null;
    if (map.has(f.path) && !sgEqual(map.get(f.path), f.after)) return null;
    map.set(f.path, f.after);
  }
  return map;
}
const sgNonblank = v => typeof v === 'string' && v.trim() !== '';
const sgStringList = v => Array.isArray(v) && v.every(sgNonblank);
const sgUnavailable = what => ({ ok: false, html: `<div class="sg-content sg-unavailable" role="alert"><h3>Preview unavailable</h3><p>The exact ${esc(what)} could not be shown, so this proposal cannot be approved from here.</p></div>` });
const sgField = (label, valueHtml) => `<div class="sg-content-row" data-sg-field="${esc(String(label).toLowerCase())}"><span class="sg-content-label">${esc(label)}</span><span class="sg-content-value">${valueHtml}</span></div>`;
// Why it is proposed, then what the program read for the owner beside the change: who gets it and what came before. The
// messages that came before ("They wrote", "You wrote", "Dana wrote", "You last wrote here") wait behind one line, under the
// recipient they belong to, until the owner opens it. Telegram lists the other facts in the same order (`_fact_lines`).
const sgEarlierMessage = fact => /\bwrote( here)?$/.test(fact.label);
function sgFactsHtml(preview) {
  const facts = (Array.isArray(preview.facts) ? preview.facts : []).filter(f => f && sgNonblank(f.label));
  const field = f => sgField(f.label,
    [sgNonblank(f.text) ? esc(f.text) : '', sgInstant(f.at) ? `<span class="sg-fact-time">${esc(relativeDueTime(f.at))}, ${esc(sgInstant(f.at))}</span>` : '']
      .filter(Boolean).join(' · '));
  const rows = facts.map((f, i) => {
    if (!sgEarlierMessage(f)) return field(f);
    const first = !i || !sgEarlierMessage(facts[i - 1]), last = i === facts.length - 1 || !sgEarlierMessage(facts[i + 1]);
    return `${first ? '<details class="sg-earlier"><summary>Earlier messages</summary>' : ''}${field(f)}${last ? '</details>' : ''}`;
  });
  return rows.length ? `<section class="sg-content sg-facts" aria-label="Facts">${rows.join('')}</section>` : '';
}
// Only selected same-origin extension assets register provider renderers.
const SG_MESSAGE_RENDERERS = new Map();
function registerSignoffRenderer(operation, renderer) {
  if (!/^[a-z][a-z0-9_]+$/.test(operation) || SG_MESSAGE_RENDERERS.has(operation)
      || !renderer || !['preview','values','fieldError'].every(name => typeof renderer[name] === 'function'))
    throw new Error('Invalid or duplicate Signoff renderer');
  SG_MESSAGE_RENDERERS.set(operation, Object.freeze(renderer));
}
window.registerSignoffRenderer = registerSignoffRenderer;
window.signoffMessageRenderer = operation => SG_MESSAGE_RENDERERS.get(operation);
// Short recipient text for a list of addresses: the first one (its name when "Name <addr>"), then " +N" for the others.
function sgAddressRecipient(list) {
  const items = (Array.isArray(list) ? list : [list]).filter(sgNonblank).map(a => a.trim());
  if (!items.length) return '';
  const m = /^"?([^<>"]*?)"?\s*<[^<>]*>$/.exec(items[0]);
  return ((m && m[1].trim()) || items[0].replace(/^<|>$/g, '').trim()) + (items.length > 1 ? ` +${items.length - 1}` : '');
}
// Who a Signoff read with its preview is addressed to, as short plain text; '' when unknown. Never throws.
function sgSignoffRecipient(s) {
  try {
    const preview = s && s.preview, renderer = SG_MESSAGE_RENDERERS.get(s && s.operation_name);
    if (renderer && typeof renderer.recipient === 'function') return String(renderer.recipient(preview) || '').trim();
    for (const change of preview && Array.isArray(preview.changes) ? preview.changes : []) {
      if (!change || change.kind !== 'structured' || !/_account$/.test(change.resource && change.resource.resource_type || '') || !Array.isArray(change.fields)) continue;
      const to = change.fields.find(f => f && f.path === 'to');
      const text = to && sgAddressRecipient(to.after);
      if (text) return text;
    }
    for (const effect of preview && Array.isArray(preview.effects) ? preview.effects : []) {
      const line = typeof effect === 'string' ? effect : effect && effect.description;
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
function sgMessageValues(s) {
  const custom = SG_MESSAGE_RENDERERS.get(s.operation_name);
  if(custom)return custom.values(s);
  return null;
}

// The same editor/save/revision flow serves each structured message type.
function sgMessageFieldError(s,key,value) {
  const custom=SG_MESSAGE_RENDERERS.get(s.operation_name);
  if(custom)return custom.fieldError(key,value);
  return 'This field cannot be edited.';
}
// The coordinator's filing on a timeline, when a permission setting holds it for the owner's review: the item, one line per change, the owner's quoted words.
const SG_TIMELINE_TYPES = { task: 'Task', project: 'Project', global: 'Global' };
function sgTimelineLine(c) {
  const text = sgNonblank(c?.text) ? c.text : '', question = sgNonblank(c?.question) ? c.question : '';
  if (c?.action === 'add') return sgNonblank(c.kind) && text ? `Add ${c.kind}: ${text}` : null;
  if (c?.action === 'remove') return text ? `Remove: ${text}${sgNonblank(c.reason) ? ` (reason: ${c.reason})` : ''}` : null;
  if (c?.action === 'ask') return text ? `Ask${c.blocking ? ' (blocking)' : ''}: ${text}` : null;
  if (c?.action === 'answer') return question && text ? `Answer “${question}”: ${text}` : null;
  if (c?.action === 'drop') return question ? `Drop: ${question}` : null;
  return null;
}
function sgTimelineFiling(preview) {
  const f = sgFrozenFields(preview, 'timeline_filing');
  const type = f?.get('item_type'), changes = f?.get('changes'), sources = f?.get('sources');
  const lines = Array.isArray(changes) ? changes.map(sgTimelineLine) : [];
  if (!SG_TIMELINE_TYPES[type] || !lines.length || lines.includes(null) || !Array.isArray(sources)) return sgUnavailable('timeline filing');
  const title = f.get('item_title'), item = type === 'global' ? 'Global' : `${SG_TIMELINE_TYPES[type]}: ${sgNonblank(title) ? title : f.get('item_id')}`;
  const quotes = sources.filter(q => sgNonblank(q?.quote));
  return { ok: true, hiddenResources: ['timeline_filing'], html: `<section class="sg-content sg-timeline" aria-label="Proposed timeline filing">`
    + sgField('Item', `<strong>${esc(item)}</strong>`)
    + `<ul class="sg-timeline-changes">${lines.map(line => `<li>${esc(line)}</li>`).join('')}</ul>`
    + (quotes.length ? `<span class="sg-content-label">Your words</span>${quotes.map(q => `<blockquote class="sg-timeline-quote">${esc(q.quote)}</blockquote>`).join('')}` : '')
    + `</section>` };
}
registerSignoffRenderer('timeline_file', { preview: sgTimelineFiling, values: () => null, fieldError: () => 'This field cannot be edited.' });
// A rule an agent filed from the owner's words, for the owner to check its wording: the rule as filed (the one editable field)
// and whom it applies to. It is already in the Learning Applier's queue; approving changes no instruction.
function sgRuleCheck(preview) {
  const f = sgFrozenFields(preview, 'experience_rule');
  if (!f || !sgNonblank(f.get('text')) || !sgNonblank(f.get('applies_to'))) return sgUnavailable('rule');
  const by = sgNonblank(f.get('filed_by')) ? f.get('filed_by') : 'An agent';
  return { ok: true, hiddenResources: ['experience_rule'], html: `<section class="sg-content sg-rule-check" aria-label="Rule to check">`
    + `<p class="sg-rule-notice">${esc(by)} filed this rule from your words. It is already in the Learning Applier’s queue; no instruction changes until the weekly review.</p>`
    + `<span class="sg-content-label">Rule as filed</span>`
    + sgTextBlock(f.get('text'), 'Rule as filed').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="text"')
    + sgField('Applies to', esc(f.get('applies_to'))) + `</section>` };
}
registerSignoffRenderer('experience_rule_check', {
  preview: sgRuleCheck,
  fieldLabels: { text: 'Rule as filed' },
  values(s) {
    const text = sgFrozenFields(s.preview, 'experience_rule')?.get('text');
    return typeof text === 'string' ? { text } : null;
  },
  fieldError(key, value) {
    if (key !== 'text' || typeof value !== 'string') return 'This field cannot be edited.';
    if (!value.trim() || value.trim().length > 2000) return 'Enter a rule of 1 to 2,000 characters.';
    return '';
  }
});

registerSignoffRenderer('expert_message_send', {
  message: true,
  recipient(preview) {
    const fields = sgFrozenFields(preview, 'expert_message');
    if (!fields) return '';
    const sessionId = sgNonblank(fields.get('session_id')) ? fields.get('session_id').trim() : '';
    const sessionName = sgNonblank(fields.get('session_name')) ? fields.get('session_name').trim() : '';
    const type = sgNonblank(fields.get('class_title')) ? fields.get('class_title').trim() : '';
    const session = sessionName && sessionId && sessionName !== sessionId
      ? `${sessionName} (${sessionId})`
      : sessionName || sessionId;
    if (session && type && session !== type) return `${session} · ${type}`;
    return session || type;
  },
  preview(preview) {
    const fields = sgFrozenFields(preview, 'expert_message');
    const classId = fields?.get('class_id'), classTitle = fields?.get('class_title'), message = fields?.get('message');
    const sessionId = fields?.get('session_id'), sessionName = fields?.get('session_name');
    const hasSession = !!fields && (fields.has('session_id') || fields.has('session_name'));
    if (!fields || !sgNonblank(classTitle) || !sgNonblank(classId) || !sgNonblank(message)
        || (hasSession && (!sgNonblank(sessionId) || !sgNonblank(sessionName))))
      return sgUnavailable('Expert and message');
    const typeText = classTitle !== classId ? `${esc(classTitle)} (${esc(classId)})` : esc(classTitle);
    const targetFields = hasSession
      ? sgField('To', sessionName !== sessionId ? `${esc(sessionName)} (${esc(sessionId)})` : esc(sessionName))
        + sgField('Type', typeText)
      : sgField('To', typeText);
    return {ok: true, hiddenResources: ['expert_message'], html: '<section class="sg-content sg-expert-message">'
      + targetFields + '<span class="sg-content-label">Message</span>'
      + sgTextBlock(message, 'Message') + '</section>'};
  },
  values() { return null; },
  fieldError() { return 'This field cannot be edited.'; }
});

// Apply every hunk to the frozen text before showing an approvable change.
function sgPreferenceChange(preview, effects, resourceType) {
  const changes = (preview && Array.isArray(preview.changes) ? preview.changes : []).filter(c => c && c.kind === 'text' && c.resource?.resource_type === resourceType);
  const change = changes.length === 1 ? changes[0] : null;
  if (!change || typeof change.diff !== 'string' || typeof change.before !== 'string' || typeof change.after !== 'string') return sgUnavailable('preference change');
  const textLines = text => text ? text.replace(/\n+$/, '').split('\n') : [];
  const before = textLines(change.before), after = textLines(change.after), diff = change.diff.split('\n');
  if (!diff[0]?.startsWith('--- ') || !diff[1]?.startsWith('+++ ')) return sgUnavailable('preference change');
  let i = 2, oldPos = 0, newPos = 0; const applied = [], hunks = [];
  while (i < diff.length) {
    const match = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*)$/.exec(diff[i++]);
    if (!match) return sgUnavailable('preference change');
    const oldCount = match[2] === undefined ? 1 : Number(match[2]), newCount = match[4] === undefined ? 1 : Number(match[4]);
    const oldStart = Number(match[1]) - (oldCount ? 1 : 0), newStart = Number(match[3]) - (newCount ? 1 : 0);
    if (oldStart < oldPos || newStart < newPos || oldStart > before.length || newStart > after.length || oldStart - oldPos !== newStart - newPos) return sgUnavailable('preference change');
    applied.push(...before.slice(oldPos, oldStart)); oldPos = oldStart; newPos = newStart;
    let oldUsed = 0, newUsed = 0; const lines = [];
    while (i < diff.length && !diff[i].startsWith('@@ ')) {
      const line = diff[i++], mark = line[0], value = line.slice(1);
      if (![' ', '+', '-'].includes(mark)) return sgUnavailable('preference change');
      if (mark !== '+') { if (before[oldPos++] !== value) return sgUnavailable('preference change'); oldUsed++; }
      if (mark !== '-') { applied.push(value); newPos++; newUsed++; }
      lines.push(line);
    }
    if (!lines.length || oldUsed !== oldCount || newUsed !== newCount) return sgUnavailable('preference change');
    hunks.push(lines);
  }
  applied.push(...before.slice(oldPos));
  if (!hunks.length || applied.length !== after.length || applied.some((line, index) => line !== after[index])) return sgUnavailable('preference change');
  const row = line => { const kind = line[0] === '+' ? 'add' : line[0] === '-' ? 'del' : '';
    return `<div class="sg-diff-line${kind ? ' ' + kind : ''}"><span class="sg-diff-mark"${kind ? ` role="img" aria-label="${kind === 'add' ? 'Added' : 'Removed'}"` : ''}>${kind ? (kind === 'add' ? '+' : '−') : ''}</span><span>${esc(line.slice(1))}</span></div>`; };
  let target = '';
  try { target = JSON.parse(change.resource.resource_id)[0]; } catch (_) {}
  const label = resourceType === 'skill_rule' ? 'Your rule for this skill' : target === 'all' ? 'Preferences for all agents' : 'Preferences for this skill';
  return { ok: true, hiddenResources: [resourceType], html: `<section class="sg-content sg-rule-change"><span class="sg-content-label">${label}</span>`
    + `<div class="sg-text sg-diff" tabindex="0" role="region" aria-label="Preference change">${hunks.map(lines => lines.map(row).join('')).join('<div class="sg-diff-line">…</div>')}</div>`
    + (effects || []).map(effect => `<p class="sg-rule-effect">${esc(effect)}</p>`).join('') + `</section>` };
}
for (const [operation, resourceType] of [['skill_rule_set', 'skill_rule'], ['preference_set', 'preference']]) {
  registerSignoffRenderer(operation, {
    preview: (preview, effects) => sgPreferenceChange(preview, effects, resourceType),
    values() { return null; },
    fieldError() { return 'This field cannot be edited.'; }
  });
}

// A proposal may name its Approve button, and offer one more button that makes the owner's edit of its editable fields
// and approves the edited proposal in one click. Both come from the proposal's own preview, never from a list here.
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

// A send proposal's frozen warning that an identical earlier send was never confirmed. The message renderers draw only the
// fields they know, so the card shows it here, above any of them, and leaves it out of the change rows.
function sgSendWarning(preview) {
  let text = '';
  const changes = preview.changes.map(c => {
    const found = c?.kind === 'structured' && /_account$/.test(c.resource?.resource_type || '') && Array.isArray(c.fields)
      && c.fields.find(f => f?.path === 'send_warning' && sgNonblank(f.after));
    if (!found) return c;
    text = found.after;
    return { ...c, fields: c.fields.filter(f => f !== found) };
  });
  return { html: text ? `<p class="sg-notice sg-changed" role="alert">${esc(text)}</p>` : '', preview: text ? { ...preview, changes } : preview };
}

// Returns {ok, html} for operations with an exact-content renderer, or null for generic changes.
function sgProposal(s, effects) {
  const custom=SG_MESSAGE_RENDERERS.get(s.operation_name);
  if(custom)return custom.preview(s.preview,effects,s.operation_name);
  return null;
}

// Scope-specific review. The server owns preparation, decisions and application.
const sgViews = new Set();
const SG_DENIED_CODES = ['forbidden', 'not_found', 'policy_denied', 'invalid_principal'];
const SG_STATE_LABELS = { pending: "Pending", approved: "Approved, applying", applied: "Applied", rejected: "Rejected", conflicted: "Outdated", failed: "Failed", answered: "Answered", cancelled: "Withdrawn" };
// `notSaved`: decisions that left at once and were then refused, by Signoff id. `reviewKept`: the text typed into a draft review whose
// decision left at once, so a refusal gives it back when the card is opened again.
const sgShared = { drafts: new Map(), choices: new Map(), questionDrafts: new Map(), busy: new Map(), receipts: new Map(), refreshed: new Set(), executions: new Map(),
  notSaved: new Map(), reviewKept: new Map() };
// What a refused decision is called in the note that says it was not saved.
function sgDecisionNoun(action, s) { return action === 'approve' ? 'Approval' : action === 'reject' ? 'Rejection' : action === 'retry' ? 'Retry' : sgIsAcknowledge(s) ? 'Acknowledgement' : 'Answer'; }
// The browser finishes a keepalive request after the page is gone, up to 64 KB of them at a time; a decision body under this size asks for it.
const SG_KEEPALIVE_MAX = 60000;
const sgKeepalive = body => new TextEncoder().encode(JSON.stringify(body)).length < SG_KEEPALIVE_MAX;
let sgQuestionViewSequence = 0;
// The detail Signoff as `sgReadSignoff` returned it, by id: filled by every successful detail read and by reading ahead, so a Signoff the
// owner is about to open paints from it at once. A copy is only used for a row of the same revision and is always checked again in the
// background, so a change event does not empty the cache. An entry goes when its Signoff is decided, when a list read no longer lists it
// as pending (sgPruneDetails), when a row of another revision meets it, and at sign-out.
const sgDetails = new Map();
const sgClone = value => typeof structuredClone === 'function' ? structuredClone(value) : JSON.parse(JSON.stringify(value));
window.sgPruneDetails = pendingIds => { const keep = new Set(pendingIds); for (const id of [...sgDetails.keys()]) if (!keep.has(id)) sgDetails.delete(id); };
// Reads Signoffs ahead into the cache without drawing anything, one request at a time. It only reads: nothing here marks a Signoff viewed.
const sgPrefetchQueue = [];
let sgPrefetchBusy = false;
async function sgPrefetchNext() {
  if (sgPrefetchBusy) return;
  sgPrefetchBusy = true;
  try {
    while (sgPrefetchQueue.length) {
      const job = sgPrefetchQueue.shift();
      if (!job.isCurrent() || sgDetails.has(job.id)) continue;
      const base = job.slug && job.slug !== 'scope:global' ? `/project/${encodeURIComponent(job.slug)}/signoffs` : '/root/signoffs';
      try { await sgReadSignoff(base, job.id, () => false, job.isCurrent); } catch (_) { /* Opening it reads it again and shows the failure then. */ }
    }
  } finally { sgPrefetchBusy = false; }
}
window.sgPrefetch = (slug, id, projectId = null, isCurrent = () => true) => {
  // A reopened list can queue the same rows while an old read is still finishing.
  if (!id || sgDetails.has(id) || sgPrefetchQueue.some(job => job.id === id && job.isCurrent())) return;
  sgPrefetchQueue.push({slug, id, projectId, isCurrent});
  void sgPrefetchNext();
};
window.sgForget = () => { sgDetails.clear(); sgPrefetchQueue.length = 0; };
// One Signoff by id, following the owner's edits of a message to its current revision while `follow` allows.
async function sgReadSignoff(base, id, follow = () => true, isCurrent = () => true) {
  if(typeof extensionsLoad === "function")await extensionsLoad();
  if (!isCurrent()) return;
  const read = async key => coreData(await api(`${base}/${encodeURIComponent(key)}`)).signoff;
  let s=await read(id);
  if(!s || s.id!==id)throw new Error('The proposal did not match this reference.');
  const seen=new Set([id]);
  while(sgMessageValues(s) && s.superseded_by_id && follow(s)) {
    if(seen.has(s.superseded_by_id) || seen.size>=64)throw new Error('Could not resolve the revised proposal.');
    const next=await read(s.superseded_by_id);
    if(!next || next.id!==s.superseded_by_id || next.review_project_id!==s.review_project_id
      || next.operation_name!==s.operation_name)throw new Error('The revised proposal did not match this reference.');
    if(next.preview?.owner_edit?.previous_id!==s.id)break;
    seen.add(next.id);s=next;
  }
  // A recipient or open card sharing this GET can still save its own copy after the list closes.
  if (isCurrent()) sgDetails.set(s.id, sgClone(s));
  return s;
}
function sgCreateView(options) {
  const labels = SG_STATE_LABELS;
  const sg = {
    slug: null, projectId: null, generation: 0, mount: null, session: null,
    items: new Map(), order: [], selected: null, selections: new Map(),
    verified: new Map(), detailErrors: new Map(), detailRequest: 0, detailLoading: null,
    counts: null, nextCursor: null, loading: false, loaded: false,
    listRequest: 0, error: null, changed: new Set(), provisional: new Set(), ...sgShared,
  };
  const active = options.active;
  const workspace = options.workspace || (() => state.project);
  const prefix = options.prefix || "";
  const questionPrefix = `${prefix}q${++sgQuestionViewSequence}-`;
  const capture = () => ({ slug: sg.slug, generation: sg.generation, mount: sg.mount });
  const mounted = c => c.slug === workspace() && c.slug === sg.slug && c.generation === sg.generation && c.mount === sg.mount && c.mount && c.mount.isConnected;
  const current = c => active() && mounted(c);
  // Observe the selected detail itself, after it has rendered, including clipped feeds. (A Chat row is never a read:
  // see sgChatMount.)
  let readTarget=null,readVisible=false;
  const readObserver=typeof IntersectionObserver==='undefined'?null:new IntersectionObserver(entries=>{
    for(const entry of entries)if(entry.target===readTarget)readVisible=entry.isIntersecting;
    markSelectedRead();
  });
  function markSelectedRead(){
    if(!active() || !sg.mount?.isConnected)return;
    const item=sg.items.get(sg.selected);
    const detail=[...sg.mount.querySelectorAll('.sg-row')].find(row=>row.dataset.id===sg.selected)?.querySelector('.sg-detail');
    if(detail!==readTarget){readObserver?.disconnect();readTarget=detail;readVisible=!readObserver;if(detail)readObserver?.observe(detail);}
    if(readVisible && detail && item && !sg.error && !sg.detailErrors.has(item.id) && sg.verified.get(item.id)===item.status_revision && completePreview(item) && typeof attentionQueue!=='undefined')attentionQueue.signoffViewed(item,detail);
  }
  document.addEventListener('visibilitychange',markSelectedRead);
  window.addEventListener('focus',markSelectedRead);
  const path = (slug, id = "") => `${options.global ? "/root" : "/project/" + encodeURIComponent(slug)}/signoffs${id ? "/" + encodeURIComponent(id) : ""}`;
  const binding = s => `${s.id}:${s.proposal_revision}:${s.payload_hash}`;
  const expected = s => s.actionable !== false && (!options.expectedBinding || (!options.readOnly && s.id === options.expectedBinding.signoff_id && s.proposal_revision === options.expectedBinding.proposal_revision && s.payload_hash === options.expectedBinding.payload_hash && !s.superseded_by_id && options.expectedBinding.actionable));
  const expertExpected = s => !!s && s.operation_name === 'expert_message_send' && !s.superseded_by_id && (!options.expectedBinding || (!options.readOnly && s.id === options.expectedBinding.signoff_id && s.proposal_revision === options.expectedBinding.proposal_revision && s.payload_hash === options.expectedBinding.payload_hash && options.expectedBinding.actionable));
  const expertRetryable = s => expertExpected(s) && s.state === "failed" && s.error?.retryable === true && (!s.decision || s.decision.kind === "approve") && s.decision_state !== "rejected";
  const serverSettled = (receipt, s) => receipt.action === "retry" ? s.state !== "failed" || s.status_revision !== receipt.body.expected_status_revision : s.state !== "pending";
  const busyKey = (slug, s) => `${sgIsQuestionnaire(s) ? 'questions:'+owner()+':'+(s.review_project_id || 'global') : slug}:${binding(s)}`;
  const owner = () => sg.session && sg.session.principal_kind === "human" && sg.session.is_owner === true && sg.session.principal_id;
  const draftKey = s => owner() && (sg.projectId || options.global) ? `sgdraft:${owner()}:${options.global ? "scope:global" : sg.projectId}:${options.expectedBinding ? `${options.expectedBinding.signoff_id}:${options.expectedBinding.proposal_revision}:${options.expectedBinding.payload_hash}` : binding(s)}` : null;
  const questionKey = s => owner() ? `sgquestions:${owner()}:${s.review_project_id || 'global'}:${binding(s)}` : null;
  const isAuth = error => error && ([401, 403].includes(error.httpStatus) || /^(unauthorized|forbidden|authentication_required|owner_required)$/.test(error.code));
  const stamp = value => {
    const date = new Date(value);
    return value && !isNaN(date) ? sjDateTime(date) : "";
  };
  const age = value => {
    const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(value)) / 60000));
    return !Number.isFinite(minutes) ? "" : minutes < 1 ? "Just now" : minutes < 60 ? `${minutes}m ago` : minutes < 1440 ? `${Math.floor(minutes / 60)}h ago` : `${Math.floor(minutes / 1440)}d ago`;
  };
  const projectName = id => ((state.projects || []).find(b => b.id === id || b.project_id === id) || {}).name || "Unavailable project";
  // One cleanup for every denied read of a card inside a record thread: no private content outlives the denial.
  const dropDenied = error => {
    if (!options.dropOnDenied || !SG_DENIED_CODES.includes(error?.code)) return false;
    // A terminal denial outranks every read still in flight: older successes can neither repaint nor clear this state.
    sg.generation++; sg.listRequest++; sg.detailRequest++; sg.loading = false; sg.detailLoading = null;
    sg.items.clear(); sg.order = []; sg.selected = null; sg.verified.clear(); sg.detailErrors.clear();
    sg.error = error;
    render();
    options.onUnavailable?.(error);
    return true;
  };
  const conversationSource = (id, projectId) => {
    const project = options.global ? (state.projects || []).find(b => b.id === projectId || b.project_id === projectId) : null;
    return { type: "signoff", id, project: options.global ? project?.slug || null : sg.slug };
  };
  const errorHtml = (error, action) => `<div class="sg-error" role="alert"><span>${esc(error.message || error)}</span>${action ? `<button type="button" class="sg-command" data-sg="${action}">Retry</button>` : ""}</div>`;
  // Message drafts belong to this mounted view and survive background refreshes.
  const messageEdits = new Map(), ownedWrites = new Set();
  const reviewEdits = new Map();
  const resizeMessages=()=>{if(!active())return;sg.mount?.querySelectorAll('.sg-message-editor').forEach(fitMessage);if(options.inline)sg.mount?.querySelectorAll('.sg-feedback:not(.sg-decision-feedback)').forEach(fitFeedback);else sg.mount?.querySelectorAll('.sg-draft-feedback .sg-feedback, .sg-question-notes').forEach(fitFeedback);};
  window.addEventListener('resize',resizeMessages);
  const canEditMessage = s => expected(s) && completePreview(s) && sgMessageValues(s) && Object.keys(sgMessageValues(s)).some(key=>s.editable_fields?.includes(key))
    && s.state === 'pending' && !s.superseded_by_id && owner() && !sg.error && !sg.detailErrors.has(s.id)
    && sg.verified.get(s.id) === s.status_revision && !sg.busy.has(busyKey(sg.slug,s));
  // Inline feedback starts one line tall and grows with its text; a hidden field has no measurable height.
  // A fitted field is fitted again whenever its width changes (the pane narrows or widens, a scroll bar comes or goes, a font loads):
  // its text then wraps onto more or fewer lines, and a field fitted only on paint, typing and window resize cut off its last lines.
  const fittedWidths = new WeakMap();
  const widthObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
    for (const entry of entries) {
      const field = entry.target, width = entry.contentRect.width;
      if (fittedWidths.get(field) === width) continue;
      fittedWidths.set(field, width);
      if (!field.isConnected || !width) continue;
      if (field.classList.contains('sg-message-editor')) fitMessage(field); else fitFeedback(field);
    }
  }) : null;
  // A font that finishes loading rewraps the text at the same width.
  const refitAll = () => sg.mount?.querySelectorAll('.sg-message-editor, .sg-feedback, .sg-question-notes').forEach(field => { if (fittedWidths.has(field) && field.offsetParent) (field.classList.contains('sg-message-editor') ? fitMessage : fitFeedback)(field); });
  document.fonts?.addEventListener?.('loadingdone', refitAll);
  const watchWidth = field => { if (widthObserver && !fittedWidths.has(field)) { fittedWidths.set(field, field.getBoundingClientRect().width ? null : 0); widthObserver.observe(field); } };
  // Measuring a field collapses it for a moment, which shortens every scroll area around it; the browser then pulls their
  // scroll position up and does not put it back, so typing a letter anywhere in a Signoff jumped its body towards the top.
  const keepScroll = (field, fit) => {
    const kept = [];
    for (let node = field.parentElement; node; node = node.parentElement) if (node.scrollTop) kept.push([node, node.scrollTop]);
    fit();
    for (const [node, top] of kept) if (node.scrollTop !== top) node.scrollTop = top;
  };
  const fitFeedback = field => { watchWidth(field); keepScroll(field, () => { field.style.height = ''; if (field.offsetParent && field.scrollHeight > field.clientHeight) field.style.height = field.scrollHeight + field.offsetHeight - field.clientHeight + 'px'; }); };
  const fitMessage = field => { watchWidth(field); keepScroll(field, () => { field.style.height='auto'; field.style.height=field.scrollHeight+'px'; }); };
  function questionDraft(s) {
    const key = questionKey(s);
    if (!key) return {answers:sgQuestionAnswers(s, []), errors:{}, conflict:''};
    if (!sg.questionDrafts.has(key)) sg.questionDrafts.set(key, {answers:sgQuestionAnswers(s, []), errors:{}, conflict:''});
    return sg.questionDrafts.get(key);
  }
  function questionChanged(s) {
    const draft = questionDraft(s); draft.errors = {}; draft.conflict = '';
    sgViews.forEach(peer => peer.render());
  }
  function paintQuestions(detail, s, canReview, busy) {
    let host = detail.querySelector('.sg-questions');
    if (!sgQuestionFormValid(s)) { host?.remove(); return; }
    if (!host) {
      host = document.createElement('div'); host.className = 'sg-questions sg-content';
      host.innerHTML = '<p class="sg-question-progress sg-notice" role="status"></p><div class="sg-question-fields"></div>';
      detail.querySelector('.sg-preview').after(host);
    }
    const draft = questionDraft(s), final = s.state === 'answered', locked = !canReview || !!busy || s.state !== 'pending';
    const savedValid = final && sgQuestionDecisionValid(s);
    const answers = savedValid ? sgQuestionAnswers(s, s.decision.answers) : draft.answers;
    const retained = !!draft.conflict || (s.state !== 'pending' && draft.answers.some(a => a.not_now || a.notes || a.selected_choices.length) && !sgQuestionMatches(s, draft.answers));
    // Only a problem is announced here: a conflict, a closed request holding unsent answers, or a form error. No progress count.
    const progress = host.querySelector('.sg-question-progress');
    progress.textContent = draft.conflict || (retained ? 'This request is closed. Your unsubmitted answers are kept here.' : draft.errors._form || '');
    progress.hidden = !progress.textContent;
    const fields = host.querySelector('.sg-question-fields');
    const summary = (q,a) => a.not_now ? 'Not now' : !a.selected_choices.length && !a.notes.trim() ? 'Not answered (optional)'
      : [q.choices.filter(c => a.selected_choices.includes(c.id)).map(c => c.label).join(', '), a.notes].filter(Boolean).join('\n');
    for (const [index,q] of s.input.questions.entries()) {
      const a = answers[index], id = `sg-question-${questionPrefix}${s.id}-${q.id}`;
      let group = [...fields.children].find(node => node.dataset.questionId === q.id);
      if (!group) {
        group = document.createElement('fieldset'); group.className = 'sg-question'; group.dataset.questionId = q.id;
        const legend = document.createElement('legend'); legend.id = id; legend.textContent = q.required ? q.prompt : `${q.prompt} (optional)`;
        const explanation = document.createElement('div'); explanation.className = 'sg-question-explanation'; explanation.innerHTML = q.explanation ? sgRichText(q.explanation) : ''; explanation.hidden = !q.explanation;
        const guidance = document.createElement('p'); guidance.className = 'sg-notice';
        // The choices and the answer box explain themselves; only a written-details requirement is said.
        guidance.textContent = q.notes_required && q.selection_mode !== 'none' ? 'Add a few words with your choice.' : '';
        guidance.hidden = !guidance.textContent;
        const choices = document.createElement('div'); choices.className = 'sg-question-choices'; choices.setAttribute('role',q.selection_mode === 'single' ? 'radiogroup' : 'group'); choices.setAttribute('aria-labelledby',id);
        const control = sgAnswerTextField(q.selection_mode === 'none' ? 'Your answer' : 'Something else', id+'-notes','sg-feedback sg-question-notes',8000);
        // The box is named by its placeholder, as in a chat: no caption above it.
        control.caption.hidden = true; control.field.placeholder = q.selection_mode === 'none' ? 'Your answer' : 'Something else…';
        // Validate Unicode code points on Done; native maxlength counts UTF-16 code units.
        control.field.removeAttribute('maxlength');
        control.field.dataset.questionNotes = q.id; control.field.setAttribute('aria-describedby',id+'-error');
        const error = document.createElement('p'); error.id = id+'-error'; error.className = 'sg-question-error'; error.setAttribute('role','alert');
        const notNow = document.createElement('button'); notNow.type = 'button'; notNow.className = 'sg-reject sg-question-not-now'; notNow.dataset.questionNotNow = q.id; notNow.textContent = 'Not now';
        const saved = document.createElement('p'); saved.className = 'sg-question-saved';
        const copy = document.createElement('p'); copy.className = 'sg-question-retained';
        group.append(legend,explanation,guidance,choices,control.caption,control.field,notNow,error,saved,copy); fields.append(group);
      }
      const field = group.querySelector('.sg-question-notes'), choices = group.querySelector('.sg-question-choices');
      field.hidden = final; choices.hidden = final || q.selection_mode === 'none';
      if (field.value !== a.notes) field.value = a.notes;
      field.readOnly = locked || !!a.not_now; field.disabled = !!a.not_now; field.setAttribute('aria-required',String(!a.not_now && q.required && (q.selection_mode === 'none' || q.notes_required)));
      const notNow = group.querySelector('[data-question-not-now]'); notNow.hidden = final; notNow.disabled = locked; notNow.setAttribute('aria-pressed',String(!!a.not_now));
      html(choices, q.choices.map(c => `<button type="button" class="sg-choice" role="${q.selection_mode === 'single' ? 'radio' : 'checkbox'}" aria-checked="${a.selected_choices.includes(c.id)}" data-question-choice="${esc(c.id)}"${locked || a.not_now ? ' disabled' : ''}><span class="sg-choice-name">${esc(c.label)}</span><span class="sg-choice-explanation">${esc(c.explanation)}</span></button>`).join('')
        );
      const error = group.querySelector('.sg-question-error'); error.textContent = final ? '' : draft.errors[q.id] || ''; error.hidden = !error.textContent;
      field.setAttribute('aria-invalid',String(!error.hidden)); choices.setAttribute('aria-describedby',error.id);
      const saved = group.querySelector('.sg-question-saved'); saved.hidden = !final; saved.textContent = final ? savedValid ? summary(q,a) : 'Saved answer unavailable. Reload this Signoff.' : '';
      const copy = group.querySelector('.sg-question-retained'); copy.hidden = !final || !retained;
      copy.textContent = !copy.hidden ? 'Your unsubmitted answer: '+summary(q,draft.answers[index]) : '';
      fitFeedback(field);
    }
  }
  // The tab itself is shown live: the one shared browser's live view, on this Signoff's tab, so the owner acts right here (Focus and
  // the Signoffs page; chat shows only a one-line row that opens Focus). Without the live view (or for a tab with no usable reference)
  // Chat's own tab chip stands in. The page label and the agent's name come from outside and are set as text. A repaint with the same
  // tab keeps the mounted view; it is closed when the tab changes, the Signoff stops being pending, its row is closed or removed.
  // The view is drawn as large as the pane has room for, and a button at its top right opens it over the whole window
  // (signoff-live.js); the card's own view is closed meanwhile, so the tab has one stream, and comes back when that is closed.
  const browserTabUsable = tab => tab?.available === true && typeof tab.agent_id === 'string' && typeof tab.tab_id === 'string';
  function disposeBrowserTab(host) { host?._sgFull?.close(false); host?._sgCard?.dispose(); if (host) host._sgCard = null; }
  function paintBrowserTab(detail, s) {
    let host = detail.querySelector('.sg-browser-tab');
    if (!sgIsBrowserAction(s) || s.state !== 'pending') { disposeBrowserTab(host); host?.remove(); return; }
    if (host?._sgFull) { host._sgFit?.refit(); return; }
    const tab = s.tab, available = browserTabUsable(tab);
    const live = available && typeof agliveMount === 'function';
    const open = available && !live && typeof chatViewTabButton === 'function' && typeof chatViewTabTarget === 'function' && !!chatViewTabTarget(tab);
    const signature = live ? JSON.stringify(['live', tab.agent_id, tab.tab_id]) : open ? JSON.stringify([tab.agent_id, tab.tab_id, tab.label ?? '', tab.agent_label ?? '']) : 'closed';
    if (!host) { host = document.createElement('div'); host.className = 'sg-browser-tab'; detail.querySelector('.sg-preview').after(host); }
    if (host._sgTab === signature) { host._sgFit?.refit(); return; }
    disposeBrowserTab(host);
    host._sgTab = signature;
    if (live) {
      const stops = []; let disposed = false;
      const dispose = () => { disposed = true; for (const stop of stops.splice(0)) stop(); };
      host._sgCard = {dispose};
      host.replaceChildren();
      if (typeof sgFitLive === 'function') { host._sgFit = sgFitLive(host, () => sgLiveScroller(host)); stops.push(host._sgFit.stop); }
      // A row that was replaced or removed leaves its host disconnected; the next check (every picture) then closes the stream.
      const current = () => { if (!disposed && !(host.isConnected && host._sgTab === signature && !detail.hidden)) dispose(); return !disposed; };
      const expand = typeof sgLiveFull === 'function' ? tabId => {
        if (host._sgFull) return;
        disposeBrowserTab(host);
        const note = document.createElement('p'); note.className = 'sg-notice'; note.textContent = 'This tab is open full screen.'; host.replaceChildren(note);
        host._sgFull = sgLiveFull({...tab, tab_id: typeof tabId === 'string' && tabId ? tabId : tab.tab_id}, {
          alive: () => host.isConnected && !detail.hidden,
          onClose: repaint => { host._sgFull = null; host._sgTab = null; if (repaint && host.isConnected) sgViews.forEach(peer => peer.render()); }});
      } : null;
      void agliveMount(tab.agent_id, host, {current, onDispose: stop => { if (disposed) stop(); else stops.push(stop); }, tab: tab.tab_id, expand});
    }
    else if (open) { const card = chatViewTabButton(tab); host.replaceChildren(card.el); host._sgCard = card; }
    else { const note = document.createElement('p'); note.className = 'sg-notice'; note.textContent = 'This tab is no longer open.'; host.replaceChildren(note); }
  }
  // A card already put off says when it returns instead.
  const askTomorrowButton = (s, locked) => sgSnoozed(s) ? '' : `<button type="button" class="sg-reject" data-sg="ask-tomorrow"${locked}>Ask tomorrow</button>`;
  // The answer buttons (Done and Could not do it on a browser action's card; Approve and Reject): whether they are offered and
  // whether they can be pressed now.
  function browserAnswerState(s) {
    const error = sg.detailErrors.get(s.id), busy = sg.busy.get(busyKey(sg.slug, s));
    const canReview = expected(s) && sg.verified.get(s.id) === s.status_revision && completePreview(s) && owner() && !sg.error && !error && !s.superseded_by_id;
    return {shown: s.state === 'pending' && !!owner() && completePreview(s) && !s.superseded_by_id, disabled: !canReview || !!busy, error};
  }
  function paintDraftReview(detail, s, canReview, busy) {
    let host = detail.querySelector('.sg-draft-review');
    if (!sgIsDraftReview(s)) { host?.remove(); return; }
    if (!host) {
      host = document.createElement('div'); host.className = 'sg-draft-review sg-content sg-email';
      host.innerHTML = (s.input.audience === 'external' ? '<p class="sg-notice sg-draft-audience">External: written for someone outside Qorqbot</p>' : '')
        + '<div class="sg-draft-fields"></div><p class="sg-draft-status sg-notice" role="status"></p>';
      detail.querySelector('.sg-preview').after(host);
    }
    const edit = reviewEdits.get(s.id), stale = edit && edit.revision !== s.status_revision;
    const values = edit?.values || s.decision?.draft_values || sgDraftValues(s);
    const fields = host.querySelector('.sg-draft-fields');
    // Preserve the actual focused controls across polling and other view updates.
    for (const spec of s.input.draft_fields) {
      let field = [...fields.querySelectorAll('[data-sg-draft-field]')].find(f => f.dataset.sgDraftField === spec.id);
      if (!field) {
        const group = document.createElement('div'); group.className = 'sg-draft-field' + (spec.multiline === false ? ' sg-content-row' : '');
        if (spec.multiline !== false) group.dataset.draftMultiline = 'true';
        const control = sgAnswerTextField(spec.label, `sg-draft-${prefix}${s.id}-${spec.id}`, 'sg-text sg-message-editor sg-draft-editor', 16000);
        field = control.field; field.dataset.sgDraftField = spec.id;
        group.append(control.caption, field); fields.append(group);
      }
      if (field.value !== values[spec.id]) field.value = values[spec.id];
      field.readOnly = !canReview || s.state !== 'pending' || !!busy || !!edit?.saving || !!edit?.receipt;
      field.setAttribute('aria-required', String(!!spec.required));
      if (field.offsetParent) fitMessage(field); else watchWidth(field);
    }
    const status = host.querySelector('.sg-draft-status');
    status.textContent = edit?.error || (stale ? 'This draft changed elsewhere. Discard your edits to load the latest version, or choose Keep my edits.' : '');
  }
  function reviewEditControls(s, canReview, busy) {
    const edit = reviewEdits.get(s.id);
    if (!edit) return '';
    const stale = edit.revision !== s.status_revision, locked = !!busy || edit.saving;
    return `<div class="sg-actions"><button type="button" class="sg-approve" data-sg="save-draft"${locked || (stale && !edit.receipt) || !canReview || s.state !== 'pending' ? ' disabled' : ''}>${edit.saving ? 'Saving…' : edit.receipt ? 'Retry save' : 'Save'}</button><button type="button" class="sg-reject" data-sg="discard-draft"${locked || edit.receipt ? ' disabled' : ''}>Discard</button>${stale && canReview && s.state === 'pending' && !edit.receipt ? '<button type="button" class="sg-reject" data-sg="rebase-draft">Keep my edits</button>' : ''}</div>`;
  }
  async function saveReviewDraft(s) {
    const edit = reviewEdits.get(s.id);
    if (!edit || edit.saving || (!edit.receipt && (edit.revision !== s.status_revision || s.state !== 'pending'))) return;
    const problem = sgDraftProblem(s, edit.values);
    if (problem) { edit.error = problem; render(); return; }
    const c = capture();
    edit.receipt ||= {values: {...edit.values}, proposal_revision: s.proposal_revision, payload_hash: s.payload_hash,
      expected_status_revision: edit.revision, idempotency_key: newRequestId()};
    edit.saving = true; edit.error = ''; render();
    try {
      const next = coreData(await post(path(c.slug, s.id) + '/draft', edit.receipt)).signoff;
      if (!next || next.id !== s.id || binding(next) !== binding(s) || next.review_project_id !== s.review_project_id || !next.draft_review) throw new Error('The saved draft could not be verified.');
      reviewEdits.delete(s.id);
      if (current(c)) { sg.detailRequest++; sg.listRequest++; sg.loading = false; sg.detailLoading = null; merge(next); sg.verified.set(next.id, next.status_revision); sg.detailErrors.delete(next.id); }
      sgViews.forEach(peer => { if (peer !== view) peer.refresh(); });
    } catch (error) {
      edit.error = error.message || 'Could not save. Your text is kept.';
      if (error.code && error.code !== 'invalid_response') {
        edit.receipt = null;
        if (current(c)) { if (error.details?.signoff) { merge(error.details.signoff); sg.verified.set(s.id, error.details.signoff.status_revision); } else void loadDetail(s.id, true); }
      } else edit.error = 'The response was lost. Retry save to check the same version.';
    } finally { edit.saving = false; if (current(c)) render(); }
  }
  const readReference = (slug, id) => sgReadSignoff(path(slug), id, s => !options.expectedBinding && !messageEdits.has(s.id));
  // The owner's session comes from the page-wide read (core.js loadSession): one read for every view, not one per card.
  async function readSession() {
    if (sg.session) return;
    const session = await loadSession();
    if (!session) throw failureError('network_unavailable');
    sg.session = session;
  }
  // An auth refusal: this view forgets its session and the page reads it again.
  function sessionLost() { sg.session = null; void loadSession(true); }
  function paintMessageEditor(detail,s) {
    const edit=messageEdits.get(s.id), enabled=canEditMessage(s);
    if(!edit && !enabled)return;
    const values=sgMessageValues(s);
    if(!values)return;
    for(const block of detail.querySelectorAll('[data-sg-edit-field]')) {
      const key=block.dataset.sgEditField;
      if(!s.editable_fields?.includes(key) && !edit)continue;
      let field=block;
      if(block.tagName!=='TEXTAREA') {
        field=document.createElement('textarea');field.className='sg-text sg-message-editor';
        field.dataset.sgEditField=key;field.rows=1;
        field.value=values[key];field.setAttribute('aria-label',SG_MESSAGE_RENDERERS.get(s.operation_name)?.fieldLabels?.[key] || (key==='text'?'WhatsApp message text':key==='subject'?'Email subject':'Email body'));field.spellcheck=true;
        field.onfocus=()=>{
          const current=sg.items.get(s.id);
          if(!current || messageEdits.has(s.id) || !canEditMessage(current))return;
          const values=sgMessageValues(current);
          messageEdits.set(s.id,{values:{...values},original:{...values},binding:binding(current),revision:current.status_revision,error:'',saving:false,receipt:null});
          render();
        };
        block.replaceWith(field);
      }
      field.readOnly=!edit || !!edit.saving || !!edit.receipt;
      field.dataset.editable=enabled?'true':'false';
      field.removeAttribute('title');
      if(edit && field.value!==edit.values[key])field.value=edit.values[key];
      fitMessage(field);
    }
  }
  function messageEditControls(s) {
    const edit=messageEdits.get(s.id);
    if(!edit)return '';
    const stale=edit.binding!==binding(s) || edit.revision!==s.status_revision || s.state!=='pending' || s.superseded_by_id;
    return `<p class="sg-notice" role="status">${esc(edit.error || (stale?'This proposal changed. Your text is kept; discard to load the current proposal.':''))}</p><div class="sg-actions"><button type="button" class="sg-approve" data-sg="save-message"${edit.saving || (stale && !edit.receipt)?' disabled':''}>${edit.saving?'Saving…':edit.receipt?'Retry save':'Save'}</button><button type="button" class="sg-reject" data-sg="cancel-message"${edit.saving || edit.receipt?' disabled':''}>Discard</button></div>`;
  }

  async function saveMessage(s) {
    const edit=messageEdits.get(s.id);
    if(!edit || edit.saving)return;
    if(!edit.receipt && (!canEditMessage(s) || edit.binding!==binding(s) || edit.revision!==s.status_revision))return;
    const changes=Object.fromEntries(Object.entries(edit.values).filter(([key,value])=>value!==edit.original[key]));
    for(const [key,value] of Object.entries(changes)) {
      const problem=sgMessageFieldError(s,key,value);
      if(problem){edit.error=problem;render();return;}
    }
    if(!edit.receipt && !Object.keys(changes).length){messageEdits.delete(s.id);render();return;}
    const c=capture();
    edit.receipt ||= {changes,proposal_revision:s.proposal_revision,payload_hash:s.payload_hash,
      expected_status_revision:edit.revision,idempotency_key:newRequestId()};
    edit.saving=true;edit.error='';render();
    try {
      const next=coreData(await post(path(c.slug,s.id)+'/amend',edit.receipt)).signoff;
      if(!next || next.supersedes_id!==s.id || next.operation_name!==s.operation_name || next.review_project_id!==s.review_project_id)throw new Error('The saved revision could not be verified. Retry save to check it.');
      messageEdits.delete(s.id);
      if (options.expectedBinding?.signoff_id === s.id) options.expectedBinding = {
        signoff_id:next.id,proposal_revision:next.proposal_revision,payload_hash:next.payload_hash,actionable:next.actionable!==false
      };
      if(current(c)) {
        // Invalidate reads started before this save so they cannot restore the old card.
        sg.listRequest++;sg.detailRequest++;sg.loading=false;sg.detailLoading=null;
        sg.items.delete(s.id);sg.order=sg.order.filter(id=>id!==s.id);sg.verified.delete(s.id);
        merge(next);sg.selected=next.id;sg.selections.set(sg.slug,next.id);sg.verified.set(next.id,next.status_revision);
        render();
      }
      sgViews.forEach(peer=>{if(peer!==view)peer.refresh();});
      if(typeof attentionQueue!=='undefined')void attentionQueue.refreshSignoffs();
    } catch(error) {
      edit.error=error.message || 'Could not save. Your text is kept.';
      if(error.code && error.code!=='invalid_response') {
        edit.receipt=null;
        if(current(c) && error.details?.signoff)merge(error.details.signoff);
      } else edit.error='The response was lost. Retry save to check the same edit.';
    } finally {edit.saving=false;if(current(c))render();}
  }
  function html(el, value) {
    if (!el || el._sgHtml === value) return;
    // The ages on a card change while it is read; the earlier messages the owner opened stay open.
    const open = [...el.querySelectorAll('.sg-earlier')].map(fold => fold.open);
    el.innerHTML = value; el._sgHtml = value;
    if (open.includes(true)) el.querySelectorAll('.sg-earlier').forEach((fold, i) => { fold.open = !!open[i]; });
  }
  // Decision feedback is its own field: never a private or team channel draft.
  function draft(s) {
    const key = draftKey(s);
    if (!key) return "";
    if (!sg.drafts.has(key)) sg.drafts.set(key, "");
    return sg.drafts.get(key);
  }
  function rejectionNeedsMessage(s) {
    return s.rejection_requires_message;
  }
  function saveDraft(key, value) {
    if (!key) return;
    sg.drafts.set(key, value);
    sgViews.forEach(view => view.syncDraft(key, value));

  }
  function merge(item) {
    if (!item || !item.id || !labels[item.state]) return false;
    if (item.state !== 'pending') sg.notSaved.delete(item.id);
    const old = sg.items.get(item.id);
    if (old && old.status_revision > item.status_revision) return false;
    if (old && old.payload_hash && binding(old) !== binding(item) && !options.expectedBinding) {
      sg.verified.delete(item.id);
      sg.detailErrors.set(item.id, new Error("The proposal binding changed. Reload the proposal."));
      return false;
    }
    if (!old) sg.order.push(item.id);
    if (old && old.state !== item.state && sg.counts) {
      sg.counts[old.state] = Math.max(0, (sg.counts[old.state] || 0) - 1);
      sg.counts[item.state] = (sg.counts[item.state] || 0) + 1;
    }
    // Background send results change without a new status_revision; the newest outcome object replaces the old one, and a
    // message that went out or was cancelled is no longer held.
    const next = { ...old, ...item };
    for (const field of ["outcome", "held_until"]) if (!(field in item)) delete next[field];
    sg.items.set(item.id, next);
    return true;
  }
  function previewHtml(s) {
    if (s.category === "platform_action" && s.platform?.available !== false) return sgPlatformPreview(s);
    const preview = s.preview;
    if (s.platform?.available === false) return '<p class="sg-notice">This action’s integration is no longer installed. This is saved history; execution is disabled.</p>'
      + (preview?.rationale ? `<div class="sg-rationale">${sgRichText(preview.rationale)}</div>` : '')
      + (Array.isArray(preview?.changes) ? sgChangesHtml(preview) : '');
    // A daily report shows the timeline of its day under the text, so the text need not retell what was done.
    if (s.input) return sgIsAcknowledge(s) ? sgReportHtml(s.input.explanation, options.focusLayout && options.item ? s.id : null) + (s.request_key === 'daily-report' && typeof ownerTimelineReportMount === 'function'
      ? `<section class="sg-report-timeline" data-report-timeline data-until="${esc(s.created_at || '')}" aria-label="Timeline of this report"></section>` : '')
      : (sgIsBrowserAction(s) ? `<h3 class="sg-browser-heading">${s.state === 'pending' ? 'Browser action needed' : 'Browser action'}</h3>` : '') + sgInputExplanation(s.input.explanation);
    if (!preview || !Array.isArray(preview.changes)) return "";
    const effects = (preview.effects || []).map(effect => typeof effect === "string" ? effect : effect && effect.description).filter(effect => typeof effect === "string");
    const proposal = sgProposal(s, effects);
    const warning = sgSendWarning(preview), rest = warning.preview;
    const content = warning.html + sgSendTimeHtml(s) + (proposal ? proposal.html + (proposal.ok ? sgChangesHtml({ ...rest, changes: rest.changes.filter(c => !(c && c.resource && (proposal.hiddenResources || []).includes(c.resource.resource_type))) }) : "") : sgChangesHtml(rest));
    const why = preview.rationale ? `<div class="sg-rationale"><h3>${s.proposer_agent_id ? "Agent's explanation" : "Proposer's explanation"}</h3>${sgRichText(preview.rationale)}</div>` : "";
    // A message comes first; what an unnamed change is for comes before its fields.
    return `${s.legacy_review_routing ? '<p class="sg-notice">Created under previous review routing.</p>' : ""}${proposal ? content + why : why + content}${sgFactsHtml(preview)}`;
  }
  function completePreview(s) {
    if (s.input && Object.hasOwn(s.input, 'schema_version')) return !!s.preview && sgQuestionFormValid(s)
      && (s.state !== 'answered' || sgQuestionDecisionValid(s));
    if (sgIsDraftReview(s)) return !!s.preview && Array.isArray(s.input.choices) && Array.isArray(s.input.draft_fields)
      && s.input.draft_fields.length > 0 && s.draft_review && s.input.draft_fields.every(f => typeof s.draft_review.values?.[f.id] === 'string');
    if (s.input) return !!s.preview && Array.isArray(s.input.choices);
    if (s.category === "platform_action") return sgPlatformComplete(s);
    if (!(s.preview && Array.isArray(s.preview.changes) && s.preview.changes.length > 0 && s.preview.changes.every(change =>
      change && (change.kind === "structured" ? Array.isArray(change.fields) : change.kind === "text" && typeof change.diff === "string" && "before" in change && "after" in change)))) return false;
    // Exact-content operations are approvable only when their frozen content is present and valid.
    const effects = (s.preview.effects || []).map(effect => typeof effect === "string" ? effect : effect && effect.description).filter(effect => typeof effect === "string");
    const proposal = sgProposal(s, effects);
    return !proposal || proposal.ok;
  }
  function appliedRefresh(s, slug) {
    const key = busyKey(slug, s);
    if (s.state !== "applied" || sg.refreshed.has(key) || workspace() !== slug) return;
    sg.refreshed.add(key);
    if (["project_archive", "project_create"].includes(s.operation_name)) loadProject({ preserveNavigation: true });
    if (options.global) { if (typeof rtRefresh === "function") rtRefresh(); return; }
    if (typeof refreshTasksSoon === "function") refreshTasksSoon();
    // Each affected view owns its normal refresh and editor protections.
    if (typeof acRefresh === "function") acRefresh();
    if (typeof rtRefresh === "function" && tView === "routines") rtRefresh();
    if (typeof refreshSideSoon === "function") refreshSideSoon();
  }
  // A decision leaves at once (its chip or row goes before the server answers) in the Focus cards the top row opens and in the full
  // Signoffs list. Every other view, and a browser action whose live tab is shown in the card, waits for the server as before.
  const instantView = () => typeof options.onResolved === 'function' || options.waitingOnly === true;
  const liveBrowserMounted = s => {
    if (!sgIsBrowserAction(s)) return false;
    const row = sg.mount && [...sg.mount.querySelectorAll('.sg-row')].find(node => node.dataset.id === s.id), host = row?.querySelector('.sg-browser-tab');
    return !!(host?._sgCard || host?._sgFull);
  };
  // The decision carries on from module-level state (`sg.busy`, `sg.receipts`): `resolvedNotified` stops the answer from resolving it twice.
  function leaveAtOnce(receipt, s) {
    receipt.instant = true; receipt.resolvedNotified = true; receipt.noun = sgDecisionNoun(receipt.action, s);
    receipt.keepalive = sgKeepalive(receipt.body);
    sg.notSaved.delete(s.id); sg.changed.delete(s.id); sgDetails.delete(s.id);
    const edit = receipt.body.draft_values && reviewEdits.get(s.id);
    if (edit) { edit.instant = true; sg.reviewKept.set(s.id, {values: {...edit.values}, revision: edit.revision}); }
  }
  const leaving = s => sg.busy.get(busyKey(sg.slug, s))?.instant === true;
  // A decision that left at once and was then refused: the chip or row comes back marked, with a note that says why. The answers and
  // drafts the owner typed are still in the shared maps; opening the Signoff shows the card's own error box and Retry.
  function decisionRefused(receipt, error, form = false) {
    sg.busy.delete(receipt.key);
    const edit = reviewEdits.get(receipt.id);
    if (edit) edit.instant = false;
    sg.notSaved.set(receipt.id, {error, form});
    if (typeof attentionQueue !== 'undefined') attentionQueue.signoffNotSaved?.(receipt.id);
    const text = `${receipt.noun} not saved. ${error.message}`, id = receipt.id;
    const openAgain = () => (typeof attentionQueue !== 'undefined' && attentionQueue.openSignoff?.(id))
      || (options.waitingOnly ? view.open(id) : window.sgAttentionNavigate?.(receipt.slug === 'scope:global' ? null : receipt.slug, id));
    if (typeof notify === 'function') notify({text, actions: [{label: 'Open', run: openAgain}]}); else toast(text);
    sgViews.forEach(peer => peer.render());
  }
  // A Signoff opened again after its decision was refused: the error box with Retry, and the text typed into a draft review.
  function seedRefused(s) {
    if (s.state !== 'pending') { sg.notSaved.delete(s.id); sg.reviewKept.delete(s.id); return; }
    const kept = sg.reviewKept.get(s.id), failed = sg.notSaved.get(s.id);
    if (kept && !reviewEdits.has(s.id)) reviewEdits.set(s.id, {values: {...kept.values}, revision: kept.revision, saving: false, receipt: null, error: ''});
    if (failed && !failed.form) { sg.detailErrors.set(s.id, failed.error); sg.verified.delete(s.id); }
  }
  // A rejection that needs a message: inline cards reveal and focus the existing feedback field, other views toast as before.
  function messageRequired() {
    if (!options.inline) { toast('Add a message before rejecting. Use the decision message field.'); return; }
    const row = sg.mount && sg.mount.querySelector('.sg-row');
    if (!row) return;
    row.classList.add('sg-open');
    const toggle = row.querySelector('.sg-inline-toggle');
    if (toggle) { toggle.setAttribute('aria-expanded', 'true'); toggle.textContent = 'Hide details'; }
    row.querySelector('.sg-feedback')?.focus({ preventScroll: true });
  }

  function detailPaint(row, s) {
    const detail = row.querySelector(".sg-detail");
    detail.hidden = s.id !== sg.selected;
    // A question reads as one: the question as a heading, its choices as buttons, a one-line answer and Send.
    row.classList.toggle('sg-asks', sgIsAsk(s) || sgIsBrowserAction(s));
    row.querySelector(".sg-rowhead").setAttribute("aria-expanded", String(!detail.hidden));
    if (detail.hidden) { const hostTab = detail.querySelector('.sg-browser-tab'); disposeBrowserTab(hostTab); if (hostTab) hostTab._sgTab = null; return; }
    const error = sg.detailErrors.get(s.id), busy = sg.busy.get(busyKey(sg.slug, s));
    const verified = sg.verified.get(s.id) === s.status_revision;
    const canReview = expected(s) && verified && completePreview(s) && owner() && !sg.error && !error && !s.superseded_by_id;
    if (verified && !messageEdits.has(s.id) && !reviewEdits.has(s.id)) options.onSelectedItem?.(s);
    if (!detail.querySelector(".sg-preview")) {
      detail.innerHTML = `<div class="sg-detail-body"><div class="sg-detailnotice"></div><div class="sg-attention-meta"></div><div class="sg-changed-host"></div><div class="sg-email-context"></div><div class="sg-preview"></div><div class="sg-attachments" hidden></div><div class="sg-choices"></div><div class="sg-savedresponse"></div><div class="sg-work" aria-label="Related work"></div></div><div class="sg-detail-footer"><div class="sg-feedbackwrap"></div><div class="sg-actionarea"></div></div>`;
      if (!options.global && !options.inline) workRelatedChips(detail.querySelector('.sg-work'),sg.slug,'signoffs',s.id);
    }
    // A question once tied to an email conversation keeps a historical note; the conversation itself is never fetched.
    const emailContext=detail.querySelector('.sg-email-context');
    if(s.email_context)historicalEmailMount(emailContext);else emailContext.replaceChildren();
    detail.setAttribute("aria-busy", String(!!busy || sg.detailLoading === s.id));
    const expertOutcomeView = expertExpected(s) && ['approved', 'applied', 'failed'].includes(s.state);
    const notice = !expected(s) && !expertOutcomeView && options.expectedBinding ? `<p class="sg-notice">This question is read-only or has changed. Open the current change to review it.</p>` : error ? errorHtml(error, "detail") : !verified ? `<p class="sg-notice">${sg.detailLoading === s.id ? "Loading prepared change..." : "This detail is out of date."}</p>` : !completePreview(s) && s.platform?.available !== false ? errorHtml("The proposal could not be loaded completely. Reload it before approving.", "detail") : "";
    html(detail.querySelector(".sg-detailnotice"), notice);
    const attention = s.attention || {};
    // Focus shows the reason, deadline and snooze here; priority flags, their author and submission time move to Details.
    const priorityText = attention.urgent || attention.blocking ? [attention.urgent ? 'Urgent' : '', attention.blocking ? 'Blocking' : '', `Set by ${attention.priority_updated_by_name || 'not recorded'}`].filter(Boolean).join(' · ') : '';
    const attentionText = [options.focusLayout ? '' : priorityText.replace(/ · Set by .*/, ''), attention.reason || '',
      options.focusLayout ? '' : priorityText ? `Set by ${attention.priority_updated_by_name || 'not recorded'}` : '',
      attention.deadline ? `Deadline: ${relativeDueTime(attention.deadline)}${sgInstant(attention.deadline) ? ` (${sgInstant(attention.deadline)})` : ''}` : '',
      sgSnoozed(s) ? `Returns ${relativeDueTime(attention.snoozed_until)}` : ''].filter(Boolean).join(' · ');
    html(detail.querySelector('.sg-attention-meta'), attentionText ? `<p class="sg-notice">${esc(attentionText)}</p>` : '');
    // A card shown from the chip's row while its detail is read: the header and the reason, and decision buttons that do nothing yet.
    if (sg.provisional.has(s.id) && !verified) {
      html(detail.querySelector(".sg-preview"), "");
      html(detail.querySelector(".sg-actionarea"), s.state === "pending" && !s.input
        ? `<div class="sg-actions"><button type="button" class="sg-approve sg-primary-action" data-sg="approve" disabled>${SVG_CHECK}Approve</button><button type="button" class="sg-reject" data-sg="reject" disabled>${SVG_X}Reject</button></div>` : "");
      return;
    }
    if(!messageEdits.has(s.id) || !detail.querySelector(".sg-message-editor"))html(detail.querySelector(".sg-preview"), sgEmailOutcomeHtml(s) + sgExpertOutcomeHtml(s) + previewHtml(s));
    const reportTimeline = detail.querySelector('[data-report-timeline]');
    if (reportTimeline && !reportTimeline.dataset.mounted) void ownerTimelineReportMount(reportTimeline);
    // The files, tables and records the text links to are shown under it; an inline card keeps them as links.
    if (typeof sgAttachmentsMount === 'function') { const attachments = detail.querySelector('.sg-attachments');
      if (options.inline) sgAttachmentsClear(attachments); else sgAttachmentsMount(attachments, detail.querySelector('.sg-preview')); }
    paintMessageEditor(detail,s);
    if (completePreview(s)) paintDraftReview(detail, s, canReview, busy);
    paintQuestions(detail, s, canReview, busy);
    paintBrowserTab(detail, s);
    let history=detail.querySelector('.sg-edit-history');
    if(!options.inline && s.preview?.owner_edit && !history){
      history=document.createElement('details');history.className='sg-edit-history';
      history.innerHTML='<summary>Message edit history</summary><p>Edited by the owner. The previous proposal is retained.</p><button type="button" class="sg-command" data-previous-message>Show previous message</button><div class="sg-previous-message"></div>';
      detail.querySelector('.sg-preview').after(history);
      history.querySelector('button').onclick=async()=>{
        const host=history.querySelector('.sg-previous-message');
        try{const previous=coreData(await api(path(sg.slug,s.supersedes_id))).signoff;
          if(previous?.id!==s.supersedes_id || previous.review_project_id!==s.review_project_id)throw new Error('History is unavailable.');
          const values=sgMessageValues(previous);host.textContent=values?(values.text ?? ('Subject: '+values.subject+'\n\n'+values.body)):'History is unavailable.';
        }catch(e){host.textContent=e.message;}
      };
    }
    const chosen = sg.choices.get(draftKey(s)) || [];
    const submitted = s.decision?.selected_choices || [];
    const choiceMode = s.input?.selection_mode;
    html(detail.querySelector(".sg-choices"), s.input && Array.isArray(s.input.choices) && choiceMode !== "none" && !sgIsBrowserAction(s) && !sgIsApproveReject(s) ?
      `${options.focusLayout && !sgIsAsk(s) ? `<h3 class="sg-choices-title" id="sg-choices-title-${prefix}${esc(s.id)}">Choices</h3>` : ""}<div role="${choiceMode === "single" ? "radiogroup" : "group"}" ${options.focusLayout && !sgIsAsk(s) ? `aria-labelledby="sg-choices-title-${prefix}${esc(s.id)}"` : 'aria-label="Answer choices"'}>${s.input.choices.map((choice,index) => {
        const checked = (s.state === "pending" ? chosen : submitted).includes(choice.id);
        return `<button type="button" class="sg-choice" role="${choiceMode === "single" ? "radio" : "checkbox"}" aria-checked="${checked}" data-choice="${esc(choice.id)}" ${!canReview || busy || s.state !== "pending" ? "disabled" : ""}>
          ${options.inline ? "" : `<span class="sg-choice-marker ${choiceMode === "single" ? "sg-choice-letter" : "sg-choice-ball"}" aria-hidden="true">${choiceMode === "single" ? String.fromCharCode(65+index) : ""}</span>`}
          <span class="sg-choice-name">${esc(choice.label)}</span>${options.inline ? "" : `<span aria-hidden="true">—</span>
          <span class="sg-choice-explanation" title="${esc(choice.explanation)}">${esc(choice.explanation)}</span>`}</button>`;
      }).join("")}</div>` : "");
    html(detail.querySelector(".sg-savedresponse"), s.decision?.talk_first ? '<p class="sg-response-notes">Talk first</p>' : s.decision && sgIsAcknowledge(s) ? `<p class="sg-meta">Acknowledged ${esc(stamp(s.decision.at))}</p>`
      : s.decision ? `<p class="sg-response-notes">${esc(s.decision.message_id && !sgIsDraftReview(s) ? "" : (s.decision.notes ?? s.decision.feedback ?? ""))}</p>${options.focusLayout ? "" : `<p class="sg-meta">Submitted ${esc(stamp(s.decision.at))}</p>`}` : "");
    const feedback = detail.querySelector(".sg-feedbackwrap");
    feedback.classList.toggle('sg-draft-feedback', sgIsDraftReview(s));
    const retainedFeedback = sgIsDraftReview(s) && reviewEdits.has(s.id) && s.state !== 'pending';
    if ((s.state === "pending" || retainedFeedback) && completePreview(s) && owner() && !s.superseded_by_id && (!options.inline || s.input || rejectionNeedsMessage(s))) {
      const requirement = s.input ? (s.input.notes_required ? "(required)" : "(optional)") : rejectionNeedsMessage(s) ? "(required to reject)" : "(optional)";
      if (!feedback.querySelector("textarea")) {
        const fieldId = `sg-feedback-${prefix}${esc(s.id)}`;
        // Inline action cards drop the visible label: the one-line field is named by aria-label and placeholder. Questions keep "Answer".
        const unlabeled = !s.input || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s) || sgIsAcknowledge(s) || sgIsQuestionnaire(s);
        const offered = Array.isArray(s.input?.choices) && s.input.choices.length && s.input.selection_mode !== "none";
        const placeholder = sgIsBrowserAction(s) || sgIsApproveReject(s) ? "Add a note (optional)" : sgIsAsk(s) && !sgIsQuestionnaire(s) ? (offered ? "Something else…" : "Your answer") : sgIsDraftReview(s) ? "Add feedback…" : sgIsAcknowledge(s) || sgIsQuestionnaire(s) ? "Add a comment…" : rejectionNeedsMessage(s) ? "Add a reason to reject…" : "Add a note…";
        feedback.innerHTML = `${unlabeled ? "" : `<label class="sg-label" for="${fieldId}">${sgIsDraftReview(s) ? "Feedback" : s.input ? "Answer" : "Message to send with decision"} ${requirement}</label>`}<textarea id="${fieldId}" class="sg-feedback${!s.input ? " sg-decision-feedback" : ""}" rows="${!s.input || options.inline || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s) || sgIsAcknowledge(s) || sgIsQuestionnaire(s) ? 1 : 3}"${!s.input ? ' wrap="off"' : ""} spellcheck="true"${unlabeled ? ` aria-label="${sgIsDraftReview(s) ? "Feedback" : sgIsAcknowledge(s) || sgIsQuestionnaire(s) ? "Comment" : sgIsBrowserAction(s) ? "Note" : sgIsAsk(s) ? "Answer" : "Message to send with decision"} ${requirement}" placeholder="${placeholder}"` : ""}></textarea>`;
        feedback.querySelector("textarea").value = draft(s);
      }
      feedback.querySelector("textarea").disabled = !retainedFeedback && (!!busy || !canReview);
      feedback.querySelector("textarea").readOnly = retainedFeedback;
      if (s.input && (options.inline || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s) || sgIsAcknowledge(s) || sgIsQuestionnaire(s))) fitFeedback(feedback.querySelector("textarea"));
    } else feedback.innerHTML = "";
    const disabled = !canReview || !!busy ? " disabled" : "";
    let controls = "";
    const withFeedback = !s.input && !!draft(s).trim();
    const plainDecisionControls = s.state === "pending" && owner() && completePreview(s) && !s.superseded_by_id
      ? `<div class="sg-actions">${verified ? `<button type="button" class="sg-approve${withFeedback ? "" : " sg-primary-action"}" data-sg="approve"${disabled}>${SVG_CHECK}${esc(sgApproveLabel(s))}</button>` : ""}${verified && sgAmendAndApprove(s) ? `<button type="button" class="sg-approve" data-sg="amend-approve"${disabled}>${esc(sgAmendAndApprove(s).label)}</button>` : ""}<button type="button" class="sg-reject${withFeedback ? " sg-primary-action" : ""}" data-sg="reject"${disabled}>${SVG_X}Reject</button></div>` : "";
    // Two answers, each sent with the note through the ordinary respond request.
    if (sgIsBrowserAction(s)) { const answers = browserAnswerState(s), locked = answers.disabled ? " disabled" : "";
      controls = answers.shown ? `<div class="sg-actions"><button type="button" class="sg-reject" data-sg="respond" data-answer="not_done"${locked}>Could not do it</button><button type="button" class="sg-approve sg-primary-action" data-sg="respond" data-answer="done"${locked}>Done</button></div>` : ""; }
    else if (sgIsApproveReject(s)) { const answers = browserAnswerState(s), locked = answers.disabled ? " disabled" : "";
      controls = answers.shown ? `<div class="sg-actions">${askTomorrowButton(s, locked)}<button type="button" class="sg-reject" data-sg="respond" data-answer="reject"${locked}>${SVG_X}Reject</button><button type="button" class="sg-approve sg-primary-action" data-sg="respond" data-answer="approve"${locked}>${SVG_CHECK}Approve</button></div>` : ""; }
    else if (s.input) controls = s.state === "pending" && owner() && completePreview(s) && !s.superseded_by_id ? `<div class="sg-actions">${sgIsAsk(s) ? askTomorrowButton(s, disabled) : ''}<button type="button" class="sg-approve${sgIsAcknowledge(s) ? ' sg-primary-action' : ''}" data-sg="respond"${disabled || (reviewEdits.get(s.id)?.saving || reviewEdits.get(s.id)?.receipt || (reviewEdits.has(s.id) && reviewEdits.get(s.id).revision !== s.status_revision) ? ' disabled' : '')}>${sgIsAsk(s) ? 'Send' : sgIsDraftReview(s) ? 'Return draft' : sgIsAcknowledge(s) ? `${SVG_CHECK}Acknowledge` : 'Submit'}</button></div>` : "";
    else controls = plainDecisionControls;
    // While a decision saves, the pressed button simply shows disabled; only a lost response says anything.
    if (busy?.unknown) controls += `<p class="sg-notice" role="status">The response was lost. Checking the saved decision...</p><button type="button" class="sg-command" data-sg="reconcile"${busy.checking ? " disabled" : ""}>Check decision</button>`;
    if (verified && !owner()) controls += `<p class="sg-notice">Signoff review requires an owner session.</p>`;
    if (options.execution && s.category === "platform_action" && s.state !== "pending") {
      const execution = s.platform?.execution || {};
      const pending = sg.executions.get(`${sg.slug}:${s.id}:execution`);
      const disabledExecution = !verified || !owner() || !!sg.error || !!error || !!pending;
      const command = (action, label) => `<button type="button" class="sg-command" data-sg="${action}"${disabledExecution ? " disabled" : ""}>${label}</button>`;
      const cancellation = sgPlatformCancellation(s);
      if (cancellation.canCancel) controls += command("cancel-execution", cancellation.label);
      if (cancellation.notice) controls += `<p class="sg-notice">${esc(cancellation.notice)}</p>`;
      if (!execution.historical && s.state === "applied" && (execution.cancellation?.state === "failed" || execution.error && execution.error.code !== "external_failed" && ["failed", "reconciliation_required"].includes(s.execution_state)))
        controls += command("retry-execution", "Retry interrupted work");
      if (execution.error?.message) controls += `<p class="sg-notice">${esc(execution.error.message)}</p>`;
      if (execution.historical) controls += '<p class="sg-notice">Imported history. Execution is disabled.</p>';
      if (execution.cancellation) controls += `<p class="sg-notice">Cancellation: ${esc(execution.cancellation.outcome || execution.cancellation.state || "requested")}</p>`;
      if (execution.result?.url && /^https?:\/\//.test(execution.result.url)) controls += `<p><a href="${esc(execution.result.url)}" target="_blank" rel="noopener">View result</a></p>`;
      if (pending) controls += `<p class="sg-notice">${pending.unknown ? "Response lost. Check the saved execution request." : "Saving execution request…"}</p>${pending.unknown ? '<button type="button" class="sg-command" data-sg="check-execution">Check execution</button>' : ""}`;
    } else if (s.state !== "pending" && s.category !== "platform_action" && s.execution?.error?.message
      && !(s.preview?.not_before && s.execution_state === "canceled")) {   // the send time's line says it
      controls += `<p class="sg-notice">${esc(s.execution.error.message)}</p>`;
    }
    if (s.state !== "pending" && s.error?.message && s.error.message !== s.execution?.error?.message) {
      controls += `<div class="sg-error" role="alert"><span>${esc(s.error.message)}</span></div>`;
    }
    if (s.held_until && owner()) {
      const held = !verified || busy || error || sg.error ? " disabled" : "";
      controls += `<div class="sg-actions"><button type="button" class="sg-reject" data-sg="cancel-send"${held}>Cancel sending</button><button type="button" class="sg-approve" data-sg="send-now"${held}>Send now</button></div>`;
    }
    if (expertRetryable(s) && owner()) {
      const retryDisabled = !verified || !!sg.error || !!error || !!busy ? " disabled" : "";
      controls += `<div class="sg-actions"><button type="button" class="sg-approve sg-primary-action" data-sg="retry"${retryDisabled}>Retry</button></div>`;
    }
    const changedNote = sg.changed.has(s.id) && s.state === 'pending' ? '<p class="sg-notice sg-changed" role="status">This Signoff changed while you were reading it.</p>' : '';
    html(detail.querySelector('.sg-changed-host'), changedNote);
    html(detail.querySelector(".sg-actionarea"), (messageEdits.has(s.id) ? messageEditControls(s) : reviewEdits.has(s.id) ? reviewEditControls(s, canReview, busy) : controls));
  }
  function render() {
    if (!active() || !sg.mount || !sg.mount.isConnected) return;
    const scroll = sg.mount.scrollTop;
    const focused = document.activeElement;
    const oldRow = focused && focused.closest && focused.closest(".sg-row");
    const selectedRow = [...sg.mount.querySelectorAll(".sg-row")].find(row => row.dataset.id === sg.selected);
    const anchorTop = selectedRow && selectedRow.getBoundingClientRect().top;
    sg.mount.querySelector(".sg").setAttribute("aria-busy", String(sg.loading));
    html(sg.mount.querySelector(".sg-listnotice"), !sg.slug ? `<p class="sg-empty">Pick a project first.</p>` : sg.error ? errorHtml(sg.error, "list") + (sg.items.size ? `<p class="sg-notice">Showing the last update. Review is disabled until refreshed.</p>` : "") : sg.loading && !sg.loaded ? `<p class="sg-empty">Loading signoffs...</p>` : "");
    const attention = typeof sgAttention !== 'undefined' ? sgAttention : {urgent:[]};
    // The global endpoint returns the same project-scoped proposals as a project
    // queue, so render from that unified result instead of duplicating attention
    // summaries (which used to produce a broken, non-actionable urgent toast).
    // The selected account-email Signoff stays visible after approval so its send outcome can be read, and one that became
    // outdated so that its reason can; deselecting drops it.
    const retainedEmail = s => !options.execution && s.id === sg.selected && s.state !== "pending" && (s.outcome?.kind === "account_email" || s.operation_name === "expert_message_send" || s.state === "conflicted" || s.held_until || sgIsDraftReview(s) || sgIsQuestionnaire(s));
    const urgentLocal = s => s.state === 'pending' && (s.attention?.urgent || s.attention?.blocking);
    // Something to read is not a decision: it has its own group, and stays there while selected after it is acknowledged.
    const toRead = s => sgIsAcknowledge(s) && (s.state === 'pending' || (!options.execution && s.id === sg.selected && s.state === 'answered'));
    // A decision that left at once takes its row with it, before the server answers.
    const groups = { urgent: sg.order.map(id=>sg.items.get(id)).filter(s=>s && !leaving(s) && urgentLocal(s)), waiting: sg.order.map(id => sg.items.get(id)).filter(s => s && !leaving(s) && !urgentLocal(s) && !sgIsAcknowledge(s) && (s.state === "pending" || messageEdits.has(s.id) || retainedEmail(s))),
      toread: sg.order.map(id => sg.items.get(id)).filter(s => s && !leaving(s) && !urgentLocal(s) && toRead(s)) };
    if (options.execution) groups.execution = sg.order.map(id => sg.items.get(id)).filter(s => s && s.state !== "pending" && !messageEdits.has(s.id));
    for (const name of Object.keys(groups)) {
      const container = sg.mount.querySelector(`.sg-${name}`);
      const content = container.querySelector(".sg-rows");
      container.hidden = !sg.slug || (!sg.loaded && !sg.items.size) || (['execution', 'toread'].includes(name) && !groups[name].length);
      html(container.querySelector(".sg-sectionempty"), !options.item && name === "waiting" && !groups[name].length ? `<p class="sg-empty">${attention.urgent.length ? "No other signoffs waiting." : "No signoffs waiting."}</p>` : "");
      const heading = container.querySelector('h2');
      if (name === 'toread' && heading) heading.hidden = !!options.inline;
      groups[name].forEach((s, index) => {
        let row = [...sg.mount.querySelectorAll(".sg-row")].find(node => node.dataset.id === s.id);
        if (!row) {
          row = document.createElement("article"); row.className = "sg-row mkcard"; row.dataset.id = s.id;
          row.innerHTML = `<button type="button" class="sg-rowhead" aria-expanded="false" aria-controls="sg-detail-${prefix}${esc(s.id)}"><span class="sg-rowtitle"></span><span class="sg-state"></span><span class="sg-rowmeta"></span></button><div class="sg-row-actions"></div><div class="sg-detail" id="sg-detail-${prefix}${esc(s.id)}" hidden></div>`;
        }
        if (content.children[index] !== row) content.insertBefore(row, content.children[index] || null);
        row.dataset.state = s.state;
        // Work is waiting on a blocking Signoff: its row carries a red frame wherever the list is shown.
        row.classList.toggle('sg-row-blocking', s.state === 'pending' && !!s.attention?.blocking);
        row.querySelector(".sg-rowtitle").textContent = s.title || s.preview && s.preview.title || s.operation_name;
        html(row.querySelector(".sg-state"), `<span class="sg-state-tags">${sgAttentionTags(s) || (s.state === "pending" ? "" : esc(sgItemStatus(s, labels)))}</span>${s.state === "pending" && sg.notSaved.has(s.id) ? '<span class="sg-not-saved">Not saved</span>' : ""}<time datetime="${esc(s.created_at)}" title="${esc(stamp(s.created_at))}">${esc(age(s.created_at))}</time>`);
        if (options.inline) html(row.querySelector(".sg-state"), `<span class="sg-state-tags">${esc(sgItemStatus(s, labels))}</span>`);
        const proposer = s.proposer_display_name || "Unknown proposer";
        const initiator = s.initiated_by_principal_id ? ` / initiated by ${s.initiated_by_display_name || "Unknown initiator"}` : "";
        const project = state.projects.find(b => b.id === s.review_project_id || b.project_id === s.review_project_id);
        const projectPortrait = project ? taskProjectLabel(project.name || project.slug)
          : s.review_project_id == null ? taskProjectLabel('Global', true)
          : taskProjectLabel(projectName(s.review_project_id));
        const agent = globalAgentProfile(s.proposer_agent_id) || globalAgentProfile(s.proposer_principal_id);
        if (!agent && s.proposer_agent_id && !globalAgentProfiles.length && !sg.globalProfilesRequested) {
          sg.globalProfilesRequested = true; loadGlobalAgentProfiles().then(render).catch(() => {});
        }
        const appearance = {...(agent || {})};
        const proposerPortrait = identityAvatar(s.proposer_agent_id ? 'agent' : s.proposer_principal_id === owner() ? 'founder' : 'unknown', proposer, appearance, proposer + initiator, true);
        html(row.querySelector(".sg-rowmeta"), options.inline ? `<span class="sg-inline-kind">${sgIsDraftReview(s) ? "Draft review" : sgIsAcknowledge(s) ? "For your attention" : sgIsBrowserAction(s) ? "Browser action" : "Signoff"}</span>${projectPortrait}` : `${projectPortrait}${proposerPortrait}`);
        row.dataset.input = s.input ? "1" : "";
        row.dataset.kind = sgIsAcknowledge(s) ? "acknowledge" : "";
        if (options.inline) {
          row.classList.add('sg-open');
          const icon = s.operation_name === 'expert_message_send' ? aicon('zap','currentColor',17) : sgIsEmail(s) ? aicon('mail','currentColor',17)
            : (SG_MESSAGE_RENDERERS.get(s.operation_name)?.message || /message/.test(s.operation_name)) ? RW_CHAT_ICON : T_VIEW_ICON.signoffs;
          row.querySelector('.sg-rowtitle').innerHTML = `<span class="sg-reference-icon" aria-hidden="true">${icon}</span><span>${esc(s.title || s.preview?.title || s.operation_name)}</span>`;
        }
        const quickReview = expected(s) && s.state === "pending" && !s.input && owner() && !s.superseded_by_id;
        const quickReady = quickReview && !messageEdits.has(s.id) && !sg.error && !sg.detailErrors.has(s.id) && !sg.busy.has(busyKey(sg.slug, s));
        const quick = row.querySelector(".sg-row-actions");
        html(quick, quickReview ? `<div class="sg-actions"><button type="button" class="sg-reject" data-sg="reject"${quickReady ? "" : " disabled"}>${SVG_X}Reject</button><button type="button" class="sg-review" data-sg="review"${quickReady ? "" : " disabled"}>Review</button></div>` : "");
        quick.hidden = !quickReview;
        detailPaint(row, s);
      });
      [...content.children].forEach(row => { if (!groups[name].some(s => s.id === row.dataset.id)) row.remove(); });
    }
    const foreign = [];
    const urgentSection = sg.mount.querySelector('.sg-urgent');
    urgentSection.hidden = !groups.urgent.length && !foreign.length;
    html(urgentSection.querySelector('.sg-foreign'), foreign.map(item=>`<button type="button" class="sg-urgent-link" data-attention-id="${esc(item.id)}"><small>${esc(item.project_name)}</small><span>${esc(item.title)}</span>${sgAttentionTags(item)}</button>`).join(''));
    const more = sg.mount.querySelector(".sg-more");
    const loadedPending = [...sg.items.values()].filter(s => s.state === 'pending').length;
    more.hidden = !sg.nextCursor || (options.waitingOnly && Number.isInteger(sg.counts?.pending) && loadedPending >= sg.counts.pending);
    more.disabled = sg.loading;
    if (focused && !focused.isConnected && oldRow) {
      const row = [...sg.mount.querySelectorAll(".sg-row")].find(r => r.dataset.id === oldRow.dataset.id);
      if (row) row.querySelector(".sg-rowhead").focus({ preventScroll: true });
    }
    const anchor = selectedRow && selectedRow.isConnected ? selectedRow.getBoundingClientRect().top : null;
    sg.mount.scrollTop = scroll + (anchorTop != null && anchor != null ? anchor - anchorTop : 0);
    markSelectedRead();
  }
  async function loadDetail(id, force = false) {
    if (!active() || !sg.slug) return;
    const c = capture(), request = ++sg.detailRequest;
    const old = sg.items.get(id);
    if (!force && old && completePreview(old) && sg.verified.get(id) === old.status_revision) { render(); return; }
    sg.detailLoading = id; sg.detailErrors.delete(id); render();
    try {
      const s = await readReference(c.slug,id);
      if (!current(c) || request !== sg.detailRequest || sg.selected !== id) return;
      if (!s || (!options.global && s.review_project_id !== sg.projectId)) throw new Error("The proposal did not match this workspace.");
      if(s.id!==id){sg.items.delete(id);sg.order=sg.order.filter(key=>key!==id);sg.selected=s.id;sg.selections.set(sg.slug,s.id);}
      if (merge(s)) {
        sg.verified.set(s.id, s.status_revision);
        const receipt = sg.busy.get(busyKey(c.slug, s));
        if (receipt && serverSettled(receipt, s)) finishReceipt(receipt, s);
        appliedRefresh(s, c.slug);
      }
    } catch (error) {
      if (current(c) && request === sg.detailRequest && sg.selected === id) {
        sg.detailErrors.set(id, error); sg.verified.delete(id);
        if (isAuth(error)) sessionLost();
        dropDenied(error);
      }
    } finally {
      if (mounted(c) && request === sg.detailRequest) {
        sg.detailLoading = null; render();
        if (sg.reveal === id && sg.selected === id) {
          [...sg.mount.querySelectorAll('.sg-row')].find(row=>row.dataset.id===id)?.scrollIntoView({block:'nearest'});
          sg.reveal=null;
        }
      }
    }
  }
  // The cached copy of the Signoff a single-item view is about to open, when it is of the revision the chip's row has (a row without a
  // revision never uses the cache).
  function cachedFor(target) {
    const cached = target.statusRevision != null ? sgDetails.get(target.id) : null;
    if (cached && cached.status_revision !== target.statusRevision) sgDetails.delete(target.id);
    return cached && cached.status_revision === target.statusRevision ? sgClone(cached) : null;
  }
  // Until the detail arrives the card shows what the chip's row already says (title, who asked, when, why it needs the owner), with its
  // decision buttons off: nothing can be decided from a row.
  function showProvisional(row, target) {
    sg.projectId = target.projectId;
    sg.items.clear(); sg.order = []; sg.verified.clear(); sg.provisional.clear();
    if (!merge({...row})) return;
    sg.selected = row.id; sg.provisional.add(row.id); sg.detailLoading = row.id;
    render();
  }
  // The one Signoff of a single-item view, as read (or as copied from the cache): shown as the verified detail.
  function showItem(item, target, c) {
    if (!item || item.review_project_id !== target.projectId || (!options.inline && options.category != null && item.category !== options.category)) throw new Error("The proposal did not match this workspace.");
    sg.projectId = target.projectId;
    sg.items.clear(); sg.order = []; sg.verified.clear(); sg.provisional.clear(); sg.detailLoading = null;
    merge(item); sg.selected = item.id; sg.verified.set(item.id, item.status_revision); seedRefused(item);
    const receipt = sg.busy.get(busyKey(c.slug, item));
    if (receipt && serverSettled(receipt, item)) finishReceipt(receipt, item);
    sg.nextCursor = null; sg.error = null; sg.loaded = true;
    appliedRefresh(item, c.slug);
  }
  // The open Signoff, read again behind a card painted from the cache (or after a change event): the plain read asks the server whether
  // anything changed, and a different revision is merged in with the owner's drafts and answers kept.
  async function recheck(c, id) {
    try {
      const fresh = coreData(await api(path(c.slug, id))).signoff;
      if (!fresh || fresh.id !== id) return;
      sgDetails.set(id, sgClone(fresh));
      if (!current(c) || sg.selected !== id) return;
      followChange(fresh);
    } catch (_) { /* The card shown stays; a decision on it is still checked by the server. */ }
  }
  // A newer revision of the open Signoff: merged in, with a note above the decision buttons while it is still pending; a Signoff that is no
  // longer pending (decided elsewhere, withdrawn, superseded) shows its new state and the queue moves on as it does after a decision.
  function followChange(fresh) {
    const old = sg.items.get(fresh.id);
    if (!old || sg.provisional.has(fresh.id) || (fresh.status_revision === old.status_revision && fresh.proposal_revision === old.proposal_revision)) return;
    if (!merge(fresh)) return;
    sg.verified.set(fresh.id, fresh.status_revision); sg.detailErrors.delete(fresh.id);
    if (fresh.state === 'pending' && !fresh.superseded_by_id) sg.changed.add(fresh.id);
    else if (!sg.busy.has(busyKey(sg.slug, fresh))) options.onResolved?.(fresh);
    render();
  }
  // A single-item view listens for changes only while its card is open: a `signoffs` change in its scope reads its Signoff again (the
  // store joins bursts of events into one run). Closing the card, or moving to another view, stops it.
  let stopFollowing = null;
  function followOpen() {
    stopFollowing?.(); stopFollowing = null;
    if (!options.item || !sg.mount || typeof onChange !== 'function') return;
    stopFollowing = onChange(['signoffs'], options.item().projectId ?? null, () => {
      const id = sg.selected;
      if (id && active() && sg.mount) void recheck(capture(), id);
    });
  }
  async function refresh(more = false) {
    if (!active() || !sg.slug || sg.loading) return;
    const c = capture(), request = ++sg.listRequest;
    const cursor = more ? sg.nextCursor : null;
    // Always states=pending: SignoffService._list_operation binds updated_cursor
    // to the exact filter set a call used, so a states=pending cursor could never
    // be redeemed by a no-states updated_after call or vice versa -- but this
    // pane never sends updated_after at all, only the browse cursor above, so
    // there's no mixed-filter cursor to protect against here. /live owns the
    // separate no-states change stream (for panes that are closed or between
    // polls); this refresh just re-asks "what's pending now" every cycle and
    // prunes anything that fell out of that answer.
    const query = new URLSearchParams({ limit: "50", states: "pending" });
    if (options.category) query.set("category", options.category);
    if (cursor) query.set("cursor", cursor);
    sg.loading = true; render();
    try {
      if (options.item) {
        const target = options.item();
        if (target.row?.id === target.id && !cachedFor(target)) showProvisional(target.row, target);
      }
      if(typeof extensionsLoad === "function")await extensionsLoad();
      if (options.item) {
        const target = options.item();
        // A copy read ahead (or read before) of this very revision paints at once; the server is asked again in the background.
        const cached = cachedFor(target);
        if (cached) {
          await readSession();
          if (!current(c) || request !== sg.listRequest) return;
          showItem(cached, target, c);
          void recheck(c, target.id);
          return;
        }
        const [item] = await Promise.all([readReference(c.slug, target.id), readSession()]);
        if (!current(c) || request !== sg.listRequest) return;
        showItem(item, target, c);
        return;
      }
      const [listed] = await Promise.all([api(path(c.slug) + "?" + query), readSession()]);
      if (!current(c) || request !== sg.listRequest) return;
      const data = coreData(listed);
      if (!Array.isArray(data.items) || (!options.global && (!data.review_project_id || sg.projectId && data.review_project_id !== sg.projectId))) throw new Error("The signoff list did not match this workspace.");
      sg.projectId = data.review_project_id;
      // Every non-"more" page is the full current pending set, not an
      // incremental delta, so anything tracked but absent here has left
      // "pending" and is dropped -- except the open selection, which the
      // forced loadDetail below re-fetches by id and keeps visible, now
      // resolved, until the reviewer deselects it.
      if (!more) {
        const freshIds = new Set(data.items.map(item => item.id));
        for (const id of [...sg.order]) {
          const retained = messageEdits.has(id) || sg.busy.has(busyKey(sg.slug, sg.items.get(id))) || sg.executions.has(`${sg.slug}:${id}:execution`);
          if (id !== sg.selected && !freshIds.has(id) && !retained) { sg.items.delete(id); sg.order = sg.order.filter(existing => existing !== id); }
        }
      }
      data.items.forEach(item => {
        if (merge(item) && ["project_archive", "project_create"].includes(item.operation_name)) appliedRefresh(item, c.slug);
      });
      if (!cursor || more) sg.nextCursor = data.next_cursor || null;
      sg.counts = data.counts; sg.error = null; sg.loaded = true;
      if (options.onItems) options.onItems([...sg.items.values()]);
      if (!sg.selected) {
        const previous = sg.selections.get(sg.slug);
        if (previous && sg.items.has(previous)) sg.selected = previous;
      }
      render();
      if (sg.selected) await loadDetail(sg.selected, true);
    } catch (error) {
      if (current(c) && request === sg.listRequest) {
        sg.error = error; if (isAuth(error)) sessionLost();
        if (sg.provisional.size) { sg.items.clear(); sg.order = []; sg.selected = null; sg.provisional.clear(); sg.detailLoading = null; }
        if (options.item) dropDenied(error);
      }
    } finally {
      if (mounted(c) && request === sg.listRequest) { sg.loading = false; render(); }
    }
  }
  function select(id) {
    if (sg.selected === id) return;
    sg.selected = id; sg.selections.set(sg.slug, id);
    const s = sg.items.get(id);
    if (!s) merge({ id, title: "Replacement proposal", state: "pending", status_revision: 0 });
    sg.detailRequest++; render(); loadDetail(id);
  }
  function focusRow(event) {
    const head = event.target.closest(".sg-rowhead");
    if (head) select(head.closest(".sg-row").dataset.id);
  }
  function finishReceipt(receipt, s) {
    sg.busy.delete(receipt.key);
    if (receipt.action === 'respond' && receipt.body.answers) {
      if (!sgQuestionFormValid(s) || !sgQuestionMatches(s, receipt.body.answers)) {
        sg.questionDrafts.set(receipt.draftKey, {answers:receipt.body.answers, errors:{},
          conflict:'This request was closed or answered elsewhere. Your unsubmitted answers are kept below.'});
        return;
      }
      sg.questionDrafts.delete(receipt.draftKey);
    }
    if (receipt.action === 'respond' && receipt.body.draft_values) {
      const returned = s.decision?.draft_values, submitted = receipt.body.draft_values;
      const matches = s.state === 'answered' && returned && Object.keys(returned).length === Object.keys(submitted).length
        && Object.entries(submitted).every(([key, value]) => returned[key] === value)
        && (s.decision.notes || '') === (receipt.body.notes?.trim() ? receipt.body.notes : '')
        && JSON.stringify([...(s.decision.selected_choices || [])].sort()) === JSON.stringify([...(receipt.body.selected_choices || [])].sort());
      if (!matches) {
        const edit = reviewEdits.get(s.id) || {values: {...submitted}, revision: receipt.body.expected_status_revision, saving: false, receipt: null};
        edit.error = 'This review was closed or answered elsewhere. Your unsubmitted text is kept here to copy or discard.';
        reviewEdits.set(s.id, edit);
        return;
      }
    }
    sg.receipts.set(receipt.key, s);
    // Every other view of this Signoff takes the returned decision; the lists are read once, by the change the decision announces.
    sgViews.forEach(peer => { if (peer !== view) peer.adopt?.(s); });
    // The decision note lands in the shared signoff thread; refresh the owner conversation view of it.
    if(receipt.action!=='respond' && receipt.body.feedback) {
      const source=conversationSource(receipt.id, receipt.projectId);
      for(const host of document.querySelectorAll('[data-conversation]'))
        if(host.dataset.conversation===conversationKey(source))host._conversation?.refresh();
    }
    saveDraft(receipt.draftKey, "");
    reviewEdits.delete(receipt.id); sg.reviewKept.delete(receipt.id); sg.notSaved.delete(receipt.id); sg.changed.delete(receipt.id); sgDetails.delete(receipt.id);
    sg.choices.delete(receipt.draftKey);
    if (typeof attentionQueue !== 'undefined') attentionQueue.signoffDecided?.(receipt.id);
    if (receipt.action !== 'retry' && s.state !== 'pending' && !receipt.resolvedNotified) {
      receipt.resolvedNotified = true;
      // Run after the receipt has cleared the native pending-write and draft guards.
      queueMicrotask(() => options.onResolved?.(s));
    }
  }
  async function reconcile(receipt) {
    if (receipt.checking) return;
    receipt.checking = true; render();
    try {
      const data = coreData(await api(path(receipt.slug, receipt.id)));
      const s = data.signoff;
      if (!s || s.id !== receipt.id || binding(s) !== receipt.binding || s.review_project_id !== receipt.projectId) throw new Error("The saved decision could not be verified.");
      if (serverSettled(receipt, s)) {
        finishReceipt(receipt, s);
        if (workspace() === receipt.slug && sg.slug === receipt.slug) {
          merge(s); sg.verified.set(s.id, s.status_revision); sg.detailErrors.delete(s.id); appliedRefresh(s, receipt.slug);
        }
      } else {
        // Replaying this exact body/key is safe even when the original write still owns its claim.
        await submit(receipt, false);
      }
    } catch (error) {
      if (receipt.instant) decisionRefused(receipt, error);
      else if (workspace() === receipt.slug && sg.selected === receipt.id) sg.detailErrors.set(receipt.id, error);
    } finally { receipt.checking = false; render(); }
  }
  async function submit(receipt, autoReconcile = true) {
    try {
      const data = coreData(await post(path(receipt.slug, receipt.id) + "/" + receipt.action, receipt.body, receipt.keepalive ? {keepalive: true} : {}));
      const s = data.signoff;
      if (!s || s.id !== receipt.id || binding(s) !== receipt.binding || s.review_project_id !== receipt.projectId) throw new Error("The decision response could not be verified.");
      finishReceipt(receipt, s);
      if (workspace() === receipt.slug && sg.slug === receipt.slug) {
        merge(s); sg.verified.set(s.id, s.status_revision); sg.detailErrors.delete(s.id); appliedRefresh(s, receipt.slug);
      }
      storeLocalChange('signoffs', s.review_project_id ?? null);
    } catch (error) {
      const s = error.details && error.details.signoff;
      if (s && s.id === receipt.id && (!options.expectedBinding || binding(s) === receipt.binding) && serverSettled(receipt, s)) {
        finishReceipt(receipt, s);
        if (receipt.instant) {
          // Already gone from the screen: it stays resolved, and the note says it was someone else's decision.
          if (workspace() === receipt.slug && sg.slug === receipt.slug) { merge(s); sg.verified.set(s.id, s.status_revision); sg.detailErrors.delete(s.id); }
          if (typeof notify === 'function') notify({text: 'Already decided elsewhere.'}); else toast('Already decided elsewhere.');
        } else if (workspace() === receipt.slug && sg.slug === receipt.slug) {
          merge(s); sg.verified.delete(s.id); sg.detailErrors.set(s.id, error);
          if (active() && sg.selected === s.id) loadDetail(s.id, true);
        }
      } else if (error.code && error.code !== "invalid_response" && !(receipt.instant && ['busy', 'network_unavailable'].includes(error.code))) {
        sg.busy.delete(receipt.key);
        if (receipt.body.answers && error.code === 'validation_error' && sg.questionDrafts.has(receipt.draftKey)) {
          const draft = sg.questionDrafts.get(receipt.draftKey);
          draft.errors = error.details?.field_errors || {_form:error.message};
          if (workspace() === receipt.slug && sg.slug === receipt.slug) sg.detailErrors.delete(receipt.id);
          if (receipt.instant) decisionRefused(receipt, error, true);
          return;
        }
        if (workspace() === receipt.slug && sg.slug === receipt.slug) {
          sg.detailErrors.set(receipt.id, error); sg.verified.delete(receipt.id);
          if (isAuth(error)) sessionLost();
          if (options.expectedBinding && !isAuth(error)) void loadDetail(receipt.id, true);
        }
        if (receipt.instant) decisionRefused(receipt, error);
      } else {
        receipt.unknown = true;
        if (autoReconcile) await reconcile(receipt);
        else if (receipt.instant) decisionRefused(receipt, error);
      }
    } finally { if (receipt.body.answers) sgViews.forEach(peer => peer.render()); else render(); }
  }
  async function quickDecide(id, action) {
    const listed = sg.items.get(id);
    if (messageEdits.has(id))return;
    if (action !== "reject" || !active() || !listed || !expected(listed) || !owner() || listed.state !== "pending" || listed.input || listed.superseded_by_id || sg.error) return;
    const c = capture(), key = busyKey(c.slug, listed);
    if (sg.busy.has(key)) return;
    ownedWrites.add(key); sg.busy.set(key, { key, loading: true }); render();
    try {
      const detail = coreData(await api(path(c.slug, id))).signoff;
      if (!current(c)) return;
      if (!detail || detail.id !== id || (!options.global && detail.review_project_id !== sg.projectId)
          || detail.input || !completePreview(detail)) throw new Error("Open this signoff to review and respond.");
      merge(detail); sg.verified.set(id, detail.status_revision); sg.detailErrors.delete(id);
      if(action==='reject' && detail.rejection_requires_message) {
        sg.busy.delete(key);sg.selected=id;render();
        messageRequired();
        return;
      }
      const receipt = { key, slug: c.slug, projectId: detail.review_project_id || null, id, binding: binding(detail),
        draftKey: draftKey(detail), action, body: { proposal_revision: detail.proposal_revision, payload_hash: detail.payload_hash,
          expected_status_revision: detail.status_revision, idempotency_key: newRequestId(), feedback: null }, unknown: false };
      if (instantView()) leaveAtOnce(receipt, detail);
      sg.busy.set(key, receipt); render();
      if (receipt.instant) { void submit(receipt); options.onResolved?.(detail); }
      else await submit(receipt);
    } catch (error) {
      sg.busy.delete(key);
      if (current(c)) { sg.detailErrors.set(id, error); if (isAuth(error)) sessionLost(); toast(error.message || "Could not save the decision."); }
    } finally { render(); }
  }
  function decide(action, answer) {
    const s = sg.items.get(sg.selected);
    if (!s) return;
    if (!["approve", "reject", "respond", "retry"].includes(action)) return;
    const allowed = action === "retry" ? expertRetryable(s) : (!!s && expected(s) && s.state === "pending");
    if (!active() || !allowed || !owner() || !completePreview(s) || sg.error || sg.detailErrors.has(s.id) || sg.verified.get(s.id) !== s.status_revision || s.superseded_by_id) return;
    if (messageEdits.has(s.id))return;
    const key = busyKey(sg.slug, s);
    if (sg.busy.has(key)) return;
    const body = { proposal_revision: s.proposal_revision, payload_hash: s.payload_hash, expected_status_revision: s.status_revision, idempotency_key: newRequestId() };
    if (action === "respond") {
      // Acknowledging picks nothing; a comment, when written, goes as the notes.
      if (sgIsAcknowledge(s)) { if (draft(s).trim()) body.notes = draft(s); }
      else if (sgIsQuestionnaire(s)) {
        const comment = draft(s);
        const answersDraft = questionDraft(s);
        body.answers = sgQuestionAnswers(s, answersDraft.answers);
        // One optional comment on the whole form, from the footer line.
        if (comment.trim()) body.notes = comment;
        answersDraft.errors = sgQuestionErrors(s, body.answers);
        if (Object.keys(answersDraft.errors).length) {
          render();
          sg.mount.querySelector('.sg-question [aria-invalid="true"]')?.focus();
          return;
        }
      } else {
        if (sgIsDraftReview(s)) {
          const edit = reviewEdits.get(s.id);
          if (edit && (edit.saving || edit.receipt || edit.revision !== s.status_revision)) return;
          body.draft_values = {...(edit?.values || sgDraftValues(s))};
          const problem = sgDraftProblem(s, body.draft_values, true);
          if (problem) { html(sg.mount.querySelector('.sg-detail:not([hidden]) .sg-detailnotice'), errorHtml(problem)); return; }
        }
        body.notes = draft(s);
        const byButton = sgIsBrowserAction(s) || sgIsApproveReject(s);
        body.selected_choices = byButton ? [answer] : sg.choices.get(draftKey(s)) || [];
        if (byButton && !(s.input.choices || []).some(c => c.id === answer)) return;
        if ((s.input.selection_required && !body.selected_choices.length && !body.notes.trim()) || (s.input.notes_required && !body.notes.trim())) {
          const notice = sg.mount.querySelector('.sg-detail:not([hidden]) .sg-detailnotice');
          html(notice, errorHtml('Complete the required answer before submitting.')); return;
        }
      }
    } else if (action !== "retry") {
      body.feedback = draft(s).trim() || null;
      if(action==='reject' && rejectionNeedsMessage(s) && !body.feedback) {
        messageRequired();return;
      }
    }
    const receipt = { key, slug: sg.slug, projectId: s.review_project_id || null, id: s.id, binding: binding(s), draftKey: sgIsQuestionnaire(s) ? questionKey(s) : draftKey(s), action, body, unknown: false };
    const atOnce = action !== "retry" && instantView() && !liveBrowserMounted(s);
    if (atOnce) leaveAtOnce(receipt, s);
    ownedWrites.add(key); sg.busy.set(key, receipt);

    sgViews.forEach(peer => peer.render()); void submit(receipt);
    // The write is on its way; the chip or row goes now, and the queue opens the next Signoff.
    if (atOnce) options.onResolved?.(s);
  }
  // Ask tomorrow decides nothing: the card leaves the queue and comes back tomorrow at 9:00, still waiting, with what was typed kept.
  async function askTomorrow() {
    const s = sg.items.get(sg.selected);
    if (!s || !sgIsAsk(s) || browserAnswerState(s).disabled || !active() || s.state !== 'pending' || sgSnoozed(s)) return;
    const c = capture(), key = busyKey(c.slug, s), until = remSnoozeTime('tomorrow').toISOString();
    ownedWrites.add(key); sg.busy.set(key, { key, loading: true }); sgViews.forEach(peer => peer.render());
    let saved = false;
    try {
      coreData(await post(`/me/attention/signoffs/${encodeURIComponent(s.id)}/snooze`, { until }));
      saved = true; sgDetails.delete(s.id);
      const item = sg.items.get(s.id);
      if (item) sg.items.set(s.id, { ...item, attention: { ...item.attention, snoozed_until: until } });
    } catch (error) {
      if (isAuth(error)) sessionLost();
      toast(error.message || 'Could not put this off until tomorrow.');
    } finally { sg.busy.delete(key); sgViews.forEach(peer => peer.render()); }
    if (!saved) return;
    storeLocalChange('signoffs', s.review_project_id ?? null);
    if (typeof sgAttentionRefresh === 'function') void sgAttentionRefresh();
    options.onResolved?.(s, { snoozedUntil: until });
  }
  // The second approve button: the owner's edit first, then the approval of the edited proposal. Once the edit is saved
  // the card is the edited proposal, so an approval that then fails leaves it waiting for a decision, never half done.
  async function amendAndApprove() {
    const s = sg.items.get(sg.selected), offer = sgAmendAndApprove(s);
    if (!offer || !active() || !expected(s) || !owner() || !completePreview(s) || sg.error || sg.detailErrors.has(s.id)
        || sg.verified.get(s.id) !== s.status_revision || s.superseded_by_id || s.state !== "pending" || messageEdits.has(s.id)) return;
    const c = capture(), key = busyKey(c.slug, s), feedback = draft(s).trim() || null;
    if (sg.busy.has(key)) return;
    ownedWrites.add(key); sg.busy.set(key, { key, loading: true }); render();
    let next;
    try {
      next = coreData(await post(path(c.slug, s.id) + "/amend", { changes: offer.changes, proposal_revision: s.proposal_revision,
        payload_hash: s.payload_hash, expected_status_revision: s.status_revision, idempotency_key: newRequestId() })).signoff;
      if (!next || next.supersedes_id !== s.id || next.operation_name !== s.operation_name || next.review_project_id !== s.review_project_id
          || next.state !== "pending") throw new Error("The edited proposal could not be verified. Reload it before deciding.");
    } catch (error) {
      sg.busy.delete(key);
      if (current(c)) { if (error.details?.signoff) merge(error.details.signoff); sg.detailErrors.set(s.id, error); toast(error.message || "Could not save the choice."); }
      render(); return;
    }
    sg.busy.delete(key);
    if (options.expectedBinding?.signoff_id === s.id) options.expectedBinding = {
      signoff_id: next.id, proposal_revision: next.proposal_revision, payload_hash: next.payload_hash, actionable: next.actionable !== false };
    if (!current(c)) return;
    // Reads started before the edit cannot bring the old card back.
    sg.listRequest++; sg.detailRequest++; sg.loading = false; sg.detailLoading = null;
    sg.items.delete(s.id); sg.order = sg.order.filter(id => id !== s.id); sg.verified.delete(s.id);
    merge(next); sg.selected = next.id; sg.selections.set(sg.slug, next.id); sg.verified.set(next.id, next.status_revision);
    const nextKey = busyKey(c.slug, next);
    const receipt = { key: nextKey, slug: c.slug, projectId: next.review_project_id || null, id: next.id, binding: binding(next),
      draftKey: draftKey(next), action: "approve", body: { proposal_revision: next.proposal_revision, payload_hash: next.payload_hash,
        expected_status_revision: next.status_revision, idempotency_key: newRequestId(), feedback }, unknown: false };
    ownedWrites.add(nextKey); sg.busy.set(nextKey, receipt);
    sgViews.forEach(peer => peer.render());
    await submit(receipt);
    sgViews.forEach(peer => { if (peer !== view) peer.refresh(); });
  }
  // An approved message that waits for its send time: send it now, or cancel it before it goes out.
  async function heldCommand(action) {
    const s = sg.items.get(sg.selected);
    if (!s?.held_until || !active() || !owner()) return;
    const c = capture(), key = busyKey(c.slug, s);
    if (sg.busy.has(key)) return;
    ownedWrites.add(key); sg.busy.set(key, { key, loading: true }); render();
    try { coreData(await post(`${path(c.slug, s.id)}/${action}`, {})); }
    catch (error) { toast(error.message || 'Could not change the message.'); }
    sg.busy.delete(key);
    if (current(c) && sg.selected === s.id) await loadDetail(s.id, true);
    sgViews.forEach(peer => { if (peer !== view) peer.refresh(); });
  }
  async function executionCommand(action) {
    const s = sg.items.get(sg.selected);
    if (!options.execution || !active() || !s || !owner()) return;
    const key = `${sg.slug}:${s.id}:execution`;
    let receipt = sg.executions.get(key);
    if (receipt && action !== "check-execution") return;
    if (!receipt) {
      if (sg.error || sg.verified.get(s.id) !== s.status_revision || sg.detailErrors.has(s.id)) return;
      const body = { signoff_id: s.id, status_revision: s.status_revision, idempotency_key: newRequestId() };
      if (action === "cancel-execution") {
        const original = {slug:sg.slug, id:s.id, revision:s.status_revision, binding:binding(s), projectId:s.review_project_id, principal:owner()};
        const accepted = options.confirmExecutionCancel
          ? await options.confirmExecutionCancel()
          : window.confirm("Request cancellation? Work that has already started may still need reconciliation.");
        const currentItem = sg.items.get(original.id);
        if (!accepted || !active() || sg.slug !== original.slug || workspace() !== original.slug || sg.selected !== original.id ||
            !currentItem || binding(currentItem) !== original.binding || currentItem.review_project_id !== original.projectId ||
            currentItem.status_revision !== original.revision || sg.verified.get(original.id) !== original.revision ||
            owner() !== original.principal || !original.principal || sg.error || sg.detailErrors.has(original.id) || sg.executions.has(key)) return;
      }
      receipt = { slug: sg.slug, id: s.id, operation: action === "cancel-execution" ? "signoffs_platform_cancel" : "signoffs_platform_retry", body };
      ownedWrites.add(key); sg.executions.set(key, receipt);
    }
    if (receipt.saving) return;
    receipt.saving = true; receipt.unknown = false; render();
    try {
      coreData(await post(`/project/${encodeURIComponent(receipt.slug)}/operations/${receipt.operation}`, receipt.body));
      sg.executions.delete(key);
      if (sg.slug === receipt.slug && sg.selected === receipt.id) await loadDetail(receipt.id, true);
      sgViews.forEach(peer => peer.refresh());
    } catch (error) {
      if (error.code && error.code !== "invalid_response") {
        sg.executions.delete(key);
        if (sg.slug === receipt.slug) { sg.detailErrors.set(receipt.id, error); sg.verified.delete(receipt.id); }
      } else receipt.unknown = true;
    } finally { receipt.saving = false; render(); }
  }
  function mount() {
    const body = options.body();
    sg.generation++; sg.loading = false; sg.detailLoading = null;
    sg.mount = active() ? body : null;
    if (!sg.mount) return;
    followOpen();
    if (options.item) {
      sg.items.clear(); sg.order = []; sg.selected = null; sg.verified.clear();
      sg.detailErrors.clear(); sg.error = null; sg.loaded = false;
    }
    body.classList.add("sg-body");
    body.classList.toggle("sg-inline", !!options.inline);
    body.classList.toggle("sg-single", !!options.item);
    body.innerHTML = `<div class="sg"><div class="sg-listnotice"></div><section class="sg-urgent"><h2>Urgent / blocking · All projects</h2><div class="sg-sectionempty"></div><div class="sg-rows mkcards"></div><div class="sg-foreign"></div></section><section class="sg-waiting"><div class="sg-sectionempty"></div><div class="sg-rows mkcards"></div></section><section class="sg-toread" hidden><h2>For your attention</h2><div class="sg-sectionempty"></div><div class="sg-rows mkcards"></div></section>${options.execution ? '<section class="sg-execution"><h2>Execution and history</h2><div class="sg-sectionempty"></div><div class="sg-rows mkcards"></div></section>' : ""}<button type="button" class="sg-command sg-more" data-sg="more" hidden>Load more</button></div>`;
    body.onclick = event => {
      if (event.target.matches('.sg-draft-editor')) return;
      if(event.target.matches('.sg-message-editor'))return;
      const toggle = event.target.closest('.sg-inline-toggle');
      if (toggle) {
        const open = toggle.closest('.sg-row').classList.toggle('sg-open');
        toggle.setAttribute('aria-expanded', String(open)); toggle.textContent = open ? 'Hide details' : 'Details'; return;
      }
      const urgent = event.target.closest('[data-attention-id]');
      if (urgent) { const item=sgAttention.urgent.find(i=>i.id===urgent.dataset.attentionId); if(item) sgAttentionNavigate(item.project_slug,item.id); return; }
      const notNow = event.target.closest('[data-question-not-now]');
      if (notNow && !notNow.disabled) {
        const s = sg.items.get(notNow.closest('.sg-row').dataset.id), a = questionDraft(s).answers.find(a => a.question_id === notNow.dataset.questionNotNow);
        if (a.not_now) delete a.not_now;
        else { a.not_now = true; a.selected_choices = []; a.notes = ''; }
        questionChanged(s); notNow.focus(); return;
      }
      const questionChoice = event.target.closest('[data-question-choice], [data-question-clear]');
      if (questionChoice && !questionChoice.disabled) {
        const s = sg.items.get(questionChoice.closest('.sg-row').dataset.id), group = questionChoice.closest('.sg-question');
        const q = s.input.questions.find(q => q.id === group.dataset.questionId), a = questionDraft(s).answers.find(a => a.question_id === q.id);
        const id = questionChoice.dataset.questionChoice;
        a.selected_choices = !id ? [] : q.selection_mode === 'single' ? (a.selected_choices.includes(id) ? [] : [id]) : a.selected_choices.includes(id) ? a.selected_choices.filter(x => x !== id) : [...a.selected_choices,id].sort();
        questionChanged(s);
        ([...group.querySelectorAll('[data-question-choice]')].find(el => el.dataset.questionChoice === id) || group.querySelector('button'))?.focus();
        return;
      }
      const choice = event.target.closest('[data-choice]');
      if (choice && !choice.disabled) {
        const s = sg.items.get(sg.selected), key = draftKey(s), id = choice.dataset.choice;
        const selected = sg.choices.get(key) || [];
        sg.choices.set(key, s.input.selection_mode === 'single' ? (selected.includes(id) ? [] : [id]) : selected.includes(id) ? selected.filter(x => x !== id) : [...selected,id]);
        render();
        [...body.querySelectorAll('[data-choice]')].find(x => x.dataset.choice === id)?.focus();
        return;
      }
      const command = event.target.closest("[data-sg]");
      if (command && !command.disabled) {
        const commandRow = command.closest(".sg-row");
        const action = command.dataset.sg;
        if (action === 'edit-message') {
          const s = sg.items.get(commandRow?.dataset.id);
          if (s && canEditMessage(s)) commandRow.querySelector('textarea.sg-message-editor[data-editable="true"]')?.focus({preventScroll:true});
          return;
        }
        if (['save-draft', 'discard-draft', 'rebase-draft'].includes(action)) {
          const s = sg.items.get(commandRow?.dataset.id), edit = s && reviewEdits.get(s.id);
          if (!s) return;
          if (action === 'save-draft') void saveReviewDraft(s);
          else if (edit && !edit.saving && !edit.receipt) {
            if (action === 'discard-draft') reviewEdits.delete(s.id);
            else if (s.state === 'pending' && sg.verified.get(s.id) === s.status_revision) { edit.revision = s.status_revision; edit.error = ''; }
            render();
          }
          return;
        }
        if(action==='save-message' || action==='cancel-message') {
          const s=sg.items.get(commandRow?.dataset.id),edit=s && messageEdits.get(s.id);
          if(!edit)return;
          if(action==='save-message')void saveMessage(s);
          else if(!edit.saving && !edit.receipt){messageEdits.delete(s.id);commandRow.querySelector('.sg-preview')._sgHtml=null;render();void refresh();}
          return;
        }
        // A closed card never approves: Review opens the prepared detail, and Approve lives only there.
        if (commandRow && action === "review") { const id = commandRow.dataset.id; if (sg.selected === id) loadDetail(id, true); else select(id); return; }
        if (commandRow && commandRow.dataset.id !== sg.selected && action === "reject") {
          quickDecide(commandRow.dataset.id, action); return;
        }
        if (commandRow && commandRow.dataset.id !== sg.selected) {
          sg.selected = commandRow.dataset.id;
          sg.selections.set(sg.slug, sg.selected);
        }
        if (action === "list") refresh();
        else if (action === "more") refresh(true);
        else if (action === "detail") loadDetail(sg.selected, true);
        else if (action === "reconcile") { const s = sg.items.get(sg.selected); const receipt = s && sg.busy.get(busyKey(sg.slug, s)); if (receipt) reconcile(receipt); }
        else if (["cancel-execution", "retry-execution", "check-execution"].includes(action)) executionCommand(action);
        else if (action === "amend-approve") void amendAndApprove();
        else if (action === "ask-tomorrow") void askTomorrow();
        else if (["send-now", "cancel-send"].includes(action)) void heldCommand(action);
        else decide(action, command.dataset.answer);
        return;
      }
      const row = event.target.closest(".sg-row"); if (row) select(row.dataset.id);
    };
    body.onkeydown = event => {
      const submitKey = event.ctrlKey && !event.metaKey || event.metaKey && !event.ctrlKey && event.target.matches('.sg-question-notes');
      if (event.key === 'Enter' && submitKey && !event.shiftKey && !event.altKey && !event.isComposing && event.target.matches('.sg-feedback')) {
        event.preventDefault(); event.stopPropagation();
        // A decision with a note has Reject highlighted, and the shortcut presses that one.
        const detail = event.target.closest('.sg-detail'), main = detail?.querySelector('.sg-reject.sg-primary-action') || detail?.querySelector('.sg-approve:not(:disabled)');
        if (!event.repeat && main && !main.disabled) main.click();
        return;
      }
      const choice = event.target.closest('[role="radio"]');
      if (choice && ['ArrowDown','ArrowRight','ArrowUp','ArrowLeft'].includes(event.key)) {
        event.preventDefault();
        const choices = [...choice.parentElement.querySelectorAll('[role="radio"]:not(:disabled)')];
        const delta = ['ArrowDown','ArrowRight'].includes(event.key) ? 1 : -1;
        choices[(choices.indexOf(choice)+delta+choices.length)%choices.length]?.click();
      }
    };
    // Typing a decision message moves the highlight, and the shortcut, from Approve to Reject.
    body.oninput = event => {
      if (event.target.matches('.sg-question-notes')) {
        const s = sg.items.get(event.target.closest('.sg-row').dataset.id);
        if (!s || event.target.readOnly) return;
        questionDraft(s).answers.find(a => a.question_id === event.target.dataset.questionNotes).notes = event.target.value;
        questionChanged(s); return;
      }
      if (event.target.matches('.sg-draft-editor')) {
        const s = sg.items.get(event.target.closest('.sg-row').dataset.id);
        if (!s || event.target.readOnly) return;
        let edit = reviewEdits.get(s.id);
        if (!edit) { edit = {values: {...sgDraftValues(s)}, revision: s.status_revision, saving: false, receipt: null, error: ''}; reviewEdits.set(s.id, edit); }
        edit.values[event.target.dataset.sgDraftField] = event.target.value; edit.error = ''; render(); return;
      }
      if(event.target.matches('.sg-message-editor')) {
        const edit=messageEdits.get(event.target.closest('.sg-row').dataset.id);
        if(edit && !edit.saving && !edit.receipt){edit.values[event.target.dataset.sgEditField]=event.target.value;edit.error='';fitMessage(event.target);}
        return;
      }
      if (event.target.matches(".sg-feedback")) { const s = sg.items.get(sg.selected); if (s) { saveDraft(draftKey(s), event.target.value); if (s.input && (options.inline || sgIsDraftReview(s) || sgIsAsk(s) || sgIsBrowserAction(s) || sgIsAcknowledge(s) || sgIsQuestionnaire(s))) fitFeedback(event.target); render(); } } };
    render(); refresh();
  }
  function projectChanged() {
    if (sg.slug === workspace()) return;
    sg.slug = workspace(); sg.projectId = null; sg.generation++;
    sg.items.clear(); sg.order = []; sg.selected = null; sg.reveal=null;
    sg.verified.clear(); sg.detailErrors.clear(); sg.detailRequest++;
    sg.counts = null; sg.nextCursor = null; sg.error = null; sg.loaded = false; sg.loading = false;
    mount();
  };
  const view = {
    open(id) { sg.reveal=id; sg.selected=id; sg.selections.set(workspace(),id); if (active()) { refresh(); loadDetail(id,true); } },
    projectChanged,
    render,
    // A decision that left at once is no unsaved edit and no write the card must wait for: its receipt carries on without the card.
    hasUnsaved: () => messageEdits.size > 0 || [...reviewEdits.values()].some(edit => !edit.instant),
    hasPendingWrite: () => {
      const held = key => { const receipt = sg.busy.get(key); return !!receipt && !receipt.instant; };
      if ([...messageEdits.values()].some(edit => edit.saving || edit.receipt)) return true;
      if ([...reviewEdits.values()].some(edit => edit.saving || edit.receipt)) return true;
      if ([...ownedWrites].some(key => held(key) || sg.executions.has(key))) return true;
      const ids = [...new Set([...(sg.selected ? [sg.selected] : []), ...(options.item?.()?.id ? [options.item().id] : [])])];
      return ids.some(id => (sg.items.has(id) && held(busyKey(sg.slug, sg.items.get(id)))) ||
        sg.executions.has(`${sg.slug}:${id}:execution`));
    },
    async save() {
      if (reviewEdits.size) {
        const s = sg.items.get(sg.selected);
        if (!s || !reviewEdits.has(s.id)) return false;
        await saveReviewDraft(s); return !reviewEdits.has(s.id);
      }
      if (!messageEdits.size) return true;
      const s = sg.items.get(sg.selected);
      if (!s || !messageEdits.has(s.id)) return false;
      await saveMessage(s);
      return !messageEdits.has(s.id);
    },
    paint() { if (sg.slug !== workspace()) projectChanged(); else mount(); },
    refresh: () => refresh(),
    // A decision made in another view of the same Signoff: this view's copy takes the returned Signoff instead of reading again.
    adopt(s) {
      if (!sg.items.has(s.id)) return;
      if (merge(s)) { sg.verified.set(s.id, s.status_revision); sg.detailErrors.delete(s.id); }
      render();
    },
    syncDraft(key, value) {
      const selected = sg.items.get(sg.selected);
      const row = sg.mount && [...sg.mount.querySelectorAll(".sg-row")].find(row => row.dataset.id === sg.selected);
      const textarea = row && row.querySelector(".sg-feedbackwrap .sg-feedback");
      if (selected && draftKey(selected) === key && textarea && textarea.value !== value) { textarea.value = value; if (selected.input && (options.inline || sgIsDraftReview(selected) || sgIsAsk(selected) || sgIsBrowserAction(selected))) fitFeedback(textarea); }
    },
    suspend() { stopFollowing?.();stopFollowing=null;readObserver?.disconnect();readTarget=null;readVisible=false;sg.generation++; sg.mount = null; sg.loading = false; sg.detailLoading = null; },
    dispose() { this.suspend();window.removeEventListener('focus',markSelectedRead);document.removeEventListener('visibilitychange',markSelectedRead);window.removeEventListener('resize',resizeMessages); widthObserver?.disconnect(); document.fonts?.removeEventListener?.('loadingdone', refitAll); sgViews.delete(view); document.removeEventListener('click', outsideClick); },
    livePaint(slug, live) {
      if (slug !== workspace() || slug !== sg.slug || active() || !live || !Number.isInteger(live.signoffs_pending)) return;
      sg.counts = { ...(sg.counts || {}), pending: live.signoffs_pending };
    },
  };
  const outsideClick = event => {
    if (options.item || !active() || !sg.selected || !sg.mount) return;
    if (event.composedPath().some(node => node.dataset?.action === 'open' || node.dataset?.attentionId)) return;
    const row = event.composedPath().find(node => node.classList?.contains('sg-row'));
    if (row && sg.mount.contains(row)) return;
    sg.selected=null; sg.selections.delete(sg.slug); sg.detailRequest++; render();
  };
  document.addEventListener('click', outsideClick);
  sgViews.add(view);
  return view;
}
const sgDrawer = sgCreateView({
  waitingOnly: true,
  active: () => state.scope !== "global" && typeof tView !== "undefined" && tView === "signoffs" && tPanelOpen(),
  body: () => $("#tbody"),
});
window.sgProjectChanged = () => sgDrawer.projectChanged();
const sgGlobal = sgCreateView({
  waitingOnly: true,
  global: true,
  workspace: () => state.scope === "global" ? "scope:global" : null,
  active: () => state.scope === "global" && typeof tView !== "undefined" && tView === "signoffs" && tPanelOpen(),
  body: () => $("#tbody"),
  prefix: "global-",
});
window.tPaintSignoffs = () => {
  const global = state.scope === "global";
  (global ? sgDrawer : sgGlobal).suspend();
  (global ? sgGlobal : sgDrawer).paint();
};
// A Signoff in Chat or a record thread is one row: its kind's icon, its title, its state and age, and a chevron. The row
// is a button that opens the Signoff in Focus, where all reading, editing, notes and answering happen; it carries no
// content, editor or decision of its own. Showing it is never an owner read (only opening it in Focus is), and a nearby
// row rereads its Signoff so its state follows decisions made elsewhere. A reference whose project cannot be resolved
// mounts nothing, so no broader route is ever tried.
function sgChatRowIcon(s) {
  // The same icon the Signoff wears in Focus's chip row.
  if (typeof attentionQueue !== 'undefined' && typeof attentionQueue.signoffIcon === 'function') return attentionQueue.signoffIcon(s);
  return typeof T_VIEW_ICON === 'object' ? T_VIEW_ICON.signoffs || '' : '';
}
function sgChatMount(ref, host, options = {}) {
  const slug = ref.project_slug || (ref.project_id ? (state.projects || []).find(b => b.id === ref.project_id || b.project_id === ref.project_id)?.slug : null);
  if (ref.project_id && !slug) return null;
  const base = `${ref.project_id ? '/project/' + encodeURIComponent(slug) : '/root'}/signoffs`;
  let signoff = null, error = null, request = 0, nearby = false, disposed = false, observer = null, sessionRead = false;
  const active = () => !disposed && nearby && host.isConnected && (options.active ? options.active() : true);
  const owner = () => state.session?.principal_kind === 'human' && state.session.is_owner === true;
  const row = document.createElement('button');
  row.type = 'button'; row.className = 'sg-chat-row';
  row.innerHTML = '<span class="sg-chat-row-icon" aria-hidden="true"></span><span class="sg-chat-row-title"></span><span class="sg-chat-row-state"><span class="sg-chat-row-word"></span><time class="sg-updated"></time></span><span class="sg-chat-row-chevron" aria-hidden="true">›</span>';
  const [icon, title, word, time] = ['icon', 'title', 'word'].map(name => row.querySelector('.sg-chat-row-' + name)).concat(row.querySelector('time'));
  const failure = document.createElement('div');
  failure.className = 'sg-error'; failure.setAttribute('role', 'alert'); failure.hidden = true;
  failure.innerHTML = '<span></span><button type="button" class="sg-command">Retry</button>';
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
    // Waiting on the owner: pending and the owner's to decide. Everything else is a quieter, decided row.
    row.classList.toggle('sg-chat-row-waiting', !!s && s.state === 'pending' && s.actionable !== false && !s.superseded_by_id && owner());
    const name = s ? s.title || s.preview?.title || s.operation_name || 'Signoff' : 'Loading Signoff…';
    const status = s ? s.state === 'pending' ? 'Waiting' : sgItemStatus(s, SG_STATE_LABELS) || s.state : '';
    const glyph = s ? sgChatRowIcon(s) : '';
    if (icon._html !== glyph) { icon.innerHTML = glyph; icon._html = glyph; }
    title.textContent = name; word.textContent = status;
    const changed = s ? sgChangedAt(s) : null;
    time.dateTime = changed || '';
    time.title = changed && typeof sjDateTime === 'function' ? 'Last changed: ' + sjDateTime(new Date(changed)) : '';
    tick();
    row.setAttribute('aria-label', s ? `Signoff: ${name}, ${status}` : 'Loading Signoff');
  }
  async function refresh() {
    if (!active()) return;
    const mine = ++request;
    try {
      const needSession = !(sessionRead || owner());
      const [s, session] = await Promise.all([sgReadSignoff(base, ref.id), needSession ? loadSession() : null]);
      if (disposed || mine !== request) return;
      if (needSession && !session) throw failureError('network_unavailable');
      if (session) sessionRead = true;
      if (!s || s.review_project_id !== (ref.project_id || null)) throw new Error('The proposal did not match this workspace.');
      signoff = s; error = null;
    } catch (e) {
      if (disposed || mine !== request) return;
      error = e;
      // In a record thread a denied read leaves no private content behind.
      if (options.dropOnDenied && SG_DENIED_CODES.includes(e?.code)) { signoff = null; options.onUnavailable?.(e); }
    }
    paint();
  }
  // Only nearby rows reread their Signoff: scrolling back to one refreshes it, and old history does not poll forever.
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
    adopt(s) { if (disposed || s.id !== ref.id || (s.review_project_id ?? null) !== (ref.project_id || null)) return; signoff = s; error = null; paint(); },
    hasUnsaved: () => false, hasPendingWrite: () => false,
    syncDraft() {}, livePaint() {},
    dispose() { disposed = true; observer?.disconnect(); clearInterval(ageTimer); sgViews.delete(view); },
  };
  sgViews.add(view);
  paint();
  return view;
}
window.sgRefresh = () => Promise.all([...sgViews].map(view => view.refresh()));
window.sgLivePaint = (slug, live) => sgViews.forEach(view => view.livePaint(slug, live));

window.sgOpenItem = id => (state.scope === 'global' ? sgGlobal : sgDrawer).open(id);

window.sgAttentionViewsPaint = () => sgViews.forEach(view => view.render());
