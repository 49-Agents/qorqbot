(()=>{
// The conversation's name (# for channels); '' when it has none.
function slKnownRecipient(f) {
  const id = f && f.get('conversation_id'), name = f && f.get('conversation_name');
  if (typeof id !== 'string' || typeof name !== 'string' || !name.trim() || name.trim() === id) return '';
  return id.startsWith('C') ? '#' + name.trim().replace(/^#/, '') : name.trim();
}
function sgSlack(preview) {
  const f = sgFrozenFields(preview, 'slack_account');
  if (!f || !sgNonblank(f.get('conversation_id')) || !sgNonblank(f.get('text'))) return sgUnavailable('Slack message');
  const id = f.get('conversation_id'), workspace = f.get('workspace'), thread = f.get('thread_ts');
  const recipient = slKnownRecipient(f) || (id.startsWith('D') ? 'Unnamed Slack direct message' : 'Unnamed Slack conversation');
  return { ok: true, hiddenResources: ['slack_account','jobs'], html: `<section class="sg-content sg-slack" aria-label="Proposed Slack message">`
    + sgField('To', `<strong class="sg-recipient-name">${esc(recipient)}</strong>`)
    + (sgNonblank(workspace) ? sgField('In', `<span class="sg-val-text">${esc(workspace.trim())}</span>`) : '')
    + (sgNonblank(thread) ? sgField('Thread', '<span class="sg-val-text">Reply in thread</span>') : '')
    + sgTextBlock(f.get('text'), 'Slack message text').replace('class="sg-text"', 'class="sg-text" data-sg-edit-field="text"') + `</section>` };
}
registerSignoffRenderer('slack_send', {
  message: true,
  preview: sgSlack,
  recipient: preview => slKnownRecipient(sgFrozenFields(preview, 'slack_account')),
  values(s) {
    const text=sgFrozenFields(s.preview,'slack_account')?.get('text');
    return typeof text==='string'?{text}:null;
  },
  fieldError(key,value) {
    if(key!=='text' || typeof value!=='string')return 'This field cannot be edited.';
    if(value.includes('\0'))return 'Message text cannot contain null characters.';
    if(!value.trim() || [...value].length>4000)return 'Enter text of at most 4,000 characters.';
    return '';
  }
});

})();
