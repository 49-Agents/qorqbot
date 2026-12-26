(()=>{
// The chat's name, else its phone number; '' when neither is known.
function waKnownRecipient(f) {
  const id = f && f.get('chat_id'), name = f && f.get('chat_name');
  if (typeof id !== 'string') return '';
  const named = typeof name === 'string' && name.trim() && name.trim() !== id && !/^(unknown|unnamed|none|null|n\/a|\(not available\))$/i.test(name.trim());
  const phone = /^(\d{7,15})@(?:s\.whatsapp\.net|c\.us)$/.exec(id);
  return named ? name.trim() : phone ? '+' + phone[1] : '';
}
function sgWhatsApp(preview) {
  const f = sgFrozenFields(preview, 'whatsapp_account');
  if (!f || !sgNonblank(f.get('chat_id')) || !sgNonblank(f.get('text'))) return sgUnavailable('WhatsApp message');
  const id = f.get('chat_id');
  const recipient = waKnownRecipient(f) || (id.endsWith('@g.us') ? 'Unnamed WhatsApp group' : 'Unnamed WhatsApp contact');
  return { ok: true, hiddenResources: ['whatsapp_account','jobs'], html: `<section class="sg-content sg-whatsapp" aria-label="Proposed WhatsApp message">`
    + sgField('To', `<strong class="sg-recipient-name">${esc(recipient)}</strong>`)
    + sgField('Chat ID', `<code>${esc(id)}</code>`)
    + sgTextBlock(f.get('text'), 'WhatsApp message text').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="text"') + `</section>` };
}
// A file the owner may approve: the same recipient logic, then the file itself and the caption (the one editable field).
const WA_FILE_KINDS = {image: 'Image', video: 'Video', audio: 'Audio', voice: 'Voice note', document: 'Document'};
function waFileSize(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return '';
  return value >= 1048576 ? (value / 1048576).toFixed(1) + ' MB' : Math.max(1, Math.round(value / 1024)) + ' KB';
}
function sgWhatsAppFile(preview) {
  const f = sgFrozenFields(preview, 'whatsapp_account');
  if (!f || !sgNonblank(f.get('chat_id')) || !sgNonblank(f.get('file_name')) || !sgNonblank(f.get('file_kind'))) return sgUnavailable('WhatsApp file');
  const id = f.get('chat_id');
  const recipient = waKnownRecipient(f) || (id.endsWith('@g.us') ? 'Unnamed WhatsApp group' : 'Unnamed WhatsApp contact');
  const kind = WA_FILE_KINDS[f.get('file_kind')] || 'File';
  const thumbnail = f.get('thumbnail'), fileSha = f.get('file_sha256'), size = waFileSize(f.get('file_size'));
  const caption = typeof f.get('caption') === 'string' ? f.get('caption') : '';
  const lead = typeof thumbnail === 'string' && thumbnail.startsWith('data:image/jpeg;base64,')
    ? `<img class="sg-file-thumbnail" alt="" src="${esc(thumbnail)}">` : `<span class="sg-file-kind-label">${esc(kind)}</span>`;
  return { ok: true, hiddenResources: ['whatsapp_account','jobs'], html: `<section class="sg-content sg-whatsapp" aria-label="Proposed WhatsApp file">`
    + sgField('To', `<strong class="sg-recipient-name">${esc(recipient)}</strong>`)
    + sgField('Chat ID', `<code>${esc(id)}</code>`)
    + `<div class="sg-file">${lead}<div class="sg-file-meta"><div class="sg-file-name">${esc(f.get('file_name'))}</div>`
    + `<div class="sg-file-kind">${esc(kind)}${size ? ' &middot; ' + esc(size) : ''}</div>`
    + `<div class="sg-file-sha">SHA-256 ${esc(typeof fileSha === 'string' ? fileSha.slice(0, 12) : '')}</div></div></div>`
    + sgTextBlock(caption, 'WhatsApp caption').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="caption"') + `</section>` };
}
registerSignoffRenderer('whatsapp_send_file', {
  message: true,
  preview: sgWhatsAppFile,
  recipient: preview => waKnownRecipient(sgFrozenFields(preview, 'whatsapp_account')),
  values(s) {
    const f = sgFrozenFields(s.preview, 'whatsapp_account');
    return f && typeof f.get('caption') === 'string' ? {caption: f.get('caption')} : null;
  },
  fieldError(key, value) {
    if (key !== 'caption' || typeof value !== 'string') return 'This field cannot be edited.';
    if (value.includes('\0')) return 'A caption cannot contain null characters.';
    if (value.length > 1024) return 'Enter a caption of at most 1,024 characters.';
    return '';
  }
});

registerSignoffRenderer('whatsapp_send', {
  message: true,
  preview: sgWhatsApp,
  recipient: preview => waKnownRecipient(sgFrozenFields(preview, 'whatsapp_account')),
  values(s) {
    const text=sgFrozenFields(s.preview,'whatsapp_account')?.get('text');
    return typeof text==='string'?{text}:null;
  },
  fieldError(key,value) {
    if(key!=='text' || typeof value!=='string')return 'This field cannot be edited.';
    if(value.includes('\0'))return 'Message text cannot contain null characters.';
    if(!value.trim() || new TextEncoder().encode(value).length>16384)return 'Enter text of at most 16,384 UTF-8 bytes.';
    return '';
  }
});

// The owner's own panel on the WhatsApp card in Settings (js/extension-cards.js `registerConnectionPanel`): the chats no
// agent may see at all, and the chats an agent may only send to after the owner's approval. The owner's dashboard is the
// only page that loads this file, and `/root/extensions/whatsapp/privacy` answers only the owner. A chat's mode is one
// of visible (no rule), send_only or hidden; a hidden chat also disappears from every agent's list.
const WA_PRIVACY = '/root/extensions/whatsapp/privacy';
const WA_MODES = new Map([['visible', 'Visible'], ['send_only', 'Send-only'], ['hidden', 'Hidden']]);
const WA_PRIVACY_SAID = 'Hidden chats are invisible to every agent and their stored messages and downloads are deleted; '
  + 'send-only chats can be messaged after your approval but never read.';
const WA_HIDE_ASK = 'Hide this chat? Its stored messages and downloads are deleted, and no agent can see or read it after '
  + 'that. This cannot be undone.';
const WA_OFF = 'WhatsApp is not running, so its chats cannot be listed. The chats you hid or made send-only are kept.';
const WA_NO_RULES = 'No chat is hidden or send-only yet.';
const WA_NO_CHATS = 'No chats found.';
const WA_SEARCH_EVERY = 250;
const WA_LIST_FAILED = 'The chats could not be loaded.';
const WA_SET_FAILED = 'That chat could not be changed.';
// The mode a row shows: the route sends only the three, and anything else counts as visible.
const waMode = value => WA_MODES.has(value) ? value : 'visible';
// The name of a chat or a rule, else its id (a rule keeps the name the chat had when it was hidden).
const waName = (entry, esc) => esc((typeof entry.name === 'string' ? entry.name.trim() : '') || entry.chat_id || entry.id || '');
// One choice per row: the three modes with the one in effect marked, all posted for that chat.
function waModeChoices(id, mode, esc) {
  const buttons = [...WA_MODES].map(([value, label]) => `<button type="button" class="wa-mode" data-wa-mode="${value}"`
    + ` data-wa-chat="${esc(id)}" aria-pressed="${value === mode}">${esc(label)}</button>`).join('');
  return `<span class="wa-modes" role="group" aria-label="Who can see this chat">${buttons}</span>`;
}
// One row of either list; `row` is the attribute that names the row the route can find it by.
function waRow(entry, id, row, esc) {
  return `<li class="wa-row" ${row}="${esc(id)}"><span class="wa-name">${waName(entry, esc)}</span>`
    + `${waModeChoices(id, waMode(entry.mode), esc)}</li>`;
}
// What the panel shows: the rules (always, so they can be undone while WhatsApp is off) and one page of chats.
function waPrivacyBody(state, esc) {
  const rules = (Array.isArray(state.rules) ? state.rules : []).filter(rule => rule && typeof rule.chat_id === 'string' && rule.chat_id);
  const chats = (Array.isArray(state.chats) ? state.chats : []).filter(chat => chat && typeof chat.id === 'string' && chat.id);
  const rulesHtml = '<h4 class="wa-head">Hidden and send-only</h4>' + (rules.length
    ? `<ul class="wa-list">${rules.map(rule => waRow(rule, rule.chat_id, 'data-wa-rule', esc)).join('')}</ul>`
    : `<p class="wa-said" data-wa-no-rules>${esc(WA_NO_RULES)}</p>`);
  if (!state.connected) return rulesHtml;
  const chatsHtml = '<h4 class="wa-head">Chats</h4>' + (chats.length
    ? `<ul class="wa-list">${chats.map(chat => waRow(chat, chat.id, 'data-wa-chat-row', esc)).join('')}</ul>`
    : `<p class="wa-said" data-wa-no-chats>${esc(WA_NO_CHATS)}</p>`);
  const more = state.next ? `<div class="wa-actions"><button type="button" class="quiet" data-wa-more>More</button></div>` : '';
  return rulesHtml + chatsHtml + more;
}
// Mounted by js/connectors.js inside the card of a ready WhatsApp, with the dashboard's `post`, `coreData` and `esc`
// (the route answers the dashboard envelope `{status, data}`, so `coreData` unwraps it and throws on a refusal).
// iMessage's card shows the same panel over its own route and in its own words (`page`; its assets/imessage.js).
const WA_PAGE = {route: WA_PRIVACY, said: WA_PRIVACY_SAID, hideAsk: WA_HIDE_ASK, off: WA_OFF};
function waPrivacyMount(container, helpers, page = WA_PAGE) {
  const post = helpers && helpers.post, coreData = helpers && helpers.coreData, esc = helpers && helpers.esc;
  if (!container || typeof post !== 'function' || typeof coreData !== 'function' || typeof esc !== 'function') return;
  // The query last sent, the cursor of the last page, and the answer being shown.
  const state = {query: '', next: '', connected: false, rules: [], chats: []};
  let busy = false, searchTimer = 0, seen = false;
  container.innerHTML = `<section class="wa-privacy" aria-label="Chat privacy">
    <p class="wa-said">${esc(page.said)}</p>
    <p class="wa-said wa-off" data-wa-off hidden>${esc(page.off)}</p>
    <p class="cx-note" data-wa-error role="alert" hidden></p>
    <div class="wa-search" data-wa-search hidden><input type="search" data-wa-query placeholder="Search chats"
      aria-label="Search chats" spellcheck="false" autocomplete="off"></div>
    <div class="wa-body" data-wa-body><p class="wa-said">Loading…</p></div>
  </section>`;
  const body = container.querySelector('[data-wa-body]'), search = container.querySelector('[data-wa-search]');
  const query = container.querySelector('[data-wa-query]'), off = container.querySelector('[data-wa-off]');
  const error = container.querySelector('[data-wa-error]');
  const say = text => { error.textContent = text || ''; error.hidden = !text; };
  function paint() {
    off.hidden = state.connected;
    search.hidden = !state.connected;
    body.innerHTML = waPrivacyBody(state, esc);
  }
  // One request at a time: its buttons wait for its answer, which shows as the panel's message when it is refused.
  function waiting(on) {
    busy = on;
    for (const button of container.querySelectorAll('[data-wa-mode], [data-wa-more]')) button.disabled = on;
  }
  async function ask(request, append, failed) {
    if (busy) return false;
    waiting(true);
    try {
      const answer = coreData(await post(page.route, request));
      state.connected = answer?.connected !== false;
      state.rules = Array.isArray(answer?.rules) ? answer.rules : [];
      state.chats = (append ? state.chats : []).concat(Array.isArray(answer?.chats) ? answer.chats : []);
      state.next = typeof answer?.next_after === 'string' ? answer.next_after : '';
      seen = true;
      say(''); paint();
      return true;
    } catch (failure) {
      // Nothing has arrived yet: the panel shows the refusal alone, not a request that is still on its way.
      if (!seen) body.innerHTML = '';
      say(failure?.message || failed);
      return false;
    } finally { waiting(false); }
  }
  const list = (after, append) => ask({action: 'list', query: state.query, after_chat: after}, append, WA_LIST_FAILED);
  // A change answers with the list for an empty query, so the search box is cleared with it.
  async function setMode(chatId, mode) {
    state.query = ''; query.value = '';
    await ask({action: 'set', chat_id: chatId, mode}, false, WA_SET_FAILED);
  }
  container.addEventListener('input', event => {
    if (!event.target.closest('[data-wa-query]')) return;
    clearTimeout(searchTimer);
    // Typing waits: only the query that is still there after a pause is sent.
    searchTimer = setTimeout(() => {
      state.query = typeof query.value === 'string' ? query.value.trim() : '';
      state.chats = []; state.next = '';
      void list('', false);
    }, WA_SEARCH_EVERY);
  });
  container.addEventListener('click', event => {
    if (event.target.closest('[data-wa-more]')) { void list(state.next, true); return; }
    const choice = event.target.closest('[data-wa-mode]');
    if (!choice) return;
    const chatId = choice.dataset.waChat, mode = choice.dataset.waMode;
    if (typeof chatId !== 'string' || !chatId || !WA_MODES.has(mode)) return;
    // Hiding deletes the chat's stored messages and downloads: the owner is asked first, and may say no.
    if (mode === 'hidden' && (typeof window.confirm !== 'function' || !window.confirm(page.hideAsk))) return;
    void setMode(chatId, mode);
  });
  void list('', false);
}

// The card of a ready WhatsApp offers one more button, "Chat privacy", which opens this panel inside the card.
if (typeof registerConnectionPanel === 'function') {
  registerConnectionPanel('whatsapp', {label: 'Chat privacy', mount: waPrivacyMount});
  window.chatPrivacyMount = waPrivacyMount;
}

})();
