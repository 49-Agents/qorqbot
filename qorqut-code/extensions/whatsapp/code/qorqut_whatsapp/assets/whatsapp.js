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

})();
