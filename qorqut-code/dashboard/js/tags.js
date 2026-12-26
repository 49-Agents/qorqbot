// Plain labels from one installation-wide catalog (`tags_list`): applying a new label is what creates it.
const TAG_MAX_LENGTH = 64, TAG_MAX_COUNT = 100;
const tagValid = label => !!label.length && label.length <= TAG_MAX_LENGTH && !/\p{C}/u.test(label);
const tagKey = label => label.normalize('NFKC').toLocaleLowerCase();
function tagNormalize(labels) {
  const unique = new Map();
  for (const raw of labels || []) {
    const label = String(raw).trim().replace(/\s+/g, ' ');
    if (tagValid(label) && !unique.has(tagKey(label))) unique.set(tagKey(label), label);
  }
  return [...unique.values()].slice(0, TAG_MAX_COUNT);
}
// Chips plus a typeahead. `onChange(labels)` follows each add or remove; writing them is the caller's job.
function tagPickerMount(host, {project = null, labels = [], onChange = null, disabled = false, label = 'Tags'} = {}) {
  let value = tagNormalize(labels), generation = 0, timer = null;
  host.classList.add('tag-picker');
  host.innerHTML = `<div class="tag-picker-chips" aria-label="${esc(label)}"></div>
<input class="ef-control tag-picker-input" type="text" maxlength="${TAG_MAX_LENGTH}" autocomplete="off" spellcheck="false" aria-label="Add a tag" placeholder="Add a tag"${disabled ? ' disabled' : ''}>
<div class="tag-picker-menu" role="listbox" hidden></div><p class="tag-picker-error ferr" role="alert" hidden></p>`;
  const [chips, input, menu, problem] = ['.tag-picker-chips', 'input', '.tag-picker-menu', '.tag-picker-error'].map(selector => host.querySelector(selector));
  const holds = (list, text) => list.some(item => tagKey(item) === tagKey(text));
  const complain = text => {
    if (text) problem.textContent = text;
    problem.hidden = !text;
  };
  const button = (className, text) => Object.assign(elt('button', className, text), {type: 'button'});
  const paint = () => chips.replaceChildren(...value.map(tag => {
    const chip = elt('span', 'chip tag-chip'), remove = button('tag-remove', '×');
    remove.disabled = disabled;
    remove.setAttribute('aria-label', `Remove tag ${tag}`);
    remove.onclick = () => change(value.filter(other => other !== tag));
    chip.append(elt('span', '', tag), remove);
    return chip;
  }));
  const change = next => {
    value = next;
    paint();
    onChange?.(value.slice());
  };
  const close = () => {
    menu.hidden = true;
    menu.replaceChildren();
  };
  const add = text => {
    const [tag] = tagNormalize([text]);
    if (!tag) return complain(`A tag is a visible label of 1 to ${TAG_MAX_LENGTH} characters.`);
    complain('');
    input.value = '';
    close();
    if (holds(value, tag)) return;
    if (value.length >= TAG_MAX_COUNT) return complain(`At most ${TAG_MAX_COUNT} tags.`);
    change([...value, tag]);
  };
  const suggest = async () => {
    const mine = ++generation, query = input.value.trim();
    const current = () => mine === generation && host.isConnected;
    let found = [];
    try {
      const data = await workCall(project, 'tags_list', {query: query.slice(0, TAG_MAX_LENGTH), limit: 20});
      found = (data.tags || []).map(tag => tag.label);
      complain('');
    } catch (_) {
      if (current()) complain('Could not load the tags.');
    }
    if (!current()) return;
    const offers = found.filter(tag => !holds(value, tag)).map(tag => [tag, tag]);
    if (tagValid(query) && !offers.some(([tag]) => tagKey(tag) === tagKey(query)) && !holds(value, query)) offers.push([query, `Create “${query}”`]);
    menu.replaceChildren(...offers.map(([tag, text]) => {
      const option = button('tag-option', text);
      option.setAttribute('role', 'option');
      option.onmousedown = event => event.preventDefault(); // keeps the input focused
      option.onclick = () => add(tag);
      return option;
    }));
    menu.hidden = !offers.length;
  };
  input.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(suggest, 150);
  };
  input.onfocus = () => suggest();
  input.onblur = () => setTimeout(close, 150);
  input.onkeydown = event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      if (input.value.trim()) add(input.value);
    } else if (event.key === 'Escape' && !menu.hidden) {
      event.stopPropagation();
      close();
    }
  };
  paint();
  return {
    labels: () => value.slice(),
    set: next => {
      value = tagNormalize(next);
      paint();
    },
  };
}
