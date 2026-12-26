(()=>{
function sgIMessage(preview) {
  const f = sgFrozenFields(preview, 'imessage_account');
  if (!f || !sgNonblank(f.get('chat_id')) || !sgNonblank(f.get('text'))) return sgUnavailable('iMessage');
  const id = f.get('chat_id'), recipient = imRecipient(preview) || id;
  return { ok: true, hiddenResources: ['imessage_account','jobs'], html: `<section class="sg-content sg-imessage" aria-label="Proposed iMessage">`
    + sgField('To', `<strong class="sg-recipient-name">${esc(recipient)}</strong>`)
    + (recipient === id ? '' : sgField('Chat ID', `<code>${esc(id)}</code>`))
    + sgTextBlock(f.get('text'), 'iMessage text').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="text"') + `</section>` };
}
// The group's name, or the phone number or email address of a person.
function imRecipient(preview) {
  const name = sgFrozenFields(preview, 'imessage_account')?.get('chat_name');
  return typeof name === 'string' ? name.trim() : '';
}
registerSignoffRenderer('imessage_send', {
  message: true,
  preview: sgIMessage,
  recipient: imRecipient,
  fieldLabels: {text: 'iMessage text'},
  values(s) {
    const text = sgFrozenFields(s.preview, 'imessage_account')?.get('text');
    return typeof text === 'string' ? {text} : null;
  },
  fieldError(key, value) {
    if (key !== 'text' || typeof value !== 'string') return 'This field cannot be edited.';
    if (value.includes('\0')) return 'Message text cannot contain null characters.';
    if (!value.trim() || new TextEncoder().encode(value).length > 16384) return 'Enter text of at most 16,384 UTF-8 bytes.';
    return '';
  }
});

// The same "Chat privacy" panel as WhatsApp's (its whatsapp.js, which every page with this file also loads).
const IM_PRIVACY = {
  route: '/root/extensions/imessage/privacy',
  said: 'Hidden chats are invisible to every agent; send-only chats can be messaged after your approval but never read. '
    + 'A person you write to by number and by email has one chat for each. Nothing changes in Messages.',
  hideAsk: 'Hide this chat? No agent can see or read it after that, and files already opened from it are deleted.',
  off: 'Messages cannot be read right now, so its chats cannot be listed. The chats you hid or made send-only are kept.',
};
if (typeof registerConnectionPanel === 'function')
  registerConnectionPanel('imessage', {label: 'Chat privacy',
    mount: (container, helpers) => window.chatPrivacyMount(container, helpers, IM_PRIVACY)});
})();
