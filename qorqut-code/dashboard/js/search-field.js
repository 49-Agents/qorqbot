const SEARCH_FIELD_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>';
// The HTML of the one search bar; `label` names the input and defaults to the placeholder. Styled by css/search-field.css.
function searchField({placeholder = '', label = '', value = '', attrs = {}, className = ''} = {}) {
  const entities = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'};
  const escape = text => String(text).replace(/[&<>"]/g, mark => entities[mark]);
  const attr = (name, text) => text ? ` ${name}="${escape(text)}"` : '';
  let extra = '';
  for (const [name, set] of Object.entries(attrs)) extra += set === true || set === '' ? ` ${name}` : ` ${name}="${escape(set)}"`;
  const classes = className ? ` ${escape(className)}` : '';
  return `<label class="search-field${classes}">${SEARCH_FIELD_ICON}<input type="search"${attr('placeholder', placeholder)}${attr('aria-label', label || placeholder)}${attr('value', value)} autocomplete="off" spellcheck="false"${extra}></label>`;
}
